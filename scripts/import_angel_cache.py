"""Seed closed daily Angel candles into TimescaleDB from the existing disk cache."""

import re
from collections import defaultdict

from trading_platform.agent.market_hours import now_ist
from trading_platform.config import load_settings
from trading_platform.data.angel_one_history import AngelOneHistoricalDataProvider
from trading_platform.data.angel_one_instruments import AngelOneInstrumentMasterProvider
from trading_platform.data.market_cache_store import MarketCacheStore, exchange_time, instrument_key
from trading_platform.data.persistence import TradingDatabase


def main() -> None:
    settings = load_settings()
    if not settings.database_url.startswith("postgresql"):
        raise SystemExit("Set DATABASE_URL to the trading TimescaleDB before importing")
    master = AngelOneInstrumentMasterProvider(settings).load_cached()
    identities = defaultdict(list)
    for inst in master.all():
        identities[inst.exchange.value, str(inst.token)].append(inst)
    store = MarketCacheStore(TradingDatabase(database_url=settings.database_url))
    today = now_ist().replace(hour=0, minute=0, second=0, microsecond=0)
    imported = rows = unmatched = 0
    for file in sorted(AngelOneHistoricalDataProvider._l2_dir().glob("*_ONE_DAY.json")):
        match = re.fullmatch(r"([A-Z]+)_([0-9]+)_ONE_DAY\.json", file.name)
        if not match:
            continue
        options = identities.get(match.groups(), [])
        if len(options) != 1:
            unmatched += 1
            continue
        inst = options[0]
        bars, _ = AngelOneHistoricalDataProvider._l2_load(file, inst.symbol)
        closed = [(exchange_time(bar.timestamp).replace(hour=0, minute=0, second=0, microsecond=0), bar)
                  for bar in bars if exchange_time(bar.timestamp) < today]
        if closed:
            store.seed_daily(instrument_key(inst, "ONE_DAY"), closed)
            imported += 1
            rows += len(closed)
    print(f"Imported or confirmed {rows} closed daily bars from {imported} files; {unmatched} tokens absent or ambiguous in the instrument master")


if __name__ == "__main__":
    main()
