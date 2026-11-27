"""Survivor pool routes: status board + pick submission + buyback.

Pick-lock and buyback-window decisions are pure functions in
services/survivor.py; entry/pick/buyback persistence lives in
services/survivor_data.py. This module is the thin HTTP layer: auth guard,
JSON parsing, and translating decisions into status codes.
"""
from datetime import datetime, time
from flask import Blueprint, request, jsonify, render_template, redirect, session
from routes.auth import login_required
from services.supabase_client import get_service_client
from services.competitions import (
    get_pool_competition_ids,
    get_team,
    teams_by_ref,
    get_draftable_teams,
)
from services.survivor import ET, is_locked, pick_lock_at, buyback_option
from services.scoring import match_outcomes
from services.survivor_data import (
    get_or_create_entry,
    submit_pick,
    record_buyback,
    board_data,
    resolve_week_for_pool,
    TeamAlreadyUsed,
    _is_unique_violation,
)
from services.odds import get_event_for_game, best_spread_by_team, best_by_outcome, best_total, featured_prop
from services.bookmakers import bookmakers
from services.team_colors import team_logo_url

survivor_bp = Blueprint("survivor", __name__)


def _parse_iso(ts):
    if not ts:
        return None
    try:
        return datetime.fromisoformat(ts.replace("Z", "+00:00"))
    except (ValueError, TypeError, AttributeError):
        return None


def _guard(sb, pool_id, user_id, creator_only=False):
    """Return (pool, viewer_member, err). err is a Flask response tuple or None.

    creator_only mirrors the auction blueprint's commissioner guard: the
    creator check happens before the membership lookup, so a non-member
    creator (shouldn't happen, but defensive) still gets a clean 403 rather
    than a "not a member" error that would be confusing on a commissioner
    action."""
    pool = sb.table("pools").select("*").eq("id", pool_id).execute().data
    if not pool:
        return None, None, (jsonify({"error": "Pool not found"}), 404)
    pool = pool[0]
    if creator_only and pool["creator_id"] != user_id:
        return None, None, (jsonify({"error": "Creator only"}), 403)
    member = sb.table("pool_members").select("*").eq(
        "pool_id", pool_id
    ).eq("user_id", user_id).execute().data
    if not member:
        return None, None, (jsonify({"error": "Not a member"}), 403)
    return pool, member[0], None


def _validate_pick_target(sb, pool_id, week, team_ref, espn_game_id):
    """Validate that team_ref is one of the two teams in the espn_game_id
    game for `week`, scoped to the pool's competitions. Shared by the member
    pick route and the commissioner assign-pick route so both enforce the
    same "is this even a legal pick" rule -- only the lock check differs
    between them. Returns (game, err); err is a Flask response tuple or None."""
    comp_ids = get_pool_competition_ids(sb, pool_id)
    if not comp_ids:
        return None, (jsonify({"error": "Game not found"}), 400)
    games = sb.table("game_results").select(
        "kickoff_at, competition_id, home_team_id, away_team_id"
    ).eq("espn_game_id", espn_game_id).eq("week", week).in_(
        "competition_id", comp_ids
    ).execute().data
    if not games:
        return None, (jsonify({"error": "Game not found"}), 400)
    game = games[0]

    team = get_team(sb, team_ref)
    if not team or team.get("ext_id") not in (
        game.get("home_team_id"), game.get("away_team_id")
    ):
        return None, (jsonify({"error": "Team is not in that game"}), 400)

    return game, None


def _week_sunday(sb, competition_id, week):
    """The Sunday date (ET) among a week's kickoffs; falls back to the date of
    any game in that week if none happen to land on a Sunday (bye weeks,
    all-Thursday/Monday slates, etc.)."""
    if not competition_id or week is None:
        return None
    rows = sb.table("game_results").select("kickoff_at").eq(
        "competition_id", competition_id
    ).eq("week", week).execute().data
    dates = []
    for r in rows:
        dt = _parse_iso(r.get("kickoff_at"))
        if dt:
            dates.append(dt.astimezone(ET).date())
    for d in dates:
        if d.weekday() == 6:  # Sunday
            return d
    return dates[0] if dates else None


def _week_lock_at(sb, pool_id, week):
    """The board-display lock instant for a whole week: that week's Sunday
    1 PM ET, mirroring pick_lock_at's anchor. This is a display-only
    simplification of the real per-pick lock (which can be earlier, e.g. a
    Thursday night game) -- submit_survivor_pick still enforces the precise
    per-pick lock; this just decides when the status board is allowed to
    reveal the current week's picks. Returns None if there's no game data
    yet to derive a Sunday from (e.g. week not scheduled/ingested)."""
    comp_ids = get_pool_competition_ids(sb, pool_id)
    if not comp_ids:
        return None
    week_sunday = _week_sunday(sb, comp_ids[0], week)
    if not week_sunday:
        return None
    return datetime.combine(week_sunday, time(13, 0), tzinfo=ET)


