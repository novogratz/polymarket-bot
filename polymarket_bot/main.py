"""Tick orchestration, sizing helpers, trade journal, and CLI entry point.

This module owns the end-to-end smart-money tick: load Gamma markets, sync
live positions, refresh live cash, run the cohort-exit and sell strategies,
execute the three-pass smart-money scan with reverse-lookup, place trades
with conviction-weighted dynamic sizing, optionally run the BTC edge tick
and the noise fallback, then persist state and stream a JSON tick result.

It also exposes the package's six public CLI commands: ``auto-loop``,
``dashboard``, ``journal-stats``, ``tune-strategy``, ``bootstrap-creds``,
and ``reset-ledger``.
"""

from __future__ import annotations

import datetime as dt
import json
import os
import sys
import time
from dataclasses import replace
from datetime import datetime, timedelta
from pathlib import Path

import typer

from . import notifications, tick_state
from .auto_tuner import apply_overrides, maybe_tune
from .bitcoin import CoinbaseBtcClient, choose_btc_edge_trade
from .config import Settings
from .dashboard import serve
from .dry_run_cli import app as dry_run_app
from .dry_run_runs import DryRunPaths, ensure_run_directory, update_tick_metadata
from .equity_tracker import append_equity_point
from .gamma import GammaClient
from .live_confirm import build_live_recap, prompt_live_confirmation
from .models import parse_dt, utc_now
from .portfolio import Portfolio
from .pricing import ensure_open_positions_in_pool
from .profiles import (
    ProfileValidationError,
    apply_profile_to_env,
    load_profile,
    write_snapshot_toml,
)
from .smart_money import (
    DataApiClient,
    analyze_smart_money_with_data,
    fetch_dip_signals,
    fetch_smart_money_data,
    fetch_whale_signals,
    market_category,
)
from .strategy import rank_markets
from .trading import build_client, execute_live_sell, execute_live_trade

LIVE_WEATHER_PROFILES = frozenset({"grinder", "grinder_b", "grinder_c"})


def _step(settings: Settings, msg: str = "") -> None:
    """Print a progress line unless POLYMARKET_QUIET=1 silences intermediate steps."""
    if not settings.quiet:
        print(msg, flush=True)


def load_candidates(settings: Settings):
    client = GammaClient(settings.gamma_base_url)
    now = utc_now()
    markets = client.get_markets(
        limit=settings.scan_limit,
        end_date_min=now,
        end_date_max=now + timedelta(hours=settings.soon_hours),
    )
    return rank_markets(markets, settings)


def load_btc_candidates(settings: Settings):
    client = GammaClient(settings.gamma_base_url)
    now = utc_now()
    horizon = now + timedelta(hours=settings.soon_hours)
    batches = []
    for kwargs in (
        {
            "limit": settings.scan_limit,
            "end_date_min": now,
            "end_date_max": horizon,
        },
        {
            "limit": settings.scan_limit,
            "order": "volume",
            "ascending": False,
            "end_date_min": now,
            "end_date_max": horizon,
        },
    ):
        try:
            batches.append(client.get_markets(**kwargs))
        except Exception as exc:
            print(f"⚠️  Gamma BTC market batch skipped: {type(exc).__name__}: {exc}")
    keyword_limit = max(20, min(settings.scan_limit, 100))
    for keyword in ("bitcoin", "btc"):
        try:
            batches.append(
                client.get_markets(
                    limit=keyword_limit,
                    order="volume",
                    ascending=False,
                    end_date_min=now,
                    end_date_max=horizon,
                    question_contains=keyword,
                )
            )
        except Exception as exc:
            print(f"⚠️  Gamma BTC keyword batch skipped: {keyword} {type(exc).__name__}: {exc}")
    markets_by_id = {
        str(market.get("id") or market.get("conditionId") or index): market
        for index, batch in enumerate(batches)
        for market in batch
    }
    return rank_markets(list(markets_by_id.values()), settings)


def _end_of_utc_day(now):
    """Next UTC midnight minus a hair — the upper bound for 'expiring today'."""
    return now.replace(hour=23, minute=59, second=59, microsecond=999999)


