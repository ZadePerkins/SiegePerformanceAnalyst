"""Gremlin Integrity: isolated benchmark pilot. No Discord integration."""
import argparse
import asyncio
from contextlib import closing
from datetime import datetime, timezone
import json
import math
from pathlib import Path
import sqlite3
from statistics import median
from urllib.parse import quote, urlencode
from uuid import UUID

from stats_api import StatsAPI, LookupErrorMessage, match_history_path
from api_budget import Budget

ROOT = Path(__file__).resolve().parent
PLAYLISTS = {
    "ranked-solo": ("ranked-solo-bomb", "ranked_solo_season_records"),
    "ranked": ("ranked-bomb", "ranked_season_records"),
}
MAX_REQUESTS = 5  # Either match pilot or leaderboard coverage check.
MIN_GROUP = 5


def mapping(value):
    return value if isinstance(value, dict) else {}


def identifier(value):
    try:
        return str(UUID(str(value)))
    except (ValueError, TypeError, AttributeError):
        return None


def number(value, low=0, high=None):
    if type(value) not in (int, float) or not math.isfinite(value):
        return None
    return value if value >= low and (high is None or value <= high) else None


class PlaylistMismatch(ValueError):
    """The history endpoint and detail endpoint disagree on the queue."""


def opponents(detail, seed, match_id, playlist):
    if not isinstance(detail, dict):
        raise ValueError("Unexpected match response type.")
    if identifier(detail.get("id")) != match_id:
        raise ValueError("Match detail ID did not match the requested game.")

    expected_mode = PLAYLISTS[playlist][0]
    returned_mode = detail.get("mode")
    if detail.get("playlist") != playlist or (returned_mode is not None and returned_mode != expected_mode):
        raise PlaylistMismatch(
            f"Skipped ambiguous match: expected {playlist}/{expected_mode}; "
            f"detail returned {detail.get('playlist')}/{returned_mode}."
        )
    summaries = detail.get("player_summaries")
    profiles = detail.get("profiles")
    if not isinstance(summaries, list) or not isinstance(profiles, list):
        raise ValueError("Unexpected match detail schema.")
    visible = {identifier(p.get("id")) for p in profiles if isinstance(p, dict)
               and not p.get("hidden") and p.get("platform") == "pc"}
    own = [p for p in summaries if isinstance(p, dict)
           and identifier(p.get("profile_id")) == seed and not p.get("hidden")]
    if len(own) != 1 or type(own[0].get("team")) is not int or own[0]["team"] not in (0, 1):
        raise ValueError("Could not establish the seed player's team.")
    enemy = 1 - own[0]["team"]
    result = {identifier(p.get("profile_id")) for p in summaries
              if isinstance(p, dict) and type(p.get("team")) is int
              and p["team"] == enemy and not p.get("hidden") and not p.get("privacy_username")
              and identifier(p.get("profile_id")) in visible}
    result.discard(None)
    result.discard(seed)
    if len(result) > 5:
        raise ValueError("Unexpected opponent count; skipping match.")
    return result


def features(p, season, playlist, ranks):
    if not isinstance(p, dict) or p.get("hidden") or p.get("platform") != "pc":
        return None
    mode, rank_key = PLAYLISTS[playlist]
    seasons = mapping(p.get("season_mode_records"))
    current = mapping(mapping(seasons.get(season)).get(mode))
    count = number(current.get("matches"))
    if count is None or count < 1:
        return None
    rank = mapping(mapping(p.get(rank_key)).get(season))
    tier = mapping(ranks.get(rank.get("rank"))).get("tier")
    experience = sum(any((number(mapping(mapping(m).get(mo)).get("matches")) or 0) > 0
                         for mo, _ in PLAYLISTS.values()) for m in seasons.values())
    metrics = {"level": number(p.get("level"), 1), "rank_points": number(rank.get("rank_points")),
               "matches": count, "kd": number(current.get("kd")),
               "kpm": number(current.get("kpm")), "win_rate": number(current.get("wr"), 0, 100),
               "headshot_pct": number(current.get("hs"), 0, 100) if (number(current.get("kills")) or 0) > 0 else None,
               "ranked_seasons_observed": experience}
    # Missing or false flags do NOT mean verified legitimate players.
    return {"playlist": playlist, "tier": tier if isinstance(tier, str) else "unknown",
            "metrics": metrics,
            "ubisoft_positive": p.get("is_cheating_banned") is True,
            "third_party_positive": p.get("is_cheating_flagged") is True}


