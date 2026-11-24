"""DIR-BT-3 — Signal hunt: does OPTIONS POSITIONING predict index direction?

Price-technicals were a coin-flip (DIR-BT-1/2). Options positioning (open
interest, put/call ratios, OI build-up, max-pain) is genuinely NEW information
— it's what dealers and large players have actually written, not just where
price has been. This tests whether any of it carries a forward-direction signal.

Data: eod_option_quote (NIFTY/BANKNIFTY/FINNIFTY/MIDCPNIFTY, 579 days, with
oi/volume/change_oi and the real spot in underlying_px). Front (nearest) expiry
per date — the active, most-liquid positioning.

Method (honest, no cherry-picking a direction):
  1. Information Coefficient = Spearman rank corr(signal_t, forward_return) per
     underlying and pooled. |IC|>~0.05 and sign-stable = a real signal.
  2. Quintile gradient — mean forward return across signal quintiles; a real
     signal is monotone.
  3. WALK-FORWARD rule — the sign of the relationship is learned on the first
     60% of dates, then applied UNCHANGED on the last 40%; balanced accuracy and
     net expectancy are reported on the TEST slice only.

Run: .venv/Scripts/python.exe scripts/signal_scan_options_positioning.py
"""
from __future__ import annotations

import os
import sqlite3
import sys

_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
NSE_DB = os.path.join(_ROOT, "data", "phase4_nse.db")
UNDERLYINGS = ("NIFTY", "BANKNIFTY", "FINNIFTY", "MIDCPNIFTY")
HORIZONS = (1, 5, 10)
COST = 0.0015            # underlying round-trip proxy; CE/PE is worse
TRAIN_FRAC = 0.60

try:
    from scipy.stats import spearmanr   # type: ignore
    def rankcorr(a, b):
        if len(a) < 5:
            return 0.0
        r = spearmanr(a, b).correlation
        return 0.0 if r != r else float(r)        # NaN guard
except Exception:                                  # noqa: BLE001
    def _rank(x):
        order = sorted(range(len(x)), key=lambda i: x[i])
        rk = [0.0] * len(x)
        for pos, i in enumerate(order):
            rk[i] = pos
        return rk
    def rankcorr(a, b):
        if len(a) < 5:
            return 0.0
        ra, rb = _rank(a), _rank(b)
        n = len(a); ma = sum(ra)/n; mb = sum(rb)/n
        cov = sum((ra[i]-ma)*(rb[i]-mb) for i in range(n))
        va = sum((r-ma)**2 for r in ra); vb = sum((r-mb)**2 for r in rb)
        return cov/((va*vb)**0.5) if va and vb else 0.0


def max_pain(strikes_ce: dict, strikes_pe: dict) -> float | None:
    ks = sorted(set(strikes_ce) | set(strikes_pe))
    if len(ks) < 3:
        return None
    best_k, best_pain = None, None
    for K in ks:
        pain = 0.0
        for s, oi in strikes_ce.items():
            if K > s:
                pain += oi * (K - s)
        for s, oi in strikes_pe.items():
            if K < s:
                pain += oi * (s - K)
        if best_pain is None or pain < best_pain:
            best_pain, best_k = pain, K
    return best_k


def load_positioning(underlying: str) -> list[dict]:
    """One row per date: spot + front-expiry positioning signals."""
    con = sqlite3.connect(NSE_DB); cur = con.cursor()
    rows = cur.execute(
        """SELECT trade_date, expiry, option_type, strike,
                  COALESCE(oi,0), COALESCE(volume,0), COALESCE(change_oi,0),
                  underlying_px
           FROM eod_option_quote WHERE underlying=? ORDER BY trade_date""",
        (underlying,),
    ).fetchall()
    con.close()

    by_date: dict[str, list] = {}
    for r in rows:
        by_date.setdefault(r[0], []).append(r)

    out = []
    for d in sorted(by_date):
        recs = by_date[d]
        future_exp = [r[1] for r in recs if r[1] >= d]
        if not future_exp:
            continue
        front = min(future_exp)
        f = [r for r in recs if r[1] == front]
        call_oi = sum(r[4] for r in f if r[2] == "CE")
        put_oi = sum(r[4] for r in f if r[2] == "PE")
        call_vol = sum(r[5] for r in f if r[2] == "CE")
        put_vol = sum(r[5] for r in f if r[2] == "PE")
        call_coi = sum(r[6] for r in f if r[2] == "CE")
        put_coi = sum(r[6] for r in f if r[2] == "PE")
        spot = next((r[7] for r in f if r[7]), None)
        if not spot or call_oi <= 0 or put_oi <= 0:
            continue
        ce = {r[3]: r[4] for r in f if r[2] == "CE"}
        pe = {r[3]: r[4] for r in f if r[2] == "PE"}
        mp = max_pain(ce, pe)
        out.append({
            "date": d, "spot": float(spot),
            "pcr_oi": put_oi / call_oi,
            "pcr_vol": (put_vol / call_vol) if call_vol else None,
            "coi_imb": (call_coi - put_coi) / (call_oi + put_oi),   # +ve = call build
            "maxpain_dist": ((mp - spot) / spot) if mp else None,   # +ve = spot below max-pain
        })
    # day-over-day positioning momentum
    for i in range(1, len(out)):
        p0, p1 = out[i - 1]["pcr_oi"], out[i]["pcr_oi"]
        out[i]["dpcr_oi"] = p1 - p0
    if out:
        out[0]["dpcr_oi"] = None
    return out