def load_smart_candidates(settings: Settings):
    client = GammaClient(settings.gamma_base_url)
    now = utc_now()
    horizon_hours = settings.smart_soon_hours
    if settings.smart_max_hours_to_close > 0:
        horizon_hours = min(horizon_hours, settings.smart_max_hours_to_close)
    horizon = now + timedelta(hours=horizon_hours)
    # "Expiring today" governs the upper bound when set: load everything that
    # resolves before the next UTC midnight (the natural cap for daily markets).
    if settings.smart_expiring_today_only:
        horizon = _end_of_utc_day(now)
    batches = []
    for kwargs in (
        {
            "limit": settings.smart_scan_limit,
            "end_date_min": now,
            "end_date_max": horizon,
        },
        {
            "limit": settings.smart_scan_limit,
            "order": "volume",
            "ascending": False,
            "end_date_min": now,
            "end_date_max": horizon,
        },
    ):
        try:
            batches.append(client.get_markets(**kwargs))
        except Exception as exc:
            print(f"⚠️  Gamma smart market batch skipped: {type(exc).__name__}: {exc}")
    keyword_limit = max(20, min(settings.smart_scan_limit // 10, 100))
    for keyword in _smart_discovery_keywords(settings):
        try:
            batches.append(
                client.get_markets(
                    limit=keyword_limit,
                    order="volume",
                    ascending=False,
                    end_date_min=now,
                    end_date_max=horizon,
                    question_contains=keyword,
                )
            )
        except Exception as exc:
            print(f"⚠️  Gamma keyword batch skipped: {keyword} {type(exc).__name__}: {exc}")
    markets_by_id = {
        str(market.get("id") or market.get("conditionId") or index): market
        for index, batch in enumerate(batches)
        for market in batch
    }
    smart_settings = replace(
        settings,
        scan_limit=settings.smart_scan_limit,
        soon_hours=settings.smart_soon_hours,
    )
    return rank_markets(list(markets_by_id.values()), smart_settings)


def reset_ledger(settings: Settings) -> dict[str, object]:
    cash = settings.paper_balance_usd
    source = "paper_balance"
    portfolio = Portfolio(cash=cash, positions=[])
    if settings.private_key and settings.api_key and settings.api_secret and settings.api_passphrase:
        client = build_client(settings)
        live_cash = client.live_available_balance()
        if live_cash > 0:
            cash = round(live_cash, 2)
            source = "live_clob"
        portfolio.cash = cash
        if settings.sync_live_positions and settings.funder_address and not settings.dry_run:
            _sync_live_positions(settings, portfolio)
    portfolio.save(settings.state_path)
    # Also wipe the leaderboard's live baseline snapshot. Without this
    # the printed leaderboard keeps comparing fresh equity to a stale
    # baseline from a prior bankroll era — e.g. resetting to a $45
    # bankroll but the baseline still says $14, so ROI renders as
    # +230% instead of 0%.
    state_path = Path(settings.state_path)
    baseline_path = state_path.parent / "live_baseline.json"
    if baseline_path.is_file():
        try:
            baseline_path.unlink()
        except OSError:
            pass
    # Rotate the trade journal. Race-mode profiles use a daily-drawdown
    # halt that reads `realized_today_usd` from the journal — if a prior
    # session bled $X today and we reset the bankroll to $Y < |X|, the
    # halt fires on the first tick and entries stay paused. Rotating
    # the journal to a timestamped .bak preserves history on disk but
    # zeroes today's realized for the new session.
    journal_path = Path(settings.trade_journal_path)
    journal_rotated: str | None = None
    if journal_path.is_file():
        ts = int(time.time())
        rotated = journal_path.with_name(f"{journal_path.stem}_{ts}.jsonl.bak")
        try:
            journal_path.rename(rotated)
            journal_rotated = str(rotated)
        except OSError:
            pass
    return {
        "reset": True,
        "balance_source": source,
        "baseline_cleared": str(baseline_path),
        "journal_rotated_to": journal_rotated,
        "summary": portfolio.summary(),
    }


def bootstrap_creds(settings: Settings) -> dict[str, str]:
    client = build_client(settings)
    creds = client.derive_or_create_api_creds()
    return creds.to_dict()


def require_saved_api_creds(settings: Settings) -> None:
    if settings.dry_run:
        return
    if settings.api_key and settings.api_secret and settings.api_passphrase:
        return
    if settings.relayer_api_key or settings.relayer_api_key_address:
        raise RuntimeError(
            "Relayer credentials are configured, but this bot's live order path needs CLOB credentials: "
            "POLYMARKET_API_KEY, POLYMARKET_API_SECRET, and POLYMARKET_API_PASSPHRASE. "
            "RELAYER_API_KEY and RELAYER_API_KEY_ADDRESS are not enough for this CLOB order flow."
        )
    raise RuntimeError(
        "Missing POLYMARKET_API_KEY, POLYMARKET_API_SECRET, and POLYMARKET_API_PASSPHRASE in .env. "
        "The bot will not call /auth/api-key during autonomous trading because Cloudflare is blocking "
        "credential bootstrap from this IP. Add saved CLOB API credentials, then run auto-loop again."
    )


def btc_edge_once(settings: Settings) -> dict[str, object]:
    candidates = load_btc_candidates(settings)
    btc_model = CoinbaseBtcClient().model(settings)
    portfolio = Portfolio.load(settings.state_path, settings.paper_balance_usd)
    pricing_pool = ensure_open_positions_in_pool(settings, portfolio, candidates)
    portfolio.mark_to_market(pricing_pool)

    eligible_candidates = [
        candidate
        for candidate in candidates
        if candidate.token_id
        and candidate.accepts_orders
        and candidate.best_ask is not None
        and candidate.best_bid is not None
        and candidate.tick_size is not None
        and not portfolio.has_open_position(candidate.market_id)
        and not portfolio.has_open_token(candidate.token_id)
    ]
    signal = choose_btc_edge_trade(eligible_candidates, settings, btc_model)
    if signal is None:
        return {
            "trade": None,
            "model": {
                "spot": btc_model.spot,
                "annual_volatility": btc_model.annual_volatility,
                "fetched_at": btc_model.fetched_at.isoformat(),
            },
            "summary": portfolio.summary(),
        }

    signal_payload = signal.to_dict()
    require_saved_api_creds(settings)
    client = build_client(settings)
    result = execute_live_trade(
        client,
        settings,
        signal.candidate,
        portfolio,
        min_trade_usd=settings.btc_min_trade_usd,
        max_trade_usd=settings.btc_max_trade_usd,
        strategy="btc_edge",
        signal=signal_payload,
    )
    portfolio.save(settings.state_path)
    return {
        "trade": {
            "strategy": "btc_edge",
            "signal": signal_payload,
            "order": result.order,
            "response": result.response,
        },
        "summary": portfolio.summary(),
    }


_LOSS_COOLDOWN_EXIT_REASONS = {
    "near_expiry_loser_flush",
    "resolved_market_sweep_loss",
    "stop_loss",
}


def _latest_position_exit(position: dict) -> dict:
    exits = position.get("exits")
    if isinstance(exits, list) and exits:
        latest = exits[-1]
        if isinstance(latest, dict):
            return latest
    return position


def _token_in_loss_cooldown(
    portfolio: Portfolio,
    token_id: str,
    settings: Settings,
    *,
    now: datetime | None = None,
) -> bool:
    minutes = int(settings.smart_entry_cooldown_after_loss_minutes or 0)
    if minutes <= 0 or not token_id:
        return False
    now = now or utc_now()
    cutoff = now - timedelta(minutes=minutes)
    for position in portfolio.positions:
        if str(position.get("token_id") or "") != str(token_id):
            continue
        exit_info = _latest_position_exit(position)
        reason = str(exit_info.get("reason") or position.get("exit_reason") or "")
        if reason not in _LOSS_COOLDOWN_EXIT_REASONS:
            continue
        pnl_raw = exit_info.get("realized_pnl")
        if pnl_raw is None:
            pnl_raw = position.get("realized_pnl")
        try:
            if pnl_raw is not None and float(pnl_raw) > 0:
                continue
        except (TypeError, ValueError):
            pass
        closed_raw = exit_info.get("closed_at") or position.get("closed_at")
        closed_at = parse_dt(closed_raw) if closed_raw else None
        if closed_at is None:
            continue
        if closed_at >= cutoff:
            return True
    return False


def smart_money_once(settings: Settings) -> dict[str, object]:
    print("▶  tick start", flush=True)
    auto_tune_info: dict[str, object] = {
        "applied": False,
        "journal_size": 0,
        "overrides_active": {},
    }
    if settings.smart_auto_tune_enabled:
        overrides, journal_size = maybe_tune(settings)
        auto_tune_info["journal_size"] = journal_size
        auto_tune_info["overrides_active"] = dict(overrides)
        if overrides:
            auto_tune_info["applied"] = True
            print(
                f"   auto-tune: {len(overrides)} override(s) from {journal_size} closed trade(s): {overrides}",
                flush=True,
            )
            settings = apply_overrides(settings, overrides)
        elif journal_size < settings.smart_auto_tune_min_trades and not settings.quiet:
            print(
                f"   auto-tune: paused ({journal_size}/{settings.smart_auto_tune_min_trades} closed trades)",
                flush=True,
            )
    _step(settings, "   loading markets...")
    candidates = load_smart_candidates(settings)
    _step(settings, f"   markets: {len(candidates)} candidates")
    scan_counts = {
        "strict": 0,
        "relaxed": 0,
        "deep": 0,
        "candidates_total": len(candidates),
    }
    portfolio = Portfolio.load(settings.state_path, settings.paper_balance_usd)
    if settings.sync_live_positions and settings.funder_address:
        _step(settings, "   syncing live positions...")
        sync_report = _sync_live_positions(settings, portfolio)
        if settings.dry_run:
            _step(settings, "   [DRY-RUN] live-position sync enabled for reconciliation")
        else:
            _step(settings, f"   sync actions: {len(sync_report)}")
    else:
        sync_report = []
    pricing_pool = ensure_open_positions_in_pool(settings, portfolio, candidates)
    portfolio.mark_to_market(pricing_pool)
    open_count = portfolio.summary()["open_positions"]
    _step(settings, f"   open positions: {open_count}")

    client = build_client(settings)
    pending_report = _cancel_stale_pending_orders(client, settings, portfolio)
    if pending_report:
        _step(settings, f"   pending orders cleared: {len(pending_report)}")
    live_open_count = sum(
        1 for p in portfolio.positions if p.get("status") == "open" and p.get("live")
    )
    if settings.smart_cohort_exit_enabled and live_open_count:
        _step(settings, f"   cohort-exit check on {live_open_count} live position(s)...")
    cohort_exit_tokens, whale_exit_report = _detect_cohort_exits(settings, portfolio)
    if cohort_exit_tokens:
        _step(settings, f"   cohort flipped on {len(cohort_exit_tokens)} token(s) -> exit")

    require_saved_api_creds(settings)
    _step(settings, "   running sell strategy...")
    exit_report = _execute_sell_strategy(
        client,
        settings,
        portfolio,
        pricing_pool,
        cohort_exit_tokens=cohort_exit_tokens,
    )
    sells = sum(1 for e in exit_report if e.get("action") == "sell")
    if sells:
        _step(settings, f"   sells executed: {sells}")

    if not settings.dry_run:
        try:
            live_cash = client.live_available_balance()
            portfolio.cash = round(live_cash, 2)
            _step(settings, f"   live cash: ${portfolio.cash:.2f}")
        except Exception as exc:
            print(f"   live cash refresh failed: {type(exc).__name__}: {exc}")
    else:
        _step(settings, f"   [DRY-RUN] cash: ${portfolio.cash:.2f} (simulated ledger)")

    # 2. CATEGORY DIVERSIFICATION: Count open categories
    open_categories: dict[str, int] = {}
    for pos in portfolio.positions:
        if pos.get("status") == "open":
            cat = pos.get("signal", {}).get("category") or market_category(
                str(pos.get("question") or ""),
                str(pos.get("slug") or ""),
            )
            open_categories[cat] = open_categories.get(cat, 0) + 1

    eligible_candidates = [
        candidate
        for candidate in candidates
        if candidate.token_id
        and candidate.accepts_orders
        and candidate.best_ask is not None
        and candidate.best_bid is not None
        and candidate.tick_size is not None
        and not portfolio.has_open_position(candidate.market_id)
        and not portfolio.has_open_token(candidate.token_id)
        and not portfolio.has_pending_token(candidate.token_id)
        and not portfolio.has_open_event_position(candidate)
    ]

    _step(settings, f"   smart-money scan over {len(eligible_candidates)} eligible candidate(s)...")
    smart_data = fetch_smart_money_data(settings)

    if settings.smart_reverse_lookup_enabled:
        extra_candidates = _reverse_lookup_smart_money_markets(settings, smart_data, candidates)
        if extra_candidates:
            existing_tokens_eligible = {c.token_id for c in eligible_candidates if c.token_id}
            added = 0
            for extra in extra_candidates:
                if not extra.token_id or extra.token_id in existing_tokens_eligible:
                    continue
                if (
                    not extra.accepts_orders
                    or extra.best_bid is None
                    or extra.best_ask is None
                    or extra.tick_size is None
                ):
                    continue
                if portfolio.has_open_position(extra.market_id):
                    continue
                if portfolio.has_open_token(extra.token_id):
                    continue
                if portfolio.has_pending_token(extra.token_id):
                    continue
                if portfolio.has_open_event_position(extra):
                    continue
                eligible_candidates.append(extra)
                existing_tokens_eligible.add(extra.token_id)
                added += 1
            if added:
                _step(settings, f"   eligible after reverse-lookup: {len(eligible_candidates)} (+{added})")

    # "Expiring today" gate — governs EVERY lane (consensus/whale/dip) since they
    # all draw from eligible_candidates. Keep only bets resolving before the next
    # UTC midnight (reverse-lookup can re-introduce later-dated markets).
    if settings.smart_expiring_today_only:
        _eod = _end_of_utc_day(utc_now())
        before = len(eligible_candidates)
        eligible_candidates = [
            c for c in eligible_candidates if c.end_date is not None and c.end_date <= _eod
        ]
        if len(eligible_candidates) != before:
            _step(settings, f"   expiring-today filter: {len(eligible_candidates)}/{before} resolve today")

    report = analyze_smart_money_with_data(eligible_candidates, settings, smart_data)
    _step(settings, f"   strict scan: {len(report.opportunities)} opportunity(ies)")
    scan_counts["strict"] = len(report.opportunities)
    signal = report.selected
    strategy = "smart_money"
    opportunities = list(report.opportunities)
    if open_count + len(opportunities) < settings.min_open_positions:
        print(
            f"   below min open positions ({open_count + len(opportunities)} < {settings.min_open_positions}); running relaxed scan (reusing leaderboard+trades)...",
            flush=True,
        )
        fallback_settings = replace(
            settings,
            smart_min_consensus=max(2, settings.smart_fallback_consensus),
        )
        fallback_report = analyze_smart_money_with_data(eligible_candidates, fallback_settings, smart_data)
        _step(settings, f"   relaxed scan: {len(fallback_report.opportunities)} opportunity(ies)")
        scan_counts["relaxed"] = len(fallback_report.opportunities)
        seen_tokens = {opp.candidate.token_id for opp in opportunities if opp.candidate.token_id}
        for opp in fallback_report.opportunities:
            token_id = opp.candidate.token_id
            if token_id and token_id in seen_tokens:
                continue
            opportunities.append(opp)
            if token_id:
                seen_tokens.add(token_id)
        if signal is None and fallback_report.selected is not None:
            report = fallback_report
            signal = fallback_report.selected
            strategy = "smart_money_starter"
        if (
            settings.smart_deep_fallback_enabled
            and open_count + len(opportunities) < settings.min_open_positions
        ):
            print(
                f"   still below min ({open_count + len(opportunities)} < {settings.min_open_positions}); running deep fallback (single-wallet, loosened filters)...",
                flush=True,
            )
            deep_settings = replace(
                settings,
                smart_min_consensus=max(1, settings.smart_deep_fallback_min_consensus),
                smart_min_buy_price=max(0.02, settings.smart_min_buy_price - 0.02),
                smart_max_buy_price=min(0.98, settings.smart_max_buy_price + 0.03),
                smart_max_relative_spread=max(0.40, settings.smart_max_relative_spread),
                smart_max_chase_premium=max(0.15, settings.smart_max_chase_premium),
                smart_min_copied_usdc=max(
                    settings.smart_deep_fallback_min_copied_usdc, settings.smart_min_copied_usdc
                ),
            )
            deep_report = analyze_smart_money_with_data(eligible_candidates, deep_settings, smart_data)
            _step(settings, f"   deep fallback: {len(deep_report.opportunities)} opportunity(ies)")
            scan_counts["deep"] = len(deep_report.opportunities)
            for opp in deep_report.opportunities:
                token_id = opp.candidate.token_id
                if token_id and token_id in seen_tokens:
                    continue
                opportunities.append(opp)
                if token_id:
                    seen_tokens.add(token_id)
            if signal is None and deep_report.selected is not None:
                report = deep_report
                signal = deep_report.selected
                strategy = "smart_money_deep_fallback"

    # ── Whale-copy pass — copy ANY single wallet's >= $X bet, leaderboard or
    # not (additive to the cohort consensus path; runs every tick on bot 2's
    # copy lane). Intersected with the vetted eligible universe inside
    # fetch_whale_signals so exclusions/crypto-ban/spread/liquidity still
    # apply. Whales are prioritised (prepended) since the user explicitly wants
    # big single bets copied; capped at smart_whale_max_orders_per_tick.
    if settings.smart_whale_copy_enabled:
        whale_signals = fetch_whale_signals(settings, eligible_candidates)
        if settings.smart_whale_max_orders_per_tick > 0:
            whale_signals = whale_signals[: settings.smart_whale_max_orders_per_tick]
        # NO dedup against the consensus picks (user 2026-06-15: "ok to
        # duplicate if it hits this one too"). A whale on a token consensus
        # also picked is kept; the execution loop's open/pending-token checks
        # still prevent an actual double-buy of a position already held.
        new_whales: list = list(whale_signals)
        scan_counts["whale"] = len(new_whales)
        if new_whales:
            _step(
                settings,
                f"   whale-copy: {len(new_whales)} single-wallet ≥ ${settings.smart_whale_min_usdc:,.0f} signal(s)",
            )
            opportunities = new_whales + opportunities
            if signal is None:
                signal = new_whales[0]
                strategy = "smart_money_whale"

    # ── Favorite-dip pass — buy a strong favorite that just dropped into the
    # buy band but is still alive (user 2026-06-16). Self-contained over the
    # eligible universe (respects the 6h window + filters). Deduped against
    # everything already queued/held so it never double-buys.
    if settings.smart_dip_buy_enabled:
        dip_signals = fetch_dip_signals(settings, eligible_candidates)
        if settings.smart_dip_max_orders_per_tick > 0:
            dip_signals = dip_signals[: settings.smart_dip_max_orders_per_tick]
        queued_tokens = {opp.candidate.token_id for opp in opportunities if opp.candidate.token_id}
        new_dips = [
            d for d in dip_signals
            if d.candidate.token_id
            and d.candidate.token_id not in queued_tokens
            and not portfolio.has_open_token(str(d.candidate.token_id))
            and not portfolio.has_pending_token(str(d.candidate.token_id))
        ]
        scan_counts["favorite_dip"] = len(new_dips)
        if new_dips:
            _step(settings, f"   favorite-dip: {len(new_dips)} dropped-favorite signal(s)")
            opportunities = opportunities + new_dips
            if signal is None:
                signal = new_dips[0]
                strategy = "smart_money_dip"

    signal_payload = signal.to_dict() if signal else None

    executed_trades: list[dict[str, object]] = []
    stop_reason: str | None = None
    rejected_signals: list[dict[str, object]] = []

    # Daily drawdown circuit breaker — halt NEW entries when today's realized
    # PnL is ≤ -X% of starting equity. Exits above still run. Smart-money mode
    # had no such guard (only race mode did); a live lane needs one. Reuses the
    # RACE_DAILY_DRAWDOWN_PCT knob as the shared daily-loss limit.
    if settings.race_daily_drawdown_pct > 0 and opportunities:
        from .edge_strategy import _daily_realized_pnl

        starting_equity = max(settings.paper_balance_usd, settings.assumed_live_balance_usd, 1.0)
        realized_today = _daily_realized_pnl(settings.trade_journal_path)
        dd_limit = -starting_equity * settings.race_daily_drawdown_pct
        if realized_today <= dd_limit:
            print(
                f"🛑 {strategy}: daily drawdown limit hit "
                f"(${realized_today:+.2f} ≤ ${dd_limit:+.2f}) — new entries paused",
                flush=True,
            )
            opportunities = []

    if opportunities:
        # Gracefully wait if out of funds.
        # In dry-run, trust the local ledger (no live CLOB to query).
        if settings.dry_run:
            live_cash = portfolio.cash
        else:
            live_cash = client.live_available_balance()
            portfolio.cash = round(live_cash, 2)
        if live_cash < 1.0:
            portfolio.save(settings.state_path)
            return {
                "trade": None,
                "strategy": strategy,
                "status": "waiting_for_funds",
                "available_cash": live_cash,
                "whale_exits": whale_exit_report,
                "exits": exit_report,
                "sync": sync_report,
                "pending_orders": pending_report,
                "category_summary": open_categories,
                "scan_report": report.to_dict(),
                "scan_counts": scan_counts,
                "summary": portfolio.summary(),
            }

        # One-bet-per-GAME cap (bot 2): Polymarket files one match under several
        # events (moneyline / first-to-score / totals), so without this the lane
        # can stack correlated legs of one game. Seed with games already held.
        from .race_strategies import _candidate_game_keys, _open_game_keys
        _game_cap = settings.smart_one_bet_per_game
        _seen_game_keys = _open_game_keys(portfolio) if _game_cap else set()

        for slot_index, opportunity in enumerate(opportunities):
            remaining_slots = max(1, len(opportunities) - slot_index)
            if settings.smart_max_orders_per_tick > 0 and len(executed_trades) >= settings.smart_max_orders_per_tick:
                stop_reason = "max_orders_per_tick_reached"
                break
            if portfolio.has_open_position(opportunity.candidate.market_id):
                rejected_signals.append(
                    {
                        "market_id": opportunity.candidate.market_id,
                        "question": opportunity.candidate.question,
                        "outcome": opportunity.candidate.outcome,
                        "reason": "duplicate_open_market",
                        "selection_reason": opportunity.to_dict()["selection_reason"],
                    }
                )
                continue
            _token_id = opportunity.candidate.token_id
            if _token_id and _token_in_loss_cooldown(portfolio, str(_token_id), settings):
                rejected_signals.append(
                    {
                        "market_id": opportunity.candidate.market_id,
                        "question": opportunity.candidate.question,
                        "outcome": opportunity.candidate.outcome,
                        "reason": "token_loss_cooldown",
                        "cooldown_minutes": settings.smart_entry_cooldown_after_loss_minutes,
                        "selection_reason": opportunity.to_dict()["selection_reason"],
                    }
                )
                continue
            if portfolio.has_open_event_position(opportunity.candidate):
                rejected_signals.append(
                    {
                        "market_id": opportunity.candidate.market_id,
                        "question": opportunity.candidate.question,
                        "outcome": opportunity.candidate.outcome,
                        "event_slug": opportunity.candidate.event_slug,
                        "reason": "duplicate_open_sports_event",
                        "selection_reason": opportunity.to_dict()["selection_reason"],
                    }
                )
                continue
            if _game_cap:
                _gk = _candidate_game_keys(opportunity.candidate)
                if _gk & _seen_game_keys:
                    rejected_signals.append(
                        {
                            "market_id": opportunity.candidate.market_id,
                            "question": opportunity.candidate.question,
                            "outcome": opportunity.candidate.outcome,
                            "reason": "duplicate_open_game",
                            "selection_reason": opportunity.to_dict()["selection_reason"],
                        }
                    )
                    continue
            opportunity_payload = opportunity.to_dict()
            category = str(opportunity_payload.get("category") or "OTHER")
            if (
                category == "SPORTS"
                and settings.smart_max_sports_positions >= 0
                and open_categories.get("SPORTS", 0) >= settings.smart_max_sports_positions
            ):
                rejected_signals.append(
                    {
                        "market_id": opportunity.candidate.market_id,
                        "question": opportunity.candidate.question,
                        "outcome": opportunity.candidate.outcome,
                        "reason": "sports_position_cap_reached",
                        "category": category,
                        "selection_reason": opportunity_payload["selection_reason"],
                    }
                )
                continue
            # Tag whale / dip picks distinctly in sizing + the journal.
            _src = getattr(opportunity, "source", "consensus")
            opp_strategy = (
                "smart_money_whale" if _src == "whale"
                else "smart_money_dip" if _src == "favorite_dip"
                else strategy
            )
            print(f"🧠 SELECTED: {opportunity_payload['selection_reason']}")
            max_trade_usd = _dynamic_max_trade(
                settings, opportunity_payload, opp_strategy, portfolio, remaining_slots
            )
            # Risk-weight the riskier lanes smaller than multi-wallet consensus.
            if _src == "whale":
                max_trade_usd *= settings.smart_whale_size_mult
            elif _src == "favorite_dip":
                max_trade_usd *= settings.smart_dip_size_mult
            try:
                result = execute_live_trade(
                    client,
                    settings,
                    opportunity.candidate,
                    portfolio,
                    min_trade_usd=1.0,
                    max_trade_usd=max_trade_usd,
                    strategy=opp_strategy,
                    signal=opportunity_payload,
                )
                signal = opportunity
                signal_payload = opportunity_payload
                # Stash persistence_score on the just-created position so it
                # propagates to the trade journal on close.
                _persistence_score = max(
                    (
                        smart_data.persistence_signals[w.lower()].persistence_score
                        for w in opportunity.wallets
                        if w.lower() in smart_data.persistence_signals
                    ),
                    default=0.0,
                )
                _new_pos = next(
                    (
                        p
                        for p in portfolio.positions
                        if p.get("status") == "open"
                        and p.get("market_id") == opportunity.candidate.market_id
                    ),
                    None,
                )
                if _new_pos is not None:
                    _new_pos["persistence_score"] = _persistence_score
                trade_payload = {
                    "strategy": opp_strategy,
                    "signal": signal_payload,
                    "order": result.order,
                    "response": result.response,
                }
                executed_trades.append(trade_payload)
                open_categories[category] = open_categories.get(category, 0) + 1
                if _game_cap:
                    _seen_game_keys |= _candidate_game_keys(opportunity.candidate)
                portfolio.save(settings.state_path)
            except ValueError as e:
                if "Anti-pump" in str(e):
                    print(f"⚠️  Skipping pumped signal: {str(e)}")
                    rejected_signals.append(
                        {
                            "market_id": opportunity.candidate.market_id,
                            "question": opportunity.candidate.question,
                            "outcome": opportunity.candidate.outcome,
                            "reason": str(e),
                        }
                    )
                    continue
                if _is_unfilled_market_order_error(str(e)):
                    print(f"⚠️  Skipping unfilled market order: {str(e)}")
                    rejected_signals.append(
                        {
                            "market_id": opportunity.candidate.market_id,
                            "question": opportunity.candidate.question,
                            "outcome": opportunity.candidate.outcome,
                            "reason": str(e),
                        }
                    )
                    continue
                if _is_funds_error(str(e)):
                    stop_reason = str(e)
                    break
                else:
                    raise e
            except Exception as e:
                if _is_unfilled_market_order_error(str(e)):
                    print(f"⚠️  Skipping unfilled market order: {str(e)}")
                    rejected_signals.append(
                        {
                            "market_id": opportunity.candidate.market_id,
                            "question": opportunity.candidate.question,
                            "outcome": opportunity.candidate.outcome,
                            "reason": str(e),
                        }
                    )
                    continue
                if _is_funds_error(str(e)):
                    stop_reason = str(e)
                    break
                try:
                    notifications.notify_error(
                        "order_rejected",
                        str(e)[:500],
                        dedupe_key=f"order_rejected:{opportunity.candidate.token_id}",
                    )
                except Exception:
                    pass
                raise

    noise_trades: list[dict[str, object]] = []
    if settings.smart_noise_fallback_enabled and not executed_trades:
        noise_picks = _noise_fallback_candidates(
            settings, portfolio, candidates, open_categories, smart_data=smart_data
        )
        if noise_picks:
            print(
                f"   noise fallback: trying {len(noise_picks)} small bet(s) "
                "(below min positions or above cash-pressure threshold)",
                flush=True,
            )
            for candidate in noise_picks:
                if portfolio.has_open_position(candidate.market_id):
                    continue
                if portfolio.has_open_token(candidate.token_id):
                    continue
                if portfolio.has_pending_token(candidate.token_id):
                    continue
                if candidate.token_id and _token_in_loss_cooldown(portfolio, str(candidate.token_id), settings):
                    continue
                if portfolio.has_open_event_position(candidate):
                    continue
                try:
                    noise_signal = {
                        "question": candidate.question,
                        "category": market_category(candidate.question, candidate.slug),
                        "selection_reason": "noise_fallback: no smart-money signal; small bet on top-scored candidate",
                        "selection_metrics": {
                            "current_ask": candidate.best_ask,
                            "current_bid": candidate.best_bid,
                            "spread": (candidate.best_ask or 0) - (candidate.best_bid or 0),
                        },
                    }
                    noise_result = execute_live_trade(
                        client,
                        settings,
                        candidate,
                        portfolio,
                        min_trade_usd=1.0,
                        max_trade_usd=settings.smart_noise_fallback_max_trade_usd,
                        strategy="noise_fallback",
                        signal=noise_signal,
                    )
                    noise_trades.append(
                        {
                            "strategy": "noise_fallback",
                            "signal": noise_signal,
                            "order": noise_result.order,
                            "response": noise_result.response,
                        }
                    )
                    portfolio.save(settings.state_path)
                except ValueError as exc:
                    if _is_funds_error(str(exc)):
                        break
                    _step(settings, f"   noise fallback skipped: {exc}")
                    continue
                except Exception as exc:
                    if _is_unfilled_market_order_error(str(exc)) or _is_funds_error(str(exc)):
                        continue
                    print(f"   noise fallback error: {type(exc).__name__}: {exc}")
                    continue

    portfolio.save(settings.state_path)
    last_smart_trade = executed_trades[-1] if executed_trades else None
    last_noise_trade = noise_trades[-1] if noise_trades else None
    response: dict[str, object] = {
        "trade": last_smart_trade or last_noise_trade,
        "strategy": (
            strategy
            if executed_trades
            else ("noise_fallback" if noise_trades else "smart_money")
        ),
        "trades": executed_trades,
        "orders_placed": len(executed_trades),
        "stop_reason": stop_reason,
        "noise_trades": noise_trades,
        "whale_exits": whale_exit_report,
        "exits": exit_report,
        "sync": sync_report,
        "pending_orders": pending_report,
        "category_summary": open_categories,
        "rejected_signals": rejected_signals,
        "scan_report": report.to_dict(),
        "scan_counts": scan_counts,
        "summary": portfolio.summary(),
        "auto_tune_info": auto_tune_info,
        "api_errors": {
            "trades_fetch": getattr(smart_data, "trades_fetch_errors", 0),
        },
    }
    if settings.btc_edge_integrated:
        try:
            _step(settings, "   running btc-edge tick...")
            response["btc_edge"] = btc_edge_once(settings)
        except Exception as exc:
            print(f"   btc-edge tick failed: {type(exc).__name__}: {exc}")
            response["btc_edge"] = {"error": f"{type(exc).__name__}: {exc}"}

    return response


def _append_dry_run_equity_point(settings: Settings) -> None:
    """Append one equity-curve point to the active dry-run directory and
    bump ``total_ticks`` in its metadata.

    Layout assumption: ``settings.state_path`` lives at
    ``<base>/dry_runs/<run>/state.json``. The run name is the parent
    directory; the base is two levels up. The portfolio is reloaded from
    disk so this function works for any strategy (smart-money, mirror, …)
    as long as the tick persisted the portfolio before returning.
    """
    run_root = settings.state_path.parent
    run_name = run_root.name
    base_dir = run_root.parent.parent
    paths = DryRunPaths.for_run(base_dir, run_name)
    if not paths.metadata.is_file():
        return
    portfolio = Portfolio.load(settings.state_path, settings.paper_balance_usd)
    open_positions = [
        p for p in portfolio.positions
        if p.get("status") == "open" and float(p.get("stake", 0) or 0) > 0
    ]
    invested = sum(float(p.get("stake", 0) or 0) for p in open_positions)
    unrealized = sum(float(p.get("unrealized_pnl", 0) or 0) for p in open_positions)
    metadata_raw = json.loads(paths.metadata.read_text(encoding="utf-8"))
    tick_idx = int(metadata_raw.get("total_ticks", 0)) + 1
    append_equity_point(
        paths.equity_curve,
        tick=tick_idx,
        cash=float(portfolio.cash),
        invested=invested,
        unrealized=unrealized,
    )
    update_tick_metadata(paths)


def _execute_sell_strategy(
    client,
    settings: Settings,
    portfolio: Portfolio,
    candidates,
    *,
    cohort_exit_tokens: dict[str, str] | None = None,
) -> list[dict[str, object]]:
    by_token = {candidate.token_id: candidate for candidate in candidates if candidate.token_id}
    cohort_exit_tokens = cohort_exit_tokens or {}
    exit_report: list[dict[str, object]] = []
    for position in list(portfolio.positions):
        if position.get("status") != "open" or not position.get("live"):
            continue
        token_id = position.get("token_id")
        candidate = by_token.get(token_id)
        if candidate is None or candidate.best_bid is None or candidate.best_bid <= 0:
            continue

        entry_price = float(position.get("entry_price", 0.0))
        if entry_price <= 0:
            continue
        current_pnl_pct = (candidate.best_bid - entry_price) / entry_price
        position["peak_pnl_pct"] = max(float(position.get("peak_pnl_pct", current_pnl_pct)), current_pnl_pct)
        # Resolved-market check runs BEFORE _sell_plan. When best_bid is
        # at or above the resolved threshold (default 0.97) the market is
        # functionally settled — every remaining tick at $1 just sits there
        # waiting for redemption. Plus the TP ladder would otherwise pick
        # a partial (15% / 25% / 50% of initial_shares) that on small
        # positions falls below Polymarket's 5-share sell minimum and
        # gets rejected, leaving the position stuck. Forcing a FULL
        # sell here lets the 5.0-share Aston Villa / Pyramids positions
        # liquidate at $0.999 instead of sitting until redemption.
        if (
            settings.smart_resolved_exit_threshold > 0
            and candidate.best_bid is not None
            and candidate.best_bid >= settings.smart_resolved_exit_threshold
        ):
            plan = {
                "reason": "resolved_market_exit",
                "shares": float(position.get("shares", 0.0)),
            }
        else:
            plan = _sell_plan(position, current_pnl_pct, settings)
        if plan is None and _should_exit_before_expiry(candidate, current_pnl_pct, settings):
            plan = {
                "reason": "positive_pnl_before_expiry",
                "shares": float(position.get("shares", 0.0)),
            }
        # Loser flush near expiry. When enabled, cap the tail of
        # \"resolved_market_sweep_loss\" by selling losing positions at
        # the current (non-zero) bid before the market settles them to
        # \$0. Was the biggest realized-PnL leak on baseline's 65-trade
        # sample. Opt-in via settings.smart_near_expiry_exit_losers so
        # the canonical baseline isn't changed; baseline_tight enables it.
        if (
            plan is None
            and settings.smart_near_expiry_exit_losers
            and current_pnl_pct < 0
            and candidate.hours_to_close is not None
            and candidate.hours_to_close * 60 < settings.smart_near_expiry_loser_minutes
        ):
            plan = {
                "reason": "near_expiry_loser_flush",
                "shares": float(position.get("shares", 0.0)),
            }
        if plan is None and token_id in cohort_exit_tokens:
            plan = {
                "reason": cohort_exit_tokens[token_id],
                "shares": float(position.get("shares", 0.0)),
            }
        if plan is None:
            continue

        try:
            result = execute_live_sell(
                client,
                settings,
                candidate,
                portfolio,
                position,
                shares=plan["shares"],
                reason=str(plan["reason"]),
            )
        except Exception as exc:
            message = str(exc)
            print(f"⚠️  sell skipped on {position.get('question')}: {type(exc).__name__}: {message}", flush=True)
            try:
                notifications.notify_error(
                    "order_rejected",
                    f"SELL skipped: {message}"[:500],
                    dedupe_key=f"order_rejected:{position.get('token_id') or position.get('market_id') or 'unknown'}",
                )
            except Exception:
                pass
            cancelled_ids: list[str] = []
            if "balance is not enough" in message.lower() or "allowance" in message.lower():
                position["sell_blocked_reason"] = "active_sell_order_pending"
                token_id_str = str(position.get("token_id") or "")
                if token_id_str:
                    try:
                        cancelled_ids = client.cancel_active_orders_for_token(token_id_str)
                    except Exception as cancel_exc:
                        print(
                            f"⚠️  cancel attempt failed for {position.get('question')}: {type(cancel_exc).__name__}: {cancel_exc}",
                            flush=True,
                        )
                    if cancelled_ids:
                        print(
                            f"   cancelled {len(cancelled_ids)} resting order(s) on {position.get('question')}; will retry sell next tick",
                            flush=True,
                        )
                        position.pop("sell_blocked_reason", None)
            exit_report.append(
                {
                    "market_id": position.get("market_id"),
                    "question": position.get("question"),
                    "outcome": position.get("outcome"),
                    "action": "skip_sell",
                    "reason": f"{type(exc).__name__}: {message}",
                    "cancelled_orders": cancelled_ids,
                    "pnl_pct": round(current_pnl_pct, 4),
                    "peak_pnl_pct": round(float(position.get("peak_pnl_pct", 0.0)), 4),
                }
            )
            continue

        if str(plan["reason"]).startswith("take_profit_"):
            position.setdefault("sell_tiers_hit", []).append(str(plan["tier"]))
        portfolio.save(settings.state_path)
        if position.get("status") == "closed":
            _append_trade_journal(settings, position, str(plan["reason"]))
        exit_report.append(
            {
                "market_id": position.get("market_id"),
                "question": position.get("question"),
                "outcome": position.get("outcome"),
                "action": "sell",
                "reason": plan["reason"],
                "pnl_pct": round(current_pnl_pct, 4),
                "peak_pnl_pct": round(float(position.get("peak_pnl_pct", 0.0)), 4),
                "order": result.order,
                "response": result.response,
            }
        )
    return exit_report


def _noise_fallback_candidates(
    settings: Settings,
    portfolio: Portfolio,
    candidates: list,
    open_categories: dict[str, int],
    smart_data=None,
) -> list:
    if not settings.smart_noise_fallback_enabled:
        return []
    open_count = sum(1 for p in portfolio.positions if p.get("status") == "open")
    summary = portfolio.summary()
    cash = float(summary.get("cash") or 0.0)
    invested = float(summary.get("invested") or 0.0)
    unrealized = float(summary.get("unrealized_pnl") or 0.0)
    equity = cash + invested + unrealized
    cash_pct = (cash / equity) if equity > 0 else 0.0
    below_min = open_count < settings.min_open_positions
    cash_pressure = (
        settings.smart_noise_fallback_cash_pressure_pct > 0
        and cash_pct > settings.smart_noise_fallback_cash_pressure_pct
    )
    if not below_min and not cash_pressure:
        return []

    smart_active_tokens: dict[str, float] = {}
    if smart_data is not None and getattr(smart_data, "trades", None):
        for trade in smart_data.trades:
            asset = getattr(trade, "asset", None)
            if not asset:
                continue
            smart_active_tokens[asset] = smart_active_tokens.get(asset, 0.0) + float(
                getattr(trade, "usdc_size", 0.0) or 0.0
            )

    if smart_active_tokens:
        ranked = sorted(
            (c for c in candidates if c.token_id and c.token_id in smart_active_tokens),
            key=lambda c: smart_active_tokens.get(c.token_id, 0.0),
            reverse=True,
        )
        ordered = ranked + [c for c in candidates if c not in ranked]
    else:
        ordered = list(candidates)

    picks: list = []
    seen_market_ids: set[str] = set()
    for candidate in ordered:
        if not candidate.token_id or not candidate.accepts_orders:
            continue
        if candidate.best_bid is None or candidate.best_ask is None or candidate.tick_size is None:
            continue
        if candidate.best_ask < settings.smart_noise_fallback_min_buy_price:
            continue
        if candidate.best_ask > settings.smart_noise_fallback_max_buy_price:
            continue
        spread = candidate.best_ask - candidate.best_bid
        if spread < 0 or spread > settings.smart_noise_fallback_max_spread:
            continue
        market_id = str(candidate.market_id or "")
        if market_id and market_id in seen_market_ids:
            continue
        if portfolio.has_open_position(candidate.market_id):
            continue
        if portfolio.has_open_token(candidate.token_id):
            continue
        if portfolio.has_pending_token(candidate.token_id):
            continue
        if portfolio.has_open_event_position(candidate):
            continue
        category = market_category(candidate.question, candidate.slug)
        if category == "SPORTS" and open_categories.get("SPORTS", 0) >= settings.smart_max_sports_positions:
            continue
        picks.append(candidate)
        if market_id:
            seen_market_ids.add(market_id)
        if len(picks) >= settings.smart_noise_fallback_max_trades_per_tick:
            break
    return picks


def _reverse_lookup_smart_money_markets(
    settings: Settings,
    smart_data,
    existing_candidates: list,
) -> list:
    if not settings.smart_reverse_lookup_enabled or not getattr(smart_data, "trades", None):
        return []
    existing_tokens = {c.token_id for c in existing_candidates if c.token_id}
    flow_by_token: dict[str, float] = {}
    for trade in smart_data.trades:
        if trade.side.upper() != "BUY":
            continue
        if not trade.asset or trade.asset in existing_tokens:
            continue
        flow_by_token[trade.asset] = flow_by_token.get(trade.asset, 0.0) + trade.usdc_size
    flow_by_token = {
        token: usdc
        for token, usdc in flow_by_token.items()
        if usdc >= settings.smart_reverse_lookup_min_copied_usdc
    }
    if not flow_by_token:
        return []
    top_tokens = sorted(flow_by_token.items(), key=lambda kv: kv[1], reverse=True)[
        : max(1, settings.smart_reverse_lookup_max_tokens)
    ]
    if not settings.quiet:
        print(
            f"   reverse-lookup: fetching markets for {len(top_tokens)} smart-money token(s) not in scan...",
            flush=True,
        )
    gamma = GammaClient(settings.gamma_base_url)
    try:
        markets = gamma.get_markets_by_clob_token_ids([token for token, _ in top_tokens])
    except Exception as exc:
        print(f"   reverse-lookup failed: {type(exc).__name__}: {exc}")
        return []
    if not markets:
        _step(settings, "   reverse-lookup: 0 markets returned by Gamma (clob_token_ids filter may be unsupported)")
        return []
    smart_settings = replace(
        settings,
        scan_limit=settings.smart_scan_limit,
        soon_hours=settings.smart_soon_hours,
        min_liquidity_usd=min(settings.min_liquidity_usd, settings.smart_reverse_lookup_min_liquidity_usd),
        min_volume_usd=min(settings.min_volume_usd, settings.smart_reverse_lookup_min_volume_usd),
    )
    new_candidates = rank_markets(markets, smart_settings)
    if not settings.quiet:
        print(
            f"   reverse-lookup: gamma returned {len(markets)} market(s), {len(new_candidates)} survived ranking",
            flush=True,
        )
    return new_candidates


def _detect_cohort_exits(
    settings: Settings,
    portfolio: Portfolio,
) -> tuple[dict[str, str], list[dict[str, object]]]:
    from concurrent.futures import ThreadPoolExecutor

    report: list[dict[str, object]] = []
    exit_tokens: dict[str, str] = {}
    if not settings.smart_cohort_exit_enabled or not portfolio.positions:
        return exit_tokens, report
    data_client = DataApiClient(settings.data_api_base_url)
    lookback = int(time.time()) - max(settings.smart_cohort_exit_lookback_minutes, 1) * 60
    min_age = max(settings.smart_cohort_exit_min_age_minutes, 0)
    min_wallets = max(settings.smart_cohort_exit_min_wallets, 1)

    eligible: list[tuple[dict[str, object], str, list[str], set[str]]] = []
    needed_calls: list[tuple[str, str]] = []
    for position in portfolio.positions:
        if position.get("status") != "open" or not position.get("live"):
            continue
        token_id = str(position.get("token_id") or "")
        if not token_id:
            continue
        signal = position.get("signal")
        if not isinstance(signal, dict):
            continue
        wallets = [w for w in (signal.get("wallets") or []) if isinstance(w, str) and w]
        if len(wallets) < min_wallets:
            continue
        if _position_age_minutes(position) < min_age:
            continue
        cohort_lower = {w.lower() for w in wallets}
        eligible.append((position, token_id, wallets, cohort_lower))
        for wallet in wallets:
            needed_calls.append((wallet, "BUY"))
            needed_calls.append((wallet, "SELL"))

    if not eligible:
        return exit_tokens, report

    concurrency = max(1, settings.smart_trade_fetch_concurrency)
    trades_by_call: dict[tuple[str, str], list] = {}
    failures: dict[tuple[str, str], Exception] = {}

    def _fetch(call: tuple[str, str]) -> tuple[tuple[str, str], list, Exception | None]:
        wallet, side = call
        try:
            return call, data_client.trades(user=wallet, start=lookback, side=side), None
        except Exception as exc:
            return call, [], exc

    if concurrency > 1 and len(needed_calls) > 1:
        with ThreadPoolExecutor(max_workers=concurrency) as executor:
            for call, trades, exc in executor.map(_fetch, needed_calls):
                if exc is not None:
                    failures[call] = exc
                else:
                    trades_by_call[call] = trades
    else:
        for call in needed_calls:
            _, trades, exc = _fetch(call)
            if exc is not None:
                failures[call] = exc
            else:
                trades_by_call[call] = trades

    for position, token_id, wallets, cohort_lower in eligible:
        recent_trades: list = []
        failed = False
        for wallet in wallets:
            buy_call = (wallet, "BUY")
            sell_call = (wallet, "SELL")
            if buy_call in failures or sell_call in failures:
                exc = failures.get(buy_call) or failures.get(sell_call)
                report.append(
                    {
                        "question": position.get("question"),
                        "status": "skipped",
                        "reason": f"cohort_watch_api_error: {type(exc).__name__}: {exc}",
                    }
                )
                failed = True
                break
            recent_trades.extend(trades_by_call.get(buy_call, []))
            recent_trades.extend(trades_by_call.get(sell_call, []))
        if failed:
            continue
        sells_by_cohort = {
            t.wallet.lower()
            for t in recent_trades
            if getattr(t, "asset", None) == token_id
            and t.side.upper() == "SELL"
            and t.wallet.lower() in cohort_lower
        }
        buys_by_cohort = {
            t.wallet.lower()
            for t in recent_trades
            if getattr(t, "asset", None) == token_id
            and t.side.upper() == "BUY"
            and t.wallet.lower() in cohort_lower
        }
        if sells_by_cohort:
            exit_tokens[token_id] = "cohort_sold"
            report.append(
                {
                    "question": position.get("question"),
                    "token_id": token_id,
                    "status": "cohort_sold",
                    "selling_wallets": sorted(sells_by_cohort),
                    "wallets": wallets,
                    "lookback_minutes": settings.smart_cohort_exit_lookback_minutes,
                }
            )
        elif not buys_by_cohort:
            exit_tokens[token_id] = "cohort_silent"
            report.append(
                {
                    "question": position.get("question"),
                    "token_id": token_id,
                    "status": "cohort_silent",
                    "wallets": wallets,
                    "lookback_minutes": settings.smart_cohort_exit_lookback_minutes,
                }
            )
    return exit_tokens, report


def _cancel_stale_pending_orders(client, settings: Settings, portfolio: Portfolio) -> list[dict[str, object]]:
    if settings.smart_pending_order_ttl_seconds <= 0:
        return []
    now = utc_now()
    report: list[dict[str, object]] = []
    for order in portfolio.pending_orders or []:
        if order.get("status") != "live":
            continue
        created_at = parse_dt(str(order.get("created_at") or ""))
        if created_at is None:
            continue
        age_seconds = (now - created_at).total_seconds()
        if age_seconds < settings.smart_pending_order_ttl_seconds:
            continue
        order_id = str(order.get("order_id") or "")
        if not order_id:
            order["status"] = "stale_missing_order_id"
            report.append({"action": "pending_order_stale_missing_order_id", "question": order.get("question")})
            continue
        try:
            response = client.cancel_order(order_id)
        except Exception as exc:
            order["cancel_error"] = f"{type(exc).__name__}: {exc}"
            report.append(
                {
                    "action": "pending_order_cancel_failed",
                    "order_id": order_id,
                    "question": order.get("question"),
                    "reason": order["cancel_error"],
                }
            )
            continue
        order["status"] = "canceled"
        order["canceled_at"] = now.isoformat()
        order["cancel_response"] = response
        report.append(
            {
                "action": "pending_order_canceled",
                "order_id": order_id,
                "question": order.get("question"),
                "age_seconds": round(age_seconds, 1),
                "response": response,
            }
        )
    if report:
        portfolio.save(settings.state_path)
    return report


def _signal_quality_multiplier(signal: dict[str, object]) -> tuple[float, bool]:
    metrics = signal.get("selection_metrics", {}) if isinstance(signal.get("selection_metrics"), dict) else {}
    consensus = int(metrics.get("profitable_wallet_count") or signal.get("consensus") or 0)
    copied_usdc = float(metrics.get("copied_usdc") or signal.get("copied_usdc") or 0.0)
    is_crypto_micro = bool(metrics.get("is_crypto_micro"))
    if is_crypto_micro:
        return 0.55, True
    if consensus >= 5 and copied_usdc >= 5000:
        return 2.5, False
    if consensus >= 4 and copied_usdc >= 2000:
        return 2.0, False
    if consensus >= 4 and copied_usdc >= 1000:
        return 1.6, False
    if consensus >= 3 and copied_usdc >= 500:
        return 1.3, False
    if consensus >= 3 and copied_usdc >= 250:
        return 1.1, False
    if consensus >= 2 and copied_usdc >= 1000:
        return 1.1, False
    if consensus >= 2 and copied_usdc >= 250:
        return 0.9, False
    return 0.7, False


def _dynamic_max_trade(
    settings: Settings,
    signal: dict[str, object],
    strategy: str,
    portfolio: Portfolio,
    remaining_slots: int,
) -> float:
    base = _max_trade_for_signal(settings, signal, strategy, available_cash=portfolio.cash)
    if settings.smart_cash_floor_pct <= 0 or settings.smart_cash_floor_pct >= 1:
        return base
    summary = portfolio.summary()
    cash = float(summary.get("cash") or 0.0)
    invested = float(summary.get("invested") or 0.0)
    unrealized = float(summary.get("unrealized_pnl") or 0.0)
    total_equity = cash + invested + unrealized
    if total_equity <= 0:
        return base
    target_deployed = total_equity * (1.0 - settings.smart_cash_floor_pct)
    remaining_to_deploy = max(0.0, target_deployed - invested)
    if remaining_to_deploy <= 0 or remaining_slots <= 0:
        return base
    quality_mult, is_crypto_micro = _signal_quality_multiplier(signal)
    per_slot = remaining_to_deploy / max(1, remaining_slots)
    dynamic = per_slot * quality_mult
    if is_crypto_micro:
        dynamic = min(dynamic, settings.smart_crypto_micro_max_trade_usd)
    ceiling = settings.smart_max_position_ceiling_usd
    if settings.smart_max_position_ceiling_pct > 0 and total_equity > 0:
        ceiling = max(ceiling, total_equity * settings.smart_max_position_ceiling_pct)
    if ceiling > 0:
        dynamic = min(dynamic, ceiling)
    dynamic = min(dynamic, cash)
    return round(max(base, dynamic), 2)


def _max_trade_for_signal(
    settings: Settings,
    signal: dict[str, object],
    strategy: str,
    available_cash: float | None = None,
) -> float:
    quality_mult, is_crypto_micro = _signal_quality_multiplier(signal)
    metrics = signal.get("selection_metrics", {}) if isinstance(signal.get("selection_metrics"), dict) else {}
    consensus = int(metrics.get("profitable_wallet_count") or signal.get("consensus") or 0)
    copied_usdc = float(metrics.get("copied_usdc") or signal.get("copied_usdc") or 0.0)

    if (
        settings.smart_position_pct > 0
        and available_cash is not None
        and available_cash > 0
    ):
        size = available_cash * settings.smart_position_pct * quality_mult
        # Percentage ceiling (equity-scaled, using cash as a conservative
        # proxy). Was missing — only the USD cap applied, so a 2.5x conviction
        # multiplier could reach 25% of cash and defeat the pct ceiling via the
        # max(base, dynamic) in _dynamic_max_trade.
        if settings.smart_max_position_ceiling_pct > 0:
            size = min(size, available_cash * settings.smart_max_position_ceiling_pct)
        if settings.smart_max_position_ceiling_usd > 0:
            size = min(size, settings.smart_max_position_ceiling_usd)
        if is_crypto_micro:
            size = min(size, settings.smart_crypto_micro_max_trade_usd)
        return round(max(0.0, size), 2)

    base_cap = (
        min(settings.starter_trade_usd, settings.max_position_usd)
        if strategy == "smart_money_starter"
        else min(settings.smart_max_trade_usd, settings.max_position_usd)
    )
    if is_crypto_micro:
        base_cap = min(base_cap, settings.smart_crypto_micro_max_trade_usd)
    if consensus >= 4 and copied_usdc >= 1000:
        quality_cap = settings.max_position_usd
    elif consensus >= 3 and copied_usdc >= 250:
        quality_cap = min(settings.max_position_usd, 10.0)
    elif consensus >= 2 and copied_usdc >= 1000:
        quality_cap = settings.max_position_usd
    elif consensus >= 2 and copied_usdc >= 250:
        quality_cap = min(settings.max_position_usd, 10.0)
    else:
        quality_cap = min(settings.max_position_usd, 5.0)
    return min(base_cap, quality_cap)


def _smart_discovery_keywords(settings: Settings) -> list[str]:
    seen: set[str] = set()
    keywords: list[str] = []
    for raw in settings.smart_discovery_keywords.split(","):
        keyword = raw.strip()
        key = keyword.lower()
        if keyword and key not in seen:
            seen.add(key)
            keywords.append(keyword)
    return keywords


def _sell_plan(position: dict[str, object], current_pnl_pct: float, settings: Settings) -> dict[str, object] | None:
    current_shares = float(position.get("shares", 0.0))
    if current_shares <= 0:
        return None
    peak_pnl_pct = float(position.get("peak_pnl_pct", current_pnl_pct))
    if peak_pnl_pct >= settings.smart_peak_protect_trigger and current_pnl_pct <= settings.smart_peak_protect_floor:
        return {
            "reason": "peak_profit_protection",
            "shares": current_shares,
        }

    if (
        settings.smart_trailing_stop_arm_pct > 0
        and settings.smart_trailing_stop_giveback_pct > 0
        and peak_pnl_pct >= settings.smart_trailing_stop_arm_pct
        and peak_pnl_pct < settings.smart_peak_protect_trigger
    ):
        giveback_floor = peak_pnl_pct * (1.0 - settings.smart_trailing_stop_giveback_pct)
        if current_pnl_pct <= giveback_floor and current_pnl_pct > 0:
            return {
                "reason": "trailing_stop",
                "shares": current_shares,
            }

    exits = position.get("exits", [])
    sold_shares = sum(float(exit_record.get("shares", 0.0)) for exit_record in exits if isinstance(exit_record, dict))
    initial_shares = float(position.get("initial_shares", current_shares + sold_shares))
    tiers_hit = {str(item) for item in position.get("sell_tiers_hit", []) if item is not None}
    for threshold, fraction in _take_profit_tiers(settings):
        tier_key = str(threshold)
        if current_pnl_pct >= threshold and tier_key not in tiers_hit:
            return {
                "reason": f"take_profit_{int(threshold * 100)}pct",
                "tier": tier_key,
                "shares": min(current_shares, initial_shares * fraction),
            }
    if (
        settings.smart_max_hold_hours > 0
        and _position_age_minutes(position) >= settings.smart_max_hold_hours * 60
    ):
        return {
            "reason": "max_hold_time_reached",
            "shares": current_shares,
        }
    return None


def _ledger_age_seconds(state_path) -> float | None:
    try:
        return max(0.0, time.time() - state_path.stat().st_mtime)
    except (FileNotFoundError, OSError):
        return None


def _humanize_seconds(seconds: float) -> str:
    if seconds < 60:
        return f"{int(seconds)}s ago"
    if seconds < 3600:
        return f"{int(seconds / 60)}m ago"
    if seconds < 86400:
        return f"{seconds / 3600:.1f}h ago"
    return f"{seconds / 86400:.1f}d ago"


def _humanize_close_eta(end_iso: str | None, now=None) -> str:
    if not end_iso:
        return "—"
    parsed = parse_dt(end_iso)
    if parsed is None:
        return "—"
    reference = now if now is not None else utc_now()
    delta = (parsed - reference).total_seconds()
    if delta < 0:
        return f"expired {_humanize_seconds(-delta)}"
    if delta < 60:
        return f"in {int(delta)}s"
    if delta < 3600:
        return f"in {int(delta / 60)}m"
    if delta < 86400:
        return f"in {delta / 3600:.1f}h"
    return f"in {delta / 86400:.1f}d"


def status_summary(settings: Settings) -> dict[str, object]:
    """Snapshot rapide du bot : mode, ledger, journal. Read-only."""
    portfolio = Portfolio.load(settings.state_path, settings.paper_balance_usd)
    summary = portfolio.summary()
    age = _ledger_age_seconds(settings.state_path)
    journal_records = 0
    journal_path = settings.trade_journal_path
    if journal_path.exists():
        try:
            journal_records = sum(1 for line in journal_path.read_text().splitlines() if line.strip())
        except OSError:
            journal_records = 0
    if settings.dry_run:
        mode = "dry-run"
    elif settings.live_trading_enabled:
        mode = "live"
    else:
        mode = "disabled"
    return {
        "mode": mode,
        "quiet": settings.quiet,
        "state_path": str(settings.state_path),
        "state_exists": settings.state_path.exists(),
        "ledger_age_seconds": age,
        "journal_path": str(journal_path),
        "journal_records": journal_records,
        "cash": summary["cash"],
        "invested": summary["invested"],
        "unrealized_pnl": summary["unrealized_pnl"],
        "equity": summary["equity"],
        "open_positions": summary["open_positions"],
    }


def print_status(settings: Settings) -> dict[str, object]:
    from . import _ui

    snapshot = status_summary(settings)
    mode = snapshot["mode"]
    if mode == "live":
        mode_label = _ui.red(_ui.bold("LIVE"))
    elif mode == "dry-run":
        mode_label = _ui.yellow(_ui.bold("DRY-RUN"))
    else:
        mode_label = _ui.dim("disabled")
    typer.echo(f"{_ui.bold('Mode:')}        {mode_label}{' ' + _ui.dim('(quiet)') if snapshot['quiet'] else ''}")
    typer.echo(f"{_ui.bold('Ledger:')}      {snapshot['state_path']}")
    if snapshot["state_exists"]:
        age = snapshot["ledger_age_seconds"]
        age_label = _humanize_seconds(age) if age is not None else "?"
        typer.echo(f"             last write {_ui.dim(age_label)}")
    else:
        typer.echo(f"             {_ui.dim('not yet created')}")
    journal_records = snapshot["journal_records"]
    typer.echo(f"{_ui.bold('Journal:')}     {snapshot['journal_path']} {_ui.dim(f'({journal_records} closed trades)')}")
    typer.echo("")
    cash = float(snapshot["cash"])
    invested = float(snapshot["invested"])
    unrealized = float(snapshot["unrealized_pnl"])
    equity = float(snapshot["equity"])
    typer.echo(f"  Cash         ${cash:>9.2f}")
    typer.echo(f"  Invested     ${invested:>9.2f}")
    typer.echo(f"  Unrealized   {_ui.colorize_pnl(unrealized):>17}")
    typer.echo(f"  {_ui.bold('Equity')}       ${equity:>9.2f}")
    typer.echo(f"  Positions    {snapshot['open_positions']:>9}")
    return snapshot


def format_positions_table(settings: Settings) -> str:
    """Format les positions ouvertes en table CLI alignée. Retourne une chaîne prête à imprimer."""
    from . import _ui

    portfolio = Portfolio.load(settings.state_path, settings.paper_balance_usd)
    open_positions = [p for p in portfolio.positions if p.get("status") == "open"]
    if not open_positions:
        return _ui.dim("no open positions")

    def _row_pnl(position: dict) -> float:
        try:
            return float(position.get("unrealized_pnl") or 0.0)
        except (TypeError, ValueError):
            return 0.0

    rows = sorted(open_positions, key=_row_pnl, reverse=True)
    now = utc_now()
    headers = ("Market", "Outcome", "Stake", "Entry", "Now", "PnL", "Return", "Closes")
    lines: list[tuple[str, str, str, str, str, str, str, str]] = []
    for position in rows:
        question = str(position.get("question") or position.get("slug") or position.get("market_id") or "?")
        market = question if len(question) <= 50 else question[:47] + "..."
        outcome = str(position.get("outcome") or "")
        stake = f"${float(position.get('stake') or 0):.2f}"
        entry = f"{float(position.get('entry_price') or 0):.3f}"
        now_price = f"{float(position.get('current_price') or 0):.3f}"
        pnl = float(position.get("unrealized_pnl") or 0.0)
        entry_price = float(position.get("entry_price") or 0.0)
        current = float(position.get("current_price") or 0.0)
        ret = ((current - entry_price) / entry_price) if entry_price > 0 else 0.0
        closes = _humanize_close_eta(position.get("end_date"), now=now)
        lines.append((
            market,
            outcome,
            stake,
            entry,
            now_price,
            _ui.colorize_pnl(pnl),
            _ui.colorize_pct(ret),
            closes,
        ))

    def _visible_width(text: str) -> int:
        # Strip ANSI escape sequences for column-width math.
        import re as _re
        return len(_re.sub(r"\x1b\[[0-9;]*m", "", text))

    widths = [_visible_width(h) for h in headers]
    for row in lines:
        for i, cell in enumerate(row):
            widths[i] = max(widths[i], _visible_width(cell))

    def _pad(cell: str, width: int, *, right: bool = False) -> str:
        gap = width - _visible_width(cell)
        return (" " * gap + cell) if right else (cell + " " * gap)

    right_align = {2, 3, 4, 5, 6}
    header_cells = [_pad(h, widths[i], right=(i in right_align)) for i, h in enumerate(headers)]
    out: list[str] = [_ui.bold("  ".join(header_cells))]
    out.append(_ui.dim("  ".join("-" * w for w in widths)))
    for row in lines:
        cells = [_pad(c, widths[i], right=(i in right_align)) for i, c in enumerate(row)]
        out.append("  ".join(cells))
    return "\n".join(out)


def print_positions(settings: Settings) -> None:
    typer.echo(format_positions_table(settings))


def _v4_category_breakdown(records: list[dict[str, object]]) -> dict[str, object]:
    """Per-v4-category realized stats (trades/wins/losses/win_rate/roi/avg_pnl),
    the same signal the data-driven category auto-disable acts on. Fail-soft."""
    try:
        from .categories import category_stats

        return {k: v for k, v in sorted(category_stats(records).items())}
    except Exception:
        return {}


def _v4_price_bucket_breakdown(records: list[dict[str, object]]) -> dict[str, object]:
    """Per v4 price-bucket (0.80-0.85 … 0.94-0.96) trades / win_rate / ROI."""
    try:
        from .categories import _record_cost, _record_pnl
        from .forecast import price_bucket

        agg: dict[str, dict[str, float]] = {}
        for r in records:
            b = price_bucket(r.get("entry_price"))
            if b is None:
                continue
            pnl = _record_pnl(r)
            cell = agg.setdefault(b, {"trades": 0, "wins": 0, "total_pnl": 0.0, "total_cost": 0.0})
            cell["trades"] += 1
            cell["total_pnl"] += pnl
            cell["total_cost"] += _record_cost(r)
            if pnl > 0:
                cell["wins"] += 1
        for cell in agg.values():
            cell["roi"] = round(cell["total_pnl"] / cell["total_cost"], 4) if cell["total_cost"] > 0 else 0.0
            cell["win_rate"] = round(cell["wins"] / cell["trades"], 3) if cell["trades"] else 0.0
            cell["total_pnl"] = round(cell["total_pnl"], 2)
            cell["total_cost"] = round(cell["total_cost"], 2)
        return {k: agg[k] for k in sorted(agg)}
    except Exception:
        return {}


def _v4_performance(records: list[dict[str, object]], settings: Settings) -> dict[str, object]:
    """Dashboard metrics: Sharpe, profit factor, max drawdown, promotion gate."""
    try:
        from . import forecast

        return {
            "sharpe": forecast.sharpe_ratio(records),
            "profit_factor": forecast.profit_factor(records),
            "max_drawdown": forecast.max_drawdown(records),
            "roi": forecast.roi(records),
            "promotion": forecast.promotion_status(
                records,
                min_trades=int(getattr(settings, "race_promotion_min_trades", 500)),
                min_roi=float(getattr(settings, "race_promotion_min_roi", 0.05)),
            ),
        }
    except Exception:
        return {}


def journal_stats(settings: Settings) -> dict[str, object]:
    path = settings.trade_journal_path
    records = _read_realized_records(path)
    if not records:
        return {
            "records": 0,
            "message": "no closed trades yet",
            "journal_path": str(path),
            "dry_run": settings.dry_run,
        }

    def pnl(record: dict[str, object]) -> float:
        return _record_pnl(record)

    def bucket_stats(group: list[dict[str, object]]) -> dict[str, object]:
        if not group:
            return {"count": 0, "total_pnl": 0.0, "avg_pnl": 0.0, "win_rate": 0.0}
        pnls = [pnl(r) for r in group]
        wins = sum(1 for p in pnls if p > 0)
        return {
            "count": len(group),
            "total_pnl": round(sum(pnls), 2),
            "avg_pnl": round(sum(pnls) / len(pnls), 4),
            "win_rate": round(wins / len(group), 3),
        }

    def group_by(records: list[dict[str, object]], key_fn) -> dict[str, dict[str, object]]:
        groups: dict[str, list[dict[str, object]]] = {}
        for record in records:
            key = key_fn(record)
            if key is None:
                continue
            groups.setdefault(str(key), []).append(record)
        return {k: bucket_stats(v) for k, v in sorted(groups.items())}

    def consensus_bucket(record: dict[str, object]) -> str:
        consensus = record.get("consensus")
        if consensus is None:
            return "unknown"
        try:
            consensus_int = int(consensus)
        except (TypeError, ValueError):
            return "unknown"
        if consensus_int <= 1:
            return "1_wallet"
        if consensus_int == 2:
            return "2_wallets"
        if consensus_int == 3:
            return "3_wallets"
        return "4plus_wallets"

    def price_bucket(record: dict[str, object]) -> str:
        try:
            entry = float(record.get("entry_price") or 0)
        except (TypeError, ValueError):
            return "unknown"
        if entry <= 0:
            return "unknown"
        if entry < 0.20:
            return "0.00-0.20"
        if entry < 0.50:
            return "0.20-0.50"
        if entry < 0.80:
            return "0.50-0.80"
        return "0.80-1.00"

    pnls = [pnl(r) for r in records]
    wins = sum(1 for p in pnls if p > 0)
    losses = sum(1 for p in pnls if p < 0)
    flats = sum(1 for p in pnls if p == 0)
    records_sorted = sorted(records, key=lambda r: str(r.get("closed_at") or ""))
    running_pnl = 0.0
    peak_pnl = 0.0
    max_drawdown = 0.0
    for record in records_sorted:
        running_pnl += pnl(record)
        peak_pnl = max(peak_pnl, running_pnl)
        max_drawdown = min(max_drawdown, running_pnl - peak_pnl)
    return {
        "records": len(records),
        "total_pnl": round(sum(pnls), 2),
        "wins": wins,
        "losses": losses,
        "flats": flats,
        "win_rate": round(wins / len(records), 3),
        "avg_pnl": round(sum(pnls) / len(records), 4),
        "max_drawdown": round(max_drawdown, 2),
        "by_category": group_by(records, lambda r: r.get("category")),
        "by_v4_category": _v4_category_breakdown(records),
        "by_v4_price_bucket": _v4_price_bucket_breakdown(records),
        "v4_performance": _v4_performance(records, settings),
        "by_consensus": group_by(records, consensus_bucket),
        "by_strategy": group_by(records, lambda r: r.get("strategy")),
        "by_exit_reason": group_by(records, lambda r: r.get("exit_reason")),
        "by_entry_price_bucket": group_by(records, price_bucket),
        "suggestions": _journal_suggestions(records),
        "journal_path": str(path),
        "dry_run": settings.dry_run,
    }


def _journal_suggestions(records: list[dict[str, object]]) -> list[dict[str, object]]:
    if len(records) < 30:
        return [{
            "id": "below_min_trades",
            "param": None,
            "ratio": None,
            "records": len(records),
            "reason": (
                f"only {len(records)} closed trades — need ~30+ before any reading is "
                "statistically meaningful; suggestions paused."
            ),
        }]
    suggestions: list[dict[str, object]] = []
    by_category: dict[str, list[float]] = {}
    by_consensus: dict[int, list[float]] = {}
    by_exit: dict[str, list[float]] = {}
    for record in records:
        try:
            pnl = float(record.get("realized_pnl") or 0)
        except (TypeError, ValueError):
            continue
        category = str(record.get("category") or "OTHER")
        by_category.setdefault(category, []).append(pnl)
        consensus = record.get("consensus")
        try:
            consensus_int = int(consensus) if consensus is not None else None
        except (TypeError, ValueError):
            consensus_int = None
        if consensus_int is not None:
            by_consensus.setdefault(consensus_int, []).append(pnl)
        exit_reason = str(record.get("exit_reason") or "unknown")
        by_exit.setdefault(exit_reason, []).append(pnl)

    for category, pnls in by_category.items():
        if len(pnls) < 10:
            continue
        avg = sum(pnls) / len(pnls)
        if avg < -0.20:
            suggestions.append({
                "id": f"weak_category_{category.lower()}",
                "param": "category_filter",
                "ratio": None,
                "category": category,
                "reason": (
                    f"category {category}: {len(pnls)} trades, avg PnL ${avg:.2f} — "
                    "consider penalizing or excluding."
                ),
            })

    for consensus, pnls in sorted(by_consensus.items()):
        if len(pnls) < 10:
            continue
        avg = sum(pnls) / len(pnls)
        if consensus <= 2 and avg < -0.10:
            suggestions.append({
                "id": f"weak_consensus_{consensus}",
                "param": "MIN_CONSENSUS",
                "ratio": None,
                "consensus": consensus,
                "reason": (
                    f"consensus={consensus}: {len(pnls)} trades, avg PnL ${avg:.2f} — "
                    "consider raising POLYMARKET_SMART_MIN_CONSENSUS."
                ),
            })

    stop_pnls = by_exit.get("stop_loss", [])
    if len(stop_pnls) >= 10:
        share = len(stop_pnls) / len(records)
        if share > 0.30:
            suggestions.append({
                "id": "excessive_stop_loss",
                "param": "MAX_CHASE_PREMIUM",
                "ratio": 0.80,
                "share": round(share, 3),
                "reason": (
                    f"stop_loss exits = {share:.0%} of {len(records)} trades — entry filters may be "
                    "too loose; consider tightening MAX_CHASE_PREMIUM or MAX_RELATIVE_SPREAD."
                ),
            })

    if not suggestions:
        suggestions.append({
            "id": "all_clear",
            "param": None,
            "ratio": None,
            "reason": "no clear underperformer across buckets with >= 10 trades each.",
        })
    return suggestions


def format_suggestions(suggestions: list[dict[str, object]]) -> list[str]:
    """Render structured suggestions into human-readable lines for the CLI."""
    lines: list[str] = []
    for suggestion in suggestions:
        reason = str(suggestion.get("reason") or "")
        param = suggestion.get("param")
        ratio = suggestion.get("ratio")
        if param and ratio is not None:
            lines.append(f"[{param} ×{ratio:.2f}] {reason}")
        elif param:
            lines.append(f"[{param}] {reason}")
        else:
            lines.append(reason)
    return lines


def _journal_stats_last_24h(
    path: Path,
) -> tuple[int, int, int, dict | None, dict | None, float]:
    """Lit le journal et retourne (trades, wins, losses, top_winner, top_loser, realized_pnl).

    ``realized_pnl`` est la somme des PnL réalisés sur les 24 dernières heures.
    """
    cutoff = dt.datetime.now(dt.UTC) - dt.timedelta(hours=24)
    trades: list[dict] = []
    for rec in _read_realized_records(path):
        ts_raw = rec.get("closed_at") or rec.get("ts")
        if not ts_raw:
            continue
        try:
            ts = dt.datetime.fromisoformat(str(ts_raw).replace("Z", "+00:00"))
        except ValueError:
            continue
        if ts.tzinfo is None:
            ts = ts.replace(tzinfo=dt.UTC)
        if ts >= cutoff:
            trades.append(rec)

    if not trades:
        return 0, 0, 0, None, None, 0.0

    wins = sum(1 for r in trades if _record_pnl(r) > 0)
    losses = sum(1 for r in trades if _record_pnl(r) < 0)
    realized_total = sum(_record_pnl(r) for r in trades)
    top_w_rec = max(trades, key=_record_pnl)
    top_l_rec = min(trades, key=_record_pnl)

    def _shape(r: dict) -> dict | None:
        pnl = _record_pnl(r)
        title = r.get("title") or r.get("market_title") or r.get("question") or ""
        return {"title": str(title), "pnl_usd": pnl}

    top_w = _shape(top_w_rec) if _record_pnl(top_w_rec) > 0 else None
    top_l = _shape(top_l_rec) if _record_pnl(top_l_rec) < 0 else None

    return len(trades), wins, losses, top_w, top_l, realized_total


def _record_pnl(record: dict[str, object]) -> float:
    for key in ("realized_pnl", "realized_pnl_usd"):
        if record.get(key) is not None:
            try:
                return float(record.get(key) or 0)
            except (TypeError, ValueError):
                return 0.0
    return 0.0


def _realized_record_key(record: dict[str, object]) -> str:
    token = str(record.get("token_id") or "")
    closed_at = str(record.get("closed_at") or "")
    reason = str(record.get("exit_reason") or record.get("reason") or "")
    pnl = round(_record_pnl(record), 4)
    if token or closed_at or reason:
        return f"{token}|{closed_at}|{reason}|{pnl}"
    return json.dumps(record, sort_keys=True)


def _realized_cache_path_for_journal(journal_path: Path) -> Path:
    return Path(os.getenv("POLYMARKET_REALIZED_CACHE_PATH", str(journal_path.parent / "realized_trade_cache.jsonl")))


def _read_realized_records(journal_path: Path) -> list[dict[str, object]]:
    records: dict[str, dict[str, object]] = {}
    for path in (journal_path, _realized_cache_path_for_journal(journal_path)):
        try:
            lines = path.read_text(encoding="utf-8").splitlines()
        except (FileNotFoundError, OSError):
            continue
        for line in lines:
            line = line.strip()
            if not line:
                continue
            try:
                rec = json.loads(line)
            except Exception:
                continue
            if not isinstance(rec, dict):
                continue
            records[_realized_record_key(rec)] = rec
    return sorted(records.values(), key=lambda r: str(r.get("closed_at") or ""))


def _profile_starting_equity_for_stats(settings: Settings) -> float | None:
    snap = settings.state_path.parent / "live_config_snapshot.toml"
    if not snap.is_file():
        return None
    try:
        import tomllib
    except ImportError:  # pragma: no cover
        return None
    try:
        data = tomllib.loads(snap.read_text(encoding="utf-8"))
        value = float((data.get("run") or {}).get("starting_cash") or 0.0)
    except Exception:
        return None
    return value if value > 0 else None


def _starting_equity_for_stats(settings: Settings) -> float:
    profile_start = _profile_starting_equity_for_stats(settings)
    if profile_start is not None:
        return profile_start
    baseline_path = settings.state_path.parent / "live_baseline.json"
    if baseline_path.is_file():
        try:
            data = json.loads(baseline_path.read_text(encoding="utf-8"))
            value = float(data.get("starting_cash") or 0.0)
            if value > 0:
                return value
        except Exception:
            pass
    return max(float(settings.paper_balance_usd or 0.0), float(settings.assumed_live_balance_usd or 0.0), 1.0)


def _append_realized_cache(settings: Settings, record: dict[str, object]) -> None:
    path = settings.realized_cache_path
    # A custom journal path is used heavily by tests, dry runs, and per-profile
    # ledgers.  Leaving the cache at its dataclass default in that situation
    # must not write the close into the production data/ cache.  Keep an
    # explicitly configured cache path, otherwise colocate it with the journal.
    if (
        path == Path("data/realized_trade_cache.jsonl")
        and settings.trade_journal_path != Path("data/trade_journal.jsonl")
    ):
        path = settings.trade_journal_path.parent / "realized_trade_cache.jsonl"
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        existing = {_realized_record_key(r) for r in _read_realized_records(path)}
        if _realized_record_key(record) in existing:
            return
        with path.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(record) + "\n")
    except Exception as exc:
        print(f"⚠️  realized cache write failed: {type(exc).__name__}: {exc}")


def _append_trade_journal(settings: Settings, position: dict[str, object], reason: str) -> None:
    # Idempotency guard. Each closed position should produce ONE journal
    # entry, ever. Without this we observed 1500+ journal lines for ~8
    # unique trades because multiple write paths fire on the same close:
    #   - _force_close_resolved_positions (universal sweep, every tick)
    #   - _execute_sell_strategy (TP/SL/cohort)
    #   - _sync_live_positions → _notify_and_journal_sync_close
    #   - concurrent processes (two live bots, observed in production)
    # The flag is persisted in paper_state.json so a restart can't undo
    # it. Re-journaling is still possible by clearing position["journaled"]
    # explicitly (e.g. during a deliberate reset_ledger).
    if position.get("journaled"):
        return
    position["journaled"] = True
    path = settings.trade_journal_path
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
    except Exception:
        return
    signal = position.get("signal") if isinstance(position.get("signal"), dict) else {}
    metrics = signal.get("selection_metrics") if isinstance(signal, dict) else {}
    metrics = metrics if isinstance(metrics, dict) else {}
    exits = position.get("exits") if isinstance(position.get("exits"), list) else []
    realized_pnl = float(position.get("realized_pnl") or 0.0)
    entry_price = float(position.get("entry_price") or 0.0)
    initial_shares = float(position.get("initial_shares") or 0.0)
    cost_basis = round(entry_price * initial_shares, 4) if entry_price and initial_shares else 0.0
    pnl_pct = round(realized_pnl / cost_basis, 4) if cost_basis > 0 else None
    record = {
        "closed_at": position.get("closed_at") or utc_now().isoformat(),
        "opened_at": position.get("opened_at"),
        "market_id": position.get("market_id"),
        "question": position.get("question"),
        "outcome": position.get("outcome"),
        "token_id": position.get("token_id"),
        "event_slug": position.get("event_slug"),
        "category": signal.get("category") if isinstance(signal, dict) else None,
        "strategy": position.get("strategy"),
        "exit_reason": reason,
        "entry_price": entry_price,
        # record_live_exit stores the realized exit price in current_price;
        # without this field race exits journaled as "exit None" and the
        # Telegram report had to reconstruct the exit from the PnL.
        "exit_price": position.get("exit_price") or position.get("current_price"),
        "initial_shares": initial_shares,
        "cost_basis": cost_basis,
        "realized_pnl": realized_pnl,
        "pnl_pct": pnl_pct,
        "peak_pnl_pct": position.get("peak_pnl_pct"),
        "consensus": metrics.get("profitable_wallet_count"),
        "copied_usdc": metrics.get("copied_usdc"),
        "avg_copy_price": metrics.get("avg_copy_price"),
        "fresh_wallets": metrics.get("fresh_wallets"),
        "largest_wallet_share": metrics.get("largest_wallet_share"),
        "flow_balance_score": metrics.get("flow_balance_score"),
        "forecast_probability": metrics.get("forecast_probability"),
        "forecast_edge": metrics.get("forecast_edge"),
        "weather_city": metrics.get("weather_city"),
        "weather_target_date": metrics.get("weather_target_date"),
        "weather_region": metrics.get("weather_region"),
        "score": signal.get("score") if isinstance(signal, dict) else None,
        "wallets": signal.get("wallets") if isinstance(signal, dict) else None,
        "persistence_score": float(position.get("persistence_score") or 0.0),
        "exit_count": len(exits),
    }
    try:
        with path.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(record) + "\n")
    except Exception as exc:
        print(f"⚠️  trade journal write failed: {type(exc).__name__}: {exc}")
    _append_realized_cache(settings, record)