async def collect(api, seed, season, ranks):
    seen = set()
    candidates = {}
    accepted = 0
    skipped = []
    for playlist in PLAYLISTS:
        history = await api.fetch(match_history_path(seed, season, playlist, limit=1), background=True)
        if not isinstance(history, list) or len(history) > 1:
            raise ValueError("Unexpected match history response.")
        for m in history:
            if not isinstance(m, dict) or m.get("playlist") != playlist:
                raise ValueError("Unexpected playlist in history.")
            mid = identifier(m.get("id"))
            s = mapping(m.get("player_summary"))
            if not mid or s.get("outcome") not in ("win", "loss"):
                continue
            if s.get("profile_id") and identifier(s["profile_id"]) != seed:
                raise ValueError("History belongs to a different player.")
            if mid in seen:
                continue
            seen.add(mid)
            detail = await api.fetch("/matches/" + quote(mid, safe=""), background=True)
            try:
                ids = opponents(detail, seed, mid, playlist)
            except PlaylistMismatch as exc:
                skipped.append(str(exc))
                continue
            accepted += 1
            for pid in ids:
                candidates.setdefault(pid, set()).add(playlist)
    if len(candidates) > 10:
        raise ValueError("Pilot profile cap exceeded.")
    found, issues = await api.profiles(sorted(candidates), background=True)
    rows = []
    for pid, playlists in candidates.items():
        p = found.get(pid)
        if not p or identifier(p.get("id")) != pid:
            continue
        for playlist in sorted(playlists):
            row = features(p, season, playlist, ranks)
            if row is not None:
                rows.append(row)
    return rows, {"matches": accepted, "matches_checked": len(seen), "ambiguous_matches_skipped": len(skipped), "unique_candidates": len(candidates),
                  "profiles_returned": len(found), "usable_playlist_rows": len(rows),
                  "issues": skipped + issues}


def summarize(rows):
    # Only aggregate groups, no identifiable rows, per-player scores or history.
    groups = []
    for playlist in PLAYLISTS:
        group = [r for r in rows if r["playlist"] == playlist]
        for tier in ["all"] + sorted({r["tier"] for r in group} - {"all"}):
            selected = group if tier == "all" else [r for r in group if r["tier"] == tier]
            if len(selected) < MIN_GROUP:
                continue
            result = {"playlist": playlist, "tier": tier, "n": len(selected), "metrics": {}}
            for key in selected[0]["metrics"]:
                values = [r["metrics"][key] for r in selected if r["metrics"][key] is not None]
                result["metrics"][key] = {"n": len(values), "median": median(values) if len(values) >= MIN_GROUP else None}
            # Keep official and third-party positive labels separate; omit small counts.
            for flag in ("ubisoft_positive", "third_party_positive"):
                total = sum(r[flag] for r in selected)
                result[flag] = total if total >= MIN_GROUP and len(selected)-total >= MIN_GROUP else None
            groups.append(result)
    return groups


def save_summary(db, season, groups, synthetic):
    # Replace the last pilot snapshot; don't accumulate repeated opponent samples.
    with closing(sqlite3.connect(db)) as c, c:
        c.execute("CREATE TABLE IF NOT EXISTS pilot (id INTEGER PRIMARY KEY CHECK(id=1), "
                  "season TEXT, collected_at TEXT, synthetic INTEGER, summary TEXT)")
        c.execute("INSERT OR REPLACE INTO pilot VALUES (1,?,?,?,?)",
                  (season, datetime.now(timezone.utc).isoformat(), int(synthetic), json.dumps(groups, allow_nan=False)))


def demo_fixture():
    """Invented sample only. No real account identifiers."""
    def uid(i):
        return str(UUID(int=i))
    season, seed = "demo-season", uid(1)
    ranks = {"demo-gold": {"tier": "gold"}}
    profiles, details, histories = {}, {}, {}
    for i, playlist in enumerate(PLAYLISTS):
        mid = uid(100+i)
        ids = [uid(j) for j in range(2+i*5, 7+i*5)]
        mode, rank_key = PLAYLISTS[playlist]
        for j, pid in enumerate(ids):
            profiles[pid] = {"id": pid, "platform": "pc", "level": 100+j*20,
                             "season_mode_records": {season: {mode: {"matches": 20+j, "kd": 0.8+j/10,
                                                                       "kpm": 4+j/2, "wr": 50+j, "hs": 40+j,
                                                                       "kills": 80+j}}},
                             rank_key: {season: {"rank": "demo-gold", "rank_points": 2500+j*50}}}
        details[mid] = {"id": mid, "playlist": playlist,
                        "player_summaries": [{"profile_id": seed, "team": 0}] +
                                            [{"profile_id": pid, "team": 1} for pid in ids],
                        "profiles": [{"id": seed, "platform": "pc"}] + [profiles[pid] for pid in ids]}
        histories[match_history_path(seed, season, playlist, limit=1)] = [
            {"id": mid, "playlist": playlist, "player_summary": {"profile_id": seed, "outcome": "win"}}]
    class Response:
        status_code, headers = 200, {}
        def __init__(self, data): self.data = data
        def json(self): return self.data
    calls = []
    def request(method, url, **kwargs):
        calls.append((method, url))
        path = url.split("/v2", 1)[1]
        if method == "POST":
            return Response([profiles[pid] for pid in kwargs["json"]["profile_ids"]])
        return Response(details[path.split("/")[-1]] if path.startswith("/matches/") else histories[path])
    api = StatsAPI("https://example.invalid/v2", "synthetic", request, OSError, interval=0)
    return api, seed, season, ranks, calls