def _reveal_maps(sb, comp_ids):
    """One batched read of the pool's games ->
    (kickoff_by_game, sunday_by_week, games_by_espn_id).

    kickoff_by_game maps espn_game_id -> ET-aware kickoff datetime; sunday_by_week
    maps week -> that week's Sunday date (same rule as _week_sunday: a real Sunday
    among the week's kickoffs, else the earliest game's date). Together they drive
    per-pick reveal: a pick is shown to other members once it has LOCKED, i.e.
    now >= pick_lock_at(its game's kickoff, its week's Sunday). Reusing the lock
    instant for reveal means an early-game pick (Thu/Fri/Sat) shows the moment that
    game kicks off, every Sunday/Monday pick stays hidden until the Sunday 1 PM
    anchor, and a pick is never revealed while it can still be changed.

    games_by_espn_id maps espn_game_id -> the full game row (scores/winner/
    is_complete), used to color each pick from its OWN game's outcome the moment
    that game finishes -- independent of whole-week resolution, which only writes
    pick.result once every game in the week is final."""
    kickoff_by_game = {}
    dates_by_week = {}
    games_by_espn_id = {}
    if not comp_ids:
        return kickoff_by_game, {}, games_by_espn_id
    rows = sb.table("game_results").select(
        "espn_game_id, week, kickoff_at, home_team_id, away_team_id, "
        "home_score, away_score, winner_team_id, is_draw, is_complete"
    ).in_("competition_id", comp_ids).execute().data
    for r in rows:
        gid = r.get("espn_game_id")
        if gid:
            games_by_espn_id[gid] = r
        dt = _parse_iso(r.get("kickoff_at"))
        if not dt:
            continue
        dt = dt.astimezone(ET)
        if gid:
            kickoff_by_game[gid] = dt
        wk = r.get("week")
        if wk is not None:
            dates_by_week.setdefault(wk, []).append(dt.date())
    sunday_by_week = {}
    for wk, dates in dates_by_week.items():
        sunday = next((d for d in dates if d.weekday() == 6), None)
        # Normal weeks have a Sunday, so the anchor is that Sunday's 1 PM and a
        # Wed/Thu/Sat pick reveals at its own (earlier) kickoff. Only a
        # Sunday-LESS week hits the fallback; use the LATEST game date so the
        # reveal anchor is never earlier than the submit-path lock (which falls
        # back via _week_sunday), keeping reveal >= lock -- a pick is never
        # shown while it can still be changed.
        sunday_by_week[wk] = sunday or max(dates)
    return kickoff_by_game, sunday_by_week, games_by_espn_id


def _team_nickname(name):
    """Last word of an ESPN display name ("Pittsburgh Steelers" -> "Steelers"),
    which is how every current NFL team's nickname is formed. Falls back to
    the full name if it's somehow empty/single-word."""
    parts = (name or "").split()
    return parts[-1] if parts else (name or "")


def _resolve_current_week(sb, comp_ids):
    """The week the pick screen should show: the earliest week that still has
    at least one game not yet locked, or the last (max) week with games if
    every week is already fully locked. A game with no kickoff_at yet is
    conservatively treated as "open" (we can't prove it's locked)."""
    if not comp_ids:
        return None
    rows = sb.table("game_results").select("week, kickoff_at").in_(
        "competition_id", comp_ids
    ).execute().data
    weeks = sorted({r["week"] for r in rows if r.get("week") is not None})
    if not weeks:
        return None
    now = datetime.now(ET)
    for w in weeks:
        week_sunday = _week_sunday(sb, comp_ids[0], w)
        for r in rows:
            if r["week"] != w:
                continue
            kickoff_at = _parse_iso(r.get("kickoff_at"))
            if kickoff_at is None:
                return w
            kickoff_et = kickoff_at.astimezone(ET)
            ws = week_sunday or kickoff_et.date()
            if not is_locked(now, kickoff_et, ws):
                return w
    return weeks[-1]


def _team_spread_points(event, home_name, away_name):
    """(home_point, away_point) from an Odds API event's best spread line,
    matched by team NAME (not home/away position) since Odds API and ESPN
    don't always agree on which side is home. Either or both may be None if
    there's no event or no spreads market for a team."""
    if not event:
        return None, None
    spreads = best_spread_by_team(event)
    home_point = away_point = None
    for name, point in spreads.items():
        n = (name or "").strip().lower()
        if n == (home_name or "").strip().lower():
            home_point = point
        elif n == (away_name or "").strip().lower():
            away_point = point
    return home_point, away_point


def _match_price_by_name(prices_by_name, name):
    """Look up a {team_name: {price, book_key, book_name}} map (from
    best_by_outcome) by team NAME, case/whitespace-insensitive, mirroring
    _team_spread_points' matching. Returns {price, book_name} or None."""
    if not name:
        return None
    n = name.strip().lower()
    for k, v in (prices_by_name or {}).items():
        if (k or "").strip().lower() == n:
            return {"price": v["price"], "book_name": v["book_name"]}
    return None


def _game_odds_view(odds_event, home_name, away_name, home_point, away_point, books, prop):
    """Build the per-game `odds` bundle the template renders in the "Odds ▾"
    panel: moneyline (both teams, best price + book), spread (both teams --
    reuses the points already computed for the inline favorite cue, no
    second lookup), total (O/U point), the referral book list, and the
    featured anytime-TD prop (or None). Safe to call with odds_event=None
    (moneyline/total come back empty/None)."""
    moneyline = best_by_outcome(odds_event) if odds_event else {}
    total = best_total(odds_event) if odds_event else None
    return {
        "moneyline": {
            "home": _match_price_by_name(moneyline, home_name),
            "away": _match_price_by_name(moneyline, away_name),
        },
        "spread": {"home": home_point, "away": away_point},
        "total": total,
        "books": books,
        "prop": prop,
    }


