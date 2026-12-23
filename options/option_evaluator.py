"""Option contract evaluation (Phase 8).

Evaluates ONE contract against configurable quality rules and returns a
`ContractAssessment` with explicit pass/fail reasons.

Rules honoured:
- Missing critical data BLOCKS the contract (LTP, bid/ask, bid/ask depth,
  traded volume, quote freshness). Nothing is inferred or defaulted.
- Stale quotes (local receive age above the threshold), crossed or
  excessively wide spreads, thin depth, low volume/OI and sub-floor premiums
  are rejected with their own reason strings.
- Premium movement is the directional confirmation: a falling premium on a
  directional long-option setup fails; a missing prior observation is
  reported as unavailable (caution) unless confirmation is configured as
  required.
- IV/Greeks are used only when supplied reliably (a delta that is exactly
  zero with every greek zero is treated as not supplied). Unreliable or
  missing Greeks never fail a contract by themselves.
- Expiry and time-of-day sensitivity: no evaluation outside trading hours,
  within the final minutes before close, on expired contracts, or on expiry
  day after the configured cutoff; expiry-day and next-day contracts carry
  decay cautions.
- Contract price is never used to rank quality; the quality score reflects
  spread, volume and depth only.
- The evaluator is pure: no broker, database or Telegram access, and it
  cannot alter any setup candidate.
"""

from __future__ import annotations

import datetime as dt
import typing
from dataclasses import dataclass, field

from options.expiry import expiry_is_tradable, parse_clock


@dataclass(frozen=True)
class OptionSettings:
    strike_offsets: tuple[int, ...] = (0, 1)
    max_spread_percent: float = 5.0
    min_bid_qty: int = 130
    min_volume: int = 1000
    min_oi: float = 10000.0
    min_premium: float = 5.0
    max_quote_age_seconds: float = 10.0
    expiry_day_cutoff: str = "14:30"
    min_minutes_to_close: int = 15
    min_abs_delta: float = 0.25
    max_abs_delta: float = 0.75
    require_premium_confirmation: bool = False
    ltp_mismatch_percent: float = 3.0
    market_open: str = "09:15"
    market_close: str = "15:30"

    def validate(self) -> None:
        if not self.strike_offsets:
            raise ValueError("strike_offsets must contain at least one offset")
        if self.max_spread_percent <= 0:
            raise ValueError("max_spread_percent must be positive")
        if self.min_bid_qty < 0 or self.min_volume < 0 or self.min_oi < 0:
            raise ValueError("liquidity minimums must be non-negative")
        if self.min_premium < 0:
            raise ValueError("min_premium must be non-negative")
        if self.max_quote_age_seconds <= 0:
            raise ValueError("max_quote_age_seconds must be positive")
        if self.min_minutes_to_close < 0:
            raise ValueError("min_minutes_to_close must be non-negative")
        if self.ltp_mismatch_percent < 0:
            raise ValueError("ltp_mismatch_percent must be non-negative")
        if not 0.0 <= self.min_abs_delta < self.max_abs_delta <= 1.0:
            raise ValueError("delta bounds must satisfy 0 <= min < max <= 1")


def option_settings_from_config(config: typing.Any) -> OptionSettings:
    """Bridge the typed application config into validated option settings."""
    options = config.options
    settings = OptionSettings(
        strike_offsets=tuple(int(v) for v in options.strike_offsets),
        max_spread_percent=float(options.max_spread_percent),
        min_bid_qty=int(options.min_bid_qty),
        min_volume=int(options.min_volume),
        min_oi=float(options.min_oi),
        min_premium=float(options.min_premium),
        max_quote_age_seconds=float(options.max_quote_age_seconds),
        expiry_day_cutoff=str(options.expiry_day_cutoff),
        min_minutes_to_close=int(options.min_minutes_to_close),
        min_abs_delta=float(options.min_abs_delta),
        max_abs_delta=float(options.max_abs_delta),
        require_premium_confirmation=bool(options.require_premium_confirmation),
        ltp_mismatch_percent=float(options.ltp_mismatch_percent),
        market_open=str(config.trading.market_open),
        market_close=str(config.trading.market_close),
    )
    settings.validate()
    return settings


