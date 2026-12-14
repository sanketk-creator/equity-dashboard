"""
Kite data-provider tests: parsers, the completed-bar guard, the parity
comparison, and both hubs switching ids/feeds without touching stored Dhan ids.
DATA_PROVIDER stays "dhan" by default — every other test file runs on Dhan.
"""
from __future__ import annotations

import asyncio
import base64
import os
import struct
import sys
import tempfile
from datetime import date, datetime, timedelta
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from backend import config as cfg
from backend import creds, provider
from backend.kite import auth as KA
from backend.kite.equity import KiteEquityRest, candles_to_bars, parse_instruments
from backend.kite.feed import parse_binary
from backend.kite.parity import compare_series, summarise
from backend.kite.totp import totp_now

HEADER = ("instrument_token,exchange_token,tradingsymbol,name,last_price,expiry,"
          "strike,tick_size,lot_size,instrument_type,segment,exchange\n")
DUMP = HEADER + "\n".join([
    "738561,2885,RELIANCE,RELIANCE INDUSTRIES,0,,0,0.1,1,EQ,NSE,NSE",
    "408065,1594,INFY,INFOSYS,0,,0,0.05,1,EQ,NSE,NSE",
    "111,1,SMALLCO-BE,SMALLCO,0,,0,0.01,1,EQ,NSE,NSE",          # BE only -> used
    "222,2,INFY-BE,INFOSYS,0,,0,0.01,1,EQ,NSE,NSE",             # EQ exists -> ignored
    "333,3,GOLDBEES,GOLD ETF,0,,0,0.01,1,EQ,NSE,NSE",
    "444,4,SOMEBOND-N1,BOND,0,,0,0.01,1,EQ,NSE,NSE",            # series variant -> fallback
    "16669,65,BAJAJ-AUTO,BAJAJ AUTO,0,,0,0.5,1,EQ,NSE,NSE",      # hyphen is part of the symbol
    "555,5,NAM-INDIA,NIPPON AMC,0,,0,0.05,1,EQ,NSE,NSE",
    "666,6,EMBASSY-RR,EMBASSY REIT,0,,0,0.01,1,EQ,NSE,NSE",
    "256265,1001,NIFTY 50,NIFTY 50,0,,0,0,0,EQ,INDICES,NSE",
    "268041,1047,NIFTY 500,NIFTY 500,0,,0,0,0,EQ,INDICES,NSE",
    "263433,1029,NIFTY AUTO,NIFTY AUTO,0,,0,0,0,EQ,INDICES,NSE",
    "bad,row",
    "999,9,NIFTY26DECFUT,NIFTY,0,2026-12-29,0,0.1,65,FUT,NFO-FUT,NFO",
])


# ---------------------------------------------------------------- defaults

def test_default_provider_is_dhan_and_factory_returns_dhan_clients():
    assert cfg.DATA_PROVIDER == "dhan"
    assert provider.make_rest().__class__.__name__ == "DhanRest"
    assert provider.make_rest(for_s23=True).__class__.__name__ == "S23Rest"


def test_kite_mode_factory_and_creds_follow_the_kite_session(monkeypatch):
    monkeypatch.setattr(cfg, "DATA_PROVIDER", "kite")
    assert isinstance(provider.make_rest(), KiteEquityRest)
    assert isinstance(provider.make_rest(for_s23=True), KiteEquityRest)
    s = KA.session
    monkeypatch.setattr(s, "state", KA.TokenState())
    assert creds.current.ok is False                       # no Kite token -> not ok
    s.state.access_token = "abcdefghijklmnopqrst"
    s.state.issued_on = KA.now_ist().date() if KA.now_ist().hour >= 6 else \
        KA.now_ist().date() - timedelta(days=1)
    assert creds.current.ok is True
    st = creds.current.status()
    assert st["provider"] == "kite" and st["configured"] and not st["expired"]
    assert "abcdefghijklmnopqrst" not in repr(st)           # never the full token


# ---------------------------------------------------------------- auth / totp

def test_totp_rfc6238_vectors():
    secret = base64.b32encode(b"12345678901234567890").decode()
    assert totp_now(secret, at=59, digits=8) == "94287082"
    assert totp_now(secret, at=1111111109, digits=8) == "07081804"


