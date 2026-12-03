from __future__ import annotations

import csv
from collections.abc import Callable
from dataclasses import replace
import html
import io

import streamlit as st

from .models import DraftPick, League, Player, Roster
from .analytics import active_roster_players, assess_team_trade, backtest_projection_model, backtest_recommendation_model, build_contexts, calc_fppg, compute_projection_profiles, compute_projections, depth_profile, evaluate_trade, explain_trade, optimize_lineup, production_sustainability, projected_points, projection_profile, trade_market_range, trade_projection_downside, tradable_roster_players
from .recommendations import Recommendation, generate_multi_step_paths, generate_sell_offers, generate_target_offers, generate_trade_ladders, recommendation_search_notes, timed_generate_recommendations
from .draft import load_draft_snapshot
from .providers import ProviderError
from .quality import assess_league_readiness
from .strategy import build_team_plan
from .auth import current_user_id
from .storage import StorageError, delete_all_user_data, delete_decision, durable_storage_configured, load_decisions, save_decision, update_decision
from .waivers import generate_waiver_recommendations
from .counteroffers import generate_counteroffers
from .journal import build_calibration_report, journal_partner_tendencies, trade_snapshot, waiver_snapshot
from .diagnostics import build_diagnostic_report
from .value_system import balance_label, format_value, pick_profile, value_profile
from .scoring import score_stats
from .news import get_player_news


def _load_recommendation(idea: object) -> None:
    for key in ("trade_team_a", "trade_team_b", "trade_a_players", "trade_b_players", "trade_a_picks", "trade_b_picks", "trade_counter_signature", "trade_counteroffers"):
        st.session_state.pop(key, None)
    st.session_state.trade_prefill = idea
    st.session_state.area = "Moves"
    st.session_state.view = "Check offer"


def _navigate(section: str, page: str) -> None:
    _close_player_card()
    st.session_state.area = section
    st.session_state.view = page


def _navigate_filtered(section: str, page: str, filter_key: str, filter_value: str) -> None:
    st.session_state[filter_key] = filter_value
    _navigate(section, page)


def _clear_trade_partner_assets() -> None:
    for key in ("trade_b_players", "trade_b_picks", "trade_counter_signature", "trade_counteroffers"):
        st.session_state.pop(key, None)


TRADE_FINDER_CACHE_VERSION = 39

RISK_PROFILE_COPY = {
    "Conservative": "Protects depth and market value; avoids meaningful overpays and fragile roster construction.",
    "Balanced": "Allows measured overpays when the lineup gain and partner fit justify the cost.",
    "Aggressive": "Searches a wider market and accepts greater depth or value risk for concentrated upside.",
}
_HOSTED_GENERATION_CACHE: dict[tuple[object, ...], object] = {}


@st.cache_data(ttl=900, show_spinner=False)
def _cached_player_news(player_name: str, team: str) -> tuple[object, ...]:
    return get_player_news(player_name, team)


def _shared_generation_cache(key: tuple[object, ...], builder: Callable[[], object]) -> tuple[object, bool]:
    if key in _HOSTED_GENERATION_CACHE:
        return _HOSTED_GENERATION_CACHE[key], True
    value = builder()
    if len(_HOSTED_GENERATION_CACHE) >= 48:
        _HOSTED_GENERATION_CACHE.pop(next(iter(_HOSTED_GENERATION_CACHE)))
    _HOSTED_GENERATION_CACHE[key] = value
    return value, False


def _calibrated_trade_league(league: League) -> League:
    try:
        learned = journal_partner_tendencies(load_decisions(current_user_id(), league.id))
    except StorageError:
        return league
    if not learned:
        return league
    tendencies = {team_id: dict(values) for team_id, values in league.manager_tendencies.items()}
    for team_id, values in learned.items():
        tendencies.setdefault(team_id, {}).update(values)
    signature = ",".join(
        f"{team_id}:{int(values.get('journal_resolved', 0))}:{int(values.get('journal_accepted', 0))}:"
        f"{int(values.get('journal_partner_reject_feedback', 0))}"
        for team_id, values in sorted(learned.items())
    )
    return replace(league, manager_tendencies=tendencies, imported_at=f"{league.imported_at or ''}|journal:{signature}")


def _cached_trade_finder(league: League, target_position: str | None, risk_profile: str, engine_version: int) -> tuple[list[object], object, bool]:
    """Cache recommendation objects in-session without pickling live dataclasses."""
    cache_key = ("finder", engine_version, league.id, league.my_team_id, league.imported_at, target_position, risk_profile)
    cache = st.session_state.get("_trade_finder_cache")
    if not isinstance(cache, dict) or "key" in cache:
        cache = {}
    if cache_key in cache:
        return (*cache[cache_key], True)
    value, shared_hit = _shared_generation_cache(
        cache_key,
        lambda: timed_generate_recommendations(
            league,
            target_position=target_position,
            include_low_confidence=True,
            include_review_candidates=True,
            risk_profile=risk_profile,
        ),
    )
    cache[cache_key] = value
    while len(cache) > 8:
        cache.pop(next(iter(cache)))
    st.session_state._trade_finder_cache = cache
    return (*value, shared_hit)


def _cached_waiver_recommendations(league: League) -> tuple[list[object], bool]:
    cache_key = ("waivers", league.id, league.my_team_id, league.imported_at, league.current_week)
    cached = st.session_state.get("_waiver_recommendation_cache")
    if cached and cached.get("key") == cache_key:
        return cached["value"], True
    value, shared_hit = _shared_generation_cache(cache_key, lambda: generate_waiver_recommendations(league))
    st.session_state._waiver_recommendation_cache = {"key": cache_key, "value": value}
    return value, shared_hit


def _cached_goal_directed_generation(kind: str, league: League, asset_id: str, risk_profile: str, builder: Callable[[], object]) -> tuple[object, bool]:
    cache_key = (kind, league.id, league.my_team_id, league.imported_at, asset_id, risk_profile)
    session_cache = st.session_state.setdefault("_goal_directed_cache", {})
    if cache_key in session_cache:
        return session_cache[cache_key], True
    value, shared_hit = _shared_generation_cache(cache_key, builder)
    session_cache[cache_key] = value
    while len(session_cache) > 12:
        session_cache.pop(next(iter(session_cache)))
    return value, shared_hit


def _page_header(kicker: str, title: str, description: str) -> None:
    st.markdown(
        f'<div class="page-intro"><div class="app-kicker">{html.escape(kicker)}</div>'
        f'<h1>{html.escape(title)}</h1><p>{html.escape(description)}</p></div>',
        unsafe_allow_html=True,
    )


def _section(title: str) -> None:
    st.markdown(f'<div class="section-title">{html.escape(title)}</div>', unsafe_allow_html=True)


def _stat_grid(items: list[tuple[str, object]]) -> None:
    cards = "".join(
        f'<div class="stat"><div class="stat-value">{html.escape(str(value))}</div>'
        f'<div class="stat-label">{html.escape(label)}</div></div>'
        for label, value in items
    )
    st.markdown(f'<div class="stat-grid">{cards}</div>', unsafe_allow_html=True)


def _asset_heading(name: str, meta: str) -> None:
    st.markdown(
        f'<div class="asset-card"><div class="asset-title">{html.escape(name)}</div>'
        f'<div class="asset-meta">{html.escape(meta)}</div></div>',
        unsafe_allow_html=True,
    )


def _data_list(rows: list[tuple[str, str, object, str]]) -> None:
    content = "".join(
        '<div class="data-row">'
        f'<div><div class="data-row-title">{html.escape(title)}</div>'
        f'<div class="data-row-meta">{html.escape(meta)}</div></div>'
        f'<div><div class="data-row-value">{html.escape(str(value))}</div>'
        f'<div class="data-row-label">{html.escape(label)}</div></div></div>'
        for title, meta, value, label in rows
    )
    st.markdown(f'<div class="data-list">{content}</div>', unsafe_allow_html=True)


def _compact_value(target: object, label: str, value: object) -> None:
    target.markdown(f"<div style='text-align:right;font-size:1.05rem;font-weight:800'>{value}</div><div style='text-align:right;color:#8b93a7;font-size:.68rem;text-transform:uppercase;letter-spacing:.06em'>{label}</div>", unsafe_allow_html=True)


def _badges(items: list[tuple[str, str]]) -> None:
    content = "".join(
        f'<span class="ui-badge badge-{html.escape(kind)}">{html.escape(label)}</span>'
        for label, kind in items
    )
    st.markdown(f'<div class="badge-row">{content}</div>', unsafe_allow_html=True)


def _deal_package(sends: list[str], receives: list[str]) -> None:
    send_text = "<br>".join(html.escape(asset) for asset in sends) or "Nothing"
    receive_text = "<br>".join(html.escape(asset) for asset in receives) or "Nothing"
    st.markdown(
        '<div class="deal-package">'
        f'<div class="deal-side"><div class="deal-label">You send</div><div class="deal-assets">{send_text}</div></div>'
        '<div class="deal-arrow">⇄</div>'
        f'<div class="deal-side receive"><div class="deal-label">You receive</div><div class="deal-assets">{receive_text}</div></div>'
        '</div>',
        unsafe_allow_html=True,
    )


@st.dialog("Draft pick profile", width="medium")
def _draft_pick_card(pick: DraftPick, league: League) -> None:
    profile = pick_profile(pick, league)
    team_names = {roster.team_id: roster.team_name for roster in league.rosters}
    st.subheader(pick.label)
    st.caption(f"Original team · {team_names.get(pick.original_owner, f'Team {pick.original_owner}')}")
    if pick.current_owner != pick.original_owner:
        st.caption(f"Current owner · {team_names.get(pick.current_owner, f'Team {pick.current_owner}')}")
    metrics = [("Projected slot", profile.projection), ("Confidence", profile.confidence)]
    if league.values_status == "live":
        metrics.extend([
            ("Estimated value", format_value(profile.adjusted_value)),
            ("Value range", f"{format_value(profile.low)}–{format_value(profile.high)}"),
        ])
    _stat_grid(metrics)
    st.write(f"**Draft class** · {profile.class_outlook}")
    if profile.top_prospects:
        st.write("**Prospects in this class** · " + ", ".join(profile.top_prospects))


def _interactive_deal_package(
    send_players: tuple[Player, ...],
    receive_players: tuple[Player, ...],
    send_picks: tuple[DraftPick, ...],
    receive_picks: tuple[DraftPick, ...],
    key_prefix: str,
    league: League,
) -> None:
    """Render a trade package whose player names open their evidence profile."""
    with st.container(key=f"trade_package_{key_prefix}"):
        send, receive = st.columns(2, gap="small")
        with send:
            st.caption("YOU SEND")
            for player in send_players:
                st.button(
                    player.name,
                    icon=":material/person_search:",
                    key=f"dealplayer_send_{key_prefix}_{player.id}",
                    use_container_width=True,
                    on_click=_open_player_card,
                    args=(player.id, send_players, receive_players),
                )
            for index, pick in enumerate(send_picks):
                if st.button(
                    pick.label, icon=":material/confirmation_number:",
                    key=f"dealplayer_send_{key_prefix}_pick_{index}",
                    use_container_width=True, on_click=_close_player_card,
                ):
                    _draft_pick_card(pick, league)
            if not send_players and not send_picks:
                st.caption("Nothing")
        with receive:
            st.caption("YOU RECEIVE")
            for player in receive_players:
                st.button(
                    player.name,
                    icon=":material/person_search:",
                    key=f"dealplayer_receive_{key_prefix}_{player.id}",
                    use_container_width=True,
                    on_click=_open_player_card,
                    args=(player.id, send_players, receive_players),
                )
            for index, pick in enumerate(receive_picks):
                if st.button(
                    pick.label, icon=":material/confirmation_number:",
                    key=f"dealplayer_receive_{key_prefix}_pick_{index}",
                    use_container_width=True, on_click=_close_player_card,
                ):
                    _draft_pick_card(pick, league)
            if not receive_players and not receive_picks:
                st.caption("Nothing")


def _decision_strip(items: list[tuple[str, str]], muted: bool = False) -> None:
    content = "".join(
        f'<div class="decision-tile"><div class="decision-value">{html.escape(value)}</div>'
        f'<div class="decision-label">{html.escape(label)}</div></div>'
        for label, value in items
    )
    muted_class = " is-muted" if muted else ""
    st.markdown(f'<div class="decision-strip{muted_class}">{content}</div>', unsafe_allow_html=True)


def _risk_callout(message: str, extra_count: int = 0) -> None:
    extra = f" · {extra_count} more" if extra_count else ""
    st.markdown(
        f'<div class="risk-callout"><strong>Primary risk</strong>{html.escape(extra)}<br>{html.escape(message)}</div>',
        unsafe_allow_html=True,
    )


def _idea_final_review(idea: Recommendation) -> tuple[bool, str]:
    reasons: list[str] = []
    if idea.score < 60:
        reasons.append("the evidence-adjusted case is too weak")
    if idea.evaluation.acceptance_score < 48:
        reasons.append("the partner fit is unlikely to support the offer")
    if idea.confidence not in {"A", "B"}:
        reasons.append("the supporting evidence is low confidence")
    if idea.evaluation.championship_probability_before is not None:
        title_delta = idea.evaluation.championship_probability_after - idea.evaluation.championship_probability_before
        if title_delta < 0:
            reasons.append("the season-outcome scenario moves backward")
    endorsed = not reasons and idea.score >= 65
    if endorsed:
        return True, "The offer clears the evidence, partner-fit, and team-impact review."
    return False, "; ".join(reasons) or "the overall recommendation case does not clear the final threshold"


def _idea_rejected_by_final_review(idea: Recommendation) -> bool:
    """Keep unsafe ideas out while allowing difficult-but-credible negotiations."""
    title_delta = None
    if idea.evaluation.championship_probability_before is not None:
        title_delta = idea.evaluation.championship_probability_after - idea.evaluation.championship_probability_before
    return (
        idea.score < 55
        or idea.evaluation.acceptance_score < 40
        or (title_delta is not None and title_delta <= -5)
    )


def _final_verdict(message: str, title: str = "Pass on this version") -> None:
    st.markdown(
        f'<div class="final-verdict"><strong>{html.escape(title)}</strong><span>{html.escape(message.capitalize())}.</span></div>',
        unsafe_allow_html=True,
    )


