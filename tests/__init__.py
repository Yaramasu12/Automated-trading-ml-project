"""Isolate persistence before test discovery imports the API singleton."""

import os
from pathlib import Path
from tempfile import TemporaryDirectory

_test_data = TemporaryDirectory(prefix="trading-tests-", ignore_cleanup_errors=True)
_root = Path(_test_data.name)

# Explicit empty values also prevent config.py from loading these from .env.
os.environ["DATABASE_URL"] = ""
os.environ["REQUIRE_POSTGRES"] = "false"
os.environ["QDRANT_ENABLED"] = "false"
os.environ["INITIAL_CAPITAL"] = "1000000"
os.environ["ANGEL_ONE_API_KEY"] = ""
os.environ["ANGEL_ONE_CLIENT_CODE"] = ""
os.environ["ANGEL_ONE_PIN"] = ""
os.environ["ANGEL_ONE_TOTP_SECRET"] = ""
os.environ["ANGEL_ONE_REDIS_URL"] = ""
os.environ["ANGEL_ONE_HISTORY_API_URL"] = ""

from trading_platform.data import persistence
from trading_platform.execution import oms_store
from trading_platform.trace import learning_journal, store as trace_store

persistence._DEFAULT_DB_PATH = _root / "trading.db"
oms_store._DEFAULT_DB_PATH = _root / "oms_events.db"
learning_journal._DEFAULT_DB_PATH = _root / "paper_learning_journal.db"
trace_store._DEFAULT_DB_PATH = _root / "trading.db"
trace_store._DEFAULT_DIR = _root / "decision_traces"