def _pick_board_data(sb, pool_id, member):
    """Everything the pick screen (view + SWR revalidation) needs for the
    member's current week: this week's games enriched with logo/spread per
    team, which teams the member has already used (greyed, tagged with the
    week used), and the member's current pick for the week, if any."""
    comp_ids = get_pool_competition_ids(sb, pool_id)
    week = _resolve_current_week(sb, comp_ids)
    if week is None:
        return {"week": None, "week_lock_at": None, "locked": False,
                "games": [], "current_pick": None}

    games_rows = sb.table("game_results").select(
        "espn_game_id, competition_id, week, kickoff_at, home_team_id, away_team_id"
    ).eq("week", week).in_("competition_id", comp_ids).execute().data

    teams_rows = sb.table("teams").select("*").in_(
        "competition_id", comp_ids
    ).execute().data
    teams_by_ext = {t["ext_id"]: t for t in teams_rows}

    comps = sb.table("competitions").select("*").in_("id", comp_ids).execute().data
    league_by_comp = {c["id"]: c.get("league") or "nfl" for c in comps}

    entries = sb.table("survivor_entries").select("*").eq(
        "pool_id", pool_id
    ).eq("member_id", member["id"]).execute().data
    entry = entries[0] if entries else None

    existing_picks = []
    if entry:
        existing_picks = sb.table("survivor_picks").select("*").eq(
            "entry_id", entry["id"]
        ).execute().data

    # Every OTHER week's pick makes that team unusable this week; this week's
    # own pick (if any) is the current selection, not a "used" team.
    used_week_by_ref = {}
    current_pick_row = None
    for p in existing_picks:
        if p["week"] == week:
            current_pick_row = p
        else:
            used_week_by_ref[p["team_ref"]] = p["week"]

    week_sunday = _week_sunday(sb, comp_ids[0], week) if comp_ids else None
    week_lock_at = _week_lock_at(sb, pool_id, week)
    now = datetime.now(ET)
    locked = week_lock_at is not None and now >= week_lock_at

    def _team_view(team, point):
        ref = team["id"]
        league = league_by_comp.get(team.get("competition_id"), "nfl")
        return {
            "team_ref": ref,
            "name": team.get("name"),
            "nickname": _team_nickname(team.get("name")),
            "abbreviation": team.get("abbreviation"),
            "logo_url": team_logo_url(league, team.get("ext_id")),
            "spread": point,
            "is_favorite": point is not None and point < 0,
            "used_week": used_week_by_ref.get(ref),
            "selected": bool(current_pick_row and current_pick_row.get("team_ref") == ref),
        }

    # Referral book list is the same for every game this week -- resolve
    # once rather than per game.
    referral_books = [
        {"name": b["name"], "referral_url": b["referral_url"]}
        for b in bookmakers() if b.get("referral_url")
    ]

    games = []
    current_pick_view = None
    for g in games_rows:
        home_team = teams_by_ext.get(g.get("home_team_id"))
        away_team = teams_by_ext.get(g.get("away_team_id"))
        if not home_team or not away_team:
            continue
        league = league_by_comp.get(g.get("competition_id"), "nfl")
        kickoff_at = _parse_iso(g.get("kickoff_at"))
        kickoff_et = kickoff_at.astimezone(ET) if kickoff_at else None
        early_lock = bool(kickoff_et and week_sunday and kickoff_et.date() != week_sunday)

        odds_event = get_event_for_game({
            "league": league,
            "home": {"name": home_team.get("name")},
            "away": {"name": away_team.get("name")},
        })
        home_point, away_point = _team_spread_points(
            odds_event, home_team.get("name"), away_team.get("name")
        )
        prop = featured_prop(odds_event["id"]) if odds_event and odds_event.get("id") else None

        home_view = _team_view(home_team, home_point)
        away_view = _team_view(away_team, away_point)
        if home_view["selected"]:
            current_pick_view = home_view
        if away_view["selected"]:
            current_pick_view = away_view

        games.append({
            "espn_game_id": g.get("espn_game_id"),
            "week": week,
            "kickoff_at": kickoff_at.isoformat() if kickoff_at else None,
            "kickoff_label": kickoff_et.strftime("%a %-I:%M %p ET") if kickoff_et else "TBD",
            "early_lock": early_lock,
            "early_lock_label": kickoff_et.strftime("%a").upper() if early_lock and kickoff_et else None,
            "home": home_view,
            "away": away_view,
            "odds": _game_odds_view(
                odds_event, home_team.get("name"), away_team.get("name"),
                home_point, away_point, referral_books, prop,
            ),
        })

    return {
        "week": week,
        "week_lock_at": week_lock_at.isoformat() if week_lock_at else None,
        "locked": locked,
        "games": games,
        "current_pick": current_pick_view,
    }


@survivor_bp.route("/pool/<pool_id>/survivor/pick")
@login_required
def survivor_pick_view(pool_id):
    sb = get_service_client()
    pool, member, err = _guard(sb, pool_id, session["user_id"])
    if err:
        return err

    data = _pick_board_data(sb, pool_id, member)

    return render_template(
        "pool/_survivor_pick.html",
        pool=pool, pool_id=pool_id, data=data,
    )