def _team_label(roster: Roster, league: League) -> str:
    return f"{roster.team_name}{' · My team' if roster.team_id == league.my_team_id else ''}"


def _asset_slot_note(roster: Roster, player_id: str) -> str:
    if player_id in roster.reserve_player_ids:
        return " · IR"
    if player_id in roster.taxi_player_ids:
        return " · Taxi"
    return ""


def _player_owner(league: League, player_id: str) -> Roster | None:
    return next((roster for roster in league.rosters if any(player.id == player_id for player in roster.players)), None)


def _open_player_card(
    player_id: str,
    send_players: tuple[Player, ...] = (),
    receive_players: tuple[Player, ...] = (),
) -> None:
    st.session_state.player_card_id = player_id
    st.session_state.player_card_route = (
        st.session_state.get("area"), st.session_state.get("view"),
    )
    if send_players or receive_players:
        st.session_state.player_card_trade_context = (send_players, receive_players)
    else:
        st.session_state.pop("player_card_trade_context", None)


def _close_player_card() -> None:
    st.session_state.pop("player_card_id", None)
    st.session_state.pop("player_card_trade_context", None)
    st.session_state.pop("player_card_route", None)


@st.dialog("Player profile", width="medium")
def _player_card(player: Player, league: League) -> None:
    owner = _player_owner(league, player.id)
    profile = projection_profile(player, league)
    sustainability = production_sustainability(player, league)
    market = value_profile(player, league)
    signal = league.player_signals.get(player.id, {})
    role = league.player_roles.get(player.id, {})
    status = player.injury_status or str(signal.get("status") or "Active")
    owner_text = f"Rostered by {owner.team_name}" if owner else "Free agent"
    slot = ""
    if owner:
        slot = _asset_slot_note(owner, player.id).removeprefix(" · ")

    trade_context = st.session_state.get("player_card_trade_context")
    impact_copy = ""
    if trade_context:
        send_players, receive_players = trade_context
        my_team = next(roster for roster in league.rosters if roster.team_id == league.my_team_id)
        before = optimize_lineup(active_roster_players(my_team), league)
        send_ids = {asset.id for asset in send_players}
        after_players = tuple(asset for asset in active_roster_players(my_team) if asset.id not in send_ids) + tuple(receive_players)
        after = optimize_lineup(after_players, league)
        before_ids = {asset.id for asset in before.starters}
        after_ids = {asset.id for asset in after.starters}
        if player.id in send_ids:
            replacements = [asset.name for asset in after.starters if asset.id not in before_ids and asset.id not in {item.id for item in receive_players}]
            impact_copy = "Starts for you now" if player.id in before_ids else "Depth asset for you now"
            if replacements:
                impact_copy += f" · If traded, {', '.join(replacements)} replaces him"
        elif player.id in {asset.id for asset in receive_players}:
            displaced = [asset.name for asset in before.starters if asset.id not in after_ids and asset.id not in send_ids]
            impact_copy = "Would start for you" if player.id in after_ids else "Would add depth, not start immediately"
            if displaced:
                impact_copy += f" · Would displace {', '.join(displaced)}"

    st.markdown(
        f'<div class="player-profile-hero"><div><div class="app-kicker">{html.escape(player.position)} · {html.escape(player.team)}</div>'
        f'<h2>{html.escape(player.name)}</h2><p>{html.escape(owner_text)}{f" · {html.escape(slot)}" if slot else ""} · '
        f'Age {player.age or "—"}</p></div><div class="player-profile-status">{html.escape(status.upper())}</div></div>',
        unsafe_allow_html=True,
    )
    overview_tab, game_log_tab, status_tab, more_tab = st.tabs(["Overview", "Game log", "Status & role", "More"])
    with overview_tab:
        _stat_grid([
            ("Expected PPG", f"{profile.expected_points:.1f}"),
            ("Season PPG", f"{profile.season_fppg:.1f}" if profile.season_fppg is not None else "—"),
            ("Last 3 PPG", f"{profile.recent_fppg:.1f}" if profile.recent_fppg is not None else "—"),
            ("Typical weekly range", f"{profile.floor:.1f}–{profile.ceiling:.1f}"),
        ])
        st.caption(
            f"{profile.confidence} projection confidence · {profile.role_trend} recent role · "
            f"{profile.availability_probability:.0%} modeled availability"
        )
        if sustainability.fpoe_per_game is not None:
            tone = "hot" if sustainability.label == "Running hot" else "cold" if sustainability.label == "Buy-low production" else "stable"
            st.markdown(
                f'<div class="sustainability-note {tone}"><strong>{html.escape(sustainability.label)}</strong>'
                f'<span>{sustainability.actual_ppg:.1f} actual PPG vs {sustainability.usage_expected_ppg:.1f} usage-expected '
                f'({sustainability.fpoe_per_game:+.1f} FPOE/game)</span></div>',
                unsafe_allow_html=True,
            )
        if impact_copy:
            st.markdown(f'<div class="player-impact-note"><strong>Trade fit</strong>{html.escape(impact_copy)}</div>', unsafe_allow_html=True)
        if profile.season_fppg and profile.recent_fppg is not None and profile.recent_fppg <= profile.season_fppg * .8:
            decline = (1 - profile.recent_fppg / profile.season_fppg) * 100
            st.warning(f"Recent scoring is {decline:.0f}% below the season baseline. Review recent usage and game context before relying on the projection.")

    season_stats = league.player_stats.get(player.id, {})
    stat_fields = {
        "QB": (("Games", "gp"), ("Completions", "pass_cmp"), ("Attempts", "pass_att"), ("Pass yards", "pass_yd"), ("Pass TD", "pass_td"), ("Interceptions", "pass_int"), ("Rush yards", "rush_yd"), ("Rush TD", "rush_td")),
        "RB": (("Games", "gp"), ("Carries", "rush_att"), ("Rush yards", "rush_yd"), ("Rush TD", "rush_td"), ("Targets", "rec_tgt"), ("Receptions", "rec"), ("Rec yards", "rec_yd"), ("Rec TD", "rec_td")),
        "WR": (("Games", "gp"), ("Targets", "rec_tgt"), ("Receptions", "rec"), ("Rec yards", "rec_yd"), ("Rec TD", "rec_td"), ("Rush yards", "rush_yd"), ("Rush TD", "rush_td")),
        "TE": (("Games", "gp"), ("Targets", "rec_tgt"), ("Receptions", "rec"), ("Rec yards", "rec_yd"), ("Rec TD", "rec_td")),
    }

    def display_stat(value: object) -> str:
        number = float(value or 0)
        return f"{number:,.0f}" if number.is_integer() else f"{number:,.1f}"

    def has_target_data(stats: dict[str, float]) -> bool:
        # Sleeper sometimes includes a zero-filled target key even when the
        # stat feed has receptions. A target total is usable only when it
        # carries positive evidence and cannot be lower than receptions.
        if "rec_tgt" not in stats and "tgt" not in stats:
            return False
        targets = float(stats.get("rec_tgt", stats.get("tgt", 0)) or 0)
        receptions = float(stats.get("rec") or 0)
        return targets > 0 and targets >= receptions

    def weekly_usage(stats: dict[str, float]) -> str:
        if player.position == "QB":
            return f'{display_stat(stats.get("pass_yd"))} pass yds · {display_stat(stats.get("pass_td"))} pass TD'
        if player.position == "RB":
            receiving = (
                f'{display_stat(stats.get("rec_tgt", stats.get("tgt")))} targets'
                if has_target_data(stats)
                else f'{display_stat(stats.get("rec"))} receptions'
            )
            return f'{display_stat(stats.get("rush_att"))} carries · {receiving}'
        if has_target_data(stats):
            return f'{display_stat(stats.get("rec_tgt", stats.get("tgt")))} targets · {display_stat(stats.get("rec"))} receptions'
        return f'{display_stat(stats.get("rec"))} receptions · {display_stat(stats.get("rec_yd"))} rec yds'

    def stat_amount(stats: dict[str, float], field: str) -> float:
        if field == "rec_tgt":
            return float(stats.get("rec_tgt", stats.get("tgt", 0)) or 0)
        return float(stats.get(field) or 0)

    weekly_for_player = [
        stats for _, players in sorted(league.weekly_player_stats.items())
        if (stats := players.get(player.id)) is not None
    ]

    def opportunities(stats: dict[str, float]) -> float:
        if player.position == "QB":
            return stat_amount(stats, "pass_att")
        if player.position == "RB":
            receiving_volume = stat_amount(stats, "rec_tgt") if has_target_data(stats) else stat_amount(stats, "rec")
            return stat_amount(stats, "rush_att") + receiving_volume
        return stat_amount(stats, "rec_tgt") if has_target_data(stats) else stat_amount(stats, "rec")

    games = max(stat_amount(season_stats, "gp"), 1)
    recent_sample = weekly_for_player[-3:]
    recent_opportunities = sum(opportunities(stats) for stats in recent_sample) / len(recent_sample) if recent_sample else 0
    position_players = [asset for roster in league.rosters for asset in roster.players if asset.position == player.position]
    ranked_position = sorted(
        position_players,
        key=lambda asset: calc_fppg(league.player_stats.get(asset.id, {}), asset, league),
        reverse=True,
    )
    position_rank = next((rank for rank, asset in enumerate(ranked_position, 1) if asset.id == player.id), None)

    usage_rows: list[tuple[str, str]] = []
    if position_rank and profile.season_fppg is not None:
        usage_rows.append(("Position rank", f"{player.position}{position_rank} by season PPG"))
    snaps = stat_amount(season_stats, "off_snp")
    team_snaps = stat_amount(season_stats, "tm_off_snp")
    if team_snaps > 0:
        usage_rows.append(("Snap share", f"{snaps / team_snaps:.0%}"))
    target_evidence_available = has_target_data(season_stats) or any(has_target_data(stats) for stats in weekly_for_player)
    usage_label = (
        "Pass attempts/game" if player.position == "QB"
        else "Opportunities/game" if target_evidence_available
        else "Touches/game" if player.position == "RB"
        else "Receptions/game"
    )
    usage_rows.append((usage_label, f"{opportunities(season_stats) / games:.1f}"))
    if player.position in {"RB", "WR", "TE"} and not target_evidence_available:
        usage_rows.append(("Target data", "Not provided by Sleeper"))
    if recent_sample:
        usage_rows.append(("Last 3 usage/game", f"{recent_opportunities:.1f}"))
    if sustainability.usage_expected_ppg is not None:
        usage_rows.append(("Usage-expected PPG", f"{sustainability.usage_expected_ppg:.1f}"))
        usage_rows.append(("FPOE/game", f"{sustainability.fpoe_per_game:+.1f}"))
    if sustainability.fantasy_points_per_snap is not None:
        usage_rows.append(("Fantasy points/snap", f"{sustainability.fantasy_points_per_snap:.3f}"))
    if sustainability.ros_projection_delta is not None:
        usage_rows.append(("Future projection vs usage", f"{sustainability.ros_projection_delta:+.1f} PPG"))
    if player.position == "QB" and stat_amount(season_stats, "pass_att") > 0:
        usage_rows.append(("Completion rate", f'{stat_amount(season_stats, "pass_cmp") / stat_amount(season_stats, "pass_att"):.1%}'))
    elif player.position == "RB":
        touches = stat_amount(season_stats, "rush_att") + stat_amount(season_stats, "rec")
        if touches > 0:
            yards = stat_amount(season_stats, "rush_yd") + stat_amount(season_stats, "rec_yd")
            usage_rows.append(("Yards/touch", f"{yards / touches:.1f}"))
    elif target_evidence_available:
        targets = stat_amount(season_stats, "rec_tgt")
        if targets > 0:
            usage_rows.append(("Catch rate", f'{stat_amount(season_stats, "rec") / targets:.1%}'))
            usage_rows.append(("Yards/target", f'{stat_amount(season_stats, "rec_yd") / targets:.1f}'))

    left, right = overview_tab.columns(2)
    with left:
        season_rows = [
            (label, display_stat(stat_amount(season_stats, field)))
            for label, field in stat_fields.get(player.position, ())
            if field == "gp" or stat_amount(season_stats, field) != 0
        ]
        rows = "".join(f'<div><span>{html.escape(label)}</span><strong>{html.escape(value)}</strong></div>' for label, value in season_rows)
        if rows:
            st.markdown(f'<div class="player-detail-list"><h3>Season production</h3>{rows}</div>', unsafe_allow_html=True)
        else:
            st.markdown('<div class="player-detail-list"><h3>Season production</h3><div><span>No completed-game stats available</span></div></div>', unsafe_allow_html=True)
    with right:
        depth = role.get("depth_chart_order")
        depth_position = role.get("depth_chart_position")
        usage_rows.append(("Depth chart", f"{depth_position or player.position}{f' {depth}' if depth else ''}" if depth or depth_position else "Not listed"))
        rows = "".join(f'<div><span>{html.escape(label)}</span><strong>{html.escape(value)}</strong></div>' for label, value in usage_rows)
        st.markdown(f'<div class="player-detail-list"><h3>Usage & role</h3>{rows}</div>', unsafe_allow_html=True)

    availability_rows = [("Game status", status.title())]
    bye_week = signal.get("bye_week")
    if bye_week:
        availability_rows.append(("Bye week", str(bye_week)))
    practice = str(signal.get("practice_description") or signal.get("practice_participation") or "").strip()
    injury = str(signal.get("injury_notes") or signal.get("injury_body_part") or "").strip()
    if practice:
        availability_rows.append(("Practice", practice))
    if injury:
        availability_rows.append(("Latest update", injury))
    rows = "".join(f'<div><span>{html.escape(label)}</span><strong>{html.escape(value)}</strong></div>' for label, value in availability_rows)
    status_tab.markdown(f'<div class="player-detail-list player-news"><h3>Availability & role</h3>{rows}</div>', unsafe_allow_html=True)
    if not practice and not injury:
        status_tab.info("No current injury or practice designation is available from Sleeper.")
    with status_tab:
        with st.spinner("Loading latest player news…"):
            news_items = _cached_player_news(player.name, player.team)
        st.markdown("### Latest news")
        if news_items:
            news_html = "".join(
                '<a class="player-news-item" target="_blank" rel="noopener noreferrer" '
                f'href="{html.escape(item.url, quote=True)}"><strong>{html.escape(item.title)}</strong>'
                f'<span>{html.escape(item.source)}{f" · {html.escape(item.published_at)}" if item.published_at else ""}</span></a>'
                for item in news_items
            )
            st.markdown(f'<div class="player-news-list">{news_html}</div>', unsafe_allow_html=True)
            st.caption("Headlines open at the original publisher. Availability and timing depend on the external feed.")
        else:
            st.info("No recent player-specific headlines were found, or the news feed is temporarily unavailable.")
    adds = int(signal.get("trending_adds_24h") or 0)
    drops = int(signal.get("trending_drops_24h") or 0)
    if adds or drops:
        status_tab.caption(f"Sleeper 24h activity · {adds:,} adds · {drops:,} drops")
    status_tab.caption("Availability and role come from Sleeper; headlines come from FantasyPros when configured, otherwise Google News RSS.")

    weekly_lines = [
        (week, stats, score_stats(stats, league.scoring_settings, player.position))
        for week, players in sorted(league.weekly_player_stats.items(), reverse=True)
        if (stats := players.get(player.id)) is not None
    ]
    if weekly_lines:
        game_rows = "".join(
            f'<div><span>Week {week}</span><strong>{points:.1f} pts · '
            f'{html.escape(weekly_usage(stats))}</strong></div>'
            for week, stats, points in weekly_lines
        )
        game_log_tab.markdown(f'<div class="player-detail-list game-log"><h3>Full season game log</h3>{game_rows}</div>', unsafe_allow_html=True)
    else:
        game_log_tab.info("No completed weekly game logs are available for this player.")

    with more_tab:
        st.markdown("### Market value & methodology")
        st.write(f"**Blended market value:** {format_value(player.value) if league.values_status == 'live' else 'Unavailable'} · {market.tier}")
        st.write(f"**Heuristic trade-value range:** {format_value(market.low)}–{format_value(market.high)}")
        for source, source_value in league.market_source_values.get(player.id, {}).items():
            st.caption(f"{source}: {format_value(source_value)}")
        if market.source_count > 1:
            st.caption(f"Provider disagreement: {market.source_disagreement:.0f}%")
        for item in profile.evidence:
            st.write(f"• {item}")
        st.markdown("### Production sustainability")
        st.caption(
            "Usage-expected scoring is learned from completed weekly stat lines in this league format. "
            "FPOE/game is actual scoring minus that opportunity-based baseline; it is supporting evidence, not a forecast."
        )
        if sustainability.evidence:
            for item in sustainability.evidence:
                st.write(f"• {item}")
        else:
            st.caption("Not enough completed weekly usage data is available yet.")
        st.caption("Expected scoring and ranges are decision aids, not forecasts. Market value is a negotiation baseline, not a required price.")