def test_token_expiry_and_pre_six_am_issue(monkeypatch):
    d = date(2026, 12, 11)
    exp = KA.token_expiry_for(d)
    assert exp.hour == 6 and exp.date() == date(2026, 12, 12)
    sess = KA.KiteSession(cache_path=os.path.join(tempfile.mkdtemp(), "t.json"))
    monkeypatch.setattr(KA, "now_ist", lambda: datetime(2026, 12, 11, 2, 0, tzinfo=cfg.IST))
    sess._adopt("x" * 20, "pasted", None)
    assert sess.state.issued_on == date(2026, 12, 10)       # dies 06:00 on the 11th
    monkeypatch.setattr(KA, "now_ist", lambda: datetime(2026, 12, 11, 7, 0, tzinfo=cfg.IST))
    sess._adopt("y" * 20, "pasted", None)
    assert sess.state.issued_on == date(2026, 12, 11)
    assert KA._extract_request_token("https://127.0.0.1/?request_token=AbC123xyz456789012&status=success") == "AbC123xyz456789012"


# ---------------------------------------------------------------- instruments

def test_parse_instruments_equities_indices_and_series_rule():
    eq, idx, tok2key = parse_instruments(DUMP)
    assert eq["RELIANCE"] == "738561" and eq["INFY"] == "408065"
    assert eq["SMALLCO"] == "111"                    # BE used when no EQ listing
    assert "SOMEBOND-N1" not in eq and eq["SOMEBOND"] == "444"
    assert eq["BAJAJ-AUTO"] == "16669" and eq["NAM-INDIA"] == "555" and eq["EMBASSY"] == "666"
    assert idx["NIFTY 50"] == "256265" and idx["NIFTY 500"] == "268041"
    assert "NIFTY26DECFUT" not in eq and "999" not in tok2key
    assert tok2key["408065"] == "NSE:INFY" and tok2key["256265"] == "NSE:NIFTY 50"


# ---------------------------------------------------------------- completed bars

def test_candles_drop_todays_forming_bar_and_keep_ist_dates():
    c = [["2026-12-09T00:00:00+0530", 100, 105, 99, 104, 1000],
         ["2026-12-10T00:00:00+0530", 104, 106, 103, 105.5, 2000],
         ["2026-12-11T00:00:00+0530", 105.5, 107, 105, 106, 300]]   # today: forming
    bars = candles_to_bars(c, "2026-12-11")
    assert [b["date"] for b in bars] == ["2026-12-09", "2026-12-10"]
    assert bars[1] == {**bars[1], "o": 104.0, "h": 106.0, "l": 103.0, "c": 105.5, "volume": 2000.0}
    assert bars[0]["ist"] == "2026-12-09 00:00:00"


# ---------------------------------------------------------------- feed packets

def _pkt(*ints):
    return struct.pack(">" + "i" * len(ints), *ints)


def test_full_mode_equity_packet_carries_last_trade_time_and_day_open():
    ltt = 1_796_800_000
    # token, ltp, last_qty, avg, volume, buy_q, sell_q, open, high, low, close
    quote = _pkt(408065, 155050, 10, 154900, 123456, 1000, 900, 154000, 156000, 153500, 152000)
    full = quote + _pkt(ltt, 0, 0, 0, ltt + 1) + b"\x00" * (184 - 64)
    assert len(full) == 184
    frame = struct.pack(">H", 2)
    for p in (quote, full):
        frame += struct.pack(">H", len(p)) + p
    q, f = parse_binary(frame)
    assert q.mode == "quote" and q.last_trade_time is None    # quote mode: NO LTT
    assert f.mode == "full" and f.last_trade_time == ltt and f.ltp == 1550.50
    assert f.open == 1540.00 and f.volume == 123456 and not f.is_index


# ---------------------------------------------------------------- parity

