"""
Kite market data with the SAME method surface as Strategy 1's DhanRest, so the
hubs swap provider without their logic changing:

  daily_history(token, days_back)   /instruments/historical/{token}/day
  index_history(token, days_back)   same endpoint, an INDICES token
  ohlc(tokens)                      /quote/ohlc   today's open/last per token
  ltp(tokens)                       /quote/ltp    last price per token
  scrip_master_nse_eq()             /instruments/NSE   symbol -> token
  index_tokens()                    /instruments/NSE   index name -> token

Ids are Kite instrument_tokens as strings. They are resolved fresh from the
day's instruments dump and held in memory only: the Dhan security ids stored
in the databases are never overwritten, so switching back is one env flag.

COMPLETED BARS ONLY. Dhan's daily API is T-1, and both hubs rely on that: a
bar that is present is final, so "every symbol has T's bar" is the signal to
freeze. Kite's day candle for TODAY exists while the session is still trading.
So today's (IST) candle is always dropped here — day T's bar appears at 00:00
IST on T+1, exactly the Dhan semantics, and the evening/overnight freeze runs on
the settled bar with the token issued that morning (valid to 06:00).

Rate limits (Kite): historical 3 req/s, quote 1 req/s. Both hubs share one
limiter per endpoint class so they can never exceed them together.
"""
from __future__ import annotations

import asyncio
import csv
import io
import logging
import time
from datetime import datetime, timedelta

from .. import config
from . import auth
from .rest import KiteRest

log = logging.getLogger("equity.kite.equity")

HIST_MIN_INTERVAL = 0.36          # < 3 req/s
QUOTE_MIN_INTERVAL = 1.05         # < 1 req/s
QUOTE_CHUNK = 250                 # instruments per quote call (Kite max 1000; URL length)


class _Pacer:
    def __init__(self, interval: float):
        self.interval = interval
        self._lock = asyncio.Lock()
        self._last = 0.0

    async def wait(self) -> None:
        async with self._lock:
            gap = self.interval - (time.monotonic() - self._last)
            if gap > 0:
                await asyncio.sleep(gap)
            self._last = time.monotonic()


_HIST = _Pacer(HIST_MIN_INTERVAL)
_QUOTE = _Pacer(QUOTE_MIN_INTERVAL)

# One parsed instruments dump per IST day, shared by every adapter instance.
_MASTER: dict = {"day": None, "eq": {}, "idx": {}, "tok2key": {}}
_MASTER_LOCK = asyncio.Lock()


def parse_instruments(text: str) -> tuple[dict[str, str], dict[str, str], dict[str, str]]:
    """Kite's NSE instruments CSV -> (equities, indices, token -> 'NSE:SYMBOL').

    equities: tradingsymbol -> token for instrument_type EQ on segment NSE. A
              plain symbol wins (hyphens are legal: BAJAJ-AUTO, NAM-INDIA);
              a 2-letter tail is a series variant ('SYM-BE', 'SYM-RR'), used
              only when the stock has no plain listing — BE first.
    indices:  upper-case tradingsymbol -> token for segment INDICES.
    """
    eq: dict[str, str] = {}
    be: dict[str, str] = {}
    alt: dict[str, str] = {}
    idx: dict[str, str] = {}
    tok2key: dict[str, str] = {}
    for row in csv.DictReader(io.StringIO(text)):
        try:
            seg = (row.get("segment") or "").strip().upper()
            tok = (row.get("instrument_token") or "").strip()
            sym = (row.get("tradingsymbol") or "").strip().upper()
            if not tok or not sym:
                continue
            if seg == "INDICES":
                idx.setdefault(sym, tok)
                tok2key[tok] = f"NSE:{sym}"
            elif seg == "NSE" and (row.get("instrument_type") or "").strip().upper() == "EQ":
                tok2key[tok] = f"NSE:{sym}"
                base, _, tail = sym.rpartition("-")
                if base and len(tail) == 2:          # a series variant: SYM-BE, SYM-RR, SYM-N1 ...
                    (be if tail == "BE" else alt).setdefault(base, tok)
                else:                                # EQ series, incl. BAJAJ-AUTO / NAM-INDIA
                    eq.setdefault(sym, tok)
        except Exception:                      # one bad row never kills the map
            continue
    for s, t in be.items():
        eq.setdefault(s, t)
    for s, t in alt.items():                         # e.g. REITs/InvITs (-RR / -IV)
        eq.setdefault(s, t)
    return eq, idx, tok2key