def _render_player_card_if_open(league: League) -> None:
    player_id = st.session_state.get("player_card_id")
    if not player_id:
        return
    open_route = st.session_state.get("player_card_route")
    current_route = (st.session_state.get("area"), st.session_state.get("view"))
    if open_route != current_route:
        _close_player_card()
        return
    players = {
        player.id: player
        for roster in league.rosters
        for player in roster.players
    }
    players.update({player.id: player for player in league.free_agents})
    player = players.get(player_id)
    if player is None:
        _close_player_card()
        return
    _player_card(player, league)


def home(league: League) -> None:
    my_team = next(roster for roster in league.rosters if roster.team_id == league.my_team_id)
    context = build_contexts(league)[my_team.team_id]
    readiness = assess_league_readiness(league)
    plan = build_team_plan(league)
    lineup = optimize_lineup(active_roster_players(my_team), league)
    biggest_need = max(context.position_needs, key=context.position_needs.get)
    status_label = readiness.title if readiness.level == "ready" else f"{readiness.title} · review inputs"
    record = my_team.record if my_team.games_played else "Preseason"
    playoff = f"{context.playoff_probability}%" if context.playoff_probability is not None else "—"
    metrics = [
        ("Competitive rank", f"#{context.league_rank}"),
        ("Record", record),
        ("Playoff odds", playoff),
        ("Resilience", f"{context.resilience_score}/100"),
    ]
    metric_html = "".join(
        f'<div class="gm-metric"><div class="gm-metric-value">{html.escape(str(value))}</div>'
        f'<div class="gm-metric-label">{html.escape(label)}</div></div>'
        for label, value in metrics
    )
    st.markdown(
        '<div class="home-dashboard-hero">'
        '<div class="app-kicker">Your league</div>'
        f'<h1>{html.escape(league.name)}</h1>'
        f'<p>{html.escape(league.season)} · {html.escape(league.mode.title())} · {league.team_count} teams</p>'
        '<div class="home-status">'
        f'<span class="home-status-primary">{html.escape(status_label)}</span>'
        f'<span class="home-status-secondary">{html.escape(context.contender_confidence)}</span>'
        '</div>'
        f'<div class="gm-metrics">{metric_html}</div>'
        '</div>',
        unsafe_allow_html=True,
    )
    if league.values_status != "live":
        st.warning("FantasyCalc values are temporarily unavailable. Players remain visible, but value analysis is disabled rather than estimated.")
    next_position = context.critical_positions[0] if context.critical_positions else biggest_need
    needs_insurance = context.resilience_score < 60 or bool(context.critical_positions)
    st.button(
        ":material/compare_arrows: Check a trade you've been offered",
        on_click=_navigate, args=("Moves", "Check offer"),
        help="Enter both sides immediately—no recommendation search required.",
    )
    is_redraft = league.mode == "redraft"
    if needs_insurance:
        brief_title = f"Start with waivers for playable {next_position} depth."
    elif is_redraft:
        brief_title = f"Look for a {next_position} who can improve your starting lineup this season."
    elif context.window in {"Win Now", "Competing"}:
        brief_title = f"Target a {next_position} upgrade that improves your weekly lineup."
    else:
        brief_title = f"Strengthen {next_position} while preserving your long-term core."
    _section("GM brief")
    st.markdown(
        '<div class="gm-brief">'
        f'<div class="gm-brief-kicker">{html.escape(plan.direction)}</div>'
        f'<div class="gm-brief-title">{html.escape(brief_title)}</div></div>',
        unsafe_allow_html=True,
    )
    primary, secondary = st.columns([1.45, 1])
    if needs_insurance:
        primary.button(
            f"Find {next_position} waiver help", type="primary", use_container_width=True,
            on_click=_navigate_filtered, args=("Moves", "Waivers", "waiver_position", next_position),
        )
        secondary.button(
            f"Explore {next_position} trades", use_container_width=True,
            on_click=_navigate_filtered, args=("Moves", "Upgrade", "recommendation_position", next_position),
        )
    else:
        primary.button(
            f"Find a {next_position} upgrade", type="primary", use_container_width=True,
            on_click=_navigate_filtered, args=("Moves", "Upgrade", "recommendation_position", next_position),
        )
        secondary.button(
            f"Check {next_position} waivers", use_container_width=True,
            on_click=_navigate_filtered, args=("Moves", "Waivers", "waiver_position", next_position),
        )
    with st.expander("See the full action plan"):
        for number, action in enumerate(plan.actions, 1):
            st.markdown(f"**{number}.** {action}")
    if is_redraft or plan.protect or plan.shop:
        protect_label = "Keep in your weekly plans" if is_redraft else "Core to protect"
        protect_copy = "Prioritize these players when setting your lineup." if is_redraft else "Build around these foundational assets."
        protect_players = plan.protect
        if is_redraft:
            starter_ids = {player.id for player in lineup.starters}
            protect_players = tuple(player for player in protect_players if player.id in starter_ids)
        shop_label = "Roster priority" if is_redraft else "Test the market"
        shop_copy = (
            "Look for an option you can use when a starter is out." if needs_insurance
            else "Look for a player who can earn a starting spot."
        ) if is_redraft else "Price-check these players; a move is optional."
        protect_chips = "".join(
            f'<span class="player-chip">{html.escape(player.name)}</span>' for player in protect_players
        )
        shop_chips = "".join(
            f'<span class="player-chip">{html.escape(player.name)}</span>' for player in plan.shop
        ) or '<span class="player-chip">No urgent sell window</span>'
        if is_redraft:
            priority = f"{next_position} depth" if needs_insurance else f"{next_position} upgrade"
            shop_chips = f'<span class="player-chip">{html.escape(priority)}</span>'
        protect_panel = (
            f'<div class="strategy-panel protect"><div class="strategy-label">{protect_label}</div>'
            f'<div class="strategy-copy">{protect_copy}</div><div class="player-chips">{protect_chips}</div></div>'
            if protect_chips else ""
        )
        _section("Roster strategy")
        st.markdown(
            '<div class="strategy-grid">'
            f'{protect_panel}'
            f'<div class="strategy-panel shop"><div class="strategy-label">{shop_label}</div>'
            f'<div class="strategy-copy">{shop_copy}</div><div class="player-chips">{shop_chips}</div></div>'
            '</div>',
            unsafe_allow_html=True,
        )
    st.button("Review full roster", use_container_width=True, on_click=_navigate, args=("Plan", "Roster"))
    settings = " · ".join(filter(None, [league.scoring.upper(), "Superflex" if league.superflex else "1QB", "TE Premium" if league.te_premium else None]))
    schedule = f" · Schedule difficulty {context.schedule_difficulty}/100" if context.schedule_difficulty is not None else ""
    deadline = f" · {context.deadline_status}" if context.deadline_status != "No deadline" else ""
    with st.expander("League context"):
        st.caption(f"{settings}  |  PF rank #{context.points_rank or '—'} · Asset rank #{context.asset_rank} · Biggest need {biggest_need}{schedule}{deadline} · Best lineup {lineup.projected_points:.1f}")
    with st.expander("Data sources and limitations"):
        for source in league.source_health:
            icon = "✓" if source.level == "ready" else "!" if source.level == "limited" else "×"
            st.markdown(f"**{icon} {source.source}** — {source.detail}")
        for issue in readiness.issues:
            st.caption(issue)


def rosters(league: League) -> None:
    _page_header("Team room", "Roster", "Review your projected starters, available backups, and injury coverage.")
    options = {_team_label(roster, league): roster for roster in league.rosters}
    scope = st.segmented_control("Roster scope", ["My team", "League team"], default="My team", label_visibility="collapsed")
    if scope == "My team":
        selected = next(roster for roster in league.rosters if roster.team_id == league.my_team_id)
    else:
        other_options = {label: roster for label, roster in options.items() if roster.team_id != league.my_team_id}
        selected = other_options[st.selectbox("Choose a team", other_options)]
    active_players = active_roster_players(selected)
    lineup = optimize_lineup(active_players, league)
    resilience = depth_profile(active_players, league, lineup)
    is_dynasty = league.mode != "redraft"

    reserve_groups = (
        ("IR", selected.reserve_player_ids),
        ("Taxi", selected.taxi_player_ids),
    )
    reserve = [
        (label, player)
        for label, ids in reserve_groups
        for player in selected.players if player.id in ids
    ]
    tabs = ["Projected lineup", "Bench"]
    if reserve:
        tabs.append("IR & taxi" if selected.taxi_player_ids else "Injured reserve")
    roster_view = st.segmented_control("Roster view", tabs, default=tabs[0], label_visibility="collapsed") or tabs[0]

    if roster_view == "Projected lineup":
        rows = lineup.slots
        summary = f"{lineup.projected_points:.1f} total PPG"
    elif roster_view == "Bench":
        rows = tuple((player.position, player) for player in lineup.bench)
        summary = f"{resilience.label} depth · {resilience.playable_backups} playable backups"
    else:
        rows = reserve
        summary = f"{len(reserve)} {'player' if len(reserve) == 1 else 'players'}"

    with st.container(key="roster_sheet"):
        st.markdown(
            f'<div class="roster-sheet-heading"><h2>{roster_view}</h2>'
            f'<strong>{html.escape(summary)}</strong></div>',
            unsafe_allow_html=True,
        )
        if roster_view == "Bench":
            for warning in resilience.warnings:
                st.markdown(f'<div class="roster-warning">{html.escape(warning)}</div>', unsafe_allow_html=True)
        if not rows:
            st.caption("No starting slots are configured." if roster_view == tabs[0] else "No bench players.")
        for index, (slot, player) in enumerate(rows):
            with st.container(key=f"roster_row_{index}"):
                slot_column, name, projection = st.columns([1, 4, 2])
                slot_column.markdown(f'<span class="roster-slot">{html.escape(slot)}</span>', unsafe_allow_html=True)
                if player is None:
                    name.caption("Unfilled")
                    projection.markdown('<div class="roster-ppg">—</div>', unsafe_allow_html=True)
                    continue
                name.button(
                    player.name, key=f"roster_player_{selected.team_id}_{slot}_{player.id}",
                    type="tertiary", on_click=_open_player_card, args=(player.id,),
                )
                position = player.position if slot != player.position else ""
                metadata = " · ".join(part for part in (position, player.team, player.injury_status) if part)
                if metadata:
                    name.markdown(f'<div class="roster-player-meta">{html.escape(metadata)}</div>', unsafe_allow_html=True)
                if roster_view in tabs[:2]:
                    projection.markdown(
                        f'<div class="roster-ppg"><strong>{projected_points(player, league):.1f}</strong> <span>PPG</span></div>',
                        unsafe_allow_html=True,
                    )
                if is_dynasty and league.values_status == "live":
                    projection.markdown(
                        f'<div class="roster-ppg"><span>Market {format_value(player.value)}</span></div>',
                        unsafe_allow_html=True,
                    )

    with st.expander("Roster details"):
        metrics = [("Players", len(selected.players)), ("Resilience", f"{resilience.score}/100")]
        if is_dynasty:
            metrics.extend([
                ("Future picks", len(selected.draft_picks)),
                ("Total assets", format_value(selected.player_value + sum(
                    pick_profile(pick, league).adjusted_value for pick in selected.draft_picks
                )) if league.values_status == "live" else "—"),
            ])
        _stat_grid(metrics)
        for position, score in resilience.position_scores:
            st.caption(f"{position} resilience · {score}/100")
    if is_dynasty and selected.draft_picks:
        with st.expander(f"Draft capital · {len(selected.draft_picks)} picks"):
            for pick in selected.draft_picks:
                owner_note = "" if pick.original_owner == selected.team_id else f" · via Team {pick.original_owner}"
                profile = pick_profile(pick, league)
                leader = f" · led by {profile.top_prospects[0]}" if profile.top_prospects else ""
                st.write(f"**{pick.label} · {profile.projection}**{owner_note} · {format_value(profile.adjusted_value)} · {profile.class_outlook}{leader} · range {format_value(profile.low)}–{format_value(profile.high)} · {profile.confidence.lower()} pick confidence")
    _render_player_card_if_open(league)