def positive_int(value, name, minimum=0):
    if type(value) is not int or value < minimum:
        raise ValueError(f"Unexpected {name} in leaderboard response.")
    return value


def leaderboard_page(data, season, page, ranks):
    if not isinstance(data, dict):
        raise ValueError("Unexpected leaderboard response type.")
    if data.get("board") != "ranked" or data.get("stat") != "rp" or data.get("platform_family") != "pc" or data.get("season") != season:
        raise ValueError("Leaderboard metadata does not match ranked PC RP and requested season.")
    pagination = mapping(data.get("pagination"))
    if pagination.get("page") != page or pagination.get("per_page") != 100:
        raise ValueError("Leaderboard pagination did not match requested page.")
    total = positive_int(pagination.get("total_items"), "total_items")
    pages = positive_int(pagination.get("total_pages"), "total_pages")
    cap = positive_int(data.get("max_entries"), "max_entries")
    entries = data.get("entries")
    if not isinstance(entries, list) or len(entries) > 100:
        raise ValueError("Unexpected leaderboard entries.")
    if total > cap or pages != (total + 99)//100:
        raise ValueError("Inconsistent leaderboard totals and cap.")
    if len(entries) != max(0, min(100, total - (page-1)*100)):
        raise ValueError("Unexpected number of entries on requested page.")
    tiers = {}
    visible = 0
    fields = {k: 0 for k in ("kd", "kpm", "wr", "hs", "matches")}
    season_records = 0
    for entry in entries:
        profile = mapping(mapping(entry).get("profile"))
        if profile.get("hidden") or profile.get("platform") != "pc":
            continue
        visible += 1
        rank_record = mapping(profile.get("ranked_season_record"))
        mode_record = mapping(profile.get("ranked_season_mode_record"))
        tier = "unknown"
        if rank_record.get("season") == season:
            tier = mapping(ranks.get(rank_record.get("rank"))).get("tier", "unknown")
        if not isinstance(tier, str):
            tier = "unknown"
        tiers[tier] = tiers.get(tier, 0) + 1
        if mode_record.get("season") == season and mode_record.get("mode") == "ranked-bomb":
            season_records += 1
            for k in fields:
                if number(mode_record.get(k)) is not None:
                    fields[k] += 1
    return {"page": page, "entries_returned": len(entries), "visible_pc_entries": visible,
            "tier_counts_at_least_five": {k: v for k, v in sorted(tiers.items()) if v >= MIN_GROUP},
            "other_or_small_tier_entries": sum(v for v in tiers.values() if v < MIN_GROUP),
            "flex_season_records": season_records, "metric_field_coverage": fields,
            "total_items": total, "total_pages": pages, "max_entries": cap,
            "last_updated": data.get("last_updated")}


def distribution_summary(data, season, ranks):
    if not isinstance(data, dict) or data.get("season") != season or data.get("platform") != "pc":
        raise ValueError("Rank distribution metadata mismatch.")
    items = data.get("ranks")
    if not isinstance(items, list):
        raise ValueError("Unexpected rank distribution response.")
    tiers = {}
    seen = set()
    for item in items:
        item = mapping(item)
        slug = item.get("rank")
        if not isinstance(slug, str) or slug in seen:
            raise ValueError("Invalid or repeated distribution rank.")
        seen.add(slug)
        tier = mapping(ranks.get(slug)).get("tier", "unknown")
        if not isinstance(tier, str):
            tier = "unknown"
        count = positive_int(item.get("total_profiles"), "rank population")
        tiers[tier] = tiers.get(tier, 0) + count
    total = positive_int(data.get("total_profiles"), "total population")
    return {"total_profiles": total, "tier_counts": tiers,
            "counts_sum_matches_total": sum(tiers.values()) == total,
            "last_updated": data.get("last_updated")}