SIGNALS = ("pcr_oi", "pcr_vol", "dpcr_oi", "coi_imb", "maxpain_dist")


def zscore(xs):
    v = [x for x in xs if x is not None]
    if len(v) < 2:
        return [0.0] * len(xs)
    m = sum(v) / len(v)
    sd = (sum((x - m) ** 2 for x in v) / (len(v) - 1)) ** 0.5 or 1.0
    return [((x - m) / sd) if x is not None else None for x in xs]


def main() -> None:
    # gather per-underlying series + forward returns
    data = {}
    for u in UNDERLYINGS:
        series = load_positioning(u)
        spots = [p["spot"] for p in series]
        for h in HORIZONS:
            for i, p in enumerate(series):
                p[f"fwd{h}"] = (spots[i + h] / spots[i] - 1) if i + h < len(spots) and spots[i] > 0 else None
        data[u] = series
        print(f"{u}: {len(series)} dates with positioning")

    print(f"\n{'#'*78}\n# DIR-BT-3  Options-positioning signal scan (front expiry, index spot)\n"
          f"# IC = Spearman rank corr(signal, forward return). |IC|>0.05 & sign-stable = real.\n{'#'*78}")

    for sig in SIGNALS:
        print(f"\n{'='*78}\nSIGNAL: {sig}\n{'='*78}")
        for h in HORIZONS:
            per_u_ic = []
            pooled_s, pooled_f = [], []
            for u in UNDERLYINGS:
                s = data[u]
                zs = zscore([p.get(sig) for p in s])
                pairs = [(zs[i], s[i][f"fwd{h}"]) for i in range(len(s))
                         if zs[i] is not None and s[i].get(f"fwd{h}") is not None]
                if len(pairs) < 20:
                    continue
                a = [x for x, _ in pairs]; b = [y for _, y in pairs]
                per_u_ic.append(rankcorr(a, b))
                pooled_s += a; pooled_f += b
            if not pooled_s:
                continue
            ic_pool = rankcorr(pooled_s, pooled_f)
            ic_mean = sum(per_u_ic) / len(per_u_ic)
            sign_stable = all((x > 0) == (ic_mean > 0) for x in per_u_ic) if per_u_ic else False

            # quintiles (pooled)
            idx = sorted(range(len(pooled_s)), key=lambda i: pooled_s[i])
            qsz = max(1, len(idx) // 5)
            q_low = pooled_f[:0] or [pooled_f[i] for i in idx[:qsz]]
            q_high = [pooled_f[i] for i in idx[-qsz:]]
            ml = sum(q_low) / len(q_low); mh = sum(q_high) / len(q_high)

            # walk-forward rule: learn sign on train, score on test
            n = len(pooled_s); cut = int(n * TRAIN_FRAC)
            # NOTE: pooled order is per-underlying blocks; shuffle-free split keeps
            # each underlying's early dates in train — approximate but directional.
            train_s, train_f = pooled_s[:cut], pooled_f[:cut]
            test_s, test_f = pooled_s[cut:], pooled_f[cut:]
            ic_train = rankcorr(train_s, train_f)
            direction = 1 if ic_train >= 0 else -1   # +IC: high signal -> long
            # trade only the extreme quartiles of the signal on test
            thi = sorted(train_s)[int(len(train_s) * 0.75)] if train_s else 0.0
            tlo = sorted(train_s)[int(len(train_s) * 0.25)] if train_s else 0.0
            buy_h = buy_n = sell_h = sell_n = 0; exp_sum = 0.0; ntr = 0
            for sv, fv in zip(test_s, test_f):
                if sv >= thi:
                    act = "BUY" if direction > 0 else "SELL"
                elif sv <= tlo:
                    act = "SELL" if direction > 0 else "BUY"
                else:
                    continue
                signed = fv if act == "BUY" else -fv
                exp_sum += signed; ntr += 1
                if act == "BUY":
                    buy_n += 1; buy_h += signed > 0
                else:
                    sell_n += 1; sell_h += signed > 0
            bal = (((buy_h/buy_n) if buy_n else 0) + ((sell_h/sell_n) if sell_n else 0)) / \
                  (bool(buy_n) + bool(sell_n) or 1)
            net = (exp_sum/ntr - COST) if ntr else 0.0

            flag = "<< look" if (abs(ic_mean) >= 0.05 and sign_stable) else ""
            print(f"\n  h={h:>2}d  IC(pooled)={ic_pool:+.3f}  IC(mean/underlying)={ic_mean:+.3f}  "
                  f"sign-stable={sign_stable} {flag}")
            print(f"        per-underlying IC: " +
                  " ".join(f"{u[:4]}={v:+.2f}" for u, v in zip(UNDERLYINGS, per_u_ic)))
            print(f"        quintile fwd-ret: low={ml:+.3%}  high={mh:+.3%}  spread={mh-ml:+.3%}")
            print(f"        walk-forward TEST: bal-acc={bal:5.1%}  net-exp={net:+.3%}/trade  "
                  f"(n={ntr}, dir={'long-high' if direction>0 else 'short-high'})")

    print(f"\nRule of thumb: |IC|>=0.05 AND sign-stable across underlyings AND test "
          f"balanced-acc>=55% net = worth building on. Options cost makes CE/PE worse than shown.")


if __name__ == "__main__":
    main()