def rankings(league: League) -> None:
    _page_header("League", "Competitive Outlook", "Compare league standings, scoring ranks, and modeled playoff odds.")
    contexts = build_contexts(league)
    mine = contexts[league.my_team_id]

    def rank_label(rank: int | None) -> str:
        return f"#{rank}" if rank is not None else "—"

    def playoff_label(odds: int | None) -> str:
        return f"{odds}%" if odds is not None else "—"

    _section(mine.roster.team_name)
    _stat_grid([
        ("Competitive rank", rank_label(mine.league_rank)),
        ("Record rank", rank_label(mine.record_rank)),
        ("Points rank", rank_label(mine.points_rank)),
        ("Modeled playoff odds", playoff_label(mine.playoff_probability)),
    ])

    lenses = ["Competitive", "Standings"]
    if league.values_status == "live":
        lenses.append("Assets")
    view = st.segmented_control("Sort teams by", lenses, default=lenses[0]) or lenses[0]
    rank_field = {"Competitive": "league_rank", "Standings": "record_rank", "Assets": "asset_rank"}[view]
    ranked = sorted(contexts.values(), key=lambda context: getattr(context, rank_field) or float("inf"))
    score_heading = "Asset score" if view == "Assets" else "Competitive score"
    rows = []
    for context in ranked:
        roster = context.roster
        is_mine = roster.team_id == league.my_team_id
        score = context.asset_score if view == "Assets" else context.power_score
        rows.append(
            f'<tr{" class=league-own-row" if is_mine else ""}>'
            f'<td>{rank_label(getattr(context, rank_field))}</td>'
            f'<th scope="row">{html.escape(roster.team_name)}'
            f'{"<small>My team</small>" if is_mine else f"<small>{html.escape(roster.owner_name)}</small>"}</th>'
            f'<td>{html.escape(roster.record) if roster.games_played else "—"}</td>'
            f'<td>{rank_label(context.points_rank)}</td>'
            f'<td>{playoff_label(context.playoff_probability)}</td>'
            f'<td>{score:.1f}</td></tr>'
        )
    st.markdown(
        '<div class="league-board" tabindex="0" role="region" aria-label="League rankings">'
        '<table><thead><tr><th scope="col">Rank</th><th scope="col">Team</th><th scope="col">Record</th>'
        '<th scope="col">Points rank</th><th scope="col">Playoff odds</th>'
        f'<th scope="col">{score_heading}</th></tr></thead><tbody>{"".join(rows)}</tbody></table></div>',
        unsafe_allow_html=True,
    )
    st.caption("Competitive rank uses the app’s team-strength score. Playoff odds are modeled estimates.")


def values(league: League) -> None:
    _page_header("Market", "Player Values", "Use market price as a negotiating baseline, then weigh range, tier, production, and your team context.")
    query = st.text_input("Search players", placeholder="Search name or NFL team")
    position = st.pills("Position", ["ALL", "QB", "RB", "WR", "TE"], default="ALL", key="values_position")
    unique_players = {player.id: player for roster in league.rosters for player in roster.players}.values()
    all_players = list(unique_players)
    position_ranks = {
        player.id: rank
        for player_position in ("QB", "RB", "WR", "TE", "K", "DEF")
        for rank, player in enumerate(
            sorted((item for item in all_players if item.position == player_position), key=lambda item: item.value, reverse=True),
            1,
        )
    }
    filtered = [
        player for player in all_players
        if (position == "ALL" or player.position == position)
        and (not query or query.lower() in player.name.lower() or query.lower() in player.team.lower())
    ]
    market_source = next((source for source in league.source_health if source.source == "FantasyCalc"), None)
    freshness = f" · refreshed {market_source.observed_at}" if market_source and market_source.observed_at else ""
    st.caption(
        f"{len(filtered)} rostered players · normalized FantasyCalc + Stats Guy market consensus"
        f" · exact-format source receives more weight in unusual league sizes{freshness}"
    )
    st.caption("Secondary market and TE-premium data from [Stats Guy Fantasy](https://statsguyfantasy.com/).")
    st.caption("Asset tiers are relative to this league's rostered market—not projected lineup roles. Negotiation bands are heuristic ranges for trade discussion, not statistical confidence intervals.")
    _section("Market board")
    for rank, player in enumerate(sorted(filtered, key=lambda item: item.value, reverse=True), 1):
        profile = value_profile(player, league)
        details, market, action = st.columns([5, 1.2, .8], vertical_alignment="center")
        details.markdown(
            f"**#{rank} · {player.name}**  \n{player.position}{position_ranks.get(player.id, '—')} · {player.team} · "
            f"Age {player.age or '—'} · {profile.tier} · range {format_value(profile.low)}–{format_value(profile.high)}"
            f"{f' · source disagreement {profile.source_disagreement:.0f}%' if profile.source_count > 1 else ' · single source'}"
        )
        _compact_value(market, "Market", format_value(player.value) if league.values_status == "live" else "—")
        action.button(":material/person_search:", key=f"market_player_{player.id}", help=f"Open {player.name} profile", on_click=_open_player_card, args=(player.id,))
    _render_player_card_if_open(league)


def projections(league: League) -> None:
    _page_header("Research", "Player Outlook", f"Week {league.current_week} · expected scoring range, recent role, and market disagreement")
    lens = st.segmented_control("Research lens", ["Weekly outlook", "Market signals"], default="Weekly outlook", label_visibility="collapsed")
    query = st.text_input("Search players", placeholder="Search player or NFL team", key="outlook_search")
    position = st.pills("Position", ["ALL", "QB", "RB", "WR", "TE"], default="ALL", key="edge_position")
    if lens == "Weekly outlook":
        sort_by = st.selectbox("Sort by", ["Expected points", "Ceiling", "Recent scoring"], label_visibility="collapsed")
        profiles = [
            item for item in compute_projection_profiles(league)
            if (position == "ALL" or item.player.position == position)
            and (not query or query.lower() in item.player.name.lower() or query.lower() in item.player.team.lower())
        ]
        key = {
            "Expected points": lambda item: item.expected_points,
            "Ceiling": lambda item: item.ceiling,
            "Recent scoring": lambda item: item.recent_fppg if item.recent_fppg is not None else -1,
        }[sort_by]
        profiles.sort(key=key, reverse=True)
        st.caption("Expected points blend the current provider projection with recent and season scoring evidence. The range describes observed scoring variability, not a guarantee.")
        st.caption(f"Showing {min(len(profiles), 50)} of {len(profiles)} matching players")
        _section("Weekly outlook")
        for item in profiles[:50]:
            with st.container(border=True):
                heading, confidence, action = st.columns([3, 1, .45], vertical_alignment="center")
                with heading:
                    _asset_heading(item.player.name, f"{item.player.position} · {item.player.team} · {item.role_trend} role")
                _compact_value(confidence, "Confidence", item.confidence)
                action.button(":material/person_search:", key=f"outlook_player_{item.player.id}", help=f"Open {item.player.name} profile", on_click=_open_player_card, args=(item.player.id,))
                _stat_grid([
                    ("Expected", f"{item.expected_points:.1f}"),
                    ("Floor–ceiling", f"{item.floor:.1f}–{item.ceiling:.1f}"),
                    ("Recent FPPG", f"{item.recent_fppg:.1f}" if item.recent_fppg is not None else "—"),
                ])
                with st.expander("Projection evidence"):
                    for evidence in item.evidence:
                        st.write(f"• {evidence}")
        _render_player_card_if_open(league)
        return
    recommendation = st.pills("Signal", ["ALL", "MODEL WELL ABOVE MARKET", "MODEL ABOVE MARKET", "MARKET ALIGNED", "MARKET ABOVE MODEL", "MARKET WELL ABOVE MODEL", "LOW CONFIDENCE"], default="ALL")
    results = [item for item in compute_projections(league) if (position == "ALL" or item.player.position == position) and (recommendation == "ALL" or item.recommendation == recommendation) and (not query or query.lower() in item.player.name.lower() or query.lower() in item.player.team.lower())]
    if not league.player_stats:
        st.warning("Season production is unavailable; results currently use neutral production and role scores.")
    st.caption("Signals describe disagreement between current production/role evidence and market rank. They are not buy or sell instructions.")
    st.caption(f"{len(results)} players match these signals")
    _section("Opportunity board")
    for item in results:
        with st.container(border=True):
            heading, signal = st.columns([3, 1])
            with heading:
                _asset_heading(item.player.name, f"{item.player.position} · {item.player.team} · Age {item.player.age or '—'}")
            signal.markdown(f'<div style="text-align:right"><span class="signal">{html.escape(item.recommendation)}</span></div>', unsafe_allow_html=True)
            _stat_grid([("Role/production rank", item.edge_score), ("Market rank", item.market_score), ("Rank gap", f"{item.edge_delta:+d}")])
            if item.signals:
                with st.expander("Why"):
                    for signal_text in item.signals:
                        st.write(f"• {signal_text}")
            st.button("Open player profile", key=f"signal_player_{item.player.id}", on_click=_open_player_card, args=(item.player.id,))
    _render_player_card_if_open(league)


def diagnostics(league: League) -> None:
    _page_header("System health", "Data Diagnostics", "See exactly which evidence is available, stale, incomplete, or limiting recommendation confidence.")
    report = build_diagnostic_report(league)
    if report.level == "Healthy":
        st.success(f"{report.level} · {report.score}/100")
    elif report.level == "Usable with limits":
        st.warning(f"{report.level} · {report.score}/100")
    else:
        st.error(f"{report.level} · {report.score}/100")
    _section("Coverage")
    for index in range(0, len(report.metrics), 3):
        _stat_grid(report.metrics[index:index + 3])
    _section("Provider status")
    for source in league.source_health:
        icon = "✓" if source.level == "ready" else "!" if source.level == "limited" else "×"
        st.markdown(f"**{icon} {source.source}** — {source.detail}")
    if report.issues:
        _section("Limits to account for")
        for issue in report.issues:
            st.write(f"• {issue}")
    if report.strengths:
        with st.expander("Healthy checks"):
            for strength in report.strengths:
                st.write(f"✓ {strength}")
    backtest = backtest_projection_model(league)
    _section("Projection validation")
    if backtest.samples:
        _stat_grid([
            ("Walk-forward samples", backtest.samples),
            ("Blended MAE", f"{backtest.blended_mae:.2f}"),
            ("Vs baseline", f"{backtest.improvement:+.1%}"),
            ("Direction correct", f"{backtest.directional_accuracy:.0%}"),
        ])
        st.caption(f"{backtest.readiness}. Each week is predicted only from earlier completed weeks; future results are never included.")
        with st.expander("Accuracy by position"):
            for item in backtest.by_position:
                st.write(f"**{item.position}** · {item.samples} samples · {item.blended_mae:.2f} MAE · {item.improvement:+.1%} vs season-average baseline")
    else:
        st.info("At least four completed weekly stat lines per player are needed before walk-forward projection validation is available.")
    replay = backtest_recommendation_model(league)
    _section("Recommendation replay")
    if replay.samples:
        _stat_grid([
            ("Upgrade replays", replay.samples),
            ("Positive next week", f"{replay.success_rate:.0%}"),
            ("Actual lineup lift", f"{replay.average_actual_lift:+.2f}"),
            ("Predicted lift", f"{replay.average_predicted_lift:+.2f}"),
            ("False positives", f"{replay.false_positive_rate:.0%}"),
            ("Role failures", f"{replay.role_failure_rate:.0%}"),
        ])
        st.caption(
            f"{replay.readiness}. Walk-forward replay uses only earlier scoring to identify same-position lineup upgrades, "
            "then measures the following week's optimized lineup. Historical prices and manager acceptance are not reconstructed."
        )
        with st.expander("Replay by position"):
            for item in replay.by_position:
                st.write(
                    f"**{item.position}** · {item.samples} replays · {item.success_rate:.0%} positive · "
                    f"{item.average_actual_lift:+.2f} actual lineup points · {item.false_positive_rate:.0%} false positives"
                )
    else:
        st.info("Recommendation replay needs at least four completed weeks for multiple rostered players at the same position.")
    st.caption("Refresh the league from the top navigation after injuries, waivers, trades, or scoring corrections.")