async def leaderboard_probe(api, season, ranks):
    """Coverage only: first, middle, last advertised pages plus two distributions."""
    def board_path(page):
        return "/leaderboards/ranked?" + urlencode(dict(stat="rp", platform="pc", season=season, page=page, per_page=100))
    result = {"season": season, "board": "ranked (Flex)", "platform": "pc",
              "pages": [], "distributions": {}, "issues": []}
    first = leaderboard_page(await api.fetch(board_path(1), background=True), season, 1, ranks)
    result["pages"].append(first)
    pages = first["total_pages"]
    for page in sorted({(pages+1)//2, pages} - {0, 1}):
        info = leaderboard_page(await api.fetch(board_path(page), background=True), season, page, ranks)
        if info["last_updated"] != first["last_updated"] or info["total_items"] != first["total_items"]:
            result["issues"].append("Board changed during check; page coverage is not one consistent snapshot.")
        result["pages"].append(info)
    for playlist in ("ranked", "ranked-solo"):
        path = "/distributions/ranks?" + urlencode(dict(platform="pc", season=season, playlist=playlist))
        data = await api.fetch(path, background=True)
        result["distributions"][playlist] = distribution_summary(data, season, ranks)
    return result


async def run(args):
    if not args.live:
        if args.leaderboard_probe:
            raise ValueError("Leaderboard probe needs --live and approved leaderboard access.")
        api, seed, season, ranks, calls = demo_fixture()
        rows, diagnostic = await collect(api, seed, season, ranks)
        groups = summarize(rows)
        save_summary(ROOT/"integrity_demo.sqlite", season, groups, True)
        print("SYNTHETIC DATA ONLY — zero live requests")
        print("Simulated API requests:", len(calls))
    else:
        if not args.approved_use or args.daily_remaining is None or args.monthly_remaining is None:
            raise ValueError("Live pilot requires approved research use and current dashboard quota values.")
        if args.daily_remaining < 25 or args.monthly_remaining < 505:
            raise ValueError("Insufficient quota above the bot's reserves.")
        seed = identifier(args.profile_id)
        if not seed and not args.leaderboard_probe:
            raise ValueError("Supply your own consenting PC profile UUID with --profile-id.")
        import os
        import requests
        from dotenv import load_dotenv
        from season_config import season_info
        load_dotenv(ROOT/".env")
        key = os.getenv("STATS_API_KEY", "").strip()
        if not key:
            raise ValueError("STATS_API_KEY missing from .env.")
        budget = Budget(ROOT/"api_usage.sqlite")
        for window, used, limit, reserve in budget.snapshot():
            if limit-used < reserve+MAX_REQUESTS:
                raise ValueError("Local bot budget has insufficient remaining quota.")
        charged = 0
        def request(method, url, **kwargs):
            nonlocal charged
            if not url.endswith("/config"):
                if charged >= MAX_REQUESTS:
                    raise OSError("Pilot request cap reached.")
                charged += 1
            return requests.request(method, url, **kwargs)
        api = StatsAPI("https://api.stats.cc/siege/v2", key, request,
                       (requests.RequestException, OSError), budget=budget)
        config = await api.config()
        season, _ = season_info(config)
        if args.leaderboard_probe:
            result = await leaderboard_probe(api, season, config["ranks"])
            print("LIVE LEADERBOARD COVERAGE CHECK — Stats.cc data")
            print("Chargeable requests attempted:", charged, "(+ one config request)")
            print(json.dumps(result, indent=2, allow_nan=False))
            print("Coverage only; no player data persisted, no benchmark inferred.")
            return
        rows, diagnostic = await collect(api, seed, season, config["ranks"])
        groups = summarize(rows)
        # No raw profile snapshots, IDs or match IDs persisted or exported.
        save_summary(ROOT/"integrity_pilot.sqlite", season, groups, False)
        print("LIVE PRIVATE AGGREGATE PILOT — Stats.cc data")
        print("Chargeable requests attempted:", charged, "(+ one config request)")
    print(json.dumps(diagnostic, indent=2))
    print("Aggregate groups with at least 5 observations:", len(groups))
    print(json.dumps(groups, indent=2, allow_nan=False))
    print("No suspicion score; a sample this small is not a benchmark.")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--live", action="store_true", help="Run only after provider approves the use.")
    parser.add_argument("--approved-use", action="store_true")
    parser.add_argument("--leaderboard-probe", action="store_true", help="Check PC ranked board pagination and rank coverage.")
    parser.add_argument("--profile-id")
    parser.add_argument("--daily-remaining", type=int)
    parser.add_argument("--monthly-remaining", type=int)
    args = parser.parse_args()
    try:
        asyncio.run(run(args))
    except (ValueError, LookupErrorMessage, sqlite3.Error) as e:
        parser.exit(1, f"Pilot stopped: {e}\n")


if __name__ == "__main__":
    main()
