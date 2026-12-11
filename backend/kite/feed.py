"""
The Kite websocket, parsed by hand.

Kite streams binary packets. The official Python client wraps them in Twisted,
which does not sit well inside an asyncio service, and the packet format is
small and stable enough that parsing it directly is less code than adapting the
client. The layout below is Kite Connect v3's documented one.

Message  = int16 packet count, then per packet: int16 length + payload.
Packet   = int32 instrument_token, then fields by MODE and by whether the
           instrument is an index (segment 9, i.e. token & 0xFF == 9):

  8 bytes            LTP mode:        last_price
  28 / 32 bytes      index quote/full: last_price high low open close change
                                        [exchange_timestamp]
  44 bytes           quote:           last_price last_qty avg_price VOLUME
                                        buy_qty sell_qty open high low close
  184 bytes          full:            quote + last_trade_time oi oi_high oi_low
                                        exchange_timestamp + 10 depth levels

All int32 big-endian. Prices are in paise (divide by 100) except the currency
segments, which are not used here.

Three kinds of instrument ride the same socket and are told apart by the hub,
not here: the three index spots (price), the three futures (VOLUME), and the
option strikes (premiums). Everything is requested in FULL mode so the futures
carry volume and the options carry a last-trade time.

One-byte binary messages are heartbeats. Text messages are JSON: order updates
(never any, we place none) and error notices, which are logged.
"""
from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import struct
import time
from dataclasses import dataclass
from typing import Awaitable, Callable

import websockets

from .. import config

log = logging.getLogger("equity.kite.feed")

INDICES_SEGMENT = 9


@dataclass
class Tick:
    token: int
    ltp: float
    is_index: bool
    volume: int | None = None            # day cumulative, futures/options only
    oi: int | None = None
    open: float | None = None
    high: float | None = None
    low: float | None = None
    close: float | None = None           # previous close
    last_trade_time: int | None = None
    exchange_time: int | None = None
    mode: str = "ltp"


TickHandler = Callable[[Tick], Awaitable[None]]


def parse_binary(data: bytes) -> list[Tick]:
    """Parse one binary frame into ticks. Malformed packets are skipped."""
    if len(data) < 2:
        return []      # heartbeat
    count = struct.unpack_from(">H", data, 0)[0]
    pos = 2
    out: list[Tick] = []
    for _ in range(count):
        if pos + 2 > len(data):
            break
        length = struct.unpack_from(">H", data, pos)[0]
        pos += 2
        packet = data[pos:pos + length]
        pos += length
        tick = _parse_packet(packet)
        if tick is not None:
            out.append(tick)
    return out


def _parse_packet(p: bytes) -> Tick | None:
    n = len(p)
    if n < 8:
        return None
    token = struct.unpack_from(">I", p, 0)[0]
    segment = token & 0xFF
    divisor = 100.0
    if segment == 3:           # CDS
        divisor = 10_000_000.0
    elif segment == 6:         # BCD
        divisor = 10_000.0
    is_index = segment == INDICES_SEGMENT

    def price(off: int) -> float:
        return struct.unpack_from(">i", p, off)[0] / divisor

    def u32(off: int) -> int:
        return struct.unpack_from(">I", p, off)[0]

    if n == 8:
        return Tick(token=token, ltp=price(4), is_index=is_index, mode="ltp")

    if is_index and n in (28, 32):
        t = Tick(token=token, ltp=price(4), is_index=True,
                 high=price(8), low=price(12), open=price(16), close=price(20),
                 mode="quote" if n == 28 else "full")
        if n == 32:
            t.exchange_time = u32(28)
        return t

    if n in (44, 184):
        t = Tick(token=token, ltp=price(4), is_index=is_index,
                 volume=u32(16), open=price(28), high=price(32), low=price(36),
                 close=price(40), mode="quote" if n == 44 else "full")
        if n == 184:
            t.last_trade_time = u32(44)
            t.oi = u32(48)
            t.exchange_time = u32(60)
        return t
    return None