def test_compare_series_flags_price_and_volume_differences():
    st = [{"date": f"2026-12-0{i}", "o": 10, "h": 11, "l": 9, "c": 10.5, "volume": 100}
          for i in range(1, 6)]
    same = [dict(b) for b in st]
    r = compare_series(same, st, 30)
    assert r["compared"] == 5 and not r["price_mismatch_dates"] and r["vol_ratio_median"] == 1.0
    kb = [dict(b) for b in st]
    kb[2]["c"] = 10.55                                  # 5 paise off
    kb[0]["volume"] = 200                               # split-adjusted volume, say
    del kb[4]                                           # a session Kite lacks
    r = compare_series(kb, st, 30)
    assert [m["date"] for m in r["price_mismatch_dates"]] == ["2026-12-03"]
    assert r["missing_in_kite"] == ["2026-12-05"] and r["vol_ratio_max"] == 2.0
    sm = summarise({"S1:A": r, "S1:B": compare_series(same, st, 30), "S23:C": {"error": "x"}})
    assert sm["price_mismatch_series"] == ["S1:A"] and sm["volume_mismatch_series"] == ["S1:A"]
    assert sm["errors"] == ["S23:C"] and sm["all_prices_match"] is False


# ---------------------------------------------------------------- adapter

class FakeApi:
    def __init__(self):
        self.calls = []

    async def instruments_csv(self, exchange):
        self.calls.append(("instruments", exchange))
        return DUMP

    async def get_json(self, path, params=None):
        self.calls.append((path, params))
        keys = [v for _, v in params]
        tok = {"NSE:INFY": 408065, "NSE:RELIANCE": 738561}
        if path == "/quote/ohlc":
            return {k: {"instrument_token": tok[k], "last_price": 1.0,
                        "ohlc": {"open": 10.0, "high": 11, "low": 9, "close": 9.5}} for k in keys}
        return {k: {"instrument_token": tok[k], "last_price": 12.5} for k in keys}

    async def historical(self, token, interval, f, t, oi=False):
        self.calls.append(("hist", token, interval))
        return [["2026-12-10T00:00:00+0530", 1, 2, 0.5, 1.5, 10]]

    async def aclose(self):
        pass


def _adapter():
    from backend.kite import equity as KE
    KE._MASTER.update(day=None, eq={}, idx={}, tok2key={})
    a = KiteEquityRest(session=KA.KiteSession(cache_path=os.path.join(tempfile.mkdtemp(), "t")))
    a.api = FakeApi()
    return a


def test_adapter_quotes_by_token_and_caches_the_dump_per_day():
    a = _adapter()
    run = asyncio.new_event_loop().run_until_complete
    o = run(a.ohlc(["408065", "738561", "123"]))               # unknown token skipped
    assert o["408065"]["open"] == 10.0 and set(o) == {"408065", "738561"}
    assert run(a.ltp(["408065"])) == {"408065": 12.5}
    assert run(a.index_token("nifty 50")) == "256265"
    with pytest.raises(RuntimeError):
        run(a.index_token("NIFTY MEDIA"))                      # fails loudly
    assert sum(1 for c in a.api.calls if c[0] == "instruments") == 1
    bars = run(a.daily_history("408065", 10))
    assert bars and bars[0]["date"] == "2026-12-10" and ("hist", 408065, "day") in a.api.calls


# ---------------------------------------------------------------- hubs in kite mode

def test_s1_hub_maps_kite_tokens_in_memory_and_routes_full_mode_ticks(monkeypatch):
    monkeypatch.setattr(cfg, "DB_PATH", os.path.join(tempfile.mkdtemp(), "equity.db"))
    monkeypatch.setattr(cfg, "DATA_PROVIDER", "kite")
    monkeypatch.setattr(type(creds.current), "ok", property(lambda self: True))
    from backend import hub as HUB
    h = HUB.EquityHub()
    h.rest = _adapter()
    run = asyncio.new_event_loop().run_until_complete
    run(h.store.upsert_constituent("INFY", security_id="1594"))     # a Dhan id
    run(h.store.upsert_constituent("LTIM"))
    run(h._map_symbols())
    assert h.symbol_ids["INFY"] == "408065" and "LTIM" in h.unmapped
    stored = {c["symbol"]: c["security_id"] for c in run(h.store.constituents())}
    assert stored["INFY"] == "1594"                                  # Dhan id untouched
    assert run(h._bench_id()) == "256265"
    seen = []
    h.recorder.on_trade = lambda *a: seen.append(a)

    class T:
        token, ltp, last_trade_time, open, is_index = 408065, 1550.5, 1_796_800_000, 1540.0, False
        mode = "full"
    run(h._on_kite_tick(T))
    T.mode = "quote"
    run(h._on_kite_tick(T))                                         # no LTT -> ignored
    assert seen == [("INFY", 1550.5, 1_796_800_000, 1540.0)]