def _position_age_minutes(position: dict[str, object]) -> float:
    opened_at = parse_dt(str(position.get("opened_at") or ""))
    if opened_at is None:
        return float("inf")
    return max((utc_now() - opened_at).total_seconds() / 60.0, 0.0)


def _should_exit_before_expiry(candidate, current_pnl_pct: float, settings: Settings) -> bool:
    # Near-expiry flush removed across the bot. It was selling at
    # break-even just because the market was about to resolve, leaving
    # real upside on the table. Now always returns False; positions
    # exit only via TP / SL / resolved / cohort signals.
    return False


def _take_profit_tiers(settings: Settings) -> list[tuple[float, float]]:
    tiers: list[tuple[float, float]] = []
    for item in settings.smart_take_profit_tiers.split(","):
        if not item.strip() or ":" not in item:
            continue
        threshold, fraction = item.split(":", 1)
        try:
            tiers.append((float(threshold), float(fraction)))
        except ValueError:
            continue
    return sorted(tiers)


def _notify_and_journal_sync_close(settings: Settings, position: dict[str, object]) -> None:
    """Telegram + journal a sync-detected close.

    The bot's exit path normally handles BUY/SELL alerts; positions that
    disappear from the CLOB response (manually closed on the Polymarket
    UI, resolved markets, etc.) bypass that path. Without this hook, the
    user sees the position vanish from the bot with no record anywhere.

    Idempotent: marks the position with ``sync_closed_notified=True``
    after the first call and short-circuits on subsequent invocations
    so a CLOB blip can't trigger duplicate Telegram + journal entries.
    """
    if position.get("sync_closed_notified"):
        return
    position["sync_closed_notified"] = True
    try:
        stake = float(position.get("stake") or 0.0)
        realized = float(position.get("realized_pnl") or 0.0)
        pnl_pct = (realized / stake * 100.0) if stake > 0 else None
        held: int | None = None
        opened_at = position.get("opened_at")
        closed_at = position.get("closed_at")
        if opened_at and closed_at:
            try:
                opened_dt = datetime.fromisoformat(str(opened_at).replace("Z", "+00:00"))
                closed_dt = datetime.fromisoformat(str(closed_at).replace("Z", "+00:00"))
                held = int((closed_dt - opened_dt).total_seconds())
            except (TypeError, ValueError):
                pass
        notifications.notify_trade_sell(
            market_title=str(position.get("question") or ""),
            token_id=str(position.get("token_id") or ""),
            price=float(position.get("current_price") or 0.0),
            size_usd=stake,
            realized_pnl_usd=realized,
            realized_pnl_pct=pnl_pct,
            reason="sync_closed",
            outcome=str(position.get("outcome") or ""),
            held_seconds=held,
            market_url=str(position.get("url") or ""),
            strategy=str(position.get("strategy") or ""),
        )
    except Exception as exc:
        print(f"⚠️  sync_closed notify failed: {type(exc).__name__}: {exc}", flush=True)
    try:
        _append_trade_journal(settings, position, "sync_closed")
    except Exception as exc:
        print(f"⚠️  sync_closed journal failed: {type(exc).__name__}: {exc}", flush=True)