@survivor_bp.route("/pool/<pool_id>/survivor/pick.json")
@login_required
def survivor_pick_json(pool_id):
    """JSON twin of the pick view, for the client's stale-while-revalidate
    cache (static/survivor.js) -- same data, same _pick_board_data call, so
    the two can never drift out of sync with each other."""
    sb = get_service_client()
    _pool, member, err = _guard(sb, pool_id, session["user_id"])
    if err:
        return err

    return jsonify(_pick_board_data(sb, pool_id, member))


def _commish_panel_data(sb, pool_id, board, current_week):
    """Everything the commissioner panel needs, in a fixed number of queries
    independent of member/entry count (pool_members, users, teams,
    game_results -- four reads total, none per-member/per-cell):

    - every pool member (not just those with a survivor_entries row --
      someone who hasn't picked yet still needs to show up in the Assign
      Pick dropdown), each tagged with their entry's status and the teams
      they've already used (derived from `board["picks"]`, already loaded
      by the caller -- no extra query per entry);
    - every team the pool can pick from, for the team dropdown;
    - each week's games as (team_ref, espn_game_id) pairs, so the client
      can build a legal assign-pick request without a round trip.
    """
    member_rows = sb.table("pool_members").select("*").eq(
        "pool_id", pool_id
    ).execute().data
    user_ids = [m["user_id"] for m in member_rows]
    users = sb.table("users").select("id,display_name").in_(
        "id", user_ids
    ).execute().data if user_ids else []
    name_by_user = {u["id"]: u.get("display_name") or "?" for u in users}

    entry_by_member = {e["member_id"]: e for e in board["entries"]}
    members_view = []
    for m in member_rows:
        entry = entry_by_member.get(m["id"])
        used_teams = sorted({
            p["team_ref"] for p in board["picks"].get(entry["id"], {}).values()
            if p.get("team_ref")
        }) if entry else []
        members_view.append({
            "member_id": m["id"],
            "display_name": name_by_user.get(m["user_id"], "?"),
            "entry_id": entry["id"] if entry else None,
            "status": entry["status"] if entry else "active",
            "eliminated_week": entry.get("eliminated_week") if entry else None,
            "used_teams": used_teams,
        })
    members_view.sort(key=lambda m: (m["display_name"] or "").lower())

    comp_ids = get_pool_competition_ids(sb, pool_id)
    teams = get_draftable_teams(sb, pool_id)
    teams_by_id = {
        t["id"]: {
            "team_ref": t["id"],
            "name": t.get("name"),
            "abbreviation": t.get("abbreviation"),
        }
        for t in teams
    }
    ext_to_ref = {t["ext_id"]: t["id"] for t in teams}

    games_rows = sb.table("game_results").select(
        "espn_game_id, week, home_team_id, away_team_id"
    ).in_("competition_id", comp_ids).execute().data if comp_ids else []
    games_by_week = {}
    for g in games_rows:
        week = g.get("week")
        if week is None:
            continue
        refs = [
            r for r in (ext_to_ref.get(g.get("home_team_id")), ext_to_ref.get(g.get("away_team_id")))
            if r
        ]
        if not refs:
            continue
        games_by_week.setdefault(week, []).append({
            "espn_game_id": g.get("espn_game_id"),
            "team_refs": refs,
        })

    return {
        "members": members_view,
        "teams": teams_by_id,
        "games_by_week": games_by_week,
        "current_week": current_week,
    }


