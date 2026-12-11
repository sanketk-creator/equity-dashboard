"""
Which market-data provider feeds the strategies: DATA_PROVIDER=dhan (default)
or kite. Strategy logic, timings and books never branch on this — only the
data plumbing (REST client, live feed, symbol ids, token handling) does.
"""
from __future__ import annotations

from . import config


def is_kite() -> bool:
    return config.DATA_PROVIDER == "kite"


def make_rest(for_s23: bool = False):
    """The REST client a hub uses. Dhan: Strategy 1's DhanRest, or S23Rest
    (same class + raw timestamps). Kite: one adapter with the same methods."""
    if is_kite():
        from .kite.equity import KiteEquityRest
        return KiteEquityRest()
    if for_s23:
        from .s23.dhan import S23Rest
        return S23Rest()
    from .rest import DhanRest
    return DhanRest()