def test_s23_hub_kite_mode_overlays_tokens_and_lists_kite_indices(monkeypatch):
    monkeypatch.setattr(cfg, "DB_PATH", os.path.join(tempfile.mkdtemp(), "equity.db"))
    from backend.s23 import hub as H
    h = H.StrategiesHub()
    run = asyncio.new_event_loop().run_until_complete

    def seed(c):
        c.execute("DELETE FROM universe")
        c.execute("INSERT INTO universe(symbol,active,sector,security_id) VALUES('INFY',1,'IT','1594')")
        c.execute("INSERT INTO universe(symbol,active,sector,security_id) VALUES('NOTKITE',1,'IT','7')")
    run(h.store.tx(seed))
    monkeypatch.setattr(cfg, "DATA_PROVIDER", "kite")
    monkeypatch.setattr(type(creds.current), "ok", property(lambda self: True))
    h.rest = _adapter()
    run(h.map_symbols())
    rows = run(h.universe_rows())
    assert rows["INFY"]["security_id"] == "408065" and rows["NOTKITE"]["security_id"] is None
    # only NIFTY 500 + NIFTY AUTO exist in the fake dump -> mapping incomplete, loudly
    assert h.status["mapped"] is False and "NIFTY PHARMA" in h.status["errors"][0]
    ins = run(h._instruments())
    assert ("IDX:NIFTY 500", "268041", True) in ins and ("INFY", "408065", False) in ins
    raw = run(h.store.q("SELECT security_id FROM universe WHERE symbol='INFY'"))
    assert raw[0]["security_id"] == "1594"                          # Dhan id untouched


def test_kite_login_cap_survives_a_restart(monkeypatch):
    """Zerodha locks an account after 3 failed 2FA attempts: the daily cap must
    be read from the database, not from process memory."""
    db = os.path.join(tempfile.mkdtemp(), "equity.db")
    monkeypatch.setattr(cfg, "DB_PATH", db)
    monkeypatch.setattr(cfg, "KITE_API_KEY", "k")
    monkeypatch.setattr(cfg, "KITE_API_SECRET", "s")
    monkeypatch.setattr(cfg, "KITE_USER_ID", "u")
    monkeypatch.setattr(cfg, "KITE_PASSWORD", "p")
    monkeypatch.setattr(cfg, "KITE_TOTP_SECRET", "GEZDGNBVGY3TQOJQ")
    monkeypatch.setattr(KA.session, "state", KA.TokenState())
    monkeypatch.setattr(KA.session, "load_cache", lambda: False)
    calls = []

    async def boom():
        calls.append(1)
        raise KA.KiteAuthError("step 3 (TOTP): invalid")
    monkeypatch.setattr(KA.session, "login_automated", boom)
    from backend import hub as HUB
    monkeypatch.setattr(HUB, "now_ist", lambda: datetime(2026, 12, 11, 7, 0, tzinfo=cfg.IST))
    run = asyncio.new_event_loop().run_until_complete
    for _ in range(3):                                   # three "restarts"
        h = HUB.EquityHub()
        for _ in range(3):
            h._kite_last_try = 0.0                       # skip the 10-minute spacing
            run(h._kite_token_step())
        h.store.close()
    assert len(calls) == cfg.KITE_MAX_AUTO_ATTEMPTS == 2