@survivor_bp.route("/pool/<pool_id>/survivor")
@login_required
def survivor_board(pool_id):
    sb = get_service_client()
    pool = sb.table("pools").select("*").eq("id", pool_id).execute().data
    if not pool:
        return "Pool not found", 404
    pool = pool[0]
    if pool.get("type") != "survivor":
        # URL-editing guard: this route backfills survivor_entries and
        # renders the survivor board, neither of which is valid for a
        # non-survivor pool. Bail out before any of that runs.
        return redirect(f"/pool/{pool_id}")

    # Self-heal on view: pull an ESPN sync + re-resolve completed weeks
    # whenever the board is opened, so eliminations appear without waiting on
    # the daily cron (Hobby crons are best-effort). Shares the scores page's
    # process-level 120s throttle -- most loads are no-ops, and the first hit
    # after a game finishes grades the week. resolve_and_apply is idempotent;
    # wrapped so any sync hiccup can never break the board render. (Lazy import
    # to avoid a routes<->routes import cycle.)
    try:
        from routes.scores import maybe_auto_sync
        maybe_auto_sync()
    except Exception:
        pass

    # Belt-and-suspenders: guarantee every pool_member has a survivor_entry
    # before board_data reads survivor_entries, regardless of how the member
    # was added (see _backfill_missing_entries docstring).
    _backfill_missing_entries(sb, pool_id)

    data = board_data(sb, pool_id)
    comp_ids = get_pool_competition_ids(sb, pool_id)
    # Display-only value for the header and the range of week columns shown:
    # the TRUE current week (earliest week with a still-unlocked game), from
    # the game schedule via _resolve_current_week -- NOT max(weeks_with_picks)
    # + 1, which overshoots by one the moment anyone submits a pick for the
    # current week (so week 2 rendered as "week 3"). Take the max with any week
    # that already has picks so a picked column is never hidden, and fall back
    # to the picks-derived guess only when there's no game data at all. This is
    # display-only -- it must NEVER gate which picks are hidden (that is the
    # per-pick reveal below), so an early pick can't flip a week's visibility.
    current_week = _resolve_current_week(sb, comp_ids) or 1
    if data["weeks"]:
        current_week = max(current_week, max(data["weeks"]))

    # Team abbreviations for every team_ref referenced by any pick, resolved
    # in one batched read here (not per-cell in the template) so board_data's
    # "exactly three reads" batching intent still holds for its own tests --
    # this is a fourth read the route layer adds on top.
    team_refs = {
        pick["team_ref"]
        for entry_picks in data["picks"].values()
        for pick in entry_picks.values()
        if pick.get("team_ref")
    }
    resolved_teams = teams_by_ref(sb, team_refs)
    team_abbrs = {
        ref: team.get("abbreviation", ref)
        for ref, team in resolved_teams.items()
    }

    # League for logo URLs, derived from the pool's competition (default
    # "nfl" -- survivor pools are NFL-only today, but this stays derived
    # rather than hardcoded so it doesn't silently break if that changes).
    # Reuses the teams already fetched above for team_abbrs -- no extra
    # per-team query.
    league = "nfl"
    if comp_ids:
        comp_rows = sb.table("competitions").select("league").in_(
            "id", comp_ids
        ).execute().data
        if comp_rows and comp_rows[0].get("league"):
            league = comp_rows[0]["league"]
    team_logos = {
        ref: team_logo_url(league, team.get("ext_id"))
        for ref, team in resolved_teams.items()
    }

    # Per-PICK reveal, computed from each pick's OWN game (never from whether
    # anyone has picked a week yet). A pick is shown to other members only once
    # it has locked -- now >= min(its game's kickoff, that week's Sunday 1 PM) --
    # so an early-game pick (Thu/Fri/Sat) reveals the moment that game kicks off
    # while every Sunday/Monday pick stays hidden until the Sunday 1 PM anchor.
    # Conservative default: a pick whose game has no kickoff data yet stays
    # hidden rather than leaking early. Stamped onto each pick dict for the
    # template's `pick.revealed` gate.
    now = datetime.now(ET)
    kickoff_by_game, sunday_by_week, games_by_espn_id = _reveal_maps(sb, comp_ids)
    ext_by_ref = {ref: team.get("ext_id") for ref, team in resolved_teams.items()}
    for entry_picks in data["picks"].values():
        for pick in entry_picks.values():
            kickoff = kickoff_by_game.get(pick.get("espn_game_id"))
            wk_sunday = sunday_by_week.get(pick.get("week"))
            pick["revealed"] = bool(
                kickoff and wk_sunday and now >= pick_lock_at(kickoff, wk_sunday)
            )
            # display_result colors the cell from the pick's OWN game the moment
            # it finishes -- so a completed game shows win/loss even while the rest
            # of the week is still being played (the whole-week resolver only
            # writes pick.result once EVERY game is final). Falls back to the
            # stored result when the game isn't complete yet. Elimination status
            # still waits for full-week resolution (mercy needs every result).
            game = games_by_espn_id.get(pick.get("espn_game_id"))
            display = pick.get("result")
            if game and game.get("is_complete"):
                team_ext = ext_by_ref.get(pick.get("team_ref"))
                for tid, outcome in match_outcomes(game):
                    if str(tid) == str(team_ext):
                        display = "tie" if outcome == "draw" else outcome
                        break
                else:
                    display = "loss"  # picked team not in the game -> a loss
            pick["display_result"] = display

    # Per-week reveal, still used for the buyback (↩) marker only -- it flags a
    # re-entry, not a team choice, so it reveals at the week's Sunday 1 PM anchor
    # rather than per-pick. Same conservative default (no game data -> hidden).
    week_locked = {}
    for w in range(1, current_week + 1):
        wk_sunday = sunday_by_week.get(w)
        week_locked[w] = bool(
            wk_sunday and now >= datetime.combine(wk_sunday, time(13, 0), tzinfo=ET)
        )
    current_week_locked = week_locked.get(current_week, False)

    # A member always sees their OWN pick, even pre-lock -- only other
    # members' picks are hidden for an unlocked week. This is a fifth read
    # (on top of board_data's three plus team_abbrs' one): find the viewing
    # user's membership in this pool, then their entry, if any.
    viewer_member = sb.table("pool_members").select("id").eq(
        "pool_id", pool_id
    ).eq("user_id", session["user_id"]).execute().data
    viewer_member_id = viewer_member[0]["id"] if viewer_member else None
    viewer_entry_id = next(
        (e["id"] for e in data["entries"] if e["member_id"] == viewer_member_id),
        None,
    ) if viewer_member_id else None

    # Inline weekly pick section: same data the standalone pick page/JSON
    # endpoint serve (_pick_board_data), scoped to the viewing member's own
    # entry only -- reuses the pool_members row already fetched above rather
    # than a second query. None for a non-member viewer, so the template
    # simply omits the section.
    pick_data = _pick_board_data(sb, pool_id, viewer_member[0]) if viewer_member else None

    alive_count = sum(1 for e in data["entries"] if e["status"] == "active")

    # Buyback summary per entry -- drives the Player Results expand detail's
    # "Super BuyBack: available/used" and "Regular buybacks used: N" lines.
    # Attached directly onto each entry dict (rather than a parallel map) so
    # the template can read entry.super_used / entry.regular_count alongside
    # the entry.buybacks list it already iterates for the per-week glyph.
    for entry in data["entries"]:
        entry["super_used"] = any(b.get("kind") == "super" for b in entry["buybacks"])
        entry["regular_count"] = sum(1 for b in entry["buybacks"] if b.get("kind") == "regular")

    rules = pool.get("survivor_config") or {}

    # Commissioner panel data is only ever assembled for the pool's creator
    # -- everyone else gets `commish=None` and the template omits the panel
    # entirely (mirrors auction_room.html's `pool.creator_id ==
    # session.get('user_id')` gate).
    is_creator = pool["creator_id"] == session["user_id"]
    commish = _commish_panel_data(sb, pool_id, data, current_week) if is_creator else None

    # Returning players the creator can add directly (co-members from any of the
    # creator's past pools, not already in this one) -- the same "add players
    # you've played with" list the generic pool page offers. Only before settle.
    addable_players = []
    if is_creator and pool.get("draft_status") == "pending":
        from routes.pools import get_addable_players
        addable_players = get_addable_players(sb, pool_id, session["user_id"])

    return render_template(
        "pool/survivor_board.html",
        pool=pool, pool_id=pool_id, board=data, current_week=current_week,
        team_abbrs=team_abbrs, team_logos=team_logos,
        current_week_locked=current_week_locked,
        week_locked=week_locked, viewer_entry_id=viewer_entry_id,
        alive_count=alive_count, total_count=len(data["entries"]),
        commish=commish, rules=rules, pick_data=pick_data,
        addable_players=addable_players,
    )