def _sync_live_positions(settings: Settings, portfolio: Portfolio) -> list[dict[str, object]]:
    if not settings.funder_address:
        return []
    report: list[dict[str, object]] = []
    try:
        live_positions = DataApiClient(settings.data_api_base_url).positions(user=settings.funder_address)
    except Exception as exc:
        return [{"action": "sync_skipped", "reason": f"{type(exc).__name__}: {exc}"}]

    def _ended(item: dict[str, object]) -> bool:
        """True if the market's endDate is comfortably in the past — used to
        confirm a near-zero value is a RESOLVED loss, not a mid-game gap."""
        raw = str(item.get("endDate") or item.get("eventEndDate") or "").strip()
        if not raw:
            return False
        raw = raw.replace("Z", "+00:00").replace(" ", "T")
        if raw.endswith("+00"):
            raw += ":00"
        try:
            d = datetime.fromisoformat(raw)
        except ValueError:
            return False
        if d.tzinfo is None:
            d = d.replace(tzinfo=dt.UTC)
        return d < utc_now()

    active_by_token: dict[str, dict[str, object]] = {}
    # v4 (user 2026-06-21): resolved positions the chain has settled but that
    # linger open in the ledger. A `redeemable` position is a RESOLVED WINNER
    # (claimable / auto-redeeming); a near-zero value PAST its endDate is a
    # RESOLVED LOSER settled to ~0. Both are booked at their TRUE on-chain
    # value below — promptly, instead of waiting on the expiry timers or (the
    # old bug) writing a loser off at its stale ~0.50 mid-price.
    resolved_by_token: dict[str, dict[str, object]] = {}
    for item in live_positions:
        token_id = str(item.get("asset") or "")
        if not token_id:
            continue
        size = _float(item.get("size"))
        if size <= 0:
            continue
        current_value = _float(item.get("currentValue"))
        redeemable = bool(item.get("redeemable"))
        if redeemable or (current_value < settings.live_position_min_value_usd and _ended(item)):
            resolved_by_token[token_id] = item
        elif current_value < settings.live_position_min_value_usd:
            continue  # low value but not confirmed resolved → treat as before
        else:
            active_by_token[token_id] = item

    local_by_token = {
        str(position.get("token_id")): position
        for position in portfolio.positions
        if position.get("live") and position.get("token_id")
    }

    # Book resolved positions FIRST (win = redeemable, loss = settled-to-~0),
    # at the actual on-chain value. Closed here, they are skipped by the
    # vanish-close and active-update passes below (which only touch open ones).
    for token_id, item in resolved_by_token.items():
        position = local_by_token.get(token_id)
        if position is None or position.get("status") != "open":
            continue
        if _position_age_minutes(position) < 5.0:
            report.append({"action": "skipped_resolve_too_young", "token_id": token_id})
            continue
        shares = float(position.get("shares") or 0.0)
        current_value = _float(item.get("currentValue"))
        redeemable = bool(item.get("redeemable"))
        exit_price = max(0.0, min(1.0, (current_value / shares) if shares > 0 else 0.0))
        cost_basis = float(position.get("stake") or 0.0)
        position["status"] = "closed"
        position["closed_at"] = utc_now().isoformat()
        position["sync_closed"] = True
        position["current_price"] = round(exit_price, 4)
        position["resolved_redeemable"] = redeemable
        position["realized_pnl"] = round(current_value - cost_basis, 2)
        portfolio.cash = round(float(portfolio.cash or 0.0) + current_value, 2)
        report.append({
            "action": "resolved_win" if redeemable else "resolved_loss",
            "token_id": token_id,
            "value": round(current_value, 2),
            "question": position.get("question"),
        })
        _notify_and_journal_sync_close(settings, position)

    for token_id, position in local_by_token.items():
        if position.get("status") == "open" and token_id not in active_by_token:
            # Data-api /positions lags the CLOB by 5-30s after a fill. Without
            # a min-age guard we'd sync-close any just-bought position on the
            # next 10s tick → phantom SELL alert, ledger flips closed, same
            # candidate gets bought again → infinite BUY/sync_closed loop
            # burning real cash on duplicate fills.
            if _position_age_minutes(position) < 5.0:
                report.append({
                    "action": "skipped_sync_close_too_young",
                    "token_id": token_id,
                    "age_minutes": round(_position_age_minutes(position), 2),
                })
                continue
            position["status"] = "closed"
            position["closed_at"] = utc_now().isoformat()
            position["sync_closed"] = True
            # No actual exit price available (the position is just gone from
            # the CLOB response). Approximate realized PnL from the last
            # known mark — best signal until a dedicated close-lookup exists.
            shares = float(position.get("shares") or 0.0)
            current_price = float(position.get("current_price") or 0.0)
            proceeds = round(shares * current_price, 2)
            cost_basis = float(position.get("stake") or 0.0)
            if not position.get("realized_pnl"):
                position["realized_pnl"] = round(proceeds - cost_basis, 2)
            portfolio.cash = round(float(portfolio.cash or 0.0) + proceeds, 2)
            report.append({"action": "closed_stale_local_position", "token_id": token_id})
            _notify_and_journal_sync_close(settings, position)

    for token_id, item in active_by_token.items():
        position = local_by_token.get(token_id)
        for pending in portfolio.pending_orders or []:
            if pending.get("status") == "live" and pending.get("token_id") == token_id:
                pending["status"] = "filled_by_live_sync"
                pending["filled_at"] = utc_now().isoformat()
        if position is None:
            position = _position_from_live_api(item)
            portfolio.positions.append(position)
            report.append({"action": "imported_live_position", "token_id": token_id, "question": position.get("question")})
        else:
            _update_position_from_live_api(position, item)
            report.append({"action": "updated_live_position", "token_id": token_id, "question": position.get("question")})
    return report


