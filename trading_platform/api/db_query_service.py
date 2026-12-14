"""DbQueryService — read-only DB query/formatting endpoints, extracted from runtime.

Phase 2 of the runtime decomposition. Thin formatters over the TradingDatabase
for the dashboard's DB views. Verbatim move; depends only on the db handle.
"""
from __future__ import annotations

from datetime import date, datetime
from typing import Any
from zoneinfo import ZoneInfo


class DbQueryService:
    def __init__(self, *, db: Any, paper_deposit_at: str = "", paper_deposit_amount: float = 0.0) -> None:
        self._db = db
        self._paper_deposit_at = datetime.fromisoformat(paper_deposit_at) if paper_deposit_at else None
        self._paper_deposit_amount = paper_deposit_amount

    def db_summary(self) -> dict:
        return self._db.summary()

    def db_trades(self, symbol: str | None = None, execution_mode: str | None = None, limit: int = 100) -> dict:
        trades = self._db.trades(symbol=symbol, execution_mode=execution_mode, limit=limit)
        return {"count": len(trades), "trades": trades}

    def db_equity_curve(self, execution_mode: str | None = None, limit: int = 200) -> dict:
        curve = self._db.equity_curve(execution_mode=execution_mode, limit=limit)
        if self._paper_deposit_at and self._paper_deposit_amount:
            for point in curve:
                if point.get("execution_mode") != "PAPER":
                    continue
                recorded = datetime.fromisoformat(str(point["recorded_at"]))
                adjustment = self._paper_deposit_amount if recorded < self._paper_deposit_at else 0.0
                point["capital_adjusted_equity"] = point["equity"] + adjustment
        return {"count": len(curve), "curve": curve}

    def db_daily_pnl(self, limit: int = 30, execution_mode: str | None = None) -> dict:
        rows = self._db.daily_pnl_history(limit=limit + 1)
        deposit_day = (
            self._paper_deposit_at.astimezone(ZoneInfo("Asia/Kolkata")).date()
            if self._paper_deposit_at and execution_mode == "PAPER" and self._paper_deposit_amount
            else None
        )
        previous_realized = 0.0
        for row in rows:
            realized = row.get("realized_pnl", 0.0)
            row["session_realized_pnl"] = realized - previous_realized
            previous_realized = realized
            if deposit_day:
                session = date.fromisoformat(str(row["trade_date"]))
                adjustment = self._paper_deposit_amount if session <= deposit_day else 0.0
                row["capital_adjusted_ending_equity"] = row["ending_equity"] + adjustment
        history = rows[-limit:] if limit else []
        return {"count": len(history), "history": history}

    def db_risk_events(self, limit: int = 50) -> dict:
        events = self._db.recent_risk_events(limit=limit)
        return {"count": len(events), "events": events}