def recommendations(league: League) -> None:
    league = _calibrated_trade_league(league)
    _page_header("Championship strategy", "Upgrade Center", "Find trades that improve your lineup and compare what each one costs.")
    risk_profile = st.segmented_control(
        "Risk preference", ["Conservative", "Balanced", "Aggressive"], default="Balanced",
        help="Conservative protects depth; Aggressive prioritizes starter and playoff upside.",
    )
    risk_profile = risk_profile or "Balanced"
    position = st.pills("Target position", ["ALL", "QB", "RB", "WR", "TE"], default="ALL", key="recommendation_position")
    with st.expander("Advanced search"):
        show_experimental = st.toggle(
            "Show low-confidence experiments",
            value=False,
            help="Show D-grade packages and recommendations scoring below 55/100.",
        )
        build_ladders = position == "ALL" and st.toggle(
            "Build multi-step trade ladders",
            value=False,
            help="Optional second-stage search. Direct recommendations load without waiting for this additional work.",
            key="build_trade_ladders",
        )
    if league.trade_deadline_week is not None and league.current_week > league.trade_deadline_week and any(roster.games_played for roster in league.rosters):
        st.info(f"Your week {league.trade_deadline_week} trade deadline has passed. Trade Finder is paused so it does not present unavailable moves.")
        return
    loading_slot = st.empty()
    loading_slot.markdown(
        '<div class="search-loading"><span class="search-spinner"></span><div>'
        '<strong>Building your upgrade plan…</strong>'
        '<span>Screening market-balanced packages and fully modeling the strongest direct deals.</span>'
        '</div></div>',
        unsafe_allow_html=True,
    )
    all_ideas, search_performance, _cache_hit = _cached_trade_finder(
        league, None if position == "ALL" else position, risk_profile, TRADE_FINDER_CACHE_VERSION,
    )
    trade_ladders: list[object] = []
    if build_ladders:
        ladder_loading = st.empty()
        ladder_loading.markdown(
            '<div class="search-loading"><span class="search-spinner"></span><div>'
            '<strong>Building conditional trade ladders…</strong>'
            '<span>Testing whether a safe first move can unlock a second upgrade.</span>'
            '</div></div>',
            unsafe_allow_html=True,
        )
        generated_ladders, _ladder_cache_hit = _cached_goal_directed_generation(
            "trade-ladder-v2", league, "portfolio", risk_profile,
            lambda: generate_trade_ladders(league, list(all_ideas), risk_profile=risk_profile),
        )
        trade_ladders = list(generated_ladders)
        ladder_loading.empty()
    loading_slot.empty()
    ideas = [
        idea for idea in all_ideas
        if show_experimental
        or (
            idea.confidence != "D"
            and idea.score >= 55
            and not _idea_rejected_by_final_review(idea)
        )
    ]
    if not ideas:
        st.info(
            "No package cleared final review for this risk profile. Holding is preferable to forcing a trade; "
            "enable low-confidence experiments only if you want to inspect the rejected near-misses."
        )
        st.caption(
            f"{search_performance.team_diagnosis or 'Team strategy'} · "
            f"{search_performance.packages_evaluated} packages screened · "
            f"{search_performance.full_evaluations} fully simulated · "
            f"{search_performance.viable_candidates} viable before final review · "
            f"{search_performance.elapsed_ms:,} ms"
        )
        with st.expander("Recommendation funnel"):
            for reason, count in search_performance.rejection_counts:
                st.write(f"**{count}** · {reason}")
        with st.expander("Why no deal cleared the gates"):
            for note in recommendation_search_notes(league, None if position == "ALL" else position):
                st.write(f"• {note}")
        return
    objective = "ALL"
    objectives = list(dict.fromkeys(idea.objective for idea in ideas))
    if len(objectives) > 1:
        objective = st.pills("Move objective", ["ALL", *objectives], default="ALL", key="recommendation_objective")
        if objective != "ALL":
            ideas = [idea for idea in ideas if idea.objective == objective]
    if not ideas:
        st.info("No package matches that move objective and position. Choose another filter to see the available shortlist.")
        return
    qualified_ideas = [
        idea for idea in ideas
        if idea.tier != "Exploratory" and idea.confidence in {"A", "B"} and idea.evaluation.acceptance_score >= 48
    ]
    actionable_ideas = qualified_ideas[:5]
    alternative_ideas = qualified_ideas[5:8]
    review_ideas = [idea for idea in ideas if idea not in qualified_ideas and idea.confidence != "D"][:3]
    experimental_ideas = [idea for idea in ideas if idea.confidence == "D"][:2]
    ideas = actionable_ideas + alternative_ideas + review_ideas + experimental_ideas
    actionable = len(actionable_ideas)
    alternatives = len(alternative_ideas)
    review = len(review_ideas)
    experimental = sum(idea.confidence == "D" for idea in ideas)
    if actionable:
        summary = f"{actionable} shortlisted"
        if alternatives:
            summary += f" · {alternatives} actionable alternative{'s' if alternatives != 1 else ''}"
        if review:
            summary += f" · {review} exploratory"
        if experimental:
            summary += f" · {experimental} experimental"
        st.caption(summary)
    else:
        st.warning(f"No best-fit or {risk_profile.lower()} option surfaced. Showing {review} exploratory candidate{'s' if review != 1 else ''} with the tradeoffs exposed.")
    my_team = next(roster for roster in league.rosters if roster.team_id == league.my_team_id)
    my_context = build_contexts(league)[my_team.team_id]
    rank_detail = " · ".join(filter(None, [
        f"Record #{my_context.record_rank}" if my_context.record_rank is not None else None,
        f"Competitive #{my_context.league_rank}",
        f"Points #{my_context.points_rank}" if my_context.points_rank is not None else None,
        f"Assets #{my_context.asset_rank}",
    ]))
    with st.expander("Search details"):
        st.write(f"**{search_performance.team_diagnosis or 'Team strategy'}**")
        st.caption(rank_detail)
        st.caption(f"Search profile: {search_performance.packages_evaluated} packages screened · {search_performance.full_evaluations} fully simulated · {search_performance.viable_candidates} viable before diversification · {search_performance.elapsed_ms:,} ms · cached until league data changes")
        if search_performance.rejection_counts:
            for reason, count in search_performance.rejection_counts:
                st.write(f"**{count}** · {reason}")
        else:
            st.caption("No candidate rejection details were recorded.")
    if objective == "ALL" and build_ladders:
        with st.expander(f"Multi-step trade ladders · {len(trade_ladders)}"):
            _render_multi_step_paths(trade_ladders, portfolio=True)
    outgoing_assets = [
        (f"player:{player.id}", player.name)
        for idea in ideas for player in idea.send_players
    ] + [
        (f"pick:{pick.year}:{pick.round}:{pick.original_owner}", pick.label)
        for idea in ideas for pick in idea.send_picks
    ]
    repeated_assets = sorted({label for key, label in outgoing_assets if sum(item_key == key for item_key, _ in outgoing_assets) > 1})
    if repeated_assets:
        st.info(f"Alternative plans—not a combined shopping list: {', '.join(repeated_assets)} is reused across multiple ideas. Complete at most one of those deals, then refresh the plan.")

    def rejected_by_final_review(idea: Recommendation) -> bool:
        if idea in actionable_ideas or idea in alternative_ideas:
            return False
        return _idea_rejected_by_final_review(idea)

    every_visible_idea_rejected = bool(ideas) and all(rejected_by_final_review(idea) for idea in ideas)
    section_title = "Best available deals" if actionable else "Rejected by final review" if every_visible_idea_rejected else "Exploratory tradeoffs"
    _section(section_title)
    offer_labels = []
    for index, offer in enumerate(ideas, 1):
        received = [player.name for player in offer.receive_players] + [pick.label for pick in offer.receive_picks]
        status = (
            "Shortlisted" if offer in actionable_ideas else "Alternative" if offer in alternative_ideas
            else "Not advised" if rejected_by_final_review(offer) else "Exploratory"
        )
        offer_labels.append(f"{index}. {', '.join(received) or offer.partner.team_name} · {status}")

    if not ideas:
        return
    picker_key = f"upgrade_offer_{hash((league.id, league.imported_at, risk_profile, position, objective, tuple(offer_labels)))}"
    current = st.session_state.get(picker_key, 0)

    def select_offer(index: int) -> None:
        _close_player_card()
        st.session_state[picker_key] = index

    if len(ideas) > 1:
        current = st.segmented_control(
            "Trade offer", range(len(ideas)), default=0, format_func=lambda index: str(index + 1),
            key=picker_key, on_change=_close_player_card,
        ) or 0
        st.caption(offer_labels[current])
        previous, next_offer = st.columns(2)
        previous.button("Previous trade", icon=":material/chevron_left:", disabled=current == 0,
                        on_click=select_offer, args=(current - 1,), use_container_width=True)
        next_offer.button("Next trade", icon=":material/chevron_right:", disabled=current == len(ideas) - 1,
                          on_click=select_offer, args=(current + 1,), use_container_width=True)
    idea_index, idea = current, ideas[current]
    with st.container(border=True, key=f"recommendation_card_{idea_index}"):
        is_actionable = idea in actionable_ideas
        is_alternative = idea in alternative_ideas
        championship_delta = None
        if idea.evaluation.championship_probability_before is not None:
            championship_delta = idea.evaluation.championship_probability_after - idea.evaluation.championship_probability_before
        weak_exploratory = rejected_by_final_review(idea)
        tier_label = (
            idea.tier if is_actionable
            else f"Alternative · {idea.tier}" if is_alternative
            else "Not advised · exploratory" if weak_exploratory
            else "Exploratory"
        )
        tier_kind = "accent" if is_actionable else "neutral" if is_alternative else "danger" if weak_exploratory else "warning"
        evidence_kind = "accent" if idea.confidence == "A" else "neutral" if idea.confidence == "B" else "warning" if idea.confidence == "C" else "danger"
        _badges([(tier_label, tier_kind), (f"Evidence {idea.confidence}", evidence_kind), (idea.objective, "neutral")])
        heading, score = st.columns([3, 1])
        with heading:
            _asset_heading(idea.partner.team_name, idea.reason)
        quality_label = "Strong idea" if idea.score >= 75 else "Good idea" if idea.score >= 60 else "Review carefully" if idea.score >= 50 else "Weak idea"
        if weak_exploratory:
            _compact_value(score, "Final review", "PASS")
        else:
            _compact_value(score, quality_label, f"{idea.score}/100")
        sends = [player.name for player in idea.send_players] + [pick.label for pick in idea.send_picks]
        receives = [player.name for player in idea.receive_players] + [pick.label for pick in idea.receive_picks]
        package_key = f"finder_{idea.partner.team_id}_{idea.objective}_{'_'.join(player.id for player in idea.send_players)}_{'_'.join(player.id for player in idea.receive_players)}"
        _interactive_deal_package(
            idea.send_players, idea.receive_players, idea.send_picks, idea.receive_picks, package_key, league,
        )
        playoff_gain = idea.evaluation.lineup_a.playoff_points_gained
        remaining_gain = idea.evaluation.lineup_a.remaining_season_points_gained
        fairness = idea.evaluation.fairness
        market_balance = balance_label(fairness)
        partner_fit = "Strong" if idea.evaluation.acceptance_score >= 65 else "Neutral" if idea.evaluation.acceptance_score >= 48 else "Difficult"
        score_range = f"{idea.score_low}–{idea.score_high}" if idea.score_high else str(idea.score)
        team_case = "High upside" if idea.team_value_score >= 80 else "Moderate upside" if idea.team_value_score >= 62 else "Limited upside"
        market_case = "Favorable cost" if fairness >= 8 else "Expensive cost" if fairness <= -8 else "Near-neutral cost"
        feasibility = "Strong" if idea.evaluation.acceptance_score >= 65 else "Workable" if idea.evaluation.acceptance_score >= 48 else "Difficult"
        if weak_exploratory:
            failure_reasons = []
            if championship_delta is not None and championship_delta <= -5:
                failure_reasons.append("the season-outcome scenario moves backward")
            if idea.evaluation.acceptance_score < 40:
                failure_reasons.append("the partner fit is unlikely to support the offer")
            if idea.score < 55:
                failure_reasons.append("the evidence-adjusted case is too weak")
            verdict_reason = "; ".join(failure_reasons) or "the final quality gates did not clear"
            st.markdown(
                f'<div class="final-verdict"><strong>Pass on this version</strong><span>{html.escape(verdict_reason.capitalize())}.</span></div>',
                unsafe_allow_html=True,
            )
        _stat_grid([
            ("This week", f"{idea.evaluation.lineup_a.points_gained:+.1f} PPG"),
            ("ROS weekly average", f"{remaining_gain:+.1f} PPG" if remaining_gain is not None else "Unavailable"),
            ("Playoff weekly average", f"{playoff_gain:+.1f} PPG" if playoff_gain is not None else "Unavailable"),
        ])
        downside_key = (
            "trade-projection-downside", league.id, league.imported_at, league.current_week, my_team.team_id,
            tuple(player.id for player in idea.send_players), tuple(player.id for player in idea.receive_players),
        )
        (downside, capped_players), _ = _shared_generation_cache(
            downside_key,
            lambda: trade_projection_downside(my_team, list(idea.send_players), list(idea.receive_players), league),
        )
        if downside is not None:
            horizons = [
                ("This week", idea.evaluation.lineup_a.points_gained, downside.points_gained),
                ("Rest of season", remaining_gain, downside.remaining_season_points_gained),
                ("Playoffs", playoff_gain, downside.playoff_points_gained),
            ]
            flips = [label for label, base, lower in horizons if base is not None and lower is not None and base > 0 >= lower]
            if flips:
                names = ", ".join(name for name, _ in capped_players)
                st.warning(f"Projection-sensitive · {', '.join(flips)} gain disappears with lower scoring from {names}.")
            with st.expander("Projection downside"):
                st.table([
                    {"Lineup horizon": label, "Base": f"{base:+.1f} PPG", "Downside": f"{lower:+.1f} PPG"}
                    for label, base, lower in horizons if base is not None and lower is not None
                ])
                st.caption("Incoming projections are capped at the lower of season and last-three-game scoring averages, then the lineup is reoptimized.")
                st.caption("Caps applied · " + " · ".join(f"{name} {cap:.1f} PPG" for name, cap in capped_players))
        else:
            with st.expander("Projection downside"):
                st.caption("No projections were lowered. The check needs at least three logged games and a projection above the scoring cap.")
        if idea.cautions:
            _risk_callout(idea.cautions[0], len(idea.cautions) - 1)
        elif idea.evaluation.lineup_a.depth_change < 0:
            _risk_callout("The move reduces roster resilience.")
        else:
            _risk_callout("Projections and player availability can change before kickoff.")
        with st.expander("Before and after roster impact"):
            if idea.evaluation.championship_probability_before is not None:
                title_delta = championship_delta or 0
                playoff_delta = idea.evaluation.playoff_probability_after - idea.evaluation.playoff_probability_before
                scenario_label = (
                    "high-variance championship signal improves" if title_delta >= 5
                    else "high-variance championship signal declines" if title_delta <= -5
                    else "playoff qualification improves; championship signal remains flat" if playoff_delta >= 5
                    else "playoff qualification declines; championship signal remains flat" if playoff_delta <= -5
                    else "no material season-outcome movement"
                )
                playoff_text = "playoff odds already near-certain" if idea.evaluation.playoff_probability_before >= 95 else f"playoffs {idea.evaluation.playoff_probability_before:.0f}% → {idea.evaluation.playoff_probability_after:.0f}%"
                st.caption(
                    f"Outlook · {playoff_text} · title {idea.evaluation.championship_probability_before:.0f}% → "
                    f"{idea.evaluation.championship_probability_after:.0f}% · {scenario_label} · directional"
                )
            impact = idea.evaluation.lineup_a
            st.write(f"**New starters:** {', '.join(impact.new_starters) or 'No change'}")
            st.write(f"**Outgoing starters:** {', '.join(impact.outgoing_starters) or 'None'}")
            st.write(f"**Internal replacements:** {', '.join(impact.internal_replacements) or 'None needed'}")
            st.write(f"**Displaced to bench:** {', '.join(impact.displaced_starters) or 'None'}")
            st.write(f"**Depth change:** {impact.depth_change:+.1f}")
            if impact.coverage_warnings:
                st.warning("Coverage after trade: " + "; ".join(impact.coverage_warnings))
        with st.expander("Evidence and cautions"):
            _decision_strip([
                ("Team impact", team_case),
                ("Deal feasibility", feasibility),
                ("Market cost", market_case),
            ], muted=weak_exploratory)
            st.caption(
                f"Deal context · {market_balance} market · {partner_fit.lower()} partner fit · "
                f"{idea.evaluation.lineup_a.depth_change:+.0f} depth · {score_range} confidence"
            )
            st.markdown(f"**Evidence grade {idea.confidence}**")
            for item in idea.confidence_reasons:
                st.write(f"• {item}")
            st.markdown("**Score breakdown**")
            for label, contribution in idea.score_breakdown:
                st.write(f"{label}: {contribution:+.1f}")
            st.markdown("**Evidence**")
            for item in idea.evidence:
                st.write(f"✓ {item}")
            for item in idea.cautions:
                st.write(f"! {item}")
            if not idea.cautions:
                st.caption("No additional quality-gate cautions were triggered.")
        simulator_label = "Stress-test in Trade Simulator" if weak_exploratory else "Open in Trade Simulator"
        simulator, journal = st.columns([3, 2])
        simulator.button(
            simulator_label,
            type="primary" if is_actionable else "secondary",
            key=f"open-{idea.partner.team_id}-{sends}-{receives}",
            use_container_width=True,
            on_click=_load_recommendation,
            args=(idea,),
        )
        if journal.button("Save to journal", key=f"save-idea-{idea.partner.team_id}-{sends}-{receives}", use_container_width=True):
            decision = trade_snapshot(
                league, my_team, idea.partner, idea.send_players, idea.receive_players,
                idea.send_picks, idea.receive_picks, idea.evaluation, my_context,
                source="trade_finder", confidence=idea.confidence, score=idea.score,
                score_breakdown=idea.score_breakdown,
            )
            try:
                save_decision(current_user_id(), decision)
                st.success("Recommendation saved with its model snapshot.")
            except StorageError as exc:
                st.error(str(exc))
    _render_player_card_if_open(league)


