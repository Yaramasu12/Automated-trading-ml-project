"""Defined-risk short-volatility strategy — harvests the NIFTY volatility risk premium.

This is the first strategy in the platform built on a VALIDATED edge. Research
(scripts/research_vol_premium.py, backtest_short_vol.py) established:
  * India VIX (implied vol) exceeds subsequently-realized vol ~76% of the time —
    a real, structural volatility risk premium.
  * A weekly defined-risk iron condor, entered ONLY when the premium is genuinely
    rich (VIX - realized >= min_vrp), backtested at ~11% CAGR / Sharpe 2.8 /
    -11% max drawdown on 2024-2026 data (SD 1.25, 5% risk budget, VRP>=2).

Honesty caveats baked into the defaults:
  * DEFINED RISK ONLY — always an iron condor (long protective wings), never naked
    short options. One crash caps the loss at the wing width, it cannot blow up
    the account.
  * VRP FILTER — do not sell vol unless it is actually rich; selling always
    quartered the Sharpe in the backtest.
  * The backtest sample had NO major crash. Forward returns will be lower and a
    2020-style gap tests the tail. Size conservatively.

This module is pure logic (signal, strike spec, sizing) so it is unit-testable and
independent of the execution/multi-leg plumbing that consumes it.
"""
from __future__ import annotations

import math
import os
from dataclasses import dataclass

import numpy as np

from trading_platform.derivatives.engine import GreeksCalculator
from trading_platform.domain.enums import OptionType, Side


@dataclass(frozen=True)
class CondorLegSpec:
    """One leg of the iron condor (strike + type + buy/sell)."""
    option_type: OptionType
    strike: float
    side: Side           # SELL = short (collect premium), BUY = long (protection)
    is_wing: bool


@dataclass(frozen=True)
class ShortVolDecision:
    enter: bool
    reason: str
    vrp: float                       # VIX - realized vol, in vol points
    legs: tuple[CondorLegSpec, ...] = ()
    lots: int = 0
    net_credit: float = 0.0          # per-lot, index points
    max_loss: float = 0.0            # per-lot, index points


