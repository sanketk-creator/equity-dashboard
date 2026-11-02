"""
Strategies 2 & 3 Dhan client: Strategy 1's DhanRest, unchanged, with one
addition — each daily bar also carries Dhan's raw timestamp ("ts") and the
IST clock time, so two rows that land on the same date can be shown exactly
as Dhan sent them. Strategy 1's own client (backend/rest.py) is not touched.
"""
from __future__ import annotations

from datetime import datetime, timedelta

from .. import config
from ..rest import BASE, DhanRest
from ..config import IST


class S23Rest(DhanRest):
    async def _historical(self, security_id: str, segment: str, instrument: str,
                          days_back: int) -> list[dict]:
        to_d = datetime.now(IST).date()
        from_d = to_d - timedelta(days=int(days_back * 1.7) + 30)
        body = {"securityId": str(security_id), "exchangeSegment": segment,
                "instrument": instrument,
                "fromDate": from_d.isoformat(), "toDate": to_d.isoformat()}
        r = await self._client.post(f"{BASE}/charts/historical",
                                    json=body, headers=self._headers())
        if r.status_code >= 400:
            raise RuntimeError(
                f"Dhan {r.status_code} on charts/historical: {r.text[:300]}")
        d = r.json()
        if isinstance(d.get("data"), dict):
            d = d["data"]
        out = []
        ts = d.get("timestamp") or []
        vol = d.get("volume") or [0] * len(ts)
        for i in range(len(ts)):
            t = datetime.fromtimestamp(ts[i], config.IST)
            out.append({
                "date": t.date().isoformat(), "ts": ts[i],
                "ist": t.strftime("%Y-%m-%d %H:%M:%S"),
                "o": float(d["open"][i]), "h": float(d["high"][i]),
                "l": float(d["low"][i]), "c": float(d["close"][i]),
                "volume": float(vol[i]),
            })
        return out