def _render_multi_step_paths(paths: list[object], portfolio: bool = False) -> None:
    if not paths:
        return
    _section("Best trade ladders" if portfolio else "Two-step acquisition paths")
    st.caption(
        "Each ladder safely improves the roster in step one, then recycles an acquired asset into another upgrade. "
        "Complete and refresh after each move—step two is a conditional path, not a simultaneous offer."
        if portfolio else
        "Execute step two only after step one completes. Each first move is scored for whether it remains defensible if the target deal falls through."
    )
    for index, path in enumerate(paths, 1):
        with st.container(border=True):
            first_send = [player.name for player in path.first.send_players] + [pick.label for pick in path.first.send_picks]
            first_receive = [player.name for player in path.first.receive_players] + [pick.label for pick in path.first.receive_picks]
            second_send = [player.name for player in path.second.send_players] + [pick.label for pick in path.second.send_picks]
            second_receive = [player.name for player in path.second.receive_players] + [pick.label for pick in path.second.receive_picks]
            title = (
                f"{index}. Improve, then recycle {path.intermediary.name}"
                if portfolio else f"{index}. Acquire {path.intermediary.name}, then convert"
            )
            playoff_copy = f"{path.final_playoff_delta:+.1f} playoff PPG" if path.final_playoff_delta is not None else "Playoff impact unavailable"
            st.markdown(
                '<div class="ladder-callout">'
                f'<div class="ladder-callout-copy"><strong>{html.escape(title)}</strong>'
                f'Execution risk: {html.escape(path.execution_risk)} · Step one remains safe if the follow-up falls through</div>'
                f'<div class="ladder-score">{path.score}/100</div></div>'
                '<div class="ladder-map">'
                '<div class="ladder-node"><div class="ladder-kicker">Current roster</div>'
                f'<div class="ladder-title">Starting point</div><div class="ladder-meta">Preserve optionality</div></div>'
                '<div class="ladder-arrow">→</div>'
                '<div class="ladder-node action"><div class="ladder-kicker">Do now · Step 1</div>'
                f'<div class="ladder-title">Receive {html.escape(", ".join(first_receive))}</div>'
                f'<div class="ladder-meta">Send {html.escape(", ".join(first_send))}<br>{html.escape(path.first.partner.team_name)} · fit {path.first.evaluation.acceptance_score}/100</div></div>'
                '<div class="ladder-arrow">→</div>'
                '<div class="ladder-node conditional"><div class="ladder-kicker">Conditional · Step 2</div>'
                f'<div class="ladder-title">Receive {html.escape(", ".join(second_receive))}</div>'
                f'<div class="ladder-meta">Recycle {html.escape(", ".join(second_send))}<br>{html.escape(path.second.partner.team_name)} · fit {path.second.evaluation.acceptance_score}/100</div></div>'
                '<div class="ladder-arrow">→</div>'
                '<div class="ladder-node final"><div class="ladder-kicker">Final roster</div>'
                f'<div class="ladder-title">{path.final_lineup_delta:+.1f} lineup PPG</div>'
                f'<div class="ladder-meta">{html.escape(playoff_copy)}<br>Recalculate after step one</div></div>'
                '</div>',
                unsafe_allow_html=True,
            )
            _stat_grid([
                ("Final lineup", f"{path.final_lineup_delta:+.1f}"),
                ("Final playoffs", f"{path.final_playoff_delta:+.1f}" if path.final_playoff_delta is not None else "—"),
                ("Stop after step 1", "Safe" if path.stop_after_step_one_safe else "Risky"),
            ])
            if not path.stop_after_step_one_safe:
                st.warning("Step one is not attractive enough as a standalone move. Treat this as an aggressive, coordinated path only.")
            st.button(
                "Open step 1 in Trade Simulator", key=f"path-open-{path.intermediary.id}-{index}",
                use_container_width=True, on_click=_load_recommendation, args=(path.first,),
            )


def _sell_seeker(league: League, my_team: Roster, risk_profile: str) -> None:
    roster_players = {player.id: player for player in tradable_roster_players(my_team) if player.position in {"QB", "RB", "WR", "TE"}}
    player_id = st.selectbox(
        "Player to move", options=sorted(roster_players, key=lambda item: roster_players[item].name),
        index=None, placeholder="Search your roster",
        format_func=lambda item: f"{roster_players[item].name} · {roster_players[item].position} · Value {roster_players[item].value:.0f}{_asset_slot_note(my_team, item)}",
    )
    if player_id is None:
        st.caption("Select a player from your depth chart to find the best destinations and returns.")
        return
    player = roster_players[player_id]
    with st.spinner(f"Finding markets for {player.name}…"):
        generated, _cache_hit = _cached_goal_directed_generation(
            "sell-survival-v5", league, player_id, risk_profile,
            lambda: generate_sell_offers(league, player_id, risk_profile=risk_profile),
        )
        offers, performance = generated
    st.markdown(
        f'<div class="insight"><strong>Move {html.escape(player.name)} · {html.escape(player.position)}</strong><br>'
        f'Market value {player.value:.0f} · {html.escape(risk_profile)} return construction</div>', unsafe_allow_html=True,
    )
    st.caption(f"{performance.packages_evaluated} returns evaluated · {performance.viable_candidates} viable · {performance.elapsed_ms:,} ms")
    if not offers:
        st.warning("No destination currently returns enough team value while clearing market, partner-fit, and roster-safety checks.")
        with st.expander("What blocked the exits"):
            for reason, count in performance.rejection_counts:
                st.write(f"**{count}** · {reason}")
        return
    _section("Best destinations")
    my_context = build_contexts(league)[my_team.team_id]
    for index, idea in enumerate(offers, 1):
        with st.container(border=True):
            endorsed, review_reason = _idea_final_review(idea)
            _badges([
                (idea.tier if endorsed else "Review only", "accent" if endorsed else "warning"),
                (f"Evidence {idea.confidence}", "accent" if idea.confidence == "A" else "neutral" if idea.confidence == "B" else "warning"),
                (idea.objective, "neutral"),
            ])
            heading, score = st.columns([3, 1])
            with heading:
                _asset_heading(f"{index}. {idea.partner.team_name}", idea.reason)
            _compact_value(score, "Overall" if endorsed else "Idea quality", f"{idea.score}/100")
            receives = [asset.name for asset in idea.receive_players] + [pick.label for pick in idea.receive_picks]
            _interactive_deal_package(
                idea.send_players, idea.receive_players, idea.send_picks, idea.receive_picks,
                f"seller_{player.id}_{index}", league,
            )
            if not endorsed:
                _final_verdict(review_reason)
            _decision_strip([
                ("Current lineup", f"{idea.evaluation.lineup_a.points_gained:+.1f} PPG"),
                ("Partner fit", "Strong" if idea.evaluation.acceptance_score >= 65 else "Workable" if idea.evaluation.acceptance_score >= 48 else "Difficult"),
                ("Market", balance_label(idea.evaluation.fairness)),
            ], muted=not endorsed)
            if idea.cautions:
                _risk_callout(idea.cautions[0], len(idea.cautions) - 1)
            st.button(
                "Open in Trade Simulator" if endorsed else "Stress-test in Trade Simulator",
                type="primary" if endorsed else "secondary",
                key=f"sell-open-{player.id}-{index}", use_container_width=True,
                on_click=_load_recommendation, args=(idea,),
            )
            if st.button("Save to journal", key=f"sell-save-{player.id}-{index}", use_container_width=True):
                decision = trade_snapshot(
                    league, my_team, idea.partner, idea.send_players, idea.receive_players,
                    idea.send_picks, idea.receive_picks, idea.evaluation, my_context,
                    source="player_seller", confidence=idea.confidence, score=idea.score,
                    score_breakdown=idea.score_breakdown,
                )
                try:
                    save_decision(current_user_id(), decision)
                    st.success("Sell option saved with its model snapshot.")
                except StorageError as exc:
                    st.error(str(exc))
    _render_player_card_if_open(league)


def player_seeker(league: League) -> None:
    league = _calibrated_trade_league(league)
    _page_header("Goal-directed trades", "Player Seeker", "Acquire an exact target, build a safe two-step path, or find the best market for a player you want to move.")
    my_team = next(roster for roster in league.rosters if roster.team_id == league.my_team_id)
    mode = st.segmented_control("Objective", ["Acquire", "Move"], default="Acquire", key="seeker_objective")
    risk_profile = st.segmented_control(
        "Offer style", ["Conservative", "Balanced", "Aggressive"], default="Balanced",
        help="Conservative protects depth; Aggressive is more willing to pay for concentrated upside.",
        key="seeker_risk_profile",
    )
    st.markdown(f'<div class="field-help">{html.escape(RISK_PROFILE_COPY[risk_profile])}</div>', unsafe_allow_html=True)
    if league.trade_deadline_week is not None and league.current_week > league.trade_deadline_week and any(roster.games_played for roster in league.rosters):
        st.info(f"Your week {league.trade_deadline_week} trade deadline has passed, so goal-directed trade paths are paused.")
        return
    if mode == "Move":
        _sell_seeker(league, my_team, risk_profile)
        return
    available = {
        player.id: (player, roster)
        for roster in league.rosters if roster.team_id != my_team.team_id
        for player in tradable_roster_players(roster)
    }
    if not available:
        st.info("No rostered players are currently available to target.")
        return
    target_id = st.selectbox(
        "Target player",
        options=sorted(available, key=lambda player_id: available[player_id][0].name),
        index=None,
        placeholder="Search for a player",
        format_func=lambda player_id: f"{available[player_id][0].name} · {available[player_id][0].position} · {available[player_id][1].team_name}{_asset_slot_note(available[player_id][1], player_id)}",
    )
    if target_id is None:
        st.caption("Select any player held by another manager to calculate direct acquisition paths.")
        return
    target, owner = available[target_id]
    with st.spinner(f"Building paths to {target.name}…"):
        generated, _cache_hit = _cached_goal_directed_generation(
            "target", league, target_id, risk_profile,
            lambda: generate_target_offers(league, target_id, risk_profile=risk_profile),
        )
        offers, performance = generated
    multi_step_paths: list[object] = []
    if not offers or max(idea.score for idea in offers) < 65:
        with st.spinner(f"Checking safe two-step routes to {target.name}…"):
            generated_paths, _paths_cache_hit = _cached_goal_directed_generation(
                "multi-step", league, target_id, risk_profile,
                lambda: generate_multi_step_paths(league, target_id, risk_profile=risk_profile),
            )
            multi_step_paths = generated_paths
    st.markdown(
        f'<div class="insight"><strong>{html.escape(target.name)} · {html.escape(target.position)}</strong><br>'
        f'Rostered by {html.escape(owner.team_name)} · Market value {target.value:.0f}<br>'
        f'{html.escape(risk_profile)} offer construction</div>',
        unsafe_allow_html=True,
    )
    st.caption(f"{performance.packages_evaluated} offers evaluated · {performance.viable_candidates} credible before diversification · {performance.elapsed_ms:,} ms")
    if not offers and not multi_step_paths:
        st.warning("No credible direct offer clears the market, partner-fit, lineup, and roster-safety checks right now.")
        with st.expander("What blocked the direct paths"):
            for reason, count in performance.rejection_counts:
                st.write(f"**{count}** · {reason}")
        st.caption("No safe two-step route was found either; the engine will not recommend getting stranded with an intermediary that hurts your roster.")
        return
    if not offers:
        st.warning("No credible direct offer clears every gate. The paths below use a defensible intermediary required by the target manager.")
        with st.expander("What blocked the direct paths"):
            for reason, count in performance.rejection_counts:
                st.write(f"**{count}** · {reason}")
        _render_multi_step_paths(multi_step_paths)
        return
    _section("Best acquisition paths")
    my_context = build_contexts(league)[my_team.team_id]
    for index, idea in enumerate(offers, 1):
        with st.container(border=True):
            endorsed, review_reason = _idea_final_review(idea)
            _badges([
                (idea.tier if endorsed else "Stretch path", "accent" if endorsed else "warning"),
                (f"Evidence {idea.confidence}", "accent" if idea.confidence == "A" else "neutral" if idea.confidence == "B" else "warning"),
                (idea.objective, "neutral"),
            ])
            heading, score = st.columns([3, 1])
            with heading:
                _asset_heading(f"{index}. {owner.team_name}", idea.reason)
            _compact_value(score, "Overall path" if endorsed else "Idea quality", f"{idea.score}/100")
            sends = [player.name for player in idea.send_players] + [pick.label for pick in idea.send_picks]
            receives = [player.name for player in idea.receive_players] + [pick.label for pick in idea.receive_picks]
            _interactive_deal_package(
                idea.send_players, idea.receive_players, idea.send_picks, idea.receive_picks,
                f"seeker_{target.id}_{index}", league,
            )
            result = idea.evaluation
            if not endorsed:
                _final_verdict(review_reason, "Stretch path—not a recommendation")
            _decision_strip([
                ("Current lineup", f"{result.lineup_a.points_gained:+.1f} PPG"),
                ("Partner fit", "Strong" if result.acceptance_score >= 65 else "Workable" if result.acceptance_score >= 48 else "Difficult"),
                ("Market", balance_label(result.fairness)),
            ], muted=not endorsed)
            score_range = f"{idea.score_low}–{idea.score_high}" if idea.score_high else str(idea.score)
            st.caption(f"Team value {idea.team_value_score}/100 · Market value {idea.market_value_score}/100 · Overall path {idea.score}/100 · confidence range {score_range}")
            if result.championship_probability_before is not None:
                st.caption(
                    f"Scenario estimate: playoffs {result.playoff_probability_before:.1f}% → {result.playoff_probability_after:.1f}% · "
                    f"championship {result.championship_probability_before:.1f}% → {result.championship_probability_after:.1f}% · not a forecast"
                )
            if result.lineup_a.points_gained < 0:
                st.caption(f"Main tradeoff: acquiring the target lowers the modeled current lineup by {abs(result.lineup_a.points_gained):.1f} PPG before future-value considerations.")
            elif idea.cautions:
                st.caption(f"Main risk: {idea.cautions[0]}")
            with st.expander("Why this path works—and what could block it"):
                for item in idea.evidence:
                    st.write(f"✓ {item}")
                for item in idea.cautions:
                    st.write(f"! {item}")
                st.markdown("**Score breakdown**")
                for label, contribution in idea.score_breakdown:
                    st.write(f"{label}: {contribution:+.1f}")
            st.button(
                "Open in Trade Simulator" if endorsed else "Stress-test in Trade Simulator",
                type="primary" if endorsed else "secondary",
                key=f"seek-open-{target.id}-{index}", use_container_width=True,
                on_click=_load_recommendation, args=(idea,),
            )
            if st.button("Save to journal", key=f"seek-save-{target.id}-{index}", use_container_width=True):
                decision = trade_snapshot(
                    league, my_team, owner, idea.send_players, idea.receive_players,
                    idea.send_picks, idea.receive_picks, result, my_context,
                    source="player_seeker", confidence=idea.confidence, score=idea.score,
                    score_breakdown=idea.score_breakdown,
                )
                try:
                    save_decision(current_user_id(), decision)
                    st.success("Target offer saved with its model snapshot.")
                except StorageError as exc:
                    st.error(str(exc))
    _render_multi_step_paths(multi_step_paths)
    _render_player_card_if_open(league)