class KiteFeed:
    """
    Keeps one websocket open, re-subscribes after every reconnect, and hands
    every tick to `on_tick`.

    `token_provider` returns the current access token, or None. It is a
    callable rather than a value because the token changes every morning and
    the feed must pick up the new one on its next reconnect without a restart.
    """

    def __init__(self, on_tick: TickHandler,
                 token_provider: Callable[[], str | None]):
        self.on_tick = on_tick
        self.token_provider = token_provider
        self.connected = False
        self.reconnects = 0
        self.last_message_at: float | None = None
        self.last_error: str | None = None
        self.messages = 0
        self.ticks = 0
        self._wanted: set[int] = set()
        self._ws: websockets.WebSocketClientProtocol | None = None
        self._task: asyncio.Task | None = None
        self._lock = asyncio.Lock()
        self._force_reconnect = asyncio.Event()

    # -- lifecycle -----------------------------------------------------------

    def start(self) -> None:
        if self._task is None:
            self._task = asyncio.create_task(self._run(), name="kite-feed")

    async def stop(self) -> None:
        if self._task:
            self._task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await self._task
            self._task = None
        await self._close()

    async def reconnect(self) -> None:
        """Drop the socket so the loop reconnects with the current token."""
        self._force_reconnect.set()
        await self._close()

    async def _close(self) -> None:
        ws = self._ws
        self._ws = None
        self.connected = False
        if ws is not None:
            with contextlib.suppress(Exception):
                await ws.close()

    # -- subscriptions -----------------------------------------------------------

    async def subscribe(self, tokens: list[int]) -> None:
        new = [t for t in tokens if t not in self._wanted]
        if not new:
            return
        self._wanted.update(new)
        await self._send_subscribe(new)

    async def unsubscribe(self, tokens: list[int]) -> None:
        gone = [t for t in tokens if t in self._wanted]
        if not gone:
            return
        self._wanted.difference_update(gone)
        if self._ws is not None and self.connected:
            with contextlib.suppress(Exception):
                await self._ws.send(json.dumps({"a": "unsubscribe", "v": gone}))

    async def _send_subscribe(self, tokens: list[int]) -> None:
        if self._ws is None or not self.connected or not tokens:
            return
        try:
            for i in range(0, len(tokens), 500):
                chunk = tokens[i:i + 500]
                await self._ws.send(json.dumps({"a": "subscribe", "v": chunk}))
                await self._ws.send(json.dumps({"a": "mode", "v": ["full", chunk]}))
        except Exception as exc:  # noqa: BLE001
            self.last_error = f"subscribe: {exc}"
            log.warning(self.last_error)

    # -- the loop --------------------------------------------------------------

    async def _run(self) -> None:
        backoff = 2.0
        while True:
            token = self.token_provider()
            if not token or not config.KITE_API_KEY:
                self.connected = False
                await asyncio.sleep(5)
                continue
            url = f"{config.KITE_WS_URL}?api_key={config.KITE_API_KEY}&access_token={token}"
            try:
                async with websockets.connect(url, ping_interval=20, ping_timeout=20,
                                              max_size=2 ** 22, open_timeout=20) as ws:
                    self._ws = ws
                    self.connected = True
                    self.last_error = None
                    self._force_reconnect.clear()
                    backoff = 2.0
                    log.info("Kite feed connected; re-subscribing %d tokens",
                             len(self._wanted))
                    await self._send_subscribe(sorted(self._wanted))
                    async for message in ws:
                        self.messages += 1
                        self.last_message_at = time.monotonic()
                        if isinstance(message, (bytes, bytearray)):
                            if len(message) <= 1:
                                continue          # heartbeat
                            for tick in parse_binary(bytes(message)):
                                self.ticks += 1
                                try:
                                    await self.on_tick(tick)
                                except Exception as exc:  # noqa: BLE001
                                    log.exception("tick handler: %s", exc)
                        else:
                            self._text(message)
                        if self._force_reconnect.is_set():
                            break
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # noqa: BLE001
                self.last_error = f"{type(exc).__name__}: {exc}"
                log.warning("feed disconnected: %s", self.last_error)
            finally:
                self.connected = False
                self._ws = None
                self.reconnects += 1
            await asyncio.sleep(backoff)
            backoff = min(backoff * 2, 60.0)

    def _text(self, message: str) -> None:
        try:
            body = json.loads(message)
        except ValueError:
            return
        kind = body.get("type")
        if kind == "error":
            self.last_error = str(body.get("data"))
            log.warning("Kite feed error: %s", self.last_error)
        elif kind == "message":
            log.info("Kite feed: %s", body.get("data"))

    def tracked_count(self) -> int:
        return len(self._wanted)

    def status(self) -> dict:
        return {
            "connected": self.connected,
            "reconnects": self.reconnects,
            "subscribed": len(self._wanted),
            "messages": self.messages,
            "ticks": self.ticks,
            "last_message_age": (round(time.monotonic() - self.last_message_at, 1)
                                 if self.last_message_at else None),
            "last_error": self.last_error,
        }