def _position_from_live_api(item: dict[str, object]) -> dict[str, object]:
    size = _float(item.get("size"))
    avg_price = _float(item.get("avgPrice"))
    current_price = _float(item.get("curPrice"), avg_price)
    stake = round(_float(item.get("initialValue"), size * avg_price), 2)
    end_date_raw = item.get("endDate") or item.get("eventEndDate") or item.get("endDateIso")
    return {
        "status": "open",
        "opened_at": utc_now().isoformat(),
        "market_id": str(item.get("conditionId") or item.get("eventId") or ""),
        "question": str(item.get("title") or ""),
        "slug": str(item.get("slug") or item.get("eventSlug") or ""),
        "event_slug": str(item.get("eventSlug") or ""),
        "url": f"https://polymarket.com/event/{item.get('eventSlug') or item.get('slug') or ''}",
        "outcome": str(item.get("outcome") or ""),
        "token_id": str(item.get("asset") or ""),
        "entry_price": avg_price,
        "current_price": current_price,
        "stake": stake,
        "shares": size,
        "initial_shares": _float(item.get("totalBought"), size),
        "unrealized_pnl": round(_float(item.get("currentValue"), size * current_price) - stake, 2),
        "realized_pnl": round(_float(item.get("realizedPnl")), 2),
        "live": True,
        "strategy": "live_sync",
        "synced_from_polymarket": True,
        "end_date": str(end_date_raw) if end_date_raw else None,
    }


def _update_position_from_live_api(position: dict[str, object], item: dict[str, object]) -> None:
    size = _float(item.get("size"))
    avg_price = _float(item.get("avgPrice"), _float(position.get("entry_price")))
    current_price = _float(item.get("curPrice"), avg_price)
    stake = round(_float(item.get("initialValue"), size * avg_price), 2)
    position["shares"] = size
    position["entry_price"] = avg_price
    position["current_price"] = current_price
    position["stake"] = stake
    position["initial_shares"] = max(_float(position.get("initial_shares")), _float(item.get("totalBought"), size), size)
    position["unrealized_pnl"] = round(_float(item.get("currentValue"), size * current_price) - stake, 2)
    position["realized_pnl"] = round(_float(item.get("realizedPnl"), _float(position.get("realized_pnl"))), 2)
    # Never resurrect a position we already sync-closed. CLOB sometimes
    # blips closed positions back into the active list transiently
    # (timing / min-value floor / dust), which would loop the
    # close→notify→reopen cycle and spam Telegram.
    if not position.get("sync_closed"):
        position["status"] = "open"
    position["synced_from_polymarket"] = True
    if item.get("eventSlug"):
        position["event_slug"] = str(item.get("eventSlug") or "")
    if item.get("slug"):
        position["slug"] = str(item.get("slug") or "")
    event_slug = str(position.get("event_slug") or item.get("eventSlug") or "")
    slug = str(position.get("slug") or item.get("slug") or "")
    if event_slug or slug:
        position["url"] = f"https://polymarket.com/event/{event_slug or slug}"


def _float(value, default: float = 0.0) -> float:
    try:
        return float(value)
    except (TypeError, ValueError):
        return default


def _is_funds_error(message: str) -> bool:
    lowered = message.lower()
    return any(
        marker in lowered
        for marker in (
            "insufficient",
            "not enough",
            "no live balance",
            "no cash available",
            "below polymarket",
            "below minimum",
        )
    )


def _is_unfilled_market_order_error(message: str) -> bool:
    lowered = message.lower()
    return any(
        marker in lowered
        for marker in (
            "fully filled or killed",
            "couldn't be fully filled",
            "could not be fully filled",
            # Thin/empty book: no executable depth to cover the minimum order.
            # Skip this opportunity (try the next) instead of aborting the whole
            # tick — common when copying into a market the wallets just moved.
            "book_too_thin",
        )
    )


def _all_time_realized_pnl(journal_path: Path) -> tuple[float, int, int, int]:
    """Sum realized PnL across every closed trade in the journal.

    Returns ``(realized_total, closed_count, wins, losses)``. Safe on
    missing/malformed files: returns zeros instead of raising.
    """
    total = 0.0
    closed = 0
    wins = 0
    losses = 0
    for rec in _read_realized_records(journal_path):
        closed += 1
        pnl = _record_pnl(rec)
        total += pnl
        if pnl > 0:
            wins += 1
        elif pnl < 0:
            losses += 1
    return total, closed, wins, losses