def waivers(league: League) -> None:
    _page_header("Weekly moves", "Waiver Assistant", "Exact add/drop recommendations measured against your lineup, playoff weeks, depth, and dynasty timeline.")
    position = st.pills("Position", ["ALL", "QB", "RB", "WR", "TE"], default="ALL", key="waiver_position")
    loading_slot = st.empty()
    loading_slot.markdown(
        '<div class="search-loading"><span class="search-spinner"></span><div>'
        '<strong>Ranking waiver moves…</strong>'
        '<span>Screening the player pool, then fully modeling the strongest add/drop finalists.</span>'
        '</div></div>',
        unsafe_allow_html=True,
    )
    ideas, _cache_hit = _cached_waiver_recommendations(league)
    loading_slot.empty()
    if position != "ALL":
        ideas = [idea for idea in ideas if idea.add.position == position]
    if not league.free_agents:
        st.info("The unrostered player pool is unavailable. Refresh or reconnect the league when market values are available.")
        return
    if not ideas:
        st.info("No available player currently clears the add/drop quality gates for this roster.")
        return
    st.caption(f"{len(ideas)} claims clear the roster-impact gates")
    shared_drops: dict[str, int] = {}
    for idea in ideas:
        if idea.drop:
            shared_drops[idea.drop.id] = shared_drops.get(idea.drop.id, 0) + 1
    repeated = [idea.drop.name for idea in ideas if idea.drop and shared_drops[idea.drop.id] > 1]
    if repeated:
        st.info(f"Submit these as a priority queue, not independent moves. Multiple claims use {repeated[0]} as the drop; only the highest successful claim can use that roster spot.")
    _section("Claim priority")
    my_team = next(roster for roster in league.rosters if roster.team_id == league.my_team_id)
    for claim_rank, idea in enumerate(ideas, 1):
        with st.container(border=True):
            endorsed = idea.score >= 65 and idea.confidence in {"A", "B"}
            _badges([
                (f"Priority {claim_rank}" if endorsed else "Monitor", "accent" if endorsed else "warning"),
                (f"Evidence {idea.confidence}", "accent" if idea.confidence == "A" else "neutral" if idea.confidence == "B" else "warning"),
                (idea.category, "neutral"),
            ])
            heading, score = st.columns([3, 1])
            with heading:
                drop = f"Drop {idea.drop.name}" if idea.drop else "Use open roster spot"
                _asset_heading(f"Add {idea.add.name}", f"{idea.add.position} · {idea.add.team} · {drop}")
            _compact_value(score, "Claim quality" if endorsed else "Idea quality", f"{idea.score}/100")
            _deal_package([idea.drop.name if idea.drop else "Open roster spot"], [idea.add.name])
            st.write(idea.reason)
            st.caption(idea.lineup_change)
            st.caption(idea.claim_guidance)
            _decision_strip([
                ("Weekly lineup", f"{idea.lineup_gain:+.1f} PPG"),
                ("Playoff lineup", f"{idea.playoff_gain:+.1f} PPG" if idea.playoff_gain is not None else "Unavailable"),
                ("Asset outlook", idea.value_band),
            ], muted=not endorsed)
            if idea.cautions or idea.confidence_reasons:
                with st.expander("Evidence and cautions"):
                    for evidence in idea.confidence_reasons:
                        st.write(f"✓ {evidence}")
                    for caution in idea.cautions:
                        st.write(f"• {caution}")
            if st.button("Save to journal", key=f"save-waiver-{idea.add.id}-{idea.drop.id if idea.drop else 'open'}", use_container_width=True):
                try:
                    save_decision(current_user_id(), waiver_snapshot(league, my_team, idea))
                    st.success("Waiver recommendation saved with its model snapshot.")
                except StorageError as exc:
                    st.error(str(exc))


def trade(league: League) -> None:
    league = _calibrated_trade_league(league)
    _page_header("Deal room", "Check an Offer", "Enter a trade you've received—or build one yourself—and get an immediate market and team-impact verdict.")
    if league.values_status != "live":
        st.warning("Trade analysis requires current market values. Refresh the league when FantasyCalc is available.")
        return
    labels = {_team_label(roster, league): roster for roster in league.rosters}
    prefill = st.session_state.get("trade_prefill")
    team_a = next(roster for roster in league.rosters if roster.team_id == league.my_team_id)
    opponents = {label: roster for label, roster in labels.items() if roster.team_id != team_a.team_id}
    partner_index = 0
    if prefill:
        partner_index = next((index for index, roster in enumerate(opponents.values()) if roster.team_id == prefill.partner.team_id), 0)
    _section("Choose a trade partner")
    team_b_label = st.selectbox(
        "Manager", opponents, index=partner_index, key="trade_team_b",
        placeholder="Choose a manager", on_change=_clear_trade_partner_assets,
    )
    team_b = opponents[team_b_label]
    _section("Build the package")
    a_options = {f"{player.name} · {player.position} · {format_value(player.value)}": player for player in sorted(team_a.players, key=lambda item: item.value, reverse=True)}
    b_options = {f"{player.name} · {player.position} · {format_value(player.value)}": player for player in sorted(team_b.players, key=lambda item: item.value, reverse=True)}
    prefill_a_ids = {player.id for player in prefill.send_players} if prefill and team_b.team_id == prefill.partner.team_id else set()
    prefill_b_ids = {player.id for player in prefill.receive_players} if prefill and team_b.team_id == prefill.partner.team_id else set()
    a_defaults = [label for label, player in a_options.items() if player.id in prefill_a_ids]
    b_defaults = [label for label, player in b_options.items() if player.id in prefill_b_ids]
    st.markdown("**You send**")
    st.markdown('<div class="field-help">Select one or more players from your roster.</div>', unsafe_allow_html=True)
    a_selected = st.multiselect("Players you send", a_options, default=a_defaults, key="trade_a_players", label_visibility="collapsed", placeholder="Add your players")
    st.markdown("**You receive**")
    st.markdown(f'<div class="field-help">Select players from {html.escape(team_b.team_name)}.</div>', unsafe_allow_html=True)
    b_selected = st.multiselect("Players you receive", b_options, default=b_defaults, key="trade_b_players", label_visibility="collapsed", placeholder="Add their players")
    roster_names = {roster.team_id: roster.team_name for roster in league.rosters}

    def pick_label(pick: DraftPick) -> str:
        profile = pick_profile(pick, league)
        original_owner = roster_names.get(pick.original_owner, f"Team {pick.original_owner}")
        return f"{pick.label} · originally {original_owner} · {profile.projection} · {profile.class_outlook} · {format_value(profile.adjusted_value)}"

    a_pick_options = {pick_label(pick): pick for pick in team_a.draft_picks}
    b_pick_options = {pick_label(pick): pick for pick in team_b.draft_picks}
    if league.mode != "redraft":
        prefill_a_picks = {(pick.year, pick.round, pick.original_owner) for pick in prefill.send_picks} if prefill else set()
        prefill_b_picks = {(pick.year, pick.round, pick.original_owner) for pick in prefill.receive_picks} if prefill else set()
        a_pick_defaults = [label for label, pick in a_pick_options.items() if (pick.year, pick.round, pick.original_owner) in prefill_a_picks]
        b_pick_defaults = [label for label, pick in b_pick_options.items() if (pick.year, pick.round, pick.original_owner) in prefill_b_picks]
        _section("Draft picks (optional)")
        if a_pick_options:
            st.markdown("**You send**")
            a_picks = st.multiselect("Picks you send", a_pick_options, default=a_pick_defaults, key="trade_a_picks", label_visibility="collapsed", placeholder="Add picks you own")
        else:
            a_picks = []
            st.caption("Sleeper reports no future picks owned by your roster.")
        if b_pick_options:
            st.markdown("**You receive**")
            b_picks = st.multiselect("Picks you receive", b_pick_options, default=b_pick_defaults, key="trade_b_picks", label_visibility="collapsed", placeholder=f"Add picks owned by {team_b.team_name}")
        else:
            b_picks = []
            st.caption(f"Sleeper reports no future picks owned by {team_b.team_name}.")
    else:
        a_picks, b_picks = [], []
    if not (a_selected or b_selected or a_picks or b_picks):
        st.info("Select players or picks to evaluate a trade.")
        return
    selected_a_players = [a_options[key] for key in a_selected]
    selected_b_players = [b_options[key] for key in b_selected]
    selected_a_picks = [a_pick_options[key] for key in a_picks]
    selected_b_picks = [b_pick_options[key] for key in b_picks]
    trade_contexts = build_contexts(league)
    result = evaluate_trade(
        team_a, team_b,
        selected_a_players, selected_b_players, league,
        selected_a_picks, selected_b_picks,
        trade_contexts,
    )
    context_a, context_b = trade_contexts[team_a.team_id], trade_contexts[team_b.team_id]
    narrative = explain_trade(team_a, selected_a_players, selected_b_players, result, context_a)
    assessment = assess_team_trade(result)
    market_range = trade_market_range(selected_a_players, selected_b_players, league, selected_a_picks, selected_b_picks)
    _section("Bottom line")
    assessment_kind = "accent" if assessment.label == "Makes your team better" else "danger" if assessment.label == "Makes your team worse" else "warning" if assessment.label in {"Conditional upgrade", "No clear improvement"} else "neutral"
    _badges([(assessment.label, assessment_kind), (result.verdict, "neutral")])
    _asset_heading("Your decision", assessment.action)
    playoff_value = result.lineup_a.playoff_points_gained
    remaining_value = result.lineup_a.remaining_season_points_gained
    _decision_strip([
        ("Current lineup", f"{result.lineup_a.points_gained:+.1f} · {assessment.current_label}"),
        ("Rest of season", f"{remaining_value:+.1f} · {assessment.remaining_label}" if remaining_value is not None else assessment.remaining_label),
        ("Playoffs", f"{playoff_value:+.1f} · {assessment.playoff_label}" if playoff_value is not None else assessment.playoff_label),
    ])
    _stat_grid([
        ("Depth", f"{result.lineup_a.before_resilience} → {result.lineup_a.after_resilience} · {assessment.depth_label}"),
        ("Market", f"{result.fairness:+.1f}% · {assessment.market_label}"),
    ])
    st.caption("Thresholds: lineup changes inside -1.0 to +2.0 PPG are treated as neutral; market differences inside ±8% are treated as valuation noise; depth is negative when resilience falls materially or coverage warnings remain.")
    st.caption(f"Market uncertainty: downside {market_range.downside_fairness:+.1f}% · base {market_range.base_fairness:+.1f}% · upside {market_range.upside_fairness:+.1f}%. This range reflects player-value and pick uncertainty, not a guaranteed outcome.")
    _section("Deal verdict")
    st.subheader(result.verdict)
    st.markdown(
        f'<div class="insight"><strong>{html.escape(narrative.label)}</strong><br>{html.escape(narrative.summary)}</div>',
        unsafe_allow_html=True,
    )
    for reason in narrative.reasons:
        st.write(f"• {reason}")
    _risk_callout(narrative.primary_risk)
    with st.expander("Market and strategy details"):
        _stat_grid([("You send", f"{result.team_a_gives:.1f}"), ("You receive", f"{result.team_b_gives:.1f}"), ("Value edge", f"{result.difference_for_a:+.1f}")])
        _stat_grid([(f"Your {context_a.window} fit", f"{result.fit_a:+.1f}"), (f"Their {context_b.window} fit", f"{result.fit_b:+.1f}"), ("Market balance", balance_label(result.fairness))])
        st.caption(f"Raw market difference: {result.fairness:+.1f}%. Treat small differences as noise inside the value range, not a precise edge.")
    st.progress(result.acceptance_score / 100, text=f"Partner-fit score for {team_b.team_name}: {result.acceptance_score}/100")
    if result.partner_urgency_reason:
        st.warning(
            f"Partner urgency: {result.partner_urgency_reason.capitalize()}. "
            f"This reduced partner fit by {result.partner_urgency_penalty} points."
        )
    tendency = league.manager_tendencies.get(team_b.team_id, {})
    history = f" This manager has completed {int(tendency.get('trades', 0))} trades this season." if tendency else ""
    st.caption("Partner fit blends market value, roster direction, lineup impact, and observed league trade behavior. It is a decision aid, not an acceptance probability." + history)
    _section("Lineup impact")
    left, right = st.columns(2)
    left.metric(team_a.team_name, f"{result.lineup_a.points_gained:+.1f} PPG", result.lineup_a.recommendation)
    right.metric(team_b.team_name, f"{result.lineup_b.points_gained:+.1f} PPG", result.lineup_b.recommendation)
    if b_selected and not result.lineup_a.received_player_starts:
        st.warning("The primary return does not currently crack your optimized starting lineup.")
    _stat_grid([("Your resilience", f"{result.lineup_a.before_resilience} → {result.lineup_a.after_resilience}"), ("Their resilience", f"{result.lineup_b.before_resilience} → {result.lineup_b.after_resilience}"), ("Your coverage", "Clear" if not result.lineup_a.coverage_warnings else f"{len(result.lineup_a.coverage_warnings)} risks")])
    if result.lineup_a.playoff_points_gained is not None:
        st.caption(f"Playoff weeks {', '.join(map(str, result.lineup_a.playoff_weeks_modeled))}: {result.lineup_a.playoff_points_gained:+.1f} projected PPG for your optimized lineup.")
    with st.expander("Before and after roster impact"):
        st.write(f"**New starters:** {', '.join(result.lineup_a.new_starters) or 'No change'}")
        st.write(f"**Outgoing starters:** {', '.join(result.lineup_a.outgoing_starters) or 'None'}")
        st.write(f"**Internal replacements:** {', '.join(result.lineup_a.internal_replacements) or 'None needed'}")
        st.write(f"**Displaced to bench:** {', '.join(result.lineup_a.displaced_starters) or 'None'}")
        if result.lineup_a.coverage_warnings:
            st.warning("Coverage after trade: " + "; ".join(result.lineup_a.coverage_warnings))
    _section("Negotiation options")
    counter_signature = (
        team_b.team_id,
        tuple(sorted(player.id for player in selected_a_players)),
        tuple(sorted(player.id for player in selected_b_players)),
        tuple(sorted((pick.year, pick.round, pick.original_owner) for pick in selected_a_picks)),
        tuple(sorted((pick.year, pick.round, pick.original_owner) for pick in selected_b_picks)),
    )
    if st.button("Build counteroffers", use_container_width=True):
        counters = generate_counteroffers(
            team_a, team_b, selected_a_players, selected_b_players, league,
            selected_a_picks, selected_b_picks, trade_contexts,
        )
        st.session_state.trade_counter_signature = counter_signature
        st.session_state.trade_counteroffers = counters
    counters = st.session_state.get("trade_counteroffers", []) if st.session_state.get("trade_counter_signature") == counter_signature else []
    if st.session_state.get("trade_counter_signature") == counter_signature and not counters:
        st.info("No one-step adjustment clears the fairness and roster-impact gates. Rebuild the package around a different primary asset.")
    for counter in counters:
        with st.container(border=True):
            st.markdown(f"**{counter.label} · {counter.edits} package edit{'s' if counter.edits != 1 else ''}**")
            st.caption(counter.description)
            sends = [player.name for player in counter.team_a_players] + [pick.label for pick in counter.team_a_picks]
            receives = [player.name for player in counter.team_b_players] + [pick.label for pick in counter.team_b_picks]
            st.write(f"**Send:** {', '.join(sends)}")
            st.write(f"**Receive:** {', '.join(receives)}")
            _stat_grid([
                ("Market", balance_label(counter.evaluation.fairness)),
                ("Your lineup", f"{counter.evaluation.lineup_a.points_gained:+.1f}"),
                ("Partner fit", f"{counter.evaluation.acceptance_score}/100"),
            ])
    if st.button("Save to journal", type="primary", use_container_width=True):
        decision = trade_snapshot(
            league, team_a, team_b, selected_a_players, selected_b_players,
            selected_a_picks, selected_b_picks, result, context_a, source="manual_evaluation",
        )
        try:
            save_decision(current_user_id(), decision)
            st.success("Decision and model inputs saved permanently." if durable_storage_configured() else "Decision and model inputs saved for this session.")
        except StorageError as exc:
            st.error(str(exc))


