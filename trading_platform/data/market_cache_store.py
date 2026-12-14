"""Durable Angel candle coverage and option-chain storage on the trading DB."""

from __future__ import annotations

from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

from trading_platform.domain.models import MarketBar
from trading_platform.logging_safety import note_swallowed

IST = ZoneInfo("Asia/Kolkata")
MINUTE = timedelta(minutes=1)

_SCHEMA = (
    """CREATE TABLE IF NOT EXISTS broker_market_bar (
        exchange TEXT NOT NULL, token TEXT NOT NULL, symbol TEXT NOT NULL,
        interval_name TEXT NOT NULL, bar_time TIMESTAMPTZ NOT NULL, origin TEXT NOT NULL,
        open_price DOUBLE PRECISION NOT NULL, high_price DOUBLE PRECISION NOT NULL,
        low_price DOUBLE PRECISION NOT NULL, close_price DOUBLE PRECISION NOT NULL, volume BIGINT NOT NULL,
        PRIMARY KEY (exchange, token, symbol, interval_name, origin, bar_time)
    )""",
    """CREATE TABLE IF NOT EXISTS broker_candle_coverage (
        exchange TEXT NOT NULL, token TEXT NOT NULL, symbol TEXT NOT NULL,
        interval_name TEXT NOT NULL, range_start TIMESTAMPTZ NOT NULL, range_end TIMESTAMPTZ NOT NULL,
        valid_until TIMESTAMPTZ,
        PRIMARY KEY (exchange, token, symbol, interval_name, range_start, range_end)
    )""",
    """CREATE TABLE IF NOT EXISTS broker_option_snapshot (
        captured_at TIMESTAMPTZ NOT NULL, underlying TEXT NOT NULL, expiry DATE NOT NULL,
        strike DOUBLE PRECISION NOT NULL, option_type TEXT NOT NULL, spot DOUBLE PRECISION NOT NULL,
        option_price DOUBLE PRECISION NOT NULL, price_time TIMESTAMPTZ NOT NULL,
        price_source TEXT NOT NULL, iv DOUBLE PRECISION, delta DOUBLE PRECISION,
        PRIMARY KEY (underlying, expiry, strike, option_type, captured_at)
    )""",
    "CREATE INDEX IF NOT EXISTS broker_option_snapshot_time_idx ON broker_option_snapshot (captured_at DESC)",
)
_UPSERT_BARS = """INSERT INTO broker_market_bar VALUES %s
    ON CONFLICT (exchange, token, symbol, interval_name, origin, bar_time) DO UPDATE SET
        open_price=EXCLUDED.open_price, high_price=EXCLUDED.high_price, low_price=EXCLUDED.low_price,
        close_price=EXCLUDED.close_price, volume=EXCLUDED.volume"""


def exchange_time(value: datetime) -> datetime:
    return value.replace(tzinfo=IST) if value.tzinfo is None else value.astimezone(IST)


def instrument_key(instrument, interval: str) -> tuple:
    return instrument.exchange.value, str(instrument.token), instrument.symbol, interval


def missing_ranges(start: datetime, end: datetime, covered: list[tuple[datetime, datetime]]) -> list[tuple]:
    """Return uncovered half-open ranges, including holes in stored coverage."""
    gaps = []
    cursor = start
    for left, right in covered:
        if cursor >= end:
            break
        if right <= cursor:
            continue
        if left > cursor:
            gaps.append((cursor, min(end, left)))
        cursor = max(cursor, right)
    if cursor < end:
        gaps.append((cursor, end))
    return gaps