@survivor_bp.route("/pool/<pool_id>/survivor/pick", methods=["POST"])
@login_required
def submit_survivor_pick(pool_id):
    sb = get_service_client()
    pool, member, err = _guard(sb, pool_id, session["user_id"])
    if err:
        return err

    data = request.get_json(silent=True) or {}
    team_ref = data.get("team_ref")
    espn_game_id = data.get("espn_game_id")
    week = data.get("week")
    if not team_ref or not espn_game_id or week is None:
        return jsonify({"error": "week, team_ref, espn_game_id required"}), 400
    try:
        week = int(week)
    except (TypeError, ValueError):
        return jsonify({"error": "week must be an integer"}), 400

    game, err = _validate_pick_target(sb, pool_id, week, team_ref, espn_game_id)
    if err:
        return err

    kickoff_at = _parse_iso(game.get("kickoff_at"))
    if kickoff_at is None:
        return jsonify({"error": "Game has no kickoff time yet"}), 400
    kickoff_et = kickoff_at.astimezone(ET)

    week_sunday = _week_sunday(sb, game.get("competition_id"), week) or kickoff_et.date()

    if is_locked(datetime.now(ET), kickoff_et, week_sunday):
        return jsonify({"error": "Picks are locked for this week"}), 409

    entry = get_or_create_entry(sb, pool_id, member["id"])

    # The lock check above only covers the game being picked. A member who
    # already holds a pick for this week whose OWN game has locked (e.g. a
    # Thursday team that is losing or has lost) must not be able to swap onto
    # a later game that is still open. Only the commissioner's assign-pick
    # route may change a locked pick.
    if _existing_pick_locked(sb, entry, week, week_sunday):
        return jsonify({"error": f"Your Week {week} pick is locked"}), 409

    try:
        pick = submit_pick(sb, entry, week, team_ref, espn_game_id)
    except TeamAlreadyUsed as exc:
        return jsonify({"error": str(exc)}), 400

    return jsonify({"ok": True, "pick": pick})


def _existing_pick_locked(sb, entry, week, week_sunday):
    """True when `entry` already has a pick for `week` and that pick's own
    game has passed its lock. A pick whose game row or kickoff can't be found
    falls back to the week's Sunday 1 PM ET anchor."""
    existing = sb.table("survivor_picks").select("espn_game_id").eq(
        "entry_id", entry["id"]
    ).eq("week", week).execute().data
    if not existing:
        return False
    now = datetime.now(ET)
    anchor = datetime.combine(week_sunday, time(13, 0), tzinfo=ET)
    games = sb.table("game_results").select("kickoff_at").eq(
        "espn_game_id", existing[0].get("espn_game_id")
    ).eq("week", week).execute().data
    kickoff = _parse_iso(games[0].get("kickoff_at")) if games else None
    if kickoff is None:
        return now >= anchor
    return is_locked(now, kickoff.astimezone(ET), week_sunday)