def history(league: League) -> None:
    _page_header("Decision history", "Journal & Calibration", "Track what the model advised, what you did, and whether the prediction held up.")
    try:
        saved = load_decisions(current_user_id(), league.id)
    except StorageError as exc:
        st.error(str(exc))
        return
    if not saved:
        st.info("No decisions saved for this league yet. Save a trade or waiver recommendation to begin calibration.")
        return
    report = build_calibration_report(saved)
    _stat_grid([
        ("Tracked", report.tracked),
        ("Positive outcome", f"{report.positive_rate:.0%}" if report.positive_rate is not None else "—"),
        ("Avg PPG error", f"{report.mean_absolute_error:.1f}" if report.mean_absolute_error is not None else "—"),
        ("Direction correct", f"{report.directional_accuracy:.0%}" if report.directional_accuracy is not None else "—"),
    ])
    st.caption(f"{report.readiness} · {report.resolved} resolved decisions · {report.observed} with observed lineup impact")
    if report.partner_observed:
        bias = report.partner_fit_bias or 0.0
        direction = "optimistic" if bias > 1 else "conservative" if bias < -1 else "well centered"
        st.caption(
            f"Partner calibration · {report.partner_observed} resolved offers · "
            f"Brier {report.partner_brier_score:.3f} (lower is better) · "
            f"fit estimate {abs(bias):.1f} points {direction}"
        )
    with st.expander("Calibration by evidence grade"):
        for item in report.by_confidence:
            outcome = f"{item.positive_rate:.0%} positive" if item.positive_rate is not None else "No resolved outcomes"
            st.write(f"**{item.label}** · {item.tracked} tracked · {item.resolved} resolved · {outcome}")
        if report.useful_feedback_rate is not None:
            st.caption(f"{report.useful_feedback_rate:.0%} of explicit model feedback marked the recommendation useful.")
    output = io.StringIO()
    export_rows = [{
        "id": item.get("id"), "saved_at": item.get("saved_at"), "type": item.get("decision_type"),
        "title": item.get("title"), "status": item.get("status"), "feedback": item.get("feedback"),
        "confidence": item.get("payload", {}).get("confidence"),
        "predicted_lineup_change": item.get("payload", {}).get("prediction", {}).get("lineup_change"),
        "actual_lineup_change": item.get("outcome", {}).get("actual_lineup_change"),
        "model_version": item.get("payload", {}).get("model_version"),
    } for item in saved]
    writer = csv.DictWriter(output, fieldnames=list(export_rows[0].keys()))
    writer.writeheader()
    writer.writerows(export_rows)
    st.download_button("Export calibration CSV", output.getvalue(), file_name=f"{league.name}-decision-journal.csv", mime="text/csv", use_container_width=True)
    _section("Decision entries")
    for index, item in enumerate(saved):
        payload = item.get("payload") or {}
        prediction = payload.get("prediction") or {}
        outcome = item.get("outcome") or {}
        with st.container(border=True):
            st.markdown(f"**{item.get('title', 'Decision')}**")
            st.caption(f"{item.get('decision_type', 'decision').title()} · {item.get('status', 'considering').replace('_', ' ').title()} · {payload.get('model_version', 'legacy model')}")
            if item.get("decision_type") == "trade":
                st.write(f"**Send:** {payload.get('sends_label', '—')}")
                st.write(f"**Receive:** {payload.get('receives_label', '—')}")
                _stat_grid([("Market", f"{float(prediction.get('fairness') or 0):+.1f}%"), ("Predicted PPG", f"{float(prediction.get('lineup_change') or 0):+.1f}"), ("Partner fit", f"{prediction.get('partner_fit', '—')}/100")])
                statuses = ["considering", "offered", "accepted", "rejected", "completed"]
            else:
                add = payload.get("add") or {}
                drop = payload.get("drop") or {}
                st.write(f"**Add:** {add.get('name', '—')} · **Drop:** {drop.get('name', 'Open spot')}")
                _stat_grid([("Predicted PPG", f"{float(prediction.get('lineup_change') or 0):+.1f}"), ("Value", f"{float(prediction.get('value_change') or 0):+.0f}"), ("Suggested FAAB", payload.get("suggested_faab", "—"))])
                statuses = ["considering", "submitted", "succeeded", "failed", "completed"]
            with st.form(f"outcome-{item['id']}"):
                current_status = item.get("status") if item.get("status") in statuses else statuses[0]
                status = st.selectbox("Outcome status", statuses, index=statuses.index(current_status))
                feedback_options = ["", "Useful", "Unrealistic", "Too expensive", "Wrong team direction", "Partner would not accept"]
                current_feedback = item.get("feedback") or ""
                feedback = st.selectbox("Model feedback", feedback_options, index=feedback_options.index(current_feedback) if current_feedback in feedback_options else 0)
                has_observation = outcome.get("actual_lineup_change") is not None or outcome.get("actual_value_change") is not None
                record_observation = st.checkbox("Record observed impact", value=has_observation, help="Leave this off until you have a real post-decision result. Missing outcomes are not treated as zero.")
                actual_lineup = st.number_input("Observed lineup change (PPG)", value=float(outcome.get("actual_lineup_change") or 0), step=0.1, disabled=not record_observation)
                actual_value = st.number_input("Observed market-value change", value=float(outcome.get("actual_value_change") or 0), step=1.0, disabled=not record_observation)
                notes = st.text_input("Outcome notes", value=str(outcome.get("notes") or ""))
                if st.form_submit_button("Update outcome", use_container_width=True):
                    try:
                        updated_outcome = {"notes": notes}
                        if record_observation:
                            updated_outcome.update({"actual_lineup_change": actual_lineup, "actual_value_change": actual_value})
                        update_decision(current_user_id(), str(item["id"]), {"status": status, "feedback": feedback or None, "outcome": updated_outcome})
                        st.rerun()
                    except StorageError as exc:
                        st.error(str(exc))
            if st.button("Remove", key=f"remove-decision-{item['saved_at']}-{index}"):
                try:
                    delete_decision(current_user_id(), str(item["id"]))
                    st.rerun()
                except StorageError as exc:
                    st.error(str(exc))
    with st.expander("Privacy and data controls"):
        st.caption("Export the CSV above before deletion if you want a copy. Deletion removes all saved trades and decision-journal entries for your account across every league.")
        confirmation = st.text_input("Type DELETE to permanently remove all saved decision data", key="delete-account-data-confirmation")
        if st.button(
            "Delete all my saved data",
            disabled=confirmation != "DELETE",
            type="secondary",
            use_container_width=True,
        ):
            try:
                delete_all_user_data(current_user_id())
                st.session_state.pop("_trade_finder_cache", None)
                st.success("All saved trade and decision data has been deleted.")
                st.rerun()
            except StorageError as exc:
                st.error(str(exc))


@st.fragment(run_every=15)
def draft(league: League) -> None:
    _page_header("Draft room", "Draft Assistant", "A live companion for your Sleeper draft: see who is available, when you pick, and how each player fits your roster.")
    st.info("This screen follows your selected Sleeper draft. It does not run a mock draft or grade future draft picks.")
    refresh = st.button("Refresh draft", use_container_width=True)
    del refresh
    try:
        with st.spinner("Loading Sleeper draft…"):
            snapshot = load_draft_snapshot(league)
    except ProviderError as exc:
        st.info(str(exc))
        return
    st.caption(f"{snapshot.season} · {snapshot.rounds} rounds · {snapshot.draft_type.title()} · {snapshot.status.replace('_', ' ').title()}")
    if snapshot.current_pick is None:
        st.success(f"Draft complete · {snapshot.picks_made}/{snapshot.total_picks} picks")
        st.caption("The board now shows players who went undrafted and may still be available in your league.")
    else:
        with st.container(border=True):
            status, number = st.columns([3, 1])
            status.markdown(f"**{'You are on the clock' if snapshot.on_clock_is_mine else snapshot.on_clock_team or 'On the clock'}**")
            status.caption(f"Your next pick: #{snapshot.my_next_pick}" if snapshot.my_next_pick else "No remaining picks")
            number.metric("Current", f"#{snapshot.current_pick}")
            if snapshot.picks_until_my_turn is not None:
                st.progress(max(0.0, min(1.0, 1 - snapshot.picks_until_my_turn / max(snapshot.teams, 1))), text=f"{snapshot.picks_until_my_turn} picks until your turn")

    position = st.pills("Position", ["ALL", "QB", "RB", "WR", "TE"], default="ALL", key="draft_position")
    available = [player for player in snapshot.available if position == "ALL" or player.position == position]
    pool_description = "rookies" if snapshot.rookies_only else "players"
    _section(f"Best available {pool_description}")
    st.caption(
        "Ranked by current market value with a small boost for positions your roster still needs. "
        "Availability is based on the selected Sleeper draft."
    )
    _data_list([
        (f"#{rank} · {player.name}", f"{player.position} · {player.team} · Age {player.age or '—'}{' · NEED' if player.need_score > 0 else ''}", player.value, "Value")
        for rank, player in enumerate(available[:30], 1)
    ])
    with st.expander(f"Recent picks · {len(snapshot.recent)}"):
        if not snapshot.recent:
            st.caption("No picks have been made.")
        for pick in snapshot.recent:
            marker = " · YOUR PICK" if pick["is_mine"] else ""
            st.write(f"**{pick['round']}.{pick['slot']:02d}** · {pick['name']} · {pick['position']} · {pick['team_name']}{marker}")