class ShortVolStrategy:
    """Weekly defined-risk short-vol on an index (NIFTY/BANKNIFTY).

    Config is env-tunable so the deployed risk posture can change without a code
    change. Defaults are the best risk-adjusted config from the sweep.
    """

    def __init__(
        self,
        *,
        sd: float | None = None,
        wing_width: float | None = None,
        risk_budget: float | None = None,
        min_vrp: float | None = None,
        strike_step: int = 50,
        hold_days: int = 5,
        kelly_fraction: float | None = None,
        floor_one_lot: bool | None = None,
    ) -> None:
        self.sd = sd if sd is not None else float(os.getenv("SHORTVOL_SD", "1.25"))
        self.wing_width = wing_width if wing_width is not None else float(os.getenv("SHORTVOL_WING", "300"))
        self.risk_budget = risk_budget if risk_budget is not None else float(os.getenv("SHORTVOL_RISK", "0.05"))
        self.min_vrp = min_vrp if min_vrp is not None else float(os.getenv("SHORTVOL_MIN_VRP", "2.0"))
        # long_straddle/strangle's entry bar (mirror of min_vrp — see decide()'s
        # own comment on why these want CHEAP, not rich, premium). Default 0.0:
        # only enter when implied vol is at or below the reference/forecast
        # vol, i.e. no premium is being overpaid just to buy optionality.
        self.max_vrp_for_long_vol = float(os.getenv("SHORTVOL_MAX_VRP_LONG", "0.0"))
        self.strike_step = strike_step
        self.hold_days = hold_days
        # Fractional Kelly multiplier (0 = disable Kelly, fall back to risk_budget).
        # Full Kelly is far too aggressive on a fat-tailed short-vol payoff, so a
        # small fraction (default 0.30) is used and always capped by risk_budget.
        self.kelly_fraction = (
            kelly_fraction if kelly_fraction is not None
            else float(os.getenv("SHORTVOL_KELLY_FRACTION", "0.30"))
        )
        # Opt-in: when the entry gate clears and there IS a positive edge
        # (f_kelly > 0) but fractional Kelly rounds to < 1 lot, take the minimum
        # tradeable 1 lot instead of flooring to 0 — because you cannot bet a
        # fractional lot, and skipping a +EV entry on a big-lot index is why the
        # live book trades so rarely. STILL capped by the risk-budget lots (and,
        # live, by the tail cap), so it never exceeds the risk limits. Default
        # OFF — must be validated through the gates before it is turned on.
        self.floor_one_lot = (
            floor_one_lot if floor_one_lot is not None
            else os.getenv("SHORTVOL_FLOOR_ONE_LOT", "false").strip().lower() in {"1", "true", "yes", "on"}
        )

    @staticmethod
    def _norm_cdf(x: float) -> float:
        return 0.5 * (1.0 + math.erf(x / math.sqrt(2.0)))

    def win_probability(self, vix: float, forecast_vol: float) -> float:
        """P(underlying stays inside the short strikes at expiry), under the
        FORECAST-vol distribution. The strikes sit at sd × implied-move; realized
        moves follow forecast vol, so when forecast < implied (VRP>0) the effective
        z-distance widens and win-prob rises — the edge, made explicit."""
        ref = forecast_vol if forecast_vol and forecast_vol > 0 else vix
        if ref <= 0:
            return 0.0
        z = self.sd * (vix / ref)           # short-strike distance in forecast-σ units
        return max(0.0, min(0.999, 2.0 * self._norm_cdf(z) - 1.0))

    def win_probability_one_sided(self, vix: float, forecast_vol: float) -> float:
        """P(underlying stays ABOVE the short put) — the win condition for a bull
        put spread. One-sided version of `win_probability`; harvests the downside
        skew/crash-risk premium (index puts are systematically overpriced)."""
        ref = forecast_vol if forecast_vol and forecast_vol > 0 else vix
        if ref <= 0:
            return 0.0
        z = self.sd * (vix / ref)
        return max(0.0, min(0.999, self._norm_cdf(z)))

    def breakeven_probability(
        self, spot: float, breakeven_up: float, breakeven_down: float, T: float, ref_vol_pct: float,
    ) -> float:
        """P(the underlying ends up BEYOND either breakeven at expiry) — the
        win condition for a long straddle/strangle: profitable only if the
        move is large enough to clear the premium paid on one side. Same
        price-space normal approximation this file already uses elsewhere
        (move = spot * vol * sqrt(T), z-scores in raw price-move units) for
        consistency, not a different/more precise model — this whole
        structure family is an unvalidated hypothesis (see decide()'s own
        comment), so a fancier probability model would be false precision."""
        ref_move = spot * (ref_vol_pct / 100.0) * math.sqrt(max(T, 1e-9))
        if ref_move <= 0:
            return 0.0
        z_up = (breakeven_up - spot) / ref_move
        z_down = (spot - breakeven_down) / ref_move
        return max(0.0, min(0.999, (1.0 - self._norm_cdf(z_up)) + self._norm_cdf(-z_down)))

    def kelly_lots(self, *, credit: float, max_loss: float, win_prob: float,
                   capital: float, lot_size: int, risk_cap_lots: int) -> int:
        """Fractional-Kelly position size, capped by the risk-budget lots.
        Kelly f* = p - q/b with b = credit/max_loss (payoff ratio)."""
        if credit <= 0 or max_loss <= 0 or lot_size <= 0:
            return 0
        b = credit / max_loss
        f_kelly = win_prob - (1.0 - win_prob) / b
        if f_kelly <= 0:
            return 0                          # no edge at this size -> don't trade
        lots = int((capital * f_kelly * self.kelly_fraction) / (max_loss * lot_size))
        if self.floor_one_lot and lots < 1 and risk_cap_lots >= 1:
            lots = 1   # +EV entry, but fractional Kelly < 1 lot — take the minimum
        return max(0, min(lots, risk_cap_lots))

    # ── signal ────────────────────────────────────────────────────────────────

    @staticmethod
    def realized_vol(closes: list[float] | np.ndarray, window: int = 20) -> float:
        """Annualized realized vol (%) from the last `window` daily closes."""
        c = np.asarray(closes, float)
        if len(c) < window + 1:
            return 0.0
        logret = np.diff(np.log(c[-(window + 1):]))
        return float(logret.std() * math.sqrt(252) * 100.0)

    def expected_realized(self, closes: list[float] | np.ndarray, forecast_vol: float | None = None) -> float:
        """Best estimate of the volatility that WILL be realized over the hold.

        VRP is implied vol minus *future* realized vol. Trailing 20-day realized
        is only a proxy; when a validated forward forecast is supplied (e.g. GARCH
        conditional vol, which captures mean-reversion), use it instead — this is
        the correct reference for the premium and sharpens every entry."""
        if forecast_vol is not None and forecast_vol > 0:
            return float(forecast_vol)
        return self.realized_vol(closes)

    def vrp(self, vix: float, closes: list[float] | np.ndarray, forecast_vol: float | None = None) -> float:
        """Volatility risk premium in vol points: implied (VIX) minus expected realized."""
        return float(vix) - self.expected_realized(closes, forecast_vol)

    # ── construction + sizing ──────────────────────────────────────────────────

    def _delta_targeted_strike(
        self, spot: float, step: int, dte: int, iv: float, option_type: OptionType, target_delta: float,
    ) -> float:
        """Nearest listed strike (on the step grid) whose Black-Scholes
        delta is closest to `target_delta` (absolute value) — the "delta
        bands" strike selection REDESIGN_PROMPT.md §4.2 asks for ("short
        strangle with delta bands"), applied to the existing defined-risk
        condor/spread construction rather than a naked strangle: this picks
        the SHORT strike only, `decide()` still adds a protective wing
        beyond it exactly as it does for the sd-multiple strike selection —
        never a naked leg. Falls back to the sd-multiple strike if no
        candidate converges (degenerate spot/iv/dte inputs only)."""
        calc = GreeksCalculator()
        best_strike, best_diff = None, float("inf")
        max_steps = max(1, int((spot * 0.20) // step))  # search out to ~20% OTM
        direction = 1 if option_type == OptionType.CE else -1
        for i in range(1, max_steps + 1):
            strike = round((spot + direction * i * step) / step) * step
            if strike <= 0:
                continue
            try:
                greeks = calc.calculate(spot, strike, dte, iv, option_type)
            except (ValueError, ZeroDivisionError):
                continue
            diff = abs(abs(greeks.delta) - target_delta)
            if diff < best_diff:
                best_diff, best_strike = diff, strike
        if best_strike is not None:
            return float(best_strike)
        move = spot * iv * math.sqrt(max(dte, 1) / 252.0)
        return round((spot + direction * self.sd * move) / step) * step

    def _bs(self, S: float, K: float, T: float, sig: float, call: bool, r: float = 0.065) -> float:
        if T <= 0 or sig <= 0:
            return max(0.0, (S - K) if call else (K - S))
        d1 = (math.log(S / K) + (r + 0.5 * sig * sig) * T) / (sig * math.sqrt(T))
        d2 = d1 - sig * math.sqrt(T)
        nd = lambda x: 0.5 * (1.0 + math.erf(x / math.sqrt(2.0)))
        if call:
            return S * nd(d1) - K * math.exp(-r * T) * nd(d2)
        return K * math.exp(-r * T) * nd(-d2) - S * nd(-d1)

    def decide(
        self,
        *,
        spot: float,
        vix: float,
        closes: list[float] | np.ndarray,
        capital: float,
        lot_size: int,
        strike_step: int | None = None,
        wing_width: float | None = None,
        forecast_vol: float | None = None,
        hold_days: int | None = None,
        structure: str = "condor",
        strike_mode: str = "sd_multiple",
        target_delta: float = 0.16,
        force_entry: bool = False,
    ) -> ShortVolDecision:
        """The full entry decision: signal → strikes → sizing. Pure/deterministic.

        `vix` is the underlying's own implied vol in vol-points (%) — for NIFTY
        this is India VIX; for other indices it must be that index's ATM IV, NOT
        India VIX (which would miscompute VRP). `strike_step`/`wing_width` let the
        caller pass the index's real strike spacing and a price-scaled wing so the
        same logic works across NIFTY/BANKNIFTY/SENSEX etc.; both fall back to the
        NIFTY-tuned defaults when omitted.

        `strike_mode` chooses how the SHORT strikes are picked — "sd_multiple"
        (default, unchanged behaviour: spot ± sd×implied-move) or
        "delta_target" (REDESIGN_PROMPT.md §4.2's "delta bands": the nearest
        strike whose own BS delta is closest to `target_delta`). Either way
        the wing is still added beyond the short strike exactly the same —
        this only changes strike selection, never removes the protective
        leg, so every structure below stays defined-risk regardless of mode."""
        vrp = self.vrp(vix, closes, forecast_vol)
        if spot <= 0 or vix <= 0:
            return ShortVolDecision(False, "no spot/vix", vrp)
        struct = (structure or "condor").lower()
        is_long_vol = struct in ("long_straddle", "strangle")
        # long_straddle/strangle are the MIRROR thesis of condor/put_spread/
        # call_spread: those sell premium and want it RICH (vrp >= min_vrp);
        # these BUY premium and want it CHEAP (vrp <= a low/negative bar) --
        # implied vol has not priced in enough for the risk. Unlike condor's
        # own thesis (established by scripts/research_vol_premium.py BEFORE
        # this strategy existed — a real, researched ~76% VRP edge), this is
        # a plausible but UNVALIDATED hypothesis: the DSR/PBO backtest gates
        # decide whether it survives, exactly as they did for trend-following
        # (rejected) and the 5 single-leg strategies validated 2026-09-08
        # (all rejected). Found 2026-09-08 investigating why 6 catalogued
        # multi-leg strategies were disabled.
        if is_long_vol:
            # force_entry (the options/commodity CANARY heartbeat) bypasses ONLY
            # this long-vol VRP edge gate — and ONLY here, for the defined-risk
            # debit structures (long_straddle/strangle: max loss = premium paid,
            # no short leg). The canary is an explicit plumbing proof, not an
            # edge claim: it is labelled '*canary*' and excluded from every ML /
            # short_vol stat (see runtime._on_fill), so placing one tiny ATM
            # straddle regardless of VRP never manufactures or pollutes edge.
            # Every OTHER guard below still runs (spot/vix, positive premium,
            # risk-budget, and build()'s real-quote + charge-floor checks), so a
            # forced canary still fails closed on bad data — it only skips the
            # "is the market paying for vol today?" question.
            if vrp > self.max_vrp_for_long_vol and not force_entry:
                return ShortVolDecision(
                    False,
                    f"vrp {vrp:.1f} > max {self.max_vrp_for_long_vol:.1f} for long-vol entry "
                    f"(premium not cheap enough to buy)",
                    vrp,
                )
        elif vrp < self.min_vrp:
            # force_entry is deliberately NOT honoured for credit structures:
            # forcing a condor/spread in a low-VRP regime would SELL cheap
            # premium (the opposite of a defined-risk-friendly heartbeat), so
            # the credit VRP floor is always enforced.
            return ShortVolDecision(False, f"vrp {vrp:.1f} < min {self.min_vrp:.1f} (premium not rich)", vrp)

        iv = vix / 100.0
        # Use the actual days-to-expiry (multi-expiry: weekly vs monthly price very
        # differently) — fall back to the configured hold when not supplied.
        dte = int(hold_days) if hold_days and hold_days > 0 else self.hold_days
        T = max(dte, 1) / 252.0
        move = spot * iv * math.sqrt(T)                      # 1-SD expected move
        step = int(strike_step) if strike_step else self.strike_step
        wing = float(wing_width) if wing_width else self.wing_width
        if (strike_mode or "sd_multiple").lower() == "delta_target":
            call_short = self._delta_targeted_strike(spot, step, dte, iv, OptionType.CE, target_delta)
            put_short = self._delta_targeted_strike(spot, step, dte, iv, OptionType.PE, target_delta)
        else:
            call_short = round((spot + self.sd * move) / step) * step
            put_short = round((spot - self.sd * move) / step) * step
        call_wing = call_short + wing
        put_wing = put_short - wing

        ref_vol = forecast_vol or self.expected_realized(closes)
        if struct == "put_spread":
            # Bull put spread — harvests the DOWNSIDE skew/crash-risk premium (OTM
            # index puts are systematically overpriced). One-sided: wins unless the
            # index falls through the short put.
            credit = self._bs(spot, put_short, T, iv, False) - self._bs(spot, put_wing, T, iv, False)
            win_prob = self.win_probability_one_sided(vix, ref_vol)
            legs = (
                CondorLegSpec(OptionType.PE, float(put_short), Side.SELL, False),
                CondorLegSpec(OptionType.PE, float(put_wing), Side.BUY, True),
            )
            label = f"put-spread {put_wing:.0f}/{put_short:.0f}"
        elif struct == "call_spread":
            # Bear call spread — harvests the UPSIDE vol premium. One-sided: wins
            # unless the index rallies through the short call. (Index call skew is
            # thinner than put skew, so credit is usually smaller — the VRP gate
            # and Kelly sizing handle that automatically.)
            credit = self._bs(spot, call_short, T, iv, True) - self._bs(spot, call_wing, T, iv, True)
            win_prob = self.win_probability_one_sided(vix, ref_vol)   # P(below short call)
            legs = (
                CondorLegSpec(OptionType.CE, float(call_short), Side.SELL, False),
                CondorLegSpec(OptionType.CE, float(call_wing), Side.BUY, True),
            )
            label = f"call-spread {call_short:.0f}/{call_wing:.0f}"
        elif struct == "long_straddle":
            # BUY both legs at the SAME (ATM) strike — defined risk (max loss
            # = premium paid, no short leg at all so block_naked_option_selling
            # never applies here regardless of multi_leg_group metadata).
            # Profits only if the move exceeds the combined premium either way.
            atm_strike = round(spot / step) * step
            call_premium = self._bs(spot, atm_strike, T, iv, True)
            put_premium = self._bs(spot, atm_strike, T, iv, False)
            debit = call_premium + put_premium
            win_prob = self.breakeven_probability(
                spot, atm_strike + debit, atm_strike - debit, T, ref_vol,
            )
            legs = (
                CondorLegSpec(OptionType.CE, float(atm_strike), Side.BUY, False),
                CondorLegSpec(OptionType.PE, float(atm_strike), Side.BUY, False),
            )
            label = f"long-straddle {atm_strike:.0f}"
        elif struct == "strangle":
            # BUY an OTM call and an OTM put — same defined-risk shape as
            # long_straddle, cheaper premium but needs a bigger move to pay
            # off. Reuses the existing OTM short-strike calc as the OTM long
            # strike (same "how far OTM" distance the condor's own short legs
            # use, just bought instead of sold).
            call_premium = self._bs(spot, call_short, T, iv, True)
            put_premium = self._bs(spot, put_short, T, iv, False)
            debit = call_premium + put_premium
            win_prob = self.breakeven_probability(
                spot, call_short + debit, put_short - debit, T, ref_vol,
            )
            legs = (
                CondorLegSpec(OptionType.CE, float(call_short), Side.BUY, False),
                CondorLegSpec(OptionType.PE, float(put_short), Side.BUY, False),
            )
            label = f"strangle {put_short:.0f}/{call_short:.0f}"
        else:
            # Symmetric iron condor — harvests the (two-sided) volatility premium.
            credit = (
                self._bs(spot, call_short, T, iv, True) - self._bs(spot, call_wing, T, iv, True)
                + self._bs(spot, put_short, T, iv, False) - self._bs(spot, put_wing, T, iv, False)
            )
            win_prob = self.win_probability(vix, ref_vol)
            legs = (
                CondorLegSpec(OptionType.CE, float(call_short), Side.SELL, False),
                CondorLegSpec(OptionType.CE, float(call_wing), Side.BUY, True),
                CondorLegSpec(OptionType.PE, float(put_short), Side.SELL, False),
                CondorLegSpec(OptionType.PE, float(put_wing), Side.BUY, True),
            )
            label = f"condor {put_wing:.0f}/{put_short:.0f}-{call_short:.0f}/{call_wing:.0f}"

        if is_long_vol:
            # `debit` was computed in the long_straddle/strangle branch above.
            # No wing/short leg exists, so there is nothing to subtract:
            # max loss IS the premium paid, full stop, if it expires worthless.
            if debit <= 0:
                return ShortVolDecision(False, "non-positive premium — cannot price entry", vrp)
            max_loss = debit
            credit = -debit   # negative on purpose: signals a net DEBIT, not a credit received
        else:
            max_loss = wing - credit
            if credit <= 0 or max_loss <= 0:
                return ShortVolDecision(False, "no net credit / non-positive risk", vrp)

        # Risk-budget cap (fixed-fractional): never risk more than risk_budget of
        # capital on one position. Hard ceiling on any sizing method.
        risk_cap_lots = int((capital * self.risk_budget) / (max_loss * lot_size))
        if risk_cap_lots < 1:
            return ShortVolDecision(False, "risk budget too small for one lot", vrp)

        # Kelly sizing (capped by the risk budget): size grows with the real edge.
        # Skipped for long-vol structures: kelly_lots()'s f*=p-q/b formula
        # assumes a roughly-binary win/loss payoff (right for a defined-risk
        # CREDIT spread), not the asymmetric, unbounded-upside payoff a long
        # straddle/strangle actually has. An unvalidated hypothesis should not
        # also carry an unvalidated position-sizing formula — the same
        # fixed-fractional risk-budget cap used as the ceiling for every
        # structure is the sizing method here, not just the cap.
        if self.kelly_fraction > 0 and not is_long_vol:
            lots = self.kelly_lots(
                credit=credit, max_loss=max_loss, win_prob=win_prob,
                capital=capital, lot_size=lot_size, risk_cap_lots=risk_cap_lots,
            )
            sizing = f"kelly(p={win_prob:.2f})"
        else:
            lots, sizing = risk_cap_lots, "risk_budget"
        if lots < 1:
            return ShortVolDecision(
                False, f"{sizing} size < 1 lot (p_win {win_prob:.2f}, edge too thin)", vrp)

        if is_long_vol:
            vrp_summary = f"VRP {vrp:.1f}<={self.max_vrp_for_long_vol:.1f}"
            if force_entry and vrp > self.max_vrp_for_long_vol:
                vrp_summary = f"VRP {vrp:.1f} (edge gate bypassed: canary heartbeat)"
        else:
            vrp_summary = f"VRP {vrp:.1f}>={self.min_vrp:.1f}"
        return ShortVolDecision(
            True,
            f"{vrp_summary}; {label} x{lots} [{sizing}]",
            vrp, legs=legs, lots=lots, net_credit=round(credit, 2), max_loss=round(max_loss, 2),
        )