@survivor_bp.route("/pool/<pool_id>/survivor/buyback", methods=["POST"])
@login_required
def submit_survivor_buyback(pool_id):
    sb = get_service_client()
    pool, member, err = _guard(sb, pool_id, session["user_id"])
    if err:
        return err

    data = request.get_json(silent=True) or {}
    week = data.get("week")
    if week is None:
        return jsonify({"error": "week required"}), 400
    try:
        week = int(week)
    except (TypeError, ValueError):
        return jsonify({"error": "week must be an integer"}), 400

    entry = get_or_create_entry(sb, pool_id, member["id"])
    if entry["status"] != "eliminated":
        return jsonify({"error": "not eliminated"}), 400

    # A buyback re-enters you the week AFTER your loss -- it must be for a week
    # LATER than the one you were eliminated in. Buying back into the losing
    # week itself sets active_from_week to that week, so the resolver re-grades
    # the loss and eliminates you right back. Reject it with a clear message.
    elim_wk = entry.get("eliminated_week")
    if elim_wk is not None and week <= elim_wk:
        return jsonify({"error": f"Buy back into week {elim_wk + 1} or later — you were eliminated in week {elim_wk}."}), 400

    config = pool.get("survivor_config") or {}
    option = buyback_option(week, config)
    if not option or not option.get("kind"):
        return jsonify({"error": "No buyback window is open for that week"}), 400

    if option["kind"] == "super":
        existing_super = sb.table("survivor_buybacks").select("id").eq(
            "entry_id", entry["id"]
        ).eq("kind", "super").execute().data
        limit = option.get("limit")
        if limit is not None and len(existing_super) >= limit:
            return jsonify({"error": "Super buyback already used"}), 400

    buyback = record_buyback(sb, entry, week, option["kind"], fee=option.get("fee"))
    return jsonify({"ok": True, "buyback": buyback})


# ---------------------------------------------------------------------------
# Commissioner tools -- all creator-only. Unlike the member-facing routes
# above, these operate on any member's entry (by member_id) and generally
# bypass the guardrails members are held to (lock time, buyback windows):
# the commissioner is the manual-override valve when reality (a text from
# someone who forgot to pick, a scoring dispute) diverges from what the app
# recorded.
# ---------------------------------------------------------------------------

def _member_in_pool(sb, pool_id, member_id):
    return bool(sb.table("pool_members").select("id").eq(
        "id", member_id
    ).eq("pool_id", pool_id).execute().data)


def _backfill_missing_entries(sb, pool_id):
    """Belt-and-suspenders for add_member: ensure every pool_members row for
    this pool has a matching survivor_entries row before the board reads
    them. Covers any member added by a path that doesn't (yet, or ever)
    create an entry itself -- idempotent via get_or_create_entry, and cheap
    (two indexed reads) since it only inserts for members actually missing
    one. Same active_from_week=1 caveat as add_member: acceptable pre-season,
    since the current week isn't derivable here without extra queries."""
    member_rows = sb.table("pool_members").select("id").eq(
        "pool_id", pool_id
    ).execute().data
    existing_entries = sb.table("survivor_entries").select("member_id").eq(
        "pool_id", pool_id
    ).execute().data
    has_entry = {e["member_id"] for e in existing_entries}
    for m in member_rows:
        if m["id"] not in has_entry:
            get_or_create_entry(sb, pool_id, m["id"])


@survivor_bp.route("/pool/<pool_id>/survivor/assign-pick", methods=["POST"])
@login_required
def assign_pick(pool_id):
    """Commissioner sets (or replaces) a member's pick for a week, bypassing
    the lock entirely. Still enforced: the team must actually be playing in
    that game that week, and TeamAlreadyUsed still applies -- discretion over
    *when* a pick can be made, not over the one-team-once rule."""
    sb = get_service_client()
    _pool, _viewer, err = _guard(sb, pool_id, session["user_id"], creator_only=True)
    if err:
        return err

    data = request.get_json(silent=True) or {}
    member_id = data.get("member_id")
    team_ref = data.get("team_ref")
    espn_game_id = data.get("espn_game_id")
    week = data.get("week")
    note = data.get("note")
    if not member_id or not team_ref or not espn_game_id or week is None:
        return jsonify({"error": "member_id, week, team_ref, espn_game_id required"}), 400
    try:
        week = int(week)
    except (TypeError, ValueError):
        return jsonify({"error": "week must be an integer"}), 400

    if not _member_in_pool(sb, pool_id, member_id):
        return jsonify({"error": "Member not in pool"}), 400

    _game, err = _validate_pick_target(sb, pool_id, week, team_ref, espn_game_id)
    if err:
        return err

    entry = get_or_create_entry(sb, pool_id, member_id)
    try:
        pick = submit_pick(
            sb, entry, week, team_ref, espn_game_id,
            set_by="commissioner", override_note=note,
        )
    except TeamAlreadyUsed as exc:
        return jsonify({"error": str(exc)}), 400

    return jsonify({"ok": True, "pick": pick})


@survivor_bp.route("/pool/<pool_id>/survivor/buyback-for", methods=["POST"])
@login_required
def record_buyback_for(pool_id):
    """Commissioner records a buyback on a member's behalf (e.g. cash handed
    over in person), bypassing the normal window/limit checks a self-serve
    buyback goes through."""
    sb = get_service_client()
    _pool, _viewer, err = _guard(sb, pool_id, session["user_id"], creator_only=True)
    if err:
        return err

    data = request.get_json(silent=True) or {}
    member_id = data.get("member_id")
    week = data.get("week")
    kind = data.get("kind", "regular")
    fee = data.get("fee")
    if not member_id or week is None:
        return jsonify({"error": "member_id and week required"}), 400
    try:
        week = int(week)
    except (TypeError, ValueError):
        return jsonify({"error": "week must be an integer"}), 400
    if kind not in ("regular", "super"):
        return jsonify({"error": "kind must be 'regular' or 'super'"}), 400

    if not _member_in_pool(sb, pool_id, member_id):
        return jsonify({"error": "Member not in pool"}), 400

    entry = get_or_create_entry(sb, pool_id, member_id)
    # Same guard as the self-serve route: re-enter the week AFTER the loss, not
    # the losing week itself (which active_from_week would then re-grade and
    # eliminate). This is the exact mistake that put week-1 losers back OUT.
    elim_wk = entry.get("eliminated_week")
    if elim_wk is not None and week <= elim_wk:
        return jsonify({"error": f"Buy back into week {elim_wk + 1} or later — this player was eliminated in week {elim_wk}."}), 400
    try:
        buyback = record_buyback(sb, entry, week, kind, fee=fee)
    except Exception as exc:
        # A second super buyback trips the uniq_super_buyback partial index;
        # surface it as a clean 400 (mirroring submit_pick's TeamAlreadyUsed
        # mapping) rather than bubbling an unhandled 500.
        if _is_unique_violation(exc):
            return jsonify({"error": "Super buyback already used"}), 400
        raise
    return jsonify({"ok": True, "buyback": buyback})