def _print_stdout_heartbeat(
    settings: Settings,
    *,
    strategy_name: str,
    summary: dict[str, object],
    trades_24h: int,
    wins_24h: int,
    losses_24h: int,
    realized_24h: float,
) -> None:
    """Multi-line portfolio snapshot to stdout.

    Triggered from ``strategy_loop`` at most every
    ``settings.stdout_heartbeat_minutes`` minutes. Independent of the
    Telegram heartbeat — both can be enabled at once.
    """
    equity = float(summary.get("equity", 0) or 0)
    cash = float(summary.get("cash", 0) or 0)
    invested = float(summary.get("invested", 0) or 0)
    unrealized = float(summary.get("unrealized_pnl", 0) or 0)
    positions = int(summary.get("open_positions", 0) or 0)
    # In live mode, fetch real equity from the Data API so the heartbeat
    # reflects the on-chain balance (not just the local ledger, which can
    # be stale when sync_closed positions are still live on-chain).
    live_equity: float | None = None
    live_invested: float | None = None
    if not settings.dry_run and settings.funder_address:
        try:
            from .smart_money import DataApiClient as _DAC
            _pos_value = 0.0
            _min_val = float(getattr(settings, "live_position_min_value_usd", 0.5) or 0.5)
            for _item in _DAC(settings.data_api_base_url).positions(user=settings.funder_address):
                try:
                    _sz = float(_item.get("size") or 0)
                    _cv = float(_item.get("currentValue") or 0)
                    if _sz > 0 and _cv >= _min_val:
                        _pos_value += _cv
                except (TypeError, ValueError):
                    pass
            live_invested = _pos_value
            live_equity = cash + _pos_value  # cash from local ledger (CLOB sync); pos from API
        except Exception:
            pass
    display_equity = live_equity if live_equity is not None else equity
    cash_pct = (cash / display_equity * 100.0) if display_equity > 0 else 0.0
    equity_note = ""
    if live_equity is not None and abs(live_equity - equity) > 0.50:
        equity_note = f"  ⚠️  ledger=${equity:.2f}"
    decided_24h = wins_24h + losses_24h
    win_rate = (wins_24h / decided_24h * 100.0) if decided_24h > 0 else 0.0
    realized_all, closed_all, wins_all, losses_all = _all_time_realized_pnl(
        settings.trade_journal_path
    )
    starting_equity = _starting_equity_for_stats(settings)
    net_since_start = display_equity - starting_equity
    decided_all = wins_all + losses_all
    win_rate_all = (wins_all / decided_all * 100.0) if decided_all > 0 else 0.0
    stamp = time.strftime("%H:%M:%S", time.localtime())
    mode = "DRY-RUN" if settings.dry_run else "LIVE"
    sep = "─" * 64
    profile_label = os.environ.get("POLYMARKET_PROFILE_LABEL", "")
    if profile_label and profile_label != strategy_name:
        label = f"{profile_label} ({strategy_name})"
    else:
        label = strategy_name
    print(sep, flush=True)
    print(f"📊 PORTFOLIO HEARTBEAT · {stamp} · {label} · {mode}", flush=True)
    display_invested = live_invested if live_invested is not None else invested
    print(
        f"   equity ${display_equity:.2f}{equity_note}  |  cash ${cash:.2f} ({cash_pct:.0f}%)  |  invested ${display_invested:.2f}",
        flush=True,
    )
    print(f"   open positions: {positions}  |  unrealized PnL: {unrealized:+.2f}", flush=True)
    print(
        f"   since start: realized {realized_all:+.2f} + unrealized {unrealized:+.2f} = "
        f"net {net_since_start:+.2f} ({closed_all} closed, {wins_all}W/{losses_all}L, "
        f"{win_rate_all:.0f}% win rate)",
        flush=True,
    )
    if trades_24h > 0:
        print(
            f"   last 24h: {trades_24h} closed  |  {wins_24h}W/{losses_24h}L "
            f"({win_rate:.0f}% win rate)  |  realized {realized_24h:+.2f}",
            flush=True,
        )
    else:
        print("   last 24h: no closed trades yet", flush=True)
    # LIVE only: compare to top 3 dry-run strategies (so user can see if
    # the live strategy is keeping up with its dry twin and the leaders).
    if not settings.dry_run:
        twin = profile_label or strategy_name
        dry_lines = _live_vs_dry_summary(twin)
        for line in dry_lines:
            print(line, flush=True)
    print(sep, flush=True)


def _live_vs_dry_summary(live_profile: str) -> list[str]:
    """Build a 1-3 line summary comparing live to the dry race top 3 +
    the live profile's dry twin. Read-only — touches data/dry_runs/*."""
    from pathlib import Path as _P
    dry_root = _P(__file__).resolve().parent.parent / "data" / "dry_runs"
    if not dry_root.exists():
        return []
    rows: list[tuple[str, float, float, int]] = []
    twin_row: tuple[str, float, float, int] | None = None
    for d in dry_root.iterdir():
        if not d.is_dir():
            continue
        s = d / "state.json"
        if not s.exists():
            continue
        try:
            st = json.loads(s.read_text())
        except Exception:
            continue
        cash = float(st.get("cash") or 0.0)
        ops = [p for p in st.get("positions", []) if p.get("status") == "open"]
        mtm = sum(
            float(p.get("current_price") or 0) * float(p.get("shares") or 0)
            for p in ops
        )
        eq = cash + mtm
        # Read starting cash from profile (fallback $20)
        starting = 20.0
        profile = _P(__file__).resolve().parent.parent / "configs" / "profiles" / f"{d.name}.toml"
        if profile.exists():
            try:
                import re as _re
                m = _re.search(r"^starting_cash\s*=\s*([\d.]+)", profile.read_text(), _re.M)
                if m:
                    starting = float(m.group(1))
            except Exception:
                pass
        pnl = eq - starting
        roi = (pnl / starting * 100.0) if starting > 0 else 0.0
        n_closed = 0
        j = d / "journal.jsonl"
        if j.exists():
            try:
                for line in j.read_text().splitlines():
                    if not line.strip():
                        continue
                    try:
                        ev = json.loads(line)
                    except Exception:
                        continue
                    if ev.get("event") == "position_closed" or ev.get("closed_at"):
                        n_closed += 1
            except Exception:
                pass
        rows.append((d.name, eq, roi, n_closed))
        if d.name == live_profile:
            twin_row = (d.name, eq, roi, n_closed)
    if not rows:
        return []
    rows.sort(key=lambda r: r[2], reverse=True)
    out: list[str] = ["   ─ live vs dry ─"]
    if twin_row:
        out.append(
            f"     dry twin: {twin_row[0]} {twin_row[2]:+.1f}% "
            f"(n={twin_row[3]})"
        )
    for r in rows[:3]:
        marker = "★" if r[0] == live_profile else " "
        out.append(
            f"     {marker} {r[0]:38s} {r[2]:+6.1f}% (n={r[3]})"
        )
    return out


def _sweep_sell_live(settings: Settings, position: dict, price: float, shares: float) -> float | None:
    """Attempt a real CLOB SELL for a sweep-closing live position.

    Only called when price is between the sweep threshold and 0.995 — markets
    at 0.995+ are effectively settled and shares auto-redeem on-chain; no sell
    is possible or necessary. Returns actual proceeds on success, None on
    failure (caller falls back to cached-price accounting).
    """
    token_id = str(position.get("token_id") or "")
    if not token_id or settings.dry_run or not settings.funder_address:
        return None
    try:
        import types as _types
        client = build_client(settings)
        # Clamp to actual on-chain share balance to avoid "balance is not enough"
        sell_shares = shares
        try:
            on_chain = client.live_share_balance(token_id)
            if on_chain is not None and 0 < on_chain < sell_shares:
                sell_shares = on_chain
        except Exception:
            pass
        if sell_shares <= 0:
            return None
        tick_size = float(position.get("tick_size") or 0.001)
        neg_risk = bool(position.get("neg_risk") or False)
        # Winner floor: the sweep only handles WIN-resolved positions; sell
        # at the live price but never below 0.97 (user 2026-06-14, was 0.99),
        # capped at 0.99.
        sell_price = round(min(max(price, 0.97), 0.99), 3)
        # Minimal stub — place_live_order only reads token_id, tick_size, neg_risk
        stub = _types.SimpleNamespace(token_id=token_id, tick_size=tick_size, neg_risk=neg_risk)
        order, response = client.place_live_order(
            candidate=stub, price=sell_price, size=round(sell_shares, 6), side="SELL"
        )
        resp_dict = response if isinstance(response, dict) else (
            response.__dict__ if hasattr(response, "__dict__") else {}
        )
        success = (
            resp_dict.get("success") is True
            or resp_dict.get("status") in ("matched", "delayed", "live")
            or bool(resp_dict.get("orderID") or resp_dict.get("orderId"))
        )
        if success:
            actual_taking = resp_dict.get("takingAmount")
            proceeds = float(actual_taking) if actual_taking is not None else round(sell_shares * sell_price, 2)
            print(
                f"💰 [sweep-sell] SELL {sell_shares} @ {sell_price} → ${proceeds:.2f}  "
                f"{str(position.get('question', ''))[:50]}",
                flush=True,
            )
            return proceeds
        print(f"   [sweep-sell] order not matched: {resp_dict}", flush=True)
    except Exception as exc:
        print(f"   [sweep-sell] failed: {type(exc).__name__}: {exc}", flush=True)
    return None


def _close_confirmed_resolved_losses(settings: Settings, strategy_name: str) -> list[dict]:
    """Record confirmed losses on positions whose price is near zero.

    For every open or sync_closed position with current_price < 0.08, query
    the Gamma API to verify the market is truly resolved (closed=true,
    active=false). Only then record the loss and send a Telegram alert.

    This prevents the sweep from firing on mid-game thin-book price spikes
    (e.g. Under 4.5 briefly showing 0.01 at 2-0). A confirmed resolved loss
    requires Polymarket itself to have marked the market closed.
    """
    from .gamma import GammaClient
    from .portfolio import Portfolio
    LOSS_PRICE_THRESHOLD = 0.08

    try:
        portfolio = Portfolio.load(settings.state_path, settings.paper_balance_usd)
    except Exception:
        return []

    candidates = [
        p for p in portfolio.positions
        if p.get("status") in ("open", "closed")
        and not p.get("confirmed_loss")
        and float(p.get("current_price") or 1.0) < LOSS_PRICE_THRESHOLD
        and p.get("token_id")
    ]
    if not candidates:
        return []

    gamma = GammaClient(settings.gamma_base_url)
    closed_records: list[dict] = []
    changed = False
    now = utc_now()

    for position in candidates:
        token_id = str(position.get("token_id") or "")
        try:
            resolved = gamma.is_market_resolved(token_id)
        except Exception:
            continue
        if not resolved:
            continue

        # Market is confirmed closed by Polymarket — record the real loss
        shares = float(position.get("shares") or 0.0)
        cur_f = float(position.get("current_price") or 0.0)
        cost_basis = float(position.get("stake") or position.get("cost_basis") or 0.0)
        proceeds = round(cur_f * shares, 4)
        realized_pnl = round(proceeds - cost_basis, 4)

        position["status"] = "closed"
        position["confirmed_loss"] = True
        position["closed_at"] = position.get("closed_at") or now.isoformat()
        position["exit_reason"] = "confirmed_resolved_loss"
        position["exit_price"] = cur_f
        position["realized_pnl"] = realized_pnl
        position["journaled"] = True
        changed = True

        rec = {
            "event": "position_closed",
            "closed_at": position["closed_at"],
            "opened_at": position.get("opened_at"),
            "question": position.get("question"),
            "outcome": position.get("outcome"),
            "token_id": token_id,
            "strategy": strategy_name,
            "exit_reason": "confirmed_resolved_loss",
            "entry_price": float(position.get("entry_price") or 0.0),
            "exit_price": cur_f,
            "shares": shares,
            "cost_basis": round(cost_basis, 4),
            "realized_pnl_usd": realized_pnl,
            "realized_pnl_pct": round(realized_pnl / cost_basis, 4) if cost_basis > 0 else 0.0,
        }
        closed_records.append(rec)
        print(
            f"💸 [confirmed-loss] {position.get('outcome')} @ {cur_f:.3f}  "
            f"pnl ${realized_pnl:+.2f}  {str(position.get('question',''))[:50]}",
            flush=True,
        )
        # Telegram alert
        try:
            from . import notifications
            notifications.notify_trade_sell(
                market_title=str(position.get("question") or ""),
                token_id=token_id,
                price=cur_f,
                size_usd=cost_basis,
                realized_pnl_usd=realized_pnl,
                realized_pnl_pct=(realized_pnl / cost_basis * 100) if cost_basis > 0 else 0.0,
                reason="confirmed_resolved_loss",
                held_seconds=None,
            )
        except Exception:
            pass

    if changed:
        try:
            portfolio.save(settings.state_path)
        except Exception as exc:
            print(f"[confirmed-loss] save failed: {exc}", flush=True)
        try:
            journal_path = Path(settings.trade_journal_path)
            journal_path.parent.mkdir(parents=True, exist_ok=True)
            with journal_path.open("a", encoding="utf-8") as fh:
                for rec in closed_records:
                    fh.write(json.dumps(rec) + "\n")
        except Exception as exc:
            print(f"[confirmed-loss] journal failed: {exc}", flush=True)

    return closed_records


def _force_close_resolved_positions(settings: Settings, strategy_name: str) -> list[dict]:
    """Universal auto-sell for WIN-resolved markets across ALL strategies.

    Every tick, iterate the local portfolio and close any position whose
    cached ``current_price`` is at or above the resolved-exit threshold
    (default 0.97). This handles markets that have dropped out of the Gamma
    scan after resolving — winners sit at 0.999 forever and the per-strategy
    exit loop never fires for them.

    LOSS SIDE IS INTENTIONALLY NOT SWEPT. Selling at 0.01–0.03 is:
      - Dangerous: thin order books and API manipulation can briefly push
        a live winning position to 0.01 (e.g. Under 4.5 at 2-0 mid-game).
        The sweep would crystallise a -98% loss on a position that will
        recover. Poland-Ukraine 2026-05-31: game was 2-0, sweep sold at 0.02
        and handed the position to an opportunist for nothing.
      - Unnecessary: losing positions naturally resolve to $0 on-chain.
        Polymarket settles them without any sell order required.
    Losing positions are held until natural on-chain resolution.
    """
    # The sweep must never realize a winner EARLIER than the per-strategy
    # resolved-exit would: use the strictest configured threshold. PR #29
    # raised race_resolved_exit_threshold to 0.99 but the sweep kept reading
    # smart_resolved_exit_threshold's 0.97 default and front-ran the race
    # exit (Spurs/Knicks O/U sold at 0.97 on 2026-06-10, 2¢ left on table).
    win_threshold = max(
        float(getattr(settings, "smart_resolved_exit_threshold", 0.97) or 0.97),
        float(getattr(settings, "race_resolved_exit_threshold", 0.0) or 0.0),
    )
    try:
        from .portfolio import Portfolio
    except Exception:
        return []
    try:
        portfolio = Portfolio.load(settings.state_path, settings.paper_balance_usd)
    except Exception:
        return []
    closed_records: list[dict] = []
    changed = False
    now = utc_now()
    for position in list(portfolio.positions):
        if position.get("status") != "open":
            continue
        if position.get("journaled"):
            # Some other code path (or a prior tick) already wrote this
            # close to the journal. Skip — duplicate sweep writes are
            # how we got 1500-line journals for 8 unique trades.
            continue
        cur = position.get("current_price")
        if cur is None:
            continue
        try:
            cur_f = float(cur)
        except (TypeError, ValueError):
            continue
        entry = float(position.get("entry_price") or 0.0)
        shares = float(position.get("shares") or 0.0)
        if entry <= 0 or shares <= 0:
            continue
        # Only sweep WIN side (price at or above resolution threshold).
        # Loss side (price near 0) is NEVER swept — see docstring above.
        # Dynamic take-profit (user 2026-06-15): require the price to clear
        # the entry by race_min_profit_margin (capped 0.99) so the sweep can't
        # close a high-entry favorite at break-even before the race exit would.
        effective_threshold = win_threshold
        margin = float(getattr(settings, "race_min_profit_margin", 0.0) or 0.0)
        if margin > 0:
            effective_threshold = min(0.99, max(win_threshold, entry + margin))
        if cur_f < effective_threshold:
            continue
        cost_basis = float(position.get("stake") or position.get("cost_basis") or (entry * shares))
        reason = "resolved_market_sweep_win"
        # For live positions not yet at final settlement value (< 0.995), try a
        # real CLOB SELL so the cash actually lands in the wallet. Markets at
        # ≥0.995 are effectively settled and shares will auto-redeem on-chain.
        live_sell_threshold = 0.995
        actual_proceeds: float | None = None
        if (
            position.get("live")
            and not position.get("sync_closed")
            and not settings.dry_run
            and cur_f < live_sell_threshold
        ):
            actual_proceeds = _sweep_sell_live(settings, position, cur_f, shares)
        proceeds = actual_proceeds if actual_proceeds is not None else cur_f * shares
        realized_pnl = proceeds - cost_basis
        position["status"] = "closed"
        position["closed_at"] = now.isoformat()
        position["realized_pnl"] = round(realized_pnl, 4)
        position["exit_reason"] = reason
        position["exit_price"] = cur_f
        position["journaled"] = True
        portfolio.cash = float(portfolio.cash or 0.0) + proceeds
        changed = True
        closed_records.append({
            "event": "position_closed",
            "closed_at": now.isoformat(),
            "opened_at": position.get("opened_at"),
            "market_id": position.get("market_id"),
            "question": position.get("question"),
            "outcome": position.get("outcome"),
            "token_id": position.get("token_id"),
            "strategy": strategy_name,
            "exit_reason": reason,
            "entry_price": entry,
            "exit_price": cur_f,
            "shares": shares,
            "cost_basis": round(cost_basis, 4),
            "realized_pnl_usd": round(realized_pnl, 4),
            "realized_pnl_pct": round(realized_pnl / cost_basis, 4) if cost_basis > 0 else 0.0,
        })
    if changed:
        try:
            portfolio.save(settings.state_path)
        except Exception as exc:
            print(f"[sweep] failed to save portfolio: {exc}", flush=True)
        # Append to journal
        try:
            journal_path = Path(settings.trade_journal_path)
            journal_path.parent.mkdir(parents=True, exist_ok=True)
            with journal_path.open("a", encoding="utf-8") as fh:
                for rec in closed_records:
                    fh.write(json.dumps(rec) + "\n")
        except Exception as exc:
            print(f"[sweep] failed to append journal: {exc}", flush=True)
        for rec in closed_records:
            emoji = "💰" if "win" in rec.get("exit_reason", "") else "💸"
            sign = "+" if rec["realized_pnl_usd"] >= 0 else ""
            print(
                f"{emoji} sweep-close {rec['outcome']} @ {rec['exit_price']:.3f}  "
                f"pnl {sign}${rec['realized_pnl_usd']:.2f} ({rec['realized_pnl_pct']*100:+.1f}%)  "
                f"{(rec['question'] or '')[:50]}",
                flush=True,
            )
            # Telegram notification — same path as normal SELL so wins reach the channel.
            try:
                opened_iso = rec.get("opened_at") or ""
                held_secs: int | None = None
                if opened_iso:
                    from datetime import datetime
                    try:
                        opened_dt = datetime.fromisoformat(opened_iso.replace("Z", "+00:00"))
                        held_secs = int((utc_now() - opened_dt).total_seconds())
                    except Exception:
                        pass
                from . import notifications
                notifications.notify_trade_sell(
                    market_title=str(rec.get("question") or ""),
                    token_id=str(rec.get("token_id") or ""),
                    price=float(rec.get("exit_price") or 0.0),
                    size_usd=float(rec.get("cost_basis") or 0.0),
                    realized_pnl_usd=float(rec.get("realized_pnl_usd") or 0.0),
                    realized_pnl_pct=(float(rec.get("realized_pnl_pct") or 0.0) * 100),
                    reason=str(rec.get("exit_reason") or "resolved_sweep"),
                    outcome=str(rec.get("outcome") or ""),
                    held_seconds=held_secs,
                    strategy=str(rec.get("strategy") or strategy_name),
                )
            except Exception as _exc:
                print(f"[sweep] telegram notify failed: {_exc}", flush=True)
    return closed_records