def candles_to_bars(candles: list[list], today_iso: str) -> list[dict]:
    """[ts, o, h, l, c, v] -> the bar dicts both hubs store. Today's candle
    (still forming while the market is open) is DROPPED — see module doc."""
    out = []
    for c in candles or []:
        t = datetime.strptime(str(c[0]), "%Y-%m-%dT%H:%M:%S%z").astimezone(config.IST)
        d = t.date().isoformat()
        if d >= today_iso:
            continue
        out.append({"date": d, "ts": int(t.timestamp()),
                    "ist": t.strftime("%Y-%m-%d %H:%M:%S"),
                    "o": float(c[1]), "h": float(c[2]), "l": float(c[3]),
                    "c": float(c[4]),
                    "volume": float(c[5]) if len(c) > 5 and c[5] is not None else 0.0})
    return out


class KiteEquityRest:
    provider = "kite"

    def __init__(self, session: auth.KiteSession | None = None):
        self.session = session or auth.session
        self.api = KiteRest(self.session)

    async def aclose(self) -> None:
        await self.api.aclose()

    # ------------------------------------------------------------ instruments

    async def _master(self) -> dict:
        today = datetime.now(config.IST).date().isoformat()
        async with _MASTER_LOCK:
            if _MASTER["day"] != today or not _MASTER["eq"]:
                text = await self.api.instruments_csv("NSE")
                eq, idx, tok2key = parse_instruments(text)
                if not eq:
                    raise RuntimeError("Kite instruments dump has no NSE equities")
                _MASTER.update(day=today, eq=eq, idx=idx, tok2key=tok2key)
                log.info("Kite instruments: %d NSE equities, %d indices", len(eq), len(idx))
        return _MASTER

    async def scrip_master_nse_eq(self) -> dict[str, str]:
        return dict((await self._master())["eq"])

    async def index_tokens(self) -> dict[str, str]:
        return dict((await self._master())["idx"])

    async def index_token(self, name: str) -> str:
        idx = await self.index_tokens()
        tok = idx.get(name.strip().upper())
        if not tok:
            raise RuntimeError(f"Kite has no index named {name!r} in the NSE INDICES dump")
        return tok

    # ------------------------------------------------------------- historical

    async def _historical(self, token: str, days_back: int) -> list[dict]:
        to_d = datetime.now(config.IST).date()
        from_d = to_d - timedelta(days=int(days_back * 1.7) + 30)
        await _HIST.wait()
        candles = await self.api.historical(int(token), "day", from_d.isoformat(),
                                            to_d.isoformat())
        return candles_to_bars(candles, to_d.isoformat())

    async def daily_history(self, security_id: str, days_back: int = 330) -> list[dict]:
        return await self._historical(str(security_id), days_back)

    async def index_history(self, security_id, days_back: int = 330) -> list[dict]:
        return await self._historical(str(security_id), days_back)

    # ------------------------------------------------------------------ quote

    async def _quote(self, kind: str, tokens: list[str]) -> dict[str, dict]:
        m = (await self._master())["tok2key"]
        keys = {m[str(t)]: str(t) for t in tokens if str(t) in m}
        out: dict[str, dict] = {}
        items = list(keys)
        for i in range(0, len(items), QUOTE_CHUNK):
            chunk = items[i:i + QUOTE_CHUNK]
            await _QUOTE.wait()
            data = await self.api.get_json(f"/quote/{kind}", params=[("i", k) for k in chunk]) or {}
            for k, q in data.items():
                tok = keys.get(k) or str(q.get("instrument_token") or "")
                if tok:
                    out[tok] = q
        return out

    async def ohlc(self, security_ids: list[str], segment: str = "NSE_EQ") -> dict[str, dict]:
        """Today's OHLC per token (the OPEN is what fills use). Kite's ohlc.close
        is the PREVIOUS session's close; only `open` and `last` are used."""
        out = {}
        for tok, q in (await self._quote("ohlc", security_ids)).items():
            o = q.get("ohlc") or {}
            out[tok] = {"open": o.get("open"), "high": o.get("high"), "low": o.get("low"),
                        "close": o.get("close"), "last": q.get("last_price")}
        return out

    async def ltp(self, security_ids: list[str]) -> dict[str, float]:
        return {tok: float(q["last_price"])
                for tok, q in (await self._quote("ltp", security_ids)).items()
                if q.get("last_price")}
