"""
A thin Kite Connect HTTP client.

Deliberately minimal: the dashboard reads instruments, historical candles and
quotes. It never places an order, so there is no order code here to misfire.

One behaviour matters: a 403 with TokenException means the day's token is dead
(logged out elsewhere, or 06:00 passed). That is reported to the session so the
UI shows "token expired" rather than every page quietly going stale.
"""
from __future__ import annotations

import logging
from typing import Any

import httpx

from .. import config
from .auth import KiteSession

log = logging.getLogger("equity.kite.rest")


class KiteApiError(Exception):
    pass


class KiteTokenError(KiteApiError):
    pass


class KiteRest:
    def __init__(self, session: KiteSession):
        self.session = session
        self._client = httpx.AsyncClient(base_url=config.KITE_API_BASE, timeout=30)

    async def aclose(self) -> None:
        await self._client.aclose()

    def _headers(self) -> dict[str, str]:
        h = self.session.auth_header()
        if not h:
            raise KiteTokenError("no valid Kite access token")
        return h

    async def get_json(self, path: str, params: dict | None = None) -> Any:
        r = await self._client.get(path, params=params, headers=self._headers())
        return self._handle(r)

    async def get_text(self, path: str) -> str:
        r = await self._client.get(path, headers=self._headers())
        if r.status_code == 403:
            self._token_dead(r)
        if r.status_code != 200:
            raise KiteApiError(f"{path}: HTTP {r.status_code}")
        return r.text

    def _handle(self, r: httpx.Response) -> Any:
        if r.status_code == 403:
            self._token_dead(r)
        try:
            body = r.json()
        except ValueError as exc:
            raise KiteApiError(f"non-JSON response ({r.status_code})") from exc
        if r.status_code != 200 or body.get("status") != "success":
            etype = body.get("error_type", "")
            msg = body.get("message", f"HTTP {r.status_code}")
            if etype == "TokenException":
                self.session.invalidate(f"Kite: {msg}")
                raise KiteTokenError(msg)
            raise KiteApiError(f"{etype}: {msg}")
        return body.get("data")

    def _token_dead(self, r: httpx.Response) -> None:
        msg = "HTTP 403"
        try:
            msg = r.json().get("message", msg)
        except ValueError:
            pass
        self.session.invalidate(f"Kite rejected the token: {msg}")
        raise KiteTokenError(msg)

    # -- endpoints -----------------------------------------------------------

    async def instruments_csv(self, exchange: str) -> str:
        return await self.get_text(f"/instruments/{exchange}")

    async def profile(self) -> dict:
        return await self.get_json("/user/profile")

    async def quote(self, instruments: list[str]) -> dict:
        """`instruments` like ["NSE:NIFTY 50", "NFO:NIFTY25SEP24000CE"]; max 500."""
        return await self.get_json("/quote", params=[("i", i) for i in instruments])

    async def historical(self, instrument_token: int, interval: str,
                         from_dt: str, to_dt: str, oi: bool = False) -> list[list]:
        """
        Candles as [timestamp, open, high, low, close, volume(, oi)].
        `interval`: minute, 3minute, 5minute, 10minute, 15minute, 30minute, 60minute, day.
        Kite limits `minute` requests to 60 days per call.
        """
        data = await self.get_json(
            f"/instruments/historical/{instrument_token}/{interval}",
            params={"from": from_dt, "to": to_dt, "oi": 1 if oi else 0},
        )
        return (data or {}).get("candles") or []