def _maybe_reload_active_profile(
    settings: Settings, last_mtime: float
) -> tuple[Settings | None, float]:
    """Hot-swap the live profile when data/live_active_profile.json changes.

    Returns (new_settings, new_mtime) if a swap happened, else (None, last_mtime).
    Skipped in dry-run mode — only live bots hot-swap.

    File format::
        {"profile": "grinder_b", "reason": "...", "switched_at": "2026-..."}

    Only synchronized production weather profiles are accepted. A profile name
    resolves to ``configs/profiles/<name>.toml``. Reload uses
    ``apply_profile_to_env(override=True)`` so the new TOML values overwrite
    the previous ones, then rebuilds Settings from env. Tick logic picks up
    the new settings on the next iteration.
    """
    # Live-only: skipped in dry_run AND when live trading isn't enabled. This
    # also guards tests (which build Settings(live_trading_enabled=False) and
    # would otherwise loop forever when this helper rebuilds Settings from env
    # and loses test-injected auto_max_ticks).
    if settings.dry_run or not settings.live_trading_enabled:
        return None, last_mtime
    active_path = Path("data/live_active_profile.json")
    if not active_path.is_file():
        return None, last_mtime
    mtime = active_path.stat().st_mtime
    if mtime <= last_mtime:
        return None, last_mtime
    try:
        payload = json.loads(active_path.read_text(encoding="utf-8"))
    except Exception as exc:
        print(f"[profile-swap] invalid JSON in {active_path}: {exc}", flush=True)
        return None, mtime
    profile_name = str(payload.get("profile") or "").strip()
    if not profile_name:
        return None, mtime
    if profile_name not in LIVE_WEATHER_PROFILES:
        allowed = ", ".join(sorted(LIVE_WEATHER_PROFILES))
        print(
            f"[profile-swap] rejected non-production profile {profile_name!r}; "
            f"live profiles: {allowed}",
            flush=True,
        )
        return None, mtime
    current = os.environ.get("POLYMARKET_PROFILE_LABEL", "")
    if profile_name == current:
        return None, mtime  # no actual change
    profile_path = Path("configs/profiles") / f"{profile_name}.toml"
    if not profile_path.is_file():
        print(f"[profile-swap] profile not found: {profile_path}", flush=True)
        return None, mtime
    print(
        f"\n🔄 PROFILE SWAP: {current or '(unknown)'} → {profile_name} "
        f"(reason: {payload.get('reason', 'n/a')})\n",
        flush=True,
    )
    try:
        profile = load_profile(profile_path)
        apply_profile_to_env(profile, override=True)
        os.environ["POLYMARKET_PROFILE_LABEL"] = profile_name
        # Rebuild Settings from the now-updated env. Preserve the dry_run flag
        # (always false here) and live-trading toggle from the existing settings.
        from dataclasses import replace as _replace

        new_settings = Settings()
        # Force live-trading + dry_run consistency with the previous Settings:
        # the swap is config-only, not a mode change.
        new_settings = _replace(
            new_settings,
            dry_run=settings.dry_run,
            live_trading_enabled=settings.live_trading_enabled,
            funder_address=settings.funder_address,
            private_key=settings.private_key,
            api_key=settings.api_key,
            api_secret=settings.api_secret,
            api_passphrase=settings.api_passphrase,
            state_path=settings.state_path,
            trade_journal_path=settings.trade_journal_path,
        )
        return new_settings, mtime
    except Exception as exc:
        print(f"[profile-swap] reload failed: {type(exc).__name__}: {exc}", flush=True)
        return None, mtime


def strategy_loop(settings: Settings, strategy_name: str, tick_fn) -> None:
    last_heartbeat_ts: float = 0.0
    tick = 0
    # Per-tick watchdog timeout. If a tick takes longer than this, SIGALRM
    # raises TickTimeoutError, the except branch logs it, and the outer
    # loop continues to the next tick. Without this, any network call
    # that ignores its own timeout (or blocks on a slow read after the
    # initial response) could hang the entire bot forever — observed
    # in production where the live bot's state file went unwritten for
    # 4+ hours while the bot's PID was alive but stuck. The watchdog
    # makes the bot self-healing against deadlocks of any source.
    import signal as _signal

    class TickTimeoutError(Exception):
        pass

    tick_timeout_seconds = int(os.environ.get("POLYMARKET_TICK_TIMEOUT_SECONDS", "120"))

    def _handle_tick_alarm(signum, frame):  # noqa: ARG001
        raise TickTimeoutError(
            f"tick exceeded {tick_timeout_seconds}s watchdog — likely a stuck network call"
        )

    # SIGALRM is Unix-only; on Windows the watchdog is a no-op. We trade
    # zero hang-protection on Windows for one extra import. Acceptable.
    watchdog_available = hasattr(_signal, "SIGALRM")
    if watchdog_available:
        _signal.signal(_signal.SIGALRM, _handle_tick_alarm)

    # Startup sweep: resolve any positions that were stuck at ≥0.97 from a
    # previous run (e.g. bot was off when the market resolved). Runs ONCE
    # before the first tick so the ledger is clean from the start.
    try:
        startup_closed = _force_close_resolved_positions(settings, strategy_name)
        if startup_closed:
            print(
                f"[startup] resolved {len(startup_closed)} stuck position(s) "
                f"at ≥{settings.smart_resolved_exit_threshold:.2f}",
                flush=True,
            )
    except Exception as _startup_exc:
        print(f"[startup] sweep failed: {_startup_exc}", flush=True)

    last_active_profile_mtime: float = 0.0
    while settings.auto_max_ticks <= 0 or tick < settings.auto_max_ticks:
        tick += 1
        started_at = utc_now()
        # Dynamic profile hot-swap. Read data/live_active_profile.json each
        # tick; if mtime changed, reload the profile in-process so the user
        # doesn't have to restart the bot. Written by scripts/live_promoter.py
        # when the dry race surfaces a winner. Hard-gated by the promoter
        # (≥10 closed + ROI > +5% + 1h cooldown). Live-only: skipped in dry_run.
        try:
            new_settings, new_mtime = _maybe_reload_active_profile(
                settings, last_active_profile_mtime
            )
            if new_settings is not None:
                settings = new_settings
                last_active_profile_mtime = new_mtime
        except Exception as exc:
            print(f"[profile-swap] failed: {type(exc).__name__}: {exc}", flush=True)
        # Universal sweep BEFORE the tick: closes positions at cached
        # price ≥ 0.97 (e.g. resolved markets no longer in Gamma scans).
        # Runs for every strategy mode — smart_money, race, edge, news.
        try:
            _force_close_resolved_positions(settings, strategy_name)
        except Exception as exc:
            print(f"[sweep] failed: {type(exc).__name__}: {exc}", flush=True)
        # Confirmed-loss checker: every 5 ticks, verify near-zero positions
        # against Gamma API. Only records a loss when Polymarket has officially
        # closed the market — prevents false fires on mid-game price spikes.
        if tick % 5 == 0:
            try:
                _close_confirmed_resolved_losses(settings, strategy_name)
            except Exception as exc:
                print(f"[confirmed-loss] failed: {type(exc).__name__}: {exc}", flush=True)
        error: dict[str, str] | None = None
        tick_result: dict[str, object] = {}
        try:
            if watchdog_available:
                _signal.alarm(tick_timeout_seconds)
            tick_result = tick_fn(settings)
        except TickTimeoutError as exc:
            print(
                f"⏱️  tick watchdog fired: {exc}. Skipping tick {tick}, "
                f"continuing loop.",
                flush=True,
            )
            error = {"type": "TickTimeoutError", "message": str(exc)}
            try:
                notifications.notify_error(
                    "tick_timeout",
                    str(exc)[:500],
                    dedupe_key="tick_timeout",
                )
            except Exception:
                pass
        except Exception as exc:
            error = {"type": type(exc).__name__, "message": str(exc)}
            try:
                notifications.notify_error(
                    "tick_failed",
                    str(exc)[:500],
                    dedupe_key="tick_failed",
                )
            except Exception:
                pass
        finally:
            # Always cancel the alarm so it doesn't fire during the
            # post-tick bookkeeping / sleep below.
            if watchdog_available:
                _signal.alarm(0)

        finished_at = utc_now()
        result: dict[str, object] = {
            "tick": tick,
            "strategy": strategy_name,
            "started_at": started_at.isoformat(),
        }
        if error is None:
            result["result"] = tick_result
        else:
            result["error"] = error

        if settings.dry_run and error is None:
            try:
                _append_dry_run_equity_point(settings)
            except Exception as exc:
                print(f"   equity-tracker append failed: {type(exc).__name__}: {exc}")

        try:
            tick_state.write_tick(
                settings,
                _build_tick_record(
                    tick_id=tick,
                    started_at=started_at,
                    finished_at=finished_at,
                    settings=settings,
                    tick_result=tick_result,
                    error=error,
                ),
            )
        except Exception:
            pass

        if settings.quiet:
            from . import _ui
            print(_ui.format_tick_footer(result, settings), flush=True)
        else:
            print(json.dumps(result, indent=2), flush=True)

        # Hooks post-tick best-effort: drawdown, equity floor, résumé quotidien.
        try:
            tick_payload = result.get("result")
            summary_snap = (
                tick_payload.get("summary")
                if isinstance(tick_payload, dict)
                else None
            )
            if not isinstance(summary_snap, dict):
                summary_snap = {}
            equity_val = float(summary_snap.get("equity", 0) or 0)
            cash_val = float(summary_snap.get("cash", 0) or 0)
            unrealized_val = float(summary_snap.get("unrealized_pnl", 0) or 0)
            open_positions_count = int(summary_snap.get("open_positions", 0) or 0)
            # Skip threshold alerts when the tick errored — summary_snap
            # is {} in that case and equity_val=$0 would falsely trigger
            # the equity_floor "🚨 Floor" alert.
            if error is None:
                notifications.notify_threshold("drawdown", {"equity_usd": equity_val})
                notifications.notify_threshold(
                    "equity_floor",
                    {
                        "equity_usd": equity_val,
                        "open_positions": open_positions_count,
                        "cash_usd": cash_val,
                    },
                )
            trades_24h, wins_24h, losses_24h, top_w, top_l, realized_24h = (
                _journal_stats_last_24h(settings.trade_journal_path)
            )
            realized_all, closed_all, wins_all, losses_all = _all_time_realized_pnl(
                settings.trade_journal_path
            )
            starting_equity = _starting_equity_for_stats(settings)
            # Show equity-vs-start so deposits don't inflate losses.
            # Cumulative realized stays in top_loser / journal; this
            # figure answers "am I up or down from when I started?"
            all_time_total = equity_val - starting_equity
            all_time_return_pct = (
                all_time_total / starting_equity * 100.0
                if starting_equity > 0
                else 0.0
            )
            notifications.notify_heartbeat(
                {
                    "equity_usd": equity_val,
                    "cash_usd": cash_val,
                    "unrealized_pnl_usd": unrealized_val,
                    "open_positions": open_positions_count,
                    "trades_24h": trades_24h,
                    "wins_24h": wins_24h,
                    "losses_24h": losses_24h,
                    "realized_pnl_24h_usd": realized_24h,
                    "top_winner": top_w,
                    "top_loser": top_l,
                    "all_time_pnl_usd": all_time_total,
                    "all_time_return_pct": all_time_return_pct,
                    "all_time_wins": wins_all,
                    "all_time_losses": losses_all,
                    "all_time_closed": closed_all,
                }
            )
            # Daily summary now handled by scripts/dry_analyst.py
            # sidecar (cross-strategy view), removed from per-bot loop.
            if settings.stdout_heartbeat_minutes > 0:
                now_ts = time.time()
                if now_ts - last_heartbeat_ts >= settings.stdout_heartbeat_minutes * 60:
                    _print_stdout_heartbeat(
                        settings,
                        strategy_name=strategy_name,
                        summary=summary_snap,
                        trades_24h=trades_24h,
                        wins_24h=wins_24h,
                        losses_24h=losses_24h,
                        realized_24h=realized_24h,
                    )
                    last_heartbeat_ts = now_ts
        except Exception as exc:
            print(f"[notif] post-tick hook failed: {exc}", file=sys.stderr, flush=True)

        if settings.auto_max_ticks > 0 and tick >= settings.auto_max_ticks:
            break
        time.sleep(settings.auto_interval_seconds)


def _build_tick_record(
    *,
    tick_id: int,
    started_at: datetime,
    finished_at: datetime,
    settings: Settings,
    tick_result: dict[str, object],
    error: dict[str, str] | None,
) -> dict[str, object]:
    """Re-shape a tick_fn return into the tick_state record format."""
    duration_s = round((finished_at - started_at).total_seconds(), 2)
    next_tick_at = (
        finished_at.timestamp() + max(0, settings.auto_interval_seconds)
    )
    record: dict[str, object] = {
        "tick_id": tick_id,
        "started_at": started_at.isoformat(),
        "finished_at": finished_at.isoformat(),
        "duration_s": duration_s,
        "mode": "dry_run" if settings.dry_run else "live",
        "scan_counts": dict(tick_result.get("scan_counts") or {}),
        "actions": _extract_tick_actions(tick_result),
        "tuner_changes": dict(tick_result.get("auto_tune_info") or {}),
        "next_tick_at": datetime.fromtimestamp(
            next_tick_at, tz=dt.UTC
        ).isoformat(),
    }
    if error is not None:
        record["error"] = error
    return record


def _extract_tick_actions(tick_result: dict[str, object]) -> list[dict[str, object]]:
    actions: list[dict[str, object]] = []
    primary = tick_result.get("trade")
    if isinstance(primary, dict):
        signal = primary.get("signal") if isinstance(primary.get("signal"), dict) else {}
        question = signal.get("question") if signal else None
        if question:
            actions.append({
                "type": "buy",
                "market": question,
                "amount_usd": signal.get("stake_usd"),
                "strategy": primary.get("strategy"),
                "reason": signal.get("selection_reason") or "smart_money_signal",
            })
    btc = tick_result.get("btc_edge")
    if isinstance(btc, dict):
        btc_trade = btc.get("trade")
        if isinstance(btc_trade, dict):
            signal = btc_trade.get("signal") if isinstance(btc_trade.get("signal"), dict) else {}
            question = signal.get("question")
            if question:
                actions.append({
                    "type": "buy",
                    "market": question,
                    "amount_usd": signal.get("stake_usd"),
                    "strategy": "btc_edge",
                    "reason": signal.get("selection_reason") or "btc_edge_signal",
                })
    for noise in tick_result.get("noise_trades") or []:
        if isinstance(noise, dict):
            noise_signal = noise.get("signal") if isinstance(noise.get("signal"), dict) else {}
            question = noise_signal.get("question") or noise.get("question")
            if question:
                actions.append({
                    "type": "buy",
                    "market": question,
                    "amount_usd": noise_signal.get("stake_usd"),
                    "strategy": "noise_fallback",
                    "reason": "noise_fallback",
                })
    for exit_record in tick_result.get("exits") or []:
        if isinstance(exit_record, dict) and exit_record.get("action") == "sell":
            actions.append({
                "type": "sell",
                "market": exit_record.get("question") or exit_record.get("market_id"),
                "reason": exit_record.get("reason"),
            })
    for rejected in tick_result.get("rejected_signals") or []:
        if isinstance(rejected, dict):
            actions.append({
                "type": "skip",
                "market": rejected.get("question") or rejected.get("market_id"),
                "reason": rejected.get("reason") or rejected.get("selection_reason"),
            })
    return actions


def smart_money_loop(settings: Settings) -> None:
    strategy_loop(settings, "smart_money", smart_money_once)


def _mask(value: str | None, keep: int = 4) -> str:
    if not value:
        return "(missing)"
    if len(value) <= keep * 2:
        return "***"
    return f"{value[:keep]}...{value[-keep:]}"


def run_doctor(settings: Settings) -> dict[str, object]:
    """Read-only health check: validates .env, auth, endpoints, local state.

    Posts no orders. Safe to run with or without live trading enabled.
    """
    from pathlib import Path

    from eth_account import Account

    from . import _ui

    print(_ui.bold("=== .env ==="))
    pk = settings.private_key or ""
    pk_ok = len(pk) == 66 and pk.startswith("0x")
    pk_marker = _ui.ok() if pk_ok else _ui.ko()
    pk_detail = "(0x + 64 hex)" if pk_ok else "(expected 66 chars: 0x + 64 hex)"
    print(f"  {pk_marker} PRIVATE_KEY    len={len(pk)} {_ui.dim(pk_detail)}")

    fa = settings.funder_address or ""
    fa_ok = len(fa) == 42 and fa.startswith("0x")
    fa_marker = _ui.ok() if fa_ok else _ui.ko()
    fa_detail = fa if fa_ok else "(invalid)"
    print(f"  {fa_marker} FUNDER_ADDRESS len={len(fa)} value={_ui.dim(fa_detail)}")

    api_complete = bool(settings.api_key and settings.api_secret and settings.api_passphrase)
    for name in ("api_key", "api_secret", "api_passphrase"):
        val = getattr(settings, name)
        marker = _ui.ok() if val else _ui.ko()
        print(f"  {marker} {name.upper():15} {_ui.dim(_mask(val))}")

    sig_label = {0: "EOA", 1: "Magic.link proxy", 2: "Gnosis Safe"}.get(settings.signature_type, "?")
    print(f"  {_ui.dim('·')} SIGNATURE_TYPE {settings.signature_type} ({sig_label})")
    if settings.live_trading_enabled:
        print(f"  {_ui.warn()} LIVE_TRADING   {_ui.bold(_ui.red('ENABLED'))} — bot will place real orders if auto-loop runs")
    else:
        print(f"  {_ui.ok()} LIVE_TRADING   {_ui.dim('disabled (safe — no orders will be placed)')}")
    if settings.dry_run:
        print(f"  {_ui.ok()} DRY_RUN        {_ui.bold(_ui.yellow('ENABLED'))} — simulated orders only, ledger at {settings.state_path}")
    print()

    print(_ui.bold("=== Auth & balance ==="))
    if pk_ok:
        try:
            eoa = Account.from_key(pk).address
            print(f"  {_ui.ok()} EOA derived    {eoa}")
        except Exception as exc:
            print(f"  {_ui.ko()} EOA derived    {type(exc).__name__}: {exc}")
    else:
        print(f"  {_ui.skip()} EOA derived    {_ui.dim('skipped (invalid private key)')}")
    print(f"  {_ui.dim('·')} Funder         {fa or _ui.dim('(missing)')}")

    balance: float | None = None
    if pk_ok and fa_ok and api_complete:
        try:
            client = build_client(settings)
            balance = client.live_available_balance()
            print(f"  {_ui.ok()} USDC balance   ${balance:.4f}")
        except Exception as exc:
            print(f"  {_ui.ko()} USDC balance   {type(exc).__name__}: {str(exc)[:120]}")
    else:
        print(f"  {_ui.skip()} USDC balance   {_ui.dim('skipped (credentials incomplete — run bootstrap-creds)')}")
    print()

    print(_ui.bold("=== Endpoints ==="))
    endpoint_results: dict[str, str] = {}
    for label, fn in [
        ("Gamma   (markets)   ", lambda: GammaClient(settings.gamma_base_url).get_markets(limit=1)),
        ("DataAPI (leaderboard)", lambda: DataApiClient(settings.data_api_base_url).leaderboard(
            category=(settings.smart_categories.split(",")[0].strip() if settings.smart_categories else "OVERALL"),
            time_period=settings.smart_time_period,
            limit=1,
        )),
    ]:
        t0 = time.time()
        try:
            fn()
            elapsed_ms = (time.time() - t0) * 1000
            print(f"  {_ui.ok()} {label} {_ui.dim(f'{elapsed_ms:.0f}ms')}")
            endpoint_results[label.strip()] = "ok"
        except Exception as exc:
            print(f"  {_ui.ko()} {label} {type(exc).__name__}: {str(exc)[:80]}")
            endpoint_results[label.strip()] = "error"
    print()

    print(_ui.bold("=== Local state ==="))
    for path_attr, label in [
        ("state_path", "paper_state.json       "),
        ("trade_journal_path", "trade_journal.jsonl    "),
        ("strategy_overrides_path", "strategy_overrides.json"),
    ]:
        p = Path(getattr(settings, path_attr))
        if p.exists():
            print(f"  {_ui.ok()} {label} {_ui.dim(f'exists ({p.stat().st_size} bytes) at {p}')}")
        else:
            print(f"  {_ui.skip()} {label} {_ui.dim(f'not yet created at {p}')}")
    print()

    setup_ok = pk_ok and fa_ok and api_complete and all(v == "ok" for v in endpoint_results.values())
    if not setup_ok:
        print(f"{_ui.bold('Verdict:')} {_ui.ko()} Setup incomplete — fix the items marked above.")
    elif settings.dry_run:
        print(f"{_ui.bold('Verdict:')} {_ui.ok()} {_ui.green('READY for DRY-RUN.')} auto-loop will simulate orders without spending any cash.")
    elif settings.live_trading_enabled:
        print(f"{_ui.bold('Verdict:')} {_ui.warn()} {_ui.yellow('READY for LIVE trading.')} Bot WILL place real orders if auto-loop runs.")
    else:
        print(f"{_ui.bold('Verdict:')} {_ui.ok()} {_ui.green('READY for read-only / dashboard.')} Set POLYMARKET_ENABLE_LIVE_TRADING=1 to enable live trading (or POLYMARKET_DRY_RUN=1 to simulate).")

    return {
        "private_key_ok": pk_ok,
        "funder_ok": fa_ok,
        "api_credentials_complete": api_complete,
        "live_trading_enabled": settings.live_trading_enabled,
        "dry_run": settings.dry_run,
        "balance_usd": balance,
        "endpoints": endpoint_results,
        "setup_ok": setup_ok,
    }