def test_kite_never_overwrites_stored_bars_but_adds_new_dates(monkeypatch):
    """Kite back-adjusts history for dividends (INFY 2026-10-30: NSE 1185.0,
    Kite 1158.5). Stored bars must stay as they are; only new dates are added."""
    monkeypatch.setattr(cfg, "DB_PATH", os.path.join(tempfile.mkdtemp(), "equity.db"))
    from backend.storage import Storage
    from backend.s23.store import Store
    run = asyncio.new_event_loop().run_until_complete
    s1 = Storage(cfg.DB_PATH)
    s23 = Store(os.path.join(tempfile.mkdtemp(), "strategies.db"))
    old = {"date": "2026-10-30", "o": 1190, "h": 1195, "l": 1180, "c": 1185.0, "volume": 13030713}
    for st in (s1, s23):
        run(st.upsert_bars("INFY", [old]))                       # Dhan mode: written
    monkeypatch.setattr(cfg, "DATA_PROVIDER", "kite")
    kite = [{**old, "c": 1158.5, "o": 1163}, {"date": "2026-11-03", "o": 1150, "h": 1152,
                                             "l": 1140, "c": 1148.1, "volume": 10495455}]
    for st in (s1, s23):
        run(st.upsert_bars("INFY", kite))
    got1 = {b["date"]: b["c"] for b in run(s1.bars_for("INFY", 10))}
    got2 = {b["date"]: b["c"] for b in run(s23.q("SELECT date,c FROM bars WHERE symbol='INFY'"))}
    assert got1 == got2 == {"2026-10-30": 1185.0, "2026-11-03": 1148.1}
    run(s1.upsert_bars("INFY", [{**old, "c": 1.0}], overwrite=True))   # operator import
    assert {b["date"]: b["c"] for b in run(s1.bars_for("INFY", 10))}["2026-10-30"] == 1.0


def test_kite_mode_does_not_rescale_volume_already_adjusted_by_kite(monkeypatch):
    monkeypatch.setattr(cfg, "DB_PATH", os.path.join(tempfile.mkdtemp(), "equity.db"))
    from backend import hub as HUB
    h = HUB.EquityHub()
    run = asyncio.new_event_loop().run_until_complete
    called = []

    async def scale(*a):
        called.append(a)

    async def acts(status):
        return [{"symbol": "TECHM", "factor": 2.0, "skip_volume": 0, "ex_date": "2026-11-30"}]
    monkeypatch.setattr(h.store, "scale_volume_adj_before", scale)
    monkeypatch.setattr(h.store, "corp_actions", acts)
    run(h._reapply_volume_factors("TECHM"))
    assert len(called) == 1                                      # Dhan: scaled
    monkeypatch.setattr(cfg, "DATA_PROVIDER", "kite")
    run(h._reapply_volume_factors("TECHM"))
    assert len(called) == 1                                      # Kite: already adjusted


def test_unmapped_symbol_does_not_block_freeze_unless_held(monkeypatch):
    """2026-12-11: ICICIPRULI had Dhan bars to 12-10 but no Kite id, so the
    12-11 freeze waited for it forever and S1 skipped 12-14."""
    monkeypatch.setattr(cfg, "DB_PATH", os.path.join(tempfile.mkdtemp(), "equity.db"))
    from backend import hub as HUB
    h = HUB.EquityHub()
    run = asyncio.new_event_loop().run_until_complete

    async def latest():
        return {"ICICIPRULI": "2026-12-10", "INFY": "2026-12-10", "TCS": "2026-12-11"}

    async def active():
        return ["ICICIPRULI", "INFY", "TCS"]
    monkeypatch.setattr(h.store, "latest_bar_dates", latest)
    monkeypatch.setattr(h, "_active_symbols", active)
    h.symbol_ids = {"INFY": "1", "TCS": "2"}
    h.unmapped = ["ICICIPRULI"]
    missing, no_data = run(h._missing_for("2026-12-11"))
    assert missing == ["INFY"] and no_data == ["ICICIPRULI"]
    # mapping failed entirely -> nothing is waived
    h.symbol_ids = {}
    missing, _ = run(h._missing_for("2026-12-11"))
    assert missing == ["ICICIPRULI", "INFY"]
    # held -> still blocks
    h.symbol_ids = {"INFY": "1", "TCS": "2"}
    monkeypatch.setattr(h, "_held_anywhere", lambda: {"ICICIPRULI"})
    missing, _ = run(h._missing_for("2026-12-11"))
    assert missing == ["ICICIPRULI", "INFY"]