class MarketCacheStore:
    def __init__(self, db):
        self._db = db
        with self._db._cursor() as cur:
            for ddl in _SCHEMA:
                cur.execute(ddl)
            cur.execute("SELECT extversion FROM pg_extension WHERE extname='timescaledb'")
            version = cur.fetchone()
            if version:
                cur.execute("SELECT create_hypertable('broker_market_bar', 'bar_time', if_not_exists=>TRUE)")
                cur.execute("SELECT create_hypertable('broker_option_snapshot', 'captured_at', if_not_exists=>TRUE)")
        if version and tuple(int(x) for x in version[0].split('.')[:2]) >= (2, 18):
            try:
                with self._db._cursor() as cur:
                    cur.execute("""SELECT hypertable_name FROM timescaledb_information.hypertables
                        WHERE compression_enabled AND hypertable_name IN ('broker_market_bar','broker_option_snapshot')""")
                    configured = {row[0] for row in cur.fetchall()}
                    if "broker_market_bar" not in configured:
                        cur.execute("""ALTER TABLE broker_market_bar SET (timescaledb.enable_columnstore=true,
                            timescaledb.segmentby='symbol,interval_name,origin', timescaledb.orderby='bar_time DESC')""")
                    if "broker_option_snapshot" not in configured:
                        cur.execute("""ALTER TABLE broker_option_snapshot SET (timescaledb.enable_columnstore=true,
                            timescaledb.segmentby='underlying', timescaledb.orderby='captured_at DESC')""")
                    cur.execute("CALL add_columnstore_policy('broker_market_bar', after=>INTERVAL '30 days', if_not_exists=>TRUE)")
                    cur.execute("CALL add_columnstore_policy('broker_option_snapshot', after=>INTERVAL '30 days', if_not_exists=>TRUE)")
            except Exception as exc:
                note_swallowed("market_cache.columnstore", exc)

    def coverage(self, key: tuple, start: datetime, end: datetime) -> list[tuple]:
        with self._db._cursor() as cur:
            cur.execute("""SELECT range_start, range_end FROM broker_candle_coverage
                WHERE exchange=%s AND token=%s AND symbol=%s AND interval_name=%s
                  AND range_start < %s AND range_end > %s AND (valid_until IS NULL OR valid_until > now())
                ORDER BY range_start""", (*key, end, start))
            return cur.fetchall()

    def bars(self, key: tuple, start: datetime, end: datetime) -> list[MarketBar]:
        with self._db._cursor() as cur:
            cur.execute("""SELECT bar_time, open_price, high_price, low_price, close_price, volume
                FROM broker_market_bar WHERE exchange=%s AND token=%s AND symbol=%s AND interval_name=%s
                AND origin='historical' AND bar_time >= %s AND bar_time < %s ORDER BY bar_time""", (*key, start, end))
            return [MarketBar(exchange_time(row[0]), key[2], *row[1:]) for row in cur.fetchall()]

    def rollup(self, key: tuple, start: datetime, end: datetime, minutes: int) -> list[MarketBar]:
        with self._db._cursor() as cur:
            cur.execute("""SELECT date_bin(make_interval(mins => %s), bar_time, TIMESTAMPTZ '2000-01-01') AS bucket,
                (array_agg(open_price ORDER BY bar_time))[1], max(high_price), min(low_price),
                (array_agg(close_price ORDER BY bar_time DESC))[1], sum(volume)::bigint
                FROM broker_market_bar WHERE exchange=%s AND token=%s AND symbol=%s AND interval_name=%s
                AND origin='historical' AND bar_time >= %s AND bar_time < %s GROUP BY bucket ORDER BY bucket""",
                        (minutes, *key, start, end))
            return [MarketBar(exchange_time(row[0]), key[2], *row[1:]) for row in cur.fetchall()]

    @staticmethod
    def _row(key: tuple, bar: MarketBar, origin: str) -> tuple:
        return (*key, exchange_time(bar.timestamp), origin, bar.open, bar.high, bar.low, bar.close, bar.volume)

    def save_history(self, key: tuple, start: datetime, end: datetime, bars: list[MarketBar],
                     valid_until: datetime | None = None) -> None:
        from psycopg2.extras import execute_values

        with self._db._cursor() as cur:
            if bars:
                execute_values(cur, _UPSERT_BARS, [self._row(key, b, "historical") for b in bars], page_size=500)
            cur.execute("""DELETE FROM broker_candle_coverage WHERE exchange=%s AND token=%s AND symbol=%s
                AND interval_name=%s AND valid_until <= now()""", key)
            cur.execute("""INSERT INTO broker_candle_coverage VALUES (%s,%s,%s,%s,%s,%s,%s)
                ON CONFLICT (exchange, token, symbol, interval_name, range_start, range_end)
                DO UPDATE SET valid_until=EXCLUDED.valid_until""", (*key, start, end, valid_until))

    def save_stream_bars(self, series: list[tuple[tuple, MarketBar]]) -> None:
        from psycopg2.extras import execute_values

        with self._db._cursor() as cur:
            execute_values(cur, _UPSERT_BARS, [self._row(key, bar, "stream") for key, bar in series], page_size=500)

    def seed_daily(self, key: tuple, bars: list[tuple[datetime, MarketBar]]) -> None:
        """Import trustworthy prior-session rows from the pre-existing disk cache."""
        from psycopg2.extras import execute_values

        if not bars:
            return
        with self._db._cursor() as cur:
            execute_values(cur, "INSERT INTO broker_market_bar VALUES %s ON CONFLICT DO NOTHING",
                           [self._row(key, bar, "historical") for _, bar in bars], page_size=500)
            execute_values(cur, "INSERT INTO broker_candle_coverage VALUES %s ON CONFLICT DO NOTHING",
                           [(*key, day, day + timedelta(days=1), None) for day, _ in bars], page_size=500)

    def save_chain(self, captured_at: datetime, rows: list[dict]) -> None:
        from psycopg2.extras import execute_values

        data = [(captured_at, row["underlying"], row["expiry"], row["strike"], row["option_type"], row["spot"],
                 row["ltp"], row["price_time"], row["price_source"], row["iv"] or None, row["delta"] or None)
                for row in rows]
        with self._db._cursor() as cur:
            execute_values(cur, "INSERT INTO broker_option_snapshot VALUES %s ON CONFLICT DO NOTHING", data)

    def status(self) -> dict:
        with self._db._cursor() as cur:
            cur.execute("SELECT captured_at FROM broker_option_snapshot ORDER BY captured_at DESC LIMIT 1")
            last = cur.fetchone()
        return {"backend": "timescaledb", "latest_chain_at": last[0].isoformat() if last else None}