app = typer.Typer(
    name="pmbot",
    no_args_is_help=True,
    add_completion=False,
    help="Deterministic Polymarket weather trading engine.",
)
app.add_typer(dry_run_app, name="dry-run")


@app.command("list")
def cmd_list_all(
    all_: bool = typer.Option(
        False,
        "--all",
        "-a",
        help="Inclure les runs sans activité (jamais lancés ou reset non relancés).",
    ),
) -> None:
    """Lister le ledger live + tous les runs dry-run.

    Alias top-level de ``pmbot dry-run list`` — ce dernier reste valable
    pour rétro-compatibilité. La sortie inclut une ligne ``(live)`` quand
    ``data/paper_state.json`` existe, suivie des runs nommés.
    """
    from .dry_run_cli import cmd_list as _cmd_list

    _cmd_list(all_=all_)


def _version_callback(value: bool) -> None:
    if value:
        from . import __version__

        typer.echo(f"pmbot {__version__}")
        raise typer.Exit()


@app.callback()
def _root(
    version: bool = typer.Option(
        False,
        "--version",
        "-V",
        callback=_version_callback,
        is_eager=True,
        help="Show the pmbot version and exit.",
    ),
) -> None:
    """Deterministic Polymarket weather trading engine."""


@app.command("auto-loop")
def cli_auto_loop(
    dry_run: bool = typer.Option(
        False, "--dry-run", help="Mode simulation: aucun ordre envoyé à Polymarket."
    ),
    live: bool = typer.Option(
        False, "--live", help="Mode trading réel. Demande confirmation interactive."
    ),
    profile: str = typer.Option(
        "baseline",
        "--profile",
        help="Nom du profil TOML dans configs/profiles/ (sans extension).",
    ),
    yes: bool = typer.Option(
        False, "--yes", help="Skip le prompt de confirmation live."
    ),
    run: str = typer.Option(
        "default",
        "--run",
        help="Nom du dossier de simulation dans data/dry_runs/. Dry-run only.",
    ),
    no_persistence: bool = typer.Option(
        False,
        "--no-persistence",
        help="Désactive le filtre de persistance d'edge (pour A/B test).",
    ),
) -> None:
    """Run the strategy loop in --dry-run or --live mode.

    The strategy is selected by ``[run].mode`` in the profile:
    ``smart_money`` (default) or ``mirror`` (copy-trade a single wallet
    configured in the ``[mirror]`` section).
    """

    if no_persistence:
        os.environ["POLYMARKET_PERSISTENCE_ENABLED"] = "false"

    # 1) Validate mode flags.
    if dry_run and live:
        typer.echo("--dry-run and --live are mutually exclusive.", err=True)
        raise typer.Exit(code=2)
    if not dry_run and not live:
        typer.echo(
            "Specify --dry-run or --live (modes are mutually exclusive and required).",
            err=True,
        )
        raise typer.Exit(code=2)
    if live and run != "default":
        typer.echo("--run is dry-run only.", err=True)
        raise typer.Exit(code=2)

    # 2) Warn on legacy env vars (no longer used to drive mode).
    if os.getenv("POLYMARKET_DRY_RUN") or os.getenv("POLYMARKET_ENABLE_LIVE_TRADING"):
        typer.echo(
            "⚠ POLYMARKET_DRY_RUN / POLYMARKET_ENABLE_LIVE_TRADING are no longer used. "
            "Pass --dry-run or --live instead.",
            err=True,
        )

    # 3) Load profile, apply to env (env vars already set take precedence).
    repo_root = Path(__file__).resolve().parent.parent
    profile_path = repo_root / "configs" / "profiles" / f"{profile}.toml"
    try:
        loaded = load_profile(profile_path)
    except ProfileValidationError as exc:
        typer.echo(f"profile error: {exc}", err=True)
        raise typer.Exit(code=2) from exc
    if live and profile not in LIVE_WEATHER_PROFILES:
        allowed = ", ".join(sorted(LIVE_WEATHER_PROFILES))
        typer.echo(
            f"Profile {profile!r} is research-only and cannot run live. "
            f"Maintained live profiles: {allowed}.",
            err=True,
        )
        raise typer.Exit(code=2)
    apply_profile_to_env(loaded)

    # 4) Dry-run: provision the named run directory and inject paths into env
    #    BEFORE Settings() reads them (so every component points to the run dir).
    paths: DryRunPaths | None = None
    if dry_run:
        try:
            paths = ensure_run_directory(
                repo_root / "data",
                run,
                starting_cash=loaded.starting_cash,
                profile_source=profile_path.name,
            )
        except ValueError as exc:
            typer.echo(f"invalid --run name: {exc}", err=True)
            raise typer.Exit(code=2) from exc
        os.environ["POLYMARKET_STATE_PATH"] = str(paths.state)
        os.environ["POLYMARKET_TRADE_JOURNAL_PATH"] = str(paths.journal)
        os.environ["POLYMARKET_STRATEGY_OVERRIDES_PATH"] = str(paths.overrides)
        os.environ["POLYMARKET_TICK_STATE_PATH"] = str(paths.tick_state)
        os.environ["POLYMARKET_TICK_HISTORY_PATH"] = str(paths.tick_history)
        os.environ["POLYMARKET_DRY_RUN"] = "1"
        os.environ["POLYMARKET_RUN_NAME"] = run
    else:
        os.environ.pop("POLYMARKET_DRY_RUN", None)
        os.environ["POLYMARKET_RUN_NAME"] = "live"

    # Expose profile stem so heartbeat/telemetry can show the source
    # profile (e.g. "kzerlepgm_baseline") rather than the generic engine
    # label ("smart_money"). Falls back gracefully if unset.
    os.environ["POLYMARKET_PROFILE_LABEL"] = profile_path.stem

    settings = Settings()
    notifications.set_dry_run(settings.dry_run)

    # 5) Snapshot effective config.
    if dry_run and paths is not None:
        snapshot_target = paths.config_snapshot
    else:
        snapshot_target = settings.state_path.parent / "live_config_snapshot.toml"
    write_snapshot_toml(snapshot_target, source_label=profile_path.name)

    # 6) Live: confirmation gate.
    if live:
        recap = build_live_recap(settings, profile_label=profile_path.name)
        approved = prompt_live_confirmation(recap_text=recap, skip=yes)
        if not approved:
            typer.echo("Live launch aborted.", err=True)
            raise typer.Exit(code=1)
        typer.echo(f"LIVE — profile={profile_path.name} ledger={settings.state_path}", err=True)
    else:
        typer.echo(
            f"[DRY-RUN] run={run} profile={profile_path.name} "
            f"ledger={settings.state_path} starting_cash=${loaded.starting_cash:g}",
            err=True,
        )

    mode = (settings.run_mode or "smart_money").lower()
    if mode == "mirror":
        from . import mirror as mirror_module

        if not settings.mirror_target:
            typer.echo(
                "mirror mode requires [mirror].target in the profile (or POLYMARKET_MIRROR_TARGET).",
                err=True,
            )
            raise typer.Exit(code=2)
        mirror_module.mirror_loop(settings)
    elif mode == "news":
        from . import news_strategy as news_module

        news_module.news_loop(settings)
    elif mode == "edge":
        from . import edge_strategy as edge_module

        edge_module.edge_loop(settings)
    elif mode == "random":
        from . import race_strategies as race_module

        race_module.random_loop(settings)
    elif mode == "contrarian":
        from . import race_strategies as race_module

        race_module.contrarian_loop(settings)
    elif mode == "favorite":
        from . import race_strategies as race_module

        race_module.favorite_loop(settings)
    elif mode == "championdumonde_breakout":
        from . import race_strategies as race_module

        race_module.championdumonde_breakout_loop(settings)
    elif mode == "late_favorite":
        from . import race_strategies as race_module

        race_module.late_favorite_loop(settings)
    elif mode == "panic_fade":
        from . import race_strategies as race_module

        race_module.panic_fade_loop(settings)
    elif mode == "pmlepgm_counter_panic_fade":
        from . import race_strategies as race_module

        race_module.pmlepgm_counter_panic_fade_loop(settings)
    elif mode == "underdog":
        from . import race_strategies as race_module

        race_module.underdog_loop(settings)
    elif mode == "hybrid_smart_money":
        from . import race_strategies as race_module

        race_module.hybrid_smart_money_loop(settings)
    elif mode == "smart_wallet_consensus":
        from . import race_strategies as race_module

        race_module.smart_wallet_consensus_loop(settings)
    elif mode == "whale_entry_detection":
        from . import race_strategies as race_module

        race_module.whale_entry_loop(settings)
    elif mode == "grinder":
        from . import race_strategies as race_module

        race_module.grinder_loop(settings)
    elif mode == "elite_momentum_consensus":
        from . import race_strategies as race_module

        race_module.elite_momentum_consensus_loop(settings)
    elif mode == "wallet_cluster_correlation":
        from . import race_strategies as race_module

        race_module.wallet_cluster_loop(settings)
    elif mode == "early_momentum_detection":
        from . import race_strategies as race_module

        race_module.early_momentum_loop(settings)
    elif mode == "liquidity_vacuum_breakout":
        from . import race_strategies as race_module

        race_module.liquidity_vacuum_loop(settings)
    elif mode == "mean_reversion_fade":
        from . import race_strategies as race_module

        race_module.mean_reversion_fade_loop(settings)
    elif mode == "range_channel_trading":
        from . import race_strategies as race_module

        race_module.range_channel_loop(settings)
    elif mode == "aggressive_buyer_detection":
        from . import race_strategies as race_module

        race_module.aggressive_buyer_loop(settings)
    elif mode == "orderbook_imbalance":
        from . import race_strategies as race_module

        race_module.orderbook_imbalance_loop(settings)
    elif mode == "late_momentum_chase":
        from . import race_strategies as race_module

        race_module.late_momentum_chase_loop(settings)
    elif mode == "weak_holder_flush":
        from . import race_strategies as race_module

        race_module.weak_holder_flush_loop(settings)
    elif mode == "weak_holder_flush_inverse":
        from . import race_strategies as race_module

        race_module.weak_holder_flush_inverse_loop(settings)
    elif mode == "pm_le_pgm_weak_holder_flush_inverse":
        from . import race_strategies as race_module

        race_module.pm_le_pgm_weak_holder_flush_inverse_loop(settings)
    elif mode == "claude_anti_favorite":
        from . import race_strategies as race_module
        race_module.claude_anti_favorite_loop(settings)
    elif mode == "claude_mid_dump_fade":
        from . import race_strategies as race_module
        race_module.claude_mid_dump_fade_loop(settings)
    elif mode == "claude_resolution_sniper":
        from . import race_strategies as race_module
        race_module.claude_resolution_sniper_loop(settings)
    elif mode == "claude_high_vol_quiet":
        from . import race_strategies as race_module
        race_module.claude_high_vol_quiet_loop(settings)
    elif mode == "claude_lottery_balanced":
        from . import race_strategies as race_module
        race_module.claude_lottery_balanced_loop(settings)
    elif mode == "claude_strong_breakout":
        from . import race_strategies as race_module
        race_module.claude_strong_breakout_loop(settings)
    elif mode == "claude_frozen_favorite":
        from . import race_strategies as race_module
        race_module.claude_frozen_favorite_loop(settings)
    elif mode == "claude_mid_rebound":
        from . import race_strategies as race_module
        race_module.claude_mid_rebound_loop(settings)
    elif mode == "claude_high_vol_panic":
        from . import race_strategies as race_module
        race_module.claude_high_vol_panic_loop(settings)
    elif mode == "claude_high_vol_pop":
        from . import race_strategies as race_module
        race_module.claude_high_vol_pop_loop(settings)
    elif mode == "claude_oversold_bounce":
        from . import race_strategies as race_module

        race_module.claude_oversold_bounce_loop(settings)
    elif mode == "claude_late_pump":
        from . import race_strategies as race_module

        race_module.claude_late_pump_loop(settings)
    elif mode == "claude_extreme_consensus":
        from . import race_strategies as race_module

        race_module.claude_extreme_consensus_loop(settings)
    elif mode == "claude_balanced_mid":
        from . import race_strategies as race_module

        race_module.claude_balanced_mid_loop(settings)
    elif mode == "claude_resolution_clock":
        from . import race_strategies as race_module

        race_module.claude_resolution_clock_loop(settings)
    elif mode == "claude_endgame_sweep":
        from . import race_strategies as race_module

        race_module.claude_endgame_sweep_loop(settings)
    elif mode == "claude_fade_extreme":
        from . import race_strategies as race_module

        race_module.claude_fade_extreme_loop(settings)
    elif mode == "claude_mid_volume_band":
        from . import race_strategies as race_module

        race_module.claude_mid_volume_band_loop(settings)
    elif mode == "claude_blue_chip":
        from . import race_strategies as race_module

        race_module.claude_blue_chip_loop(settings)
    elif mode == "claude_volume_spike":
        from . import race_strategies as race_module

        race_module.claude_volume_spike_loop(settings)
    elif mode == "claude_mid_endgame":
        from . import race_strategies as race_module

        race_module.claude_mid_endgame_loop(settings)
    elif mode == "probability_drift":
        from . import race_strategies as race_module

        race_module.probability_drift_loop(settings)
    elif mode == "resolution_compression":
        from . import race_strategies as race_module

        race_module.resolution_compression_loop(settings)
    elif mode == "liquidity_absorption":
        from . import race_strategies as race_module

        race_module.liquidity_absorption_loop(settings)
    elif mode == "momentum_exhaustion_reversal":
        from . import race_strategies as race_module

        race_module.momentum_exhaustion_loop(settings)
    elif mode == "micro_scalping":
        from . import race_strategies as race_module

        race_module.micro_scalping_loop(settings)
    elif mode == "multi_signal_consensus":
        from . import race_strategies as race_module

        race_module.multi_signal_consensus_loop(settings)
    elif mode == "kzerlepgm_ultimatestrategy":
        from . import race_strategies as race_module

        race_module.kzer_endgame_loop(settings)
    else:
        smart_money_loop(settings)


@app.command()
def dashboard(
    run: str | None = typer.Option(
        None, "--run", help="Cibler un run dry-run nommé (data/dry_runs/<run>/)."
    ),
    port: int | None = typer.Option(
        None, "--port", help="Override le port du dashboard (défaut 8765)."
    ),
) -> None:
    """Serve the read-only HTML dashboard.

    Sans flag : lit le ledger live (data/paper_state.json) sur :8765.
    Avec --run X : lit data/dry_runs/X/state.json + journal du run.
    """
    if run is not None:
        from polymarket_bot.dry_run_runs import DryRunPaths
        repo_data = Path(__file__).resolve().parent.parent / "data"
        paths = DryRunPaths.for_run(repo_data, run)
        if not paths.metadata.is_file():
            typer.echo(f"run '{run}' not found in {paths.root}", err=True)
            raise typer.Exit(code=1)
        os.environ["POLYMARKET_STATE_PATH"] = str(paths.state)
        os.environ["POLYMARKET_TRADE_JOURNAL_PATH"] = str(paths.journal)
        os.environ["POLYMARKET_STRATEGY_OVERRIDES_PATH"] = str(paths.overrides)
        os.environ["POLYMARKET_TICK_STATE_PATH"] = str(paths.tick_state)
        os.environ["POLYMARKET_TICK_HISTORY_PATH"] = str(paths.tick_history)
        os.environ["POLYMARKET_DRY_RUN"] = "1"
    if port is not None:
        os.environ["POLYMARKET_DASHBOARD_PORT"] = str(port)
    serve(Settings())


@app.command()
def doctor() -> None:
    """Read-only health check: validates .env, auth, endpoints, local state."""
    run_doctor(Settings())


@app.command()
def status() -> None:
    """Snapshot rapide du bot : mode, ledger, équité, positions ouvertes."""
    print_status(Settings())


@app.command()
def positions() -> None:
    """Affiche les positions ouvertes en table CLI, triées par PnL décroissant."""
    print_positions(Settings())


@app.command("leaderboard")
def cli_leaderboard(
    runs: str = typer.Option(
        "news,edge",
        "--runs",
        help="CSV of dry-run names to compare (e.g. 'news,edge'). Ignored when --auto-discover is set.",
    ),
    auto_discover: bool = typer.Option(
        False,
        "--auto-discover",
        help="Include every dry_runs/* subdir (picks up bots spawned at runtime, e.g. by the autonomous analyst).",
    ),
    live_only: bool = typer.Option(
        False,
        "--live-only",
        help="Show only the LIVE bot (no dry runs). Renders the live bot as the whole board with winner detail.",
    ),
    interval: int = typer.Option(
        15,
        "--interval",
        help="Refresh interval in minutes (default 15). Use --once for a single snapshot.",
    ),
    once: bool = typer.Option(
        False,
        "--once",
        help="Print the leaderboard once and exit (no polling loop).",
    ),
    telegram: bool = typer.Option(
        False,
        "--telegram",
        help="Also broadcast each refresh to Telegram (requires TELEGRAM_* env vars).",
    ),
) -> None:
    """Live leaderboard ranking dry-run strategies by ROI.

    Reads each ``data/dry_runs/<name>/`` (state.json, journal.jsonl,
    metadata.json) and prints a ranked scoreboard. Designed to run as
    a sidecar process alongside the trading bots.

    With ``--auto-discover`` the run list is rebuilt from disk on each
    refresh, so bots spawned at runtime by the autonomous analyst
    (``auto_*`` profiles) show up automatically.
    """
    from .leaderboard import (
        format_leaderboard,
        gather_live_stats,
        gather_run_stats,
        run_leaderboard_loop,
    )

    base_dir = Path(__file__).resolve().parent.parent / "data"

    def _discover() -> list[str]:
        d = base_dir / "dry_runs"
        if not d.exists():
            return []
        return sorted(p.name for p in d.iterdir() if p.is_dir())

    if live_only:
        # Live-only: no dry runs. The loop builds stats=[] and renders the
        # live bot as the whole board (format_leaderboard_telegram handles it).
        run_names = []
    elif auto_discover:
        run_names = _discover()
        if not run_names:
            typer.echo("--auto-discover: data/dry_runs/ is empty", err=True)
            raise typer.Exit(code=2)
    else:
        run_names = [r.strip() for r in runs.split(",") if r.strip()]
        if not run_names:
            typer.echo("--runs is empty", err=True)
            raise typer.Exit(code=2)

    if once:
        stats = []
        for name in run_names:
            s = gather_run_stats(base_dir, name)
            if s is not None:
                stats.append(s)
        live = gather_live_stats(base_dir)
        typer.echo(format_leaderboard(stats, live=live))
        return
    run_leaderboard_loop(
        base_dir, run_names, max(60, interval * 60),
        telegram=telegram, auto_discover=auto_discover,
    )


@app.command("journal-stats")
def cli_journal_stats() -> None:
    """Print aggregated trade-journal statistics as JSON."""
    payload = journal_stats(Settings())
    structured_suggestions = payload.get("suggestions") or []
    payload["suggestions"] = format_suggestions(structured_suggestions)
    payload["suggestions_structured"] = structured_suggestions
    typer.echo(json.dumps(payload, indent=2, default=str))


@app.command("tune-strategy")
def cli_tune_strategy() -> None:
    """Run the auto-tuner once and print the resulting overrides as JSON."""
    settings = Settings()
    overrides, journal_size = maybe_tune(settings)
    typer.echo(
        json.dumps(
            {
                "auto_tune_enabled": settings.smart_auto_tune_enabled,
                "min_trades_required": settings.smart_auto_tune_min_trades,
                "trades_seen": journal_size,
                "overrides": overrides,
                "overrides_path": str(settings.strategy_overrides_path),
            },
            indent=2,
        )
    )


@app.command("bootstrap-creds")
def cli_bootstrap_creds() -> None:
    """Derive CLOB API credentials from the private key and save them to .env."""
    typer.echo(json.dumps(bootstrap_creds(Settings()), indent=2))


@app.command("reset-ledger")
def cli_reset_ledger() -> None:
    """Reset the local paper-trading ledger (data/paper_state.json)."""
    typer.echo(json.dumps(reset_ledger(Settings()), indent=2))


if __name__ == "__main__":
    app()