@survivor_bp.route("/pool/<pool_id>/survivor/set-status", methods=["POST"])
@login_required
def set_status(pool_id):
    """Commissioner eliminates or reinstates a member's entry directly."""
    sb = get_service_client()
    _pool, _viewer, err = _guard(sb, pool_id, session["user_id"], creator_only=True)
    if err:
        return err

    data = request.get_json(silent=True) or {}
    member_id = data.get("member_id")
    status = data.get("status")
    eliminated_week = data.get("eliminated_week")
    if not member_id or status not in ("active", "eliminated"):
        return jsonify({"error": "member_id and status ('active'|'eliminated') required"}), 400

    # Reinstating advances the active_from_week watermark so the next
    # re-resolution (which re-grades every past week on every ESPN sync)
    # can't re-eliminate the entry on a loss from before it was reinstated.
    # The commissioner may pass it explicitly (active_from_week or week);
    # otherwise default to the pool's current week. Eliminating leaves the
    # watermark alone.
    active_from_week = None
    if status == "active":
        eliminated_week = None
        raw_afw = data.get("active_from_week", data.get("week"))
        if raw_afw is not None:
            try:
                active_from_week = int(raw_afw)
            except (TypeError, ValueError):
                return jsonify({"error": "active_from_week must be an integer"}), 400
        else:
            comp_ids = get_pool_competition_ids(sb, pool_id)
            active_from_week = _resolve_current_week(sb, comp_ids)
    elif eliminated_week is not None:
        try:
            eliminated_week = int(eliminated_week)
        except (TypeError, ValueError):
            return jsonify({"error": "eliminated_week must be an integer"}), 400

    if not _member_in_pool(sb, pool_id, member_id):
        return jsonify({"error": "Member not in pool"}), 400

    entry = get_or_create_entry(sb, pool_id, member_id)
    update_payload = {"status": status, "eliminated_week": eliminated_week}
    if status == "active" and active_from_week is not None:
        update_payload["active_from_week"] = active_from_week
    updated = sb.table("survivor_entries").update(
        update_payload
    ).eq("id", entry["id"]).execute().data
    return jsonify({"ok": True, "entry": updated[0] if updated else entry})


@survivor_bp.route("/pool/<pool_id>/survivor/resolve", methods=["POST"])
@login_required
def resolve_now(pool_id):
    """Re-run the resolver for one week of this pool. Idempotent: it's a pure
    function of the current entries/picks/games rows, so calling it again
    after more games go final (or with nothing changed at all) just re-derives
    and re-writes the same state -- safe to use as a manual "nudge" alongside
    the automatic resolve_and_apply() the ESPN sync path (cron + throttled
    poll) already runs on every sync. Delegates to
    services.survivor_data.resolve_week_for_pool, the same routine that path
    uses."""
    sb = get_service_client()
    pool, _viewer, err = _guard(sb, pool_id, session["user_id"], creator_only=True)
    if err:
        return err

    data = request.get_json(silent=True) or {}
    week = data.get("week")
    if week is None:
        return jsonify({"error": "week required"}), 400
    try:
        week = int(week)
    except (TypeError, ValueError):
        return jsonify({"error": "week must be an integer"}), 400

    resolution = resolve_week_for_pool(sb, pool, week)
    return jsonify({"ok": True, "resolution": resolution})


@survivor_bp.route("/pool/<pool_id>/survivor/settle", methods=["POST"])
@login_required
def settle_season(pool_id):
    """Mark the pool settled and record the winner(s) -- whichever entries are
    still 'active' when the commissioner calls it. Minimal by design: no
    payout tracking, just enough state for the UI to show "season over" and
    who won."""
    sb = get_service_client()
    pool, _viewer, err = _guard(sb, pool_id, session["user_id"], creator_only=True)
    if err:
        return err

    entries = sb.table("survivor_entries").select("*").eq("pool_id", pool_id).execute().data
    winner_entry_ids = [e["id"] for e in entries if e.get("status") == "active"]

    config = dict(pool.get("survivor_config") or {})
    config["settled"] = True
    config["winner_entry_ids"] = winner_entry_ids

    sb.table("pools").update({
        "draft_status": "complete",
        "survivor_config": config,
    }).eq("id", pool_id).execute()

    return jsonify({"ok": True, "winner_entry_ids": winner_entry_ids})