@dataclass(frozen=True)
class ContractQuoteView:
    """Flat in-memory view of the feed fields the evaluator may consume."""

    instrument_key: str
    ltp: float | None = None
    bid_price: float | None = None
    ask_price: float | None = None
    bid_qty: int | None = None
    ask_qty: int | None = None
    volume_today: int | None = None
    oi: float | None = None
    greeks: dict[str, float] | None = None
    iv: float | None = None
    age_seconds: float | None = None
    prior_ltp: float | None = None


def quote_view_from_quote(
    quote: typing.Any | None,
    age_seconds: float | None,
    prior_quote: typing.Any | None = None,
) -> ContractQuoteView | None:
    if quote is None:
        return None
    return ContractQuoteView(
        instrument_key=quote.instrument_key,
        ltp=getattr(quote, "ltp", None),
        bid_price=getattr(quote, "bid_price", None),
        ask_price=getattr(quote, "ask_price", None),
        bid_qty=getattr(quote, "bid_qty", None),
        ask_qty=getattr(quote, "ask_qty", None),
        volume_today=getattr(quote, "volume_today", None),
        oi=getattr(quote, "oi", None),
        greeks=getattr(quote, "greeks", None),
        iv=getattr(quote, "iv", None),
        age_seconds=age_seconds,
        prior_ltp=(getattr(prior_quote, "ltp", None) if prior_quote else None),
    )


def build_quote_views(
    instrument_keys: typing.Iterable[str],
    quote_lookup: typing.Callable[[str], typing.Any],
    age_lookup: typing.Callable[[str], float | None],
    prior_lookup: typing.Callable[[str], typing.Any] | None = None,
) -> dict[str, ContractQuoteView]:
    views: dict[str, ContractQuoteView] = {}
    for key in instrument_keys:
        view = quote_view_from_quote(
            quote_lookup(key),
            age_lookup(key),
            prior_lookup(key) if prior_lookup else None,
        )
        if view is not None:
            views[key] = view
    return views


@dataclass(frozen=True)
class ContractAssessment:
    instrument_key: str
    trading_symbol: str
    option_type: str
    strike: float
    expiry: dt.date
    lot_size: int
    passed: bool
    fail_reasons: tuple[str, ...] = ()
    pass_reasons: tuple[str, ...] = ()
    cautions: tuple[str, ...] = ()
    unavailable: tuple[str, ...] = ()
    quality: float | None = None
    metrics: dict[str, typing.Any] = field(default_factory=dict)


def _minutes(value: str) -> int:
    hours, minutes = value.split(":")
    return int(hours) * 60 + int(minutes)


def _reliable_delta(greeks: dict[str, float] | None) -> float | None:
    if not greeks:
        return None
    if all(abs(float(v)) == 0.0 for v in greeks.values()):
        return None
    delta = greeks.get("delta")
    return float(delta) if delta is not None else None


