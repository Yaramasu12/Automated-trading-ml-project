"""The agent's overnight sleep must end at 09:00 IST, not 09:15.

Found 2026-12-24: it aimed at the 09:15 equity open, so on most days it slept
through the whole 09:00-09:15 pre-market window and the routine that prepares
the day never ran.
"""
from __future__ import annotations

import asyncio
from datetime import datetime
from types import SimpleNamespace
from unittest.mock import patch

import pytest

from trading_platform.agent.market_hours import IST
from trading_platform.agent.trading_agent import TradingAgent


@pytest.mark.parametrize("minute, expected", [(50, 600), (35, 1500), (20, 1800)])
def test_overnight_sleep_ends_at_the_premarket_window(minute, expected):
    agent = TradingAgent(SimpleNamespace(), scan_interval=300)
    slept = []

    async def fake_wait_for(awaitable, timeout):
        awaitable.close()
        slept.append(timeout)
        raise asyncio.TimeoutError

    # Monday 28 December 2026, 08:xx IST.
    now = datetime(2026, 12, 28, 8, minute, tzinfo=IST)
    with patch("trading_platform.agent.trading_agent.now_ist", return_value=now), \
         patch("trading_platform.agent.trading_agent.asyncio.wait_for", fake_wait_for), \
         patch.object(agent, "_publish"):
        asyncio.run(agent._tick())
    assert slept == [expected]