def evaluate_contract(
    contract: typing.Any,
    view: ContractQuoteView | None,
    exchange_now: dt.datetime,
    settings: OptionSettings,
) -> ContractAssessment:
    settings.validate()
    fails: list[str] = []
    passes: list[str] = []
    cautions: list[str] = []
    unavailable: list[str] = []
    metrics: dict[str, typing.Any] = {}

    now_minutes = exchange_now.hour * 60 + exchange_now.minute
    open_minutes = _minutes(settings.market_open)
    close_minutes = _minutes(settings.market_close)

    # --- time of day and expiry sensitivity ------------------------------
    if now_minutes < open_minutes or now_minutes >= close_minutes:
        fails.append(
            f"outside trading hours ({settings.market_open}-"
            f"{settings.market_close}); no executable contract assessment"
        )
    elif close_minutes - now_minutes < settings.min_minutes_to_close:
        fails.append(
            f"only {close_minutes - now_minutes} minutes to close; minimum "
            f"{settings.min_minutes_to_close} required"
        )
    else:
        passes.append("within trading hours with sufficient time to close")

    today = exchange_now.date()
    if not expiry_is_tradable(contract.expiry, exchange_now, parse_clock(settings.market_close)):
        fails.append(
            f"contract expired on {contract.expiry.isoformat()}"
            if contract.expiry < today
            else f"contract expiring today ({contract.expiry.isoformat()}) stopped "
            f"trading at the {settings.market_close} close"
        )
    else:
        days_to_expiry = (contract.expiry - today).days
        metrics["days_to_expiry"] = days_to_expiry
        if days_to_expiry == 0:
            if now_minutes >= _minutes(settings.expiry_day_cutoff):
                fails.append(
                    "expiry-day contract after the "
                    f"{settings.expiry_day_cutoff} cutoff"
                )
            else:
                cautions.append(
                    "expiry day: rapid time decay and gamma risk; premium "
                    "can move sharply against the position"
                )
        elif days_to_expiry == 1:
            cautions.append(
                "expires tomorrow: elevated time decay for a long option"
            )

    # --- quote availability and freshness ---------------------------------
    if view is None or view.ltp is None or view.ltp <= 0:
        fails.append("critical data missing: no usable option LTP")
        return _finish(contract, fails, passes, cautions, unavailable, metrics, None)
    ltp = float(view.ltp)
    metrics["ltp"] = ltp

    if view.age_seconds is None:
        fails.append("critical data missing: quote age unknown, freshness unverifiable")
    elif view.age_seconds > settings.max_quote_age_seconds:
        fails.append(
            f"stale quote: {view.age_seconds:.1f}s old exceeds "
            f"{settings.max_quote_age_seconds:g}s"
        )
    else:
        passes.append(f"quote fresh ({view.age_seconds:.1f}s old)")
        metrics["quote_age_seconds"] = view.age_seconds

    # --- spread -------------------------------------------------------------
    spread_percent: float | None = None
    if view.bid_price is None or view.ask_price is None or view.bid_price <= 0 or view.ask_price <= 0:
        fails.append("critical data missing: bid/ask unavailable, spread unverifiable")
    elif view.ask_price < view.bid_price:
        fails.append(
            f"crossed market: ask {view.ask_price:g} below bid {view.bid_price:g}"
        )
    else:
        spread = view.ask_price - view.bid_price
        mid = (view.ask_price + view.bid_price) / 2.0
        spread_percent = spread / mid * 100.0
        metrics.update(
            bid=view.bid_price, ask=view.ask_price,
            spread_points=spread, spread_percent=spread_percent,
        )
        if spread_percent > settings.max_spread_percent:
            fails.append(
                f"excessive spread {spread_percent:.2f}% (> "
                f"{settings.max_spread_percent:g}%): bid {view.bid_price:g} / "
                f"ask {view.ask_price:g}"
            )
        else:
            passes.append(
                f"spread {spread_percent:.2f}% within {settings.max_spread_percent:g}%"
            )

    # --- LTP versus the displayed market -------------------------------------
    # The LTP is the last trade, the bid/ask the current market. A fresh feed
    # with an LTP outside the spread means the last trade is simply older, so
    # this is not a rejection (a stale feed is already rejected above and a
    # crossed market below). Executable prices are the ask for entry and the
    # bid for exit; the LTP is for observation only.
    metrics["entry_price_basis"] = "ASK"
    metrics["exit_price_basis"] = "BID"
    if spread_percent is not None and settings.ltp_mismatch_percent > 0:
        mid = (float(view.ask_price) + float(view.bid_price)) / 2.0
        outside = max(float(view.bid_price) - ltp, ltp - float(view.ask_price), 0.0)
        mismatch = outside / mid * 100.0
        metrics["ltp_outside_spread_percent"] = round(mismatch, 3)
        if mismatch > settings.ltp_mismatch_percent:
            cautions.append(
                f"LTP {ltp:g} is {mismatch:.1f}% outside the bid/ask "
                f"{view.bid_price:g}/{view.ask_price:g}: the last trade is older than "
                "the displayed market; executable bid/ask prices are used"
            )
    # --- liquidity: depth, volume, OI ---------------------------------------
    if view.bid_qty is None or view.ask_qty is None:
        fails.append("critical data missing: bid/ask depth quantities unavailable")
    else:
        depth = min(int(view.bid_qty), int(view.ask_qty))
        metrics["min_top_depth_qty"] = depth
        metrics["bid_qty"], metrics["ask_qty"] = int(view.bid_qty), int(view.ask_qty)
        if depth < settings.min_bid_qty:
            fails.append(
                f"thin top-of-book depth {depth} below minimum {settings.min_bid_qty}"
            )
        else:
            passes.append(f"top-of-book depth {depth} meets minimum {settings.min_bid_qty}")

    if view.volume_today is None:
        fails.append("critical data missing: traded volume unavailable")
    else:
        metrics["volume_today"] = int(view.volume_today)
        if view.volume_today < settings.min_volume:
            fails.append(
                f"low traded volume {view.volume_today} below minimum {settings.min_volume}"
            )
        else:
            passes.append(
                f"traded volume {view.volume_today} meets minimum {settings.min_volume}"
            )

    if view.oi is None:
        unavailable.append("open_interest")
        cautions.append("open interest not supplied; liquidity depth by OI unverified")
    else:
        metrics["oi"] = float(view.oi)
        if view.oi < settings.min_oi:
            fails.append(f"low open interest {view.oi:g} below minimum {settings.min_oi:g}")
        else:
            passes.append(f"open interest {view.oi:g} meets minimum {settings.min_oi:g}")

    # --- premium floor and directional confirmation ---------------------------
    if ltp < settings.min_premium:
        fails.append(
            f"premium {ltp:g} below the {settings.min_premium:g} floor; a "
            "cheap premium is not a quality criterion"
        )
    else:
        passes.append(f"premium {ltp:g} at or above the {settings.min_premium:g} floor")

    if view.prior_ltp is None or view.prior_ltp <= 0:
        unavailable.append("premium_change")
        if settings.require_premium_confirmation:
            fails.append(
                "premium confirmation required but no prior in-session premium observation"
            )
        else:
            cautions.append("premium movement unconfirmed: no prior observation")
    else:
        change = ltp - float(view.prior_ltp)
        metrics["premium_change"] = change
        if change > 0:
            passes.append(f"premium rising ({change:+.2f}) confirms direction")
        elif change < 0:
            fails.append(
                f"premium falling ({change:+.2f}) contradicts a long-option setup"
            )
        elif settings.require_premium_confirmation:
            fails.append("premium unchanged; confirmation required but absent")
        else:
            cautions.append("premium unchanged since the prior observation")

    # --- Greeks: only when reliably supplied -----------------------------------
    delta = _reliable_delta(view.greeks)
    if delta is None:
        unavailable.append("greeks")
        cautions.append("delta/IV not reliably supplied; moneyness not verified by Greeks")
    else:
        metrics["delta"] = delta
        if abs(delta) < settings.min_abs_delta or abs(delta) > settings.max_abs_delta:
            fails.append(
                f"|delta| {abs(delta):.2f} outside [{settings.min_abs_delta:g}, "
                f"{settings.max_abs_delta:g}]"
            )
        else:
            passes.append(f"|delta| {abs(delta):.2f} within the accepted range")
    if delta is not None and view.greeks:
        gamma = view.greeks.get("gamma")
        if gamma is not None and float(gamma) > 0:
            metrics["gamma"] = float(gamma)
    if view.iv is not None and view.iv > 0:
        metrics["iv"] = float(view.iv)

    quality = None
    if not fails:
        spread_score = 1.0 - min(1.0, (spread_percent or 0.0) / settings.max_spread_percent)
        volume_score = min(1.0, (view.volume_today or 0) / max(5.0 * max(settings.min_volume, 1), 1.0))
        depth_value = min(int(view.bid_qty or 0), int(view.ask_qty or 0))
        depth_score = min(1.0, depth_value / max(5.0 * max(settings.min_bid_qty, 1), 1.0))
        quality = round(0.5 * spread_score + 0.25 * volume_score + 0.25 * depth_score, 4)
    return _finish(contract, fails, passes, cautions, unavailable, metrics, quality)


def _finish(contract, fails, passes, cautions, unavailable, metrics, quality):
    return ContractAssessment(
        instrument_key=contract.instrument_key,
        trading_symbol=contract.trading_symbol,
        option_type=contract.option_type,
        strike=float(contract.strike),
        expiry=contract.expiry,
        lot_size=int(contract.lot_size),
        passed=not fails,
        fail_reasons=tuple(fails),
        pass_reasons=tuple(passes),
        cautions=tuple(cautions),
        unavailable=tuple(unavailable),
        quality=quality,
        metrics=metrics,
    )
