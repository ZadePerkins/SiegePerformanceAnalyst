"""Gremlin Integrity: anonymous match anomaly research, not a cheating detector."""
import argparse
import asyncio
from collections import Counter
from copy import deepcopy
from contextlib import closing
from datetime import datetime, timezone
import json
import math
from pathlib import Path
import sqlite3
from statistics import median
from urllib.parse import quote

from integrity_backfill import STEPS, QUEUES, MODE, match_features, digest
from integrity_research import identifier, mapping, number
from stats_api import match_history_path, LookupErrorMessage

ROOT = Path(__file__).resolve().parent
BASELINE = ROOT/"integrity_baseline.json"
BACKFILL = ROOT/"integrity_backfill.sqlite"
MIN_REFERENCE = 100
MIN_CURRENT = 25
MIN_PRIOR = 60
# Lower sample thresholds are descriptive only, never used for alerts or learning.
MIN_CONTEXT_CURRENT = 10
MIN_CONTEXT_PRIOR = 20
HIGH_SEASON_KD = 1.8
HIGH_SEASON_KPM = 7.5
LOW_LEVEL = 100
ACCOUNT_WEIGHT = .70
MATCH_WEIGHT = .30
ACCOUNT_STEPS={"kd_delta":.1,"kpm_delta":.5,"peak_tier_delta":1,"prior_matches":25}
# Cross-queue comparisons must not contaminate the same-queue reference.
ACCOUNT_STEPS.update({"flex_history_"+k:v for k,v in list(ACCOUNT_STEPS.items())})


def utc(value):
    d=datetime.fromisoformat(value.replace("Z","+00:00"))
    if d.tzinfo is None:
        raise ValueError("Timestamp lacks time zone.")
    return d.astimezone(timezone.utc)


def export_baseline(db=BACKFILL, destination=BASELINE):
    """Export anonymous histograms only; no match digests or seed/opponent IDs."""
    if not Path(db).is_file():
        raise ValueError("Complete the backfill before exporting a baseline.")
    uri=Path(db).resolve().as_uri()+"?mode=ro"
    with closing(sqlite3.connect(uri,uri=True)) as c:
        meta=dict(c.execute("SELECT key,value FROM meta"))
        if not meta.get("season"):
            raise ValueError("Backfill lacks season metadata.")
        scans=c.execute("SELECT COUNT(*),COALESCE(SUM(done),0) FROM scans").fetchone()
        if scans!=(2,2) or c.execute("SELECT 1 FROM matches WHERE state='pending' LIMIT 1").fetchone():
            raise ValueError("Finish the backfill before exporting.")
        groups={}
        for cohort,matches,observations in c.execute("SELECT * FROM groups"):
            metrics={}
            for metric in STEPS:
                metrics[metric]=[[b,n] for b,n in c.execute(
                    "SELECT bucket,count FROM hist WHERE cohort=? AND metric=? ORDER BY bucket",(cohort,metric))]
            groups[cohort]={"matches":matches,"observations":observations,"metrics":metrics}
    value={"version":1,"season":meta["season"],"exported_at":datetime.now(timezone.utc).isoformat(),
           "steps":STEPS,"groups":groups}
    path=Path(destination)
    tmp=path.with_suffix(".tmp")
    tmp.write_text(json.dumps(value,indent=2),encoding="utf-8")
    tmp.replace(path)
    return value


def load_baseline(path,season):
    if not Path(path).is_file():
        raise ValueError("No private baseline installed. Run the export command on the backfill PC.")
    try:
        result=json.loads(Path(path).read_text(encoding="utf-8"))
        if result.get("version")!=1 or result.get("season")!=season or result.get("steps")!=STEPS:
            raise ValueError("Baseline version, season or metric steps do not match.")
        utc(result["exported_at"])
        for cohort,g in result["groups"].items():
            if cohort not in ("ranked","ranked-solo","unresolved_ranked"):
                raise ValueError("Unexpected baseline cohort.")
            for metric,bins in g["metrics"].items():
                if metric not in STEPS or any(type(b) is not int or type(n) is not int or b<0 or n<=0 for b,n in bins):
                    raise ValueError("Invalid baseline histogram.")
                if len({b for b,n in bins})!=len(bins):
                    raise ValueError("Repeated histogram bucket.")
        return result
    except (KeyError,TypeError,AttributeError,ValueError) as e:
        raise ValueError(f"Invalid or unavailable baseline: {e}") from None


def percentile(values,metric,value,minimum=MIN_REFERENCE):
    """Conservative empirical percentile: only reference values in strictly lower bins."""
    bins=values.get(metric,[])
    n=sum(count for _,count in bins)
    if n<minimum or value is None:
        return None
    bucket=math.floor(value/STEPS[metric]+1e-9)
    return 100*sum(count for b,count in bins if b<bucket)/n


def match_signal(summary,reference):
    metrics=match_features(summary)
    # K/D and multi-kills overlap strongly with kills/round; don't sum them as independent evidence.
    families={}
    for key in ("kills_per_round","opening_kills_per_round","survival_pct"):
        p=percentile(reference,key,metrics.get(key))
        if p is not None:
            families[key]=p
    if (number(summary.get("kills")) or 0)>=8:
        p=percentile(reference,"headshot_pct",metrics.get("headshot_pct"))
        if p is not None:
            families["headshot_pct"]=p
    if "kills_per_round" not in families:
        return {"index":None,"unusual":[]}
    index=max(families.values())
    return {"index":round(index,1),"unusual":[k for k,v in families.items() if v>=95]}


def account_signal(profile,season,queue,ranks,reference=None):
    """Prefer same-queue history; older Flex is contextual fallback for Solo/Duo."""
    if not isinstance(profile,dict) or profile.get("hidden") or profile.get("platform")!="pc":
        return {"index":None,"reasons":[]}
    records=mapping(profile.get("season_mode_records"))
    mode=MODE[queue]
    current=mapping(mapping(records.get(season)).get(mode))
    matches=number(current.get("matches"))
    kills=number(current.get("kills"))
    deaths=number(current.get("deaths"))
    def totals(record):
        m,k,d=(number(record.get(key)) for key in ("matches","kills","deaths"))
        return (m,k,d) if m is not None and m>0 and k is not None and d is not None and d>0 else None
    def previous(selected_mode):
        return [t for slug,items in records.items() if slug!=season
                if (t:=totals(mapping(mapping(items).get(selected_mode)))) is not None]
    earlier=previous(mode)
    prior_matches=sum(m for m,_,_ in earlier)
    cross_queue=False
    if queue=="ranked-solo" and prior_matches<MIN_PRIOR:
        earlier=previous(MODE["ranked"])
        prior_matches=sum(m for m,_,_ in earlier)
        cross_queue=True
    if matches is None or kills is None or deaths is None or deaths<=0:
        return {"index":None,"reasons":[],"coverage":"missing_current_stats"}
    if matches<MIN_CURRENT:
        return {"index":None,"reasons":[],"coverage":"few_current_matches"}
    if prior_matches<MIN_PRIOR:
        return {"index":None,"reasons":[],"coverage":"few_prior_matches"}
    prior_kills=sum(k for _,k,_ in earlier)
    prior_deaths=sum(d for _,_,d in earlier)
    kd=kills/deaths
    historical_kd=prior_kills/prior_deaths
    kpm=kills/matches
    historical_kpm=prior_kills/prior_matches
    reasons=[]
    # Explicit provisional heuristics. K/D and kills/match overlap: max, not sum.
    kd_change=(kd-historical_kd>=.4 and kd>=1.4*historical_kd and historical_kd>0)
    kpm_change=(kpm-historical_kpm>=1.5 and kpm>=1.3*historical_kpm and historical_kpm>0)
    strength=60 if kd_change or kpm_change else 0
    if kd_change: reasons.append("historical_kd_jump")
    if kpm_change: reasons.append("historical_kpm_jump")
    key="ranked_solo_season_records" if queue=="ranked-solo" else "ranked_season_records"
    history=mapping(profile.get(key))
    tiers={name:i for i,name in enumerate(("copper","bronze","silver","gold","platinum","emerald","diamond","champion"))}
    def tier(rec):
        return tiers.get(mapping(ranks.get(mapping(rec).get("max_rank"))).get("tier"))
    old=[tier(v) for slug,v in history.items() if slug!=season]
    old=[v for v in old if v is not None]
    now=tier(history.get(season))
    if not cross_queue and now is not None and old and now-max(old)>=2:
        reasons.append("peak_rank_jump")
        strength+=40
    metrics={"kd_delta":kd-historical_kd,"kpm_delta":kpm-historical_kpm,"prior_matches":prior_matches}
    if not cross_queue and now is not None and old:
        metrics["peak_tier_delta"]=now-max(old)
    prefix="flex_history_" if cross_queue else ""
    metrics={prefix+k:v for k,v in metrics.items()}
    account_reference=reference or {}
    scores=[]
    for metric in (prefix+"kd_delta",prefix+"kpm_delta"):
        bins=account_reference.get(metric,[])
        n=sum(count for _,count in bins)
        if n>=MIN_REFERENCE:
            bucket=math.floor(metrics[metric]/ACCOUNT_STEPS[metric]+1e-9)
            scores.append(100*sum(count for b,count in bins if b<bucket)/n if metrics[metric]>0 else 0)
    if len(scores)==2:
        strength=round(max(scores),1)
        elevated=strength>=95
        if elevated:
            reasons.append("rare_historical_change")
        method="empirical"
    else:
        elevated=strength>=60
        method="provisional"
    return {"index":strength,"reasons":reasons,"metrics":metrics,"elevated":elevated,"method":method,"cross_queue":cross_queue}


def pooled_ranked_stats(rows):
    """Pool observed ranked records by actual counts, never average K/D ratios."""
    played=[]
    observed=False
    for row in rows:
        m=number(row.get("matches"))
        if m is not None:
            observed=True
        if m:
            played.append((m,row))
    games=sum(m for m,_ in played)
    kd=None
    kpm=None
    # Exact pooled K/D: ratio of total kills and deaths, not the mean of season ratios.
    raw=[(number(row.get("kills")),number(row.get("deaths"))) for _,row in played]
    if raw and all(k is not None and d is not None for k,d in raw):
        kills=sum(k for k,_ in raw)
        deaths=sum(d for _,d in raw)
        if deaths>0:
            kd=kills/deaths
    # A single published ratio can be used as-is, without estimating missing counts.
    if kd is None and len(played)==1:
        kd=number(played[0][1].get("kd"))
    contributions=[]
    for m,row in played:
        kills=number(row.get("kills"))
        rate=number(row.get("kpm"))
        if kills is not None:
            contributions.append(kills)
        elif rate is not None:
            contributions.append(rate*m)
    if games and len(contributions)==len(played):
        kpm=sum(contributions)/games
    return {"games":games,"observed":observed,"kd":kd,"kpm":kpm}


def account_context(profile,season,queue,ranks,full):
    """Account-level context across Flex and Solo/Duo; never used as alert evidence."""
    records=mapping(profile.get("season_mode_records"))
    current_rows=[mapping(mapping(records.get(season)).get(mode)) for mode in MODE.values()]
    prior_rows=[mapping(mapping(items).get(mode))
                for slug,items in records.items() if slug!=season for mode in MODE.values()]
    current=pooled_ranked_stats(current_rows)
    prior=pooled_ranked_stats(prior_rows)
    matches=current["games"]
    kd=current["kd"]
    kpm=current["kpm"]
    enough_current=matches>=MIN_CONTEXT_CURRENT
    checks={}
    if enough_current and kd is not None:
        checks["high_season_kd"]=kd>=HIGH_SEASON_KD
    if enough_current and kpm is not None:
        checks["high_season_kpm"]=kpm>=HIGH_SEASON_KPM
    level=number(profile.get("level"))
    if level is not None and level>0:
        checks["low_level"]=level<LOW_LEVEL

    # Peak rank is an independent comparison across published ranked seasons.
    tiers={name:i for i,name in enumerate(("copper","bronze","silver","gold","platinum","emerald","diamond","champion"))}
    def tier(record):
        return tiers.get(mapping(ranks.get(mapping(record).get("max_rank"))).get("tier"))
    old=[]
    now=[]
    prior_rank_counts_missing=False
    for key,mode in (("ranked_season_records",MODE["ranked"]),("ranked_solo_season_records",MODE["ranked-solo"])):
        for slug,rec in mapping(profile.get(key)).items():
            value=tier(rec)
            if value is None:
                continue
            if slug==season:
                now.append(value)
            else:
                old.append(value)
                row=mapping(mapping(records.get(slug)).get(mode))
                if not number(row.get("matches")):
                    prior_rank_counts_missing=True
    observed_history=prior["observed"] or bool(old)
    # If peak ranks exist but counts do not, history is present but its volume is unknown.
    enough_volume_info=prior["observed"] and not prior_rank_counts_missing
    if enough_current and ("high_season_kd" in checks or "high_season_kpm" in checks):
        high=checks.get("high_season_kd",False) or checks.get("high_season_kpm",False)
        if enough_volume_info:
            checks["limited_history_high_stats"]=prior["games"]<MIN_PRIOR and high
        elif not observed_history:
            checks["high_stats_history_unavailable"]=high
        else:
            checks["high_stats_history_volume_unknown"]=high
    if enough_current and now and old:
        checks["peak_rank_jump"]=max(now)-max(old)>=2

    # Descriptive only: use both queues before applying the sample gate.
    # Keep these changes out of the existing same-queue histograms and alert path.
    if enough_current and prior["games"]>=MIN_CONTEXT_PRIOR:
        prev_kd=prior["kd"]
        prev_kpm=prior["kpm"]
        if kd is not None and prev_kd is not None and prev_kd>0:
            checks["historical_kd_jump"]=kd-prev_kd>=.4 and kd>=1.4*prev_kd
        if kpm is not None and prev_kpm is not None and prev_kpm>0:
            checks["historical_kpm_jump"]=kpm-prev_kpm>=1.5 and kpm>=1.3*prev_kpm
    return {"checks":checks,"cross_queue":True,
            "early_season":current["observed"] and 0<matches<MIN_CONTEXT_CURRENT,
            "history_unavailable":not observed_history,
            "observed_prior":prior["games"] if prior["observed"] else None,
            "current_games":matches,"current_kd":kd,"current_kpm":kpm,
            "history_volume_unknown":observed_history and not enough_volume_info}


def history_diagnostic(profile,season,queue,ranks,full):
    """Counts only, for an explicit private review. No names, IDs or individual values."""
    records=mapping(profile.get("season_mode_records"))
    result=Counter()
    result["profiles"]=1
    if not records:
        result["missing_season_map"]=1
    prior_seasons=set()
    for label,selected in (("flex","ranked"),("solo","ranked-solo")):
        mode=MODE[selected]
        stats=mapping(mapping(records.get(season)).get(mode))
        matches=number(stats.get("matches"))
        if stats:
            result[label+"_current_rows"]+=1
        if matches is not None:
            result[label+"_current_matches"]+=matches
            if matches>=MIN_CURRENT:
                result[label+"_current_25plus"]+=1
            elif matches>=MIN_CONTEXT_CURRENT:
                result[label+"_current_10to24"]+=1
            elif matches>0:
                result[label+"_current_1to9"]+=1
            else:
                result[label+"_current_zero"]+=1
        elif stats:
            result[label+"_current_matches_missing"]+=1
        k=number(stats.get("kills"))
        d=number(stats.get("deaths"))
        if matches and k is not None and d and d>0:
            result[label+"_current_raw_usable"]+=1
        history=mapping(profile.get("ranked_solo_season_records" if selected=="ranked-solo" else "ranked_season_records"))
        for slug,rec in history.items():
            if slug==season:
                continue
            rec=mapping(rec)
            rank=rec.get("max_rank")
            if rank:
                result[label+"_prior_rank_rows"]+=1
                tier=mapping(ranks.get(rank)).get("tier")
                if tier in ("copper","bronze","silver","gold","platinum","emerald","diamond","champion"):
                    result[label+"_prior_rank_resolved"]+=1
                    prior_seasons.add(slug)
                elif not tier:
                    result[label+"_prior_rank_unresolved"]+=1
        raw_total=0
        usable_total=0
        for slug,items in records.items():
            if slug==season:
                continue
            row=mapping(mapping(items).get(mode))
            if not row:
                continue
            result[label+"_prior_rows"]+=1
            m,k,d=(number(row.get(field)) for field in ("matches","kills","deaths"))
            if m is None:
                result[label+"_excluded_missing_matches"]+=1
            elif m==0:
                result[label+"_excluded_zero_matches"]+=1
            else:
                raw_total+=m
                result[label+"_prior_played_rows"]+=1
                prior_seasons.add(slug)
                if number(row.get("kd")) is not None:
                    result[label+"_prior_kd_rows"]+=1
                if number(row.get("kpm")) is not None:
                    result[label+"_prior_kpm_rows"]+=1
                if k is None:
                    result[label+"_excluded_missing_kills"]+=1
                elif d is None:
                    result[label+"_excluded_missing_deaths"]+=1
                elif d==0:
                    result[label+"_excluded_zero_deaths"]+=1
                else:
                    result[label+"_prior_strict_rows"]+=1
                    usable_total+=m
        result[label+"_prior_raw_games"]+=raw_total
        result[label+"_prior_usable_games"]+=usable_total
        if raw_total>=MIN_PRIOR:
            result[label+"_profiles_prior_60plus"]+=1
        if usable_total>=MIN_PRIOR:
            result[label+"_profiles_usable_60plus"]+=1
        if raw_total>=MIN_PRIOR and usable_total<MIN_PRIOR:
            result[label+"_profiles_history_discarded"]+=1
    result["prior_season_observations"]=len(prior_seasons)
    result["profiles_prior_seasons"]=int(bool(prior_seasons))
    result["other_ranked_mode_rows"]=sum(1 for items in records.values() for mode in mapping(items)
                                         if isinstance(mode,str) and mode.startswith("ranked") and mode not in MODE.values())
    if full.get("index") is not None:
        result["strict_assessed"]+=1
        if full.get("cross_queue"):
            result["strict_flex_fallback"]+=1
    elif full.get("coverage") in ("few_current_matches","few_prior_matches","missing_current_stats"):
        result["strict_"+full["coverage"]]+=1
    return result


def format_history_diagnostic(result):
    if result.get("status")!="reviewed":
        return "No eligible completed match available."
    d=result.get("history_diagnostic",{})
    def v(k):
        return f"{d.get(k,0):g}"
    lines=[
        "HISTORY DIAGNOSTICS — aggregate only",
        f"Requested queue: {result.get('queue')} | API detail cohort: {result.get('cohort')}",
        f"Profiles: {v('profiles')}/5 | prior seasons observed in {v('profiles_prior_seasons')} profiles",
        f"Prior season observations: {v('prior_season_observations')} | other ranked-mode rows: {v('other_ranked_mode_rows')}",
        f"Missing season maps: {v('missing_season_map')}",
    ]
    for label,title in (("flex","FLEX"),("solo","SOLO/DUO")):
        def q(key): return v(label+"_"+key)
        lines.extend([
            "",
            title,
            f"Current records: {q('current_rows')} | games: {q('current_matches')} | raw usable: {q('current_raw_usable')}",
            f"Current profile counts 25+: {q('current_25plus')} | 10–24: {q('current_10to24')} | 1–9: {q('current_1to9')} | zero: {q('current_zero')} | missing count: {q('current_matches_missing')}",
            f"Prior ranked rows: {q('prior_rows')} | played: {q('prior_played_rows')} | strict usable: {q('prior_strict_rows')}",
            f"Prior games: {q('prior_raw_games')} | strict usable: {q('prior_usable_games')}",
            f"Profiles with 60+ prior games: {q('profiles_prior_60plus')} | strict 60+: {q('profiles_usable_60plus')} | lost to raw-stat filter: {q('profiles_history_discarded')}",
            f"Played prior rows with K/D: {q('prior_kd_rows')} | KPM: {q('prior_kpm_rows')}",
            f"Prior peak rank records: {q('prior_rank_rows')} | resolved tier: {q('prior_rank_resolved')} | unknown tier: {q('prior_rank_unresolved')}",
            f"Excluded rows (first reason): no match count {q('excluded_missing_matches')}, zero games {q('excluded_zero_matches')}, no kills {q('excluded_missing_kills')}, no deaths {q('excluded_missing_deaths')}, zero deaths {q('excluded_zero_deaths')}",
        ])
    lines.extend(["","STRICT GATE (25 current / 60 prior)",
        f"Assessed: {v('strict_assessed')} | Flex fallback: {v('strict_flex_fallback')}",
        f"Too few current: {v('strict_few_current_matches')} | too few comparable prior: {v('strict_few_prior_matches')} | missing current totals: {v('strict_missing_current_stats')}",
        f"Partial history comparison: {result.get('context_history_n',0)} profiles",
        "No individual data saved. Data from stats.cc."])
    return "\n".join(lines)


def roster(detail,seed,mid,queue):
    if not isinstance(detail,dict) or identifier(detail.get("id"))!=mid:
        raise ValueError("Match detail ID mismatch.")
    returned=detail.get("playlist")
    if returned not in QUEUES or detail.get("mode") not in MODE.values():
        raise ValueError("Unexpected non-ranked match detail.")
    cohort=queue if returned==queue and detail.get("mode")==MODE[queue] else "unresolved_ranked"
    players=detail.get("player_summaries")
    profiles=detail.get("profiles")
    if not isinstance(players,list) or not isinstance(profiles,list):
        raise ValueError("Unexpected match roster.")
    valid={identifier(p.get("id")) for p in profiles if isinstance(p,dict) and not p.get("hidden") and p.get("platform")=="pc"}
    valid.discard(None)
    own=[p for p in players if isinstance(p,dict) and identifier(p.get("profile_id"))==seed and not p.get("hidden")]
    if len(own)!=1 or type(own[0].get("team")) is not int or own[0]["team"] not in (0,1):
        raise ValueError("Cannot verify own team.")
    enemy=1-own[0]["team"]
    found={}
    for p in players:
        if not isinstance(p,dict) or type(p.get("team")) is not int or p["team"]!=enemy or p.get("hidden") or p.get("privacy_username"):
            continue
        pid=identifier(p.get("profile_id"))
        if pid in valid and pid!=seed:
            if pid in found:
                raise ValueError("Ambiguous opponent roster.")
            found[pid]=p
    if len(found)>5:
        raise ValueError("Ambiguous opponent count.")
    return cohort,found


def hypothetical_rp(history,queue):
    # Own loss only, exact recorded RP delta only. Not a prediction or entitlement.
    if mapping(history.get("player_summary")).get("outcome")!="loss":
        return None
    key="ranked_solo_session" if queue=="ranked-solo" else "ranked_session"
    delta=mapping(history.get(key)).get("rank_points_delta")
    return -delta if type(delta) is int and delta<0 else None


class LiveReference:
    """Anonymous rolling reference, scored before learning, deduped across consenting seeds."""
    def __init__(self,path):
        self.path=path

    def connect(self,baseline):
        c=sqlite3.connect(self.path,timeout=10)
        try:
            c.executescript("""
                CREATE TABLE IF NOT EXISTS reference_version (id INTEGER PRIMARY KEY CHECK(id=1), namespace TEXT);
                CREATE TABLE IF NOT EXISTS learned_matches (digest TEXT PRIMARY KEY);
                CREATE TABLE IF NOT EXISTS learned_groups (cohort TEXT PRIMARY KEY, matches INTEGER NOT NULL, observations INTEGER NOT NULL);
                CREATE TABLE IF NOT EXISTS learned_hist (cohort TEXT,kind TEXT,metric TEXT,bucket INTEGER,count INTEGER NOT NULL,
                    PRIMARY KEY(cohort,kind,metric,bucket));
            """)
            namespace=baseline["season"]+"|"+baseline["exported_at"]
            with c:
                row=c.execute("SELECT namespace FROM reference_version WHERE id=1").fetchone()
                if row is None or row[0]!=namespace:
                    c.execute("DELETE FROM learned_matches")
                    c.execute("DELETE FROM learned_groups")
                    c.execute("DELETE FROM learned_hist")
                    c.execute("INSERT OR REPLACE INTO reference_version VALUES (1,?)",(namespace,))
            return c
        except Exception:
            c.close()
            raise

    def read(self,baseline,token):
        result=deepcopy(baseline)
        with closing(self.connect(baseline)) as c:
            seen=bool(c.execute("SELECT 1 FROM learned_matches WHERE digest=?",(token,)).fetchone())
            for cohort,match_count,observations in c.execute("SELECT * FROM learned_groups"):
                g=result["groups"].setdefault(cohort,{"matches":0,"observations":0,"metrics":{}})
                g["matches"]=g.get("matches",0)+match_count
                g["observations"]+=observations
                for kind,metric,bucket,count in c.execute(
                        "SELECT kind,metric,bucket,count FROM learned_hist WHERE cohort=?",(cohort,)):
                    key="metrics" if kind=="match" else "account_metrics"
                    h=g.setdefault(key,{}).setdefault(metric,[])
                    for pair in h:
                        if pair[0]==bucket:
                            pair[1]+=count
                            break
                    else:
                        h.append([bucket,count])
        return result,seen

    def add(self,baseline,token,cohort,match_rows,account_rows):
        if not match_rows:
            return
        bins=Counter()
        for kind,rows,steps in (("match",match_rows,STEPS),("account",account_rows,ACCOUNT_STEPS)):
            for row in rows:
                for k,v in row.items():
                    if k in steps and type(v) in (int,float) and math.isfinite(v):
                        bins[kind,k,math.floor(v/steps[k]+1e-9)]+=1
        with closing(self.connect(baseline)) as c,c:
            c.execute("BEGIN IMMEDIATE")
            if not c.execute("INSERT OR IGNORE INTO learned_matches VALUES (?)",(token,)).rowcount:
                return
            c.execute("""INSERT INTO learned_groups VALUES (?,1,?) ON CONFLICT(cohort)
                         DO UPDATE SET matches=matches+1,observations=observations+excluded.observations""",
                      (cohort,len(match_rows)))
            for (kind,k,b),n in bins.items():
                c.execute("""INSERT INTO learned_hist VALUES (?,?,?,?,?) ON CONFLICT(cohort,kind,metric,bucket)
                             DO UPDATE SET count=count+excluded.count""",(cohort,kind,k,b,n))


async def review_latest(api,seed,season,queue,baseline,ranks,previous_digest=None,live_reference=None,diagnostics=False):
    if queue not in QUEUES or not identifier(seed):
        raise ValueError("Invalid seed or queue.")
    history=await api.fetch(match_history_path(seed,season,queue,limit=1),background=True)
    if not isinstance(history,list) or len(history)>1:
        raise ValueError("Unexpected history response.")
    if not history:
        return {"status":"no_match"}
    return await review_match(api,seed,season,queue,baseline,ranks,history[0],previous_digest,live_reference,diagnostics=diagnostics)


async def review_match(api,seed,season,queue,baseline,ranks,h,previous_digest=None,live_reference=None,diagnostics=False):
    """Review one specific completed history record, not just the newest match."""
    if queue not in QUEUES or not identifier(seed):
        raise ValueError("Invalid seed or queue.")
    if not isinstance(h,dict) or h.get("playlist")!=queue or not identifier(h.get("id")):
        raise ValueError("History mismatch.")
    s=mapping(h.get("player_summary"))
    if s.get("profile_id") and identifier(s.get("profile_id"))!=seed:
        raise ValueError("History owner mismatch.")
    if s.get("outcome") not in ("win","loss"):
        return {"status":"no_match"}
    mid=identifier(h["id"])
    token=digest(mid)
    if previous_digest==token:
        return {"status":"duplicate"}
    detail=await api.fetch("/matches/"+quote(mid,safe=""),background=True)
    cohort,opponents=roster(detail,seed,mid,queue)
    canonical=baseline
    baseline,already_learned=live_reference.read(canonical,token) if live_reference else (baseline,False)
    group=mapping(baseline["groups"].get(cohort))
    reference=mapping(group.get("metrics"))
    account_reference=mapping(group.get("account_metrics"))
    # Export time is later than every initial reference match; exclude repeat live comparisons.
    out_of_sample=utc(h["ended_at"])>utc(baseline["exported_at"]) and not already_learned
    profiles,issues=await api.profiles(sorted(opponents),background=True)
    match_scores=[]
    account_scores=[]
    combined=[]
    account_elevated=0
    empirical_accounts=0
    same_queue_accounts=0
    same_queue_elevated=0
    cross_queue_accounts=0
    coverage=Counter()
    indicator_coverage=Counter()
    indicator_flags=Counter()
    context_profiles=0
    early_season_profiles=0
    unknown_history_profiles=0
    context_history_n=0
    context_history_changes=0
    context_cross_queue=0
    context_prior_games=0
    context_prior_profiles=0
    history_volume_unknown=0
    diagnostic_counts=Counter()
    season_kds=[]
    reasons=Counter()
    match_rows=[]
    account_rows=[]
    for pid,summary in opponents.items():
        p=profiles.get(pid)
        if not isinstance(p,dict) or identifier(p.get("id"))!=pid or p.get("hidden") or p.get("platform")!="pc":
            continue
        m=match_signal(summary,reference)
        a=account_signal(p,season,queue,ranks,account_reference)
        if diagnostics:
            diagnostic_counts.update(history_diagnostic(p,season,queue,ranks,a))
        context=account_context(p,season,queue,ranks,a)
        checks=context["checks"]
        context_profiles+=1
        early_season_profiles+=int(context["early_season"])
        unknown_history_profiles+=int(context["history_unavailable"])
        context_cross_queue+=int(context["cross_queue"])
        history_volume_unknown+=int(context["history_volume_unknown"])
        if context["observed_prior"] is not None:
            context_prior_profiles+=1
            context_prior_games+=context["observed_prior"]
        historical_keys=("historical_kd_jump","historical_kpm_jump","peak_rank_jump","full_historical_change")
        if any(k in checks for k in historical_keys):
            context_history_n+=1
            context_history_changes+=int(any(checks.get(k,False) for k in historical_keys))
        for k,flag in checks.items():
            indicator_coverage[k]+=1
            if flag:
                indicator_flags[k]+=1
        if context["current_kd"] is not None and context["current_games"]>=MIN_CONTEXT_CURRENT:
            season_kds.append(context["current_kd"])
        if a["index"] is not None:
            if a.get("cross_queue"):
                cross_queue_accounts+=1
            else:
                same_queue_accounts+=1
                if a.get("elevated"): same_queue_elevated+=1
        elif a.get("coverage"):
            coverage[a["coverage"]]+=1
        if a.get("elevated"): account_elevated+=1
        if a.get("method")=="empirical": empirical_accounts+=1
        row=match_features(summary)
        if row: match_rows.append(row)
        if a.get("metrics"): account_rows.append(a["metrics"])
        if m["index"] is not None: match_scores.append(m["index"])
        if a["index"] is not None: account_scores.append(a["index"])
        if m["index"] is not None and a["index"] is not None:
            combined.append(MATCH_WEIGHT*m["index"]+ACCOUNT_WEIGHT*a["index"])
        reasons.update(m["unusual"]+a["reasons"])
    # Never return opponent usernames, IDs, raw stats or individual scores.
    # Require multiple visible observations before reporting match-level results.
    enough=len(match_scores)>=3
    # The unresolved cohort is compared only with the same conflict class, never Flex.
    # Account history is contextual for the requested queue, not proof of the match's queue.
    supported=out_of_sample and enough and len(combined)>=3 and not issues
    account_supported=out_of_sample and same_queue_accounts>=3 and not issues
    highest=round(max(combined)/5)*5 if len(combined)>=3 else None
    account_highest=round(max(account_scores)/5)*5 if len(account_scores)>=3 else None
    report={"status":"reviewed","season":season,"cohort":cohort,"queue":queue,
            "match_digest":token,"outcome":s["outcome"],"ended_at":h["ended_at"],
            "reference_observations":mapping(baseline["groups"].get(cohort)).get("observations",0),
            "visible_opponents":len(opponents),"profiles_available":len(profiles),
            "match_evidence_n":len(match_scores),"account_evidence_n":len(account_scores),
            "combined_evidence_n":len(combined),"descriptive_only":not supported or cohort=="unresolved_ranked",
            "combined_anomaly_index":highest,
            "account_anomaly_index":account_highest,
            "account_descriptive_only":not account_supported or cohort=="unresolved_ranked" or cross_queue_accounts>0,
            "cross_queue_accounts":cross_queue_accounts,
            "history_coverage":dict(coverage),
            "context_version":2,
            "context_prior_games":context_prior_games,
            "context_prior_profiles":context_prior_profiles,
            "history_volume_unknown":history_volume_unknown,
            "context_profiles":context_profiles,
            "context_history_n":context_history_n,
            "context_history_changes":context_history_changes,
            "context_cross_queue":context_cross_queue,
            "early_season_profiles":early_season_profiles,
            "unknown_history_profiles":unknown_history_profiles,
            "indicators":{k:{"assessed":n,"count":indicator_flags[k]} for k,n in indicator_coverage.items()
                          if k!="full_historical_change"},
            "season_kd_median":round(median(season_kds),2) if len(season_kds)>=3 else None,
            "own_match":own_summary(h),
            "held_out":out_of_sample,
            "elevated_match_signal_count":sum(v>=95 for v in match_scores) if enough else None,
            "historical_change_count":account_elevated if len(account_scores)>=3 else None,
            "empirical_account_evidence_n":empirical_accounts,
            "aggregate_signal_types":sorted(k for k,v in reasons.items() if v>=2),
            "notify":bool(account_supported and same_queue_elevated>0),
            "hypothetical_full_loss_reversal_rp":hypothetical_rp(h,queue),
            "coverage_notes":(["Match predates exported baseline or was already learned; held-out comparison unavailable."] if not out_of_sample else [])+
                (["Queue labels conflict; comparison uses the unresolved cohort, not verified Solo/Duo. Account history is contextual."] if cohort=="unresolved_ranked" else [])+
                (["Not enough comparable match/account observations for a combined index; available historical account evidence is reported separately."] if not enough or len(combined)<3 else [])+
                (["Some profile data unavailable; alert withheld."] if issues else [])}
    # Learn only after scoring, in aggregate; first view from any consenting seed wins.
    if diagnostics:
        report["history_diagnostic"]=dict(diagnostic_counts)
        report["notify"]=False
    if live_reference and out_of_sample and not issues and not diagnostics:
        live_reference.add(canonical,token,cohort,match_rows,account_rows)
    return report


def public_report(result):
    """Discard internal tracking metadata; retain the opted-in match navigation link."""
    return {k:v for k,v in result.items() if k not in ("match_digest","notify")}


def match_page_url(match_id):
    """Public match summary with the entire roster, never an individual anomaly link."""
    mid=identifier(match_id)
    return f"https://stats.cc/siege/matches/{mid}" if mid else None


def own_summary(h,username=None):
    s=mapping(h.get("player_summary"))
    def n(key): return str(s[key]) if type(s.get(key)) is int else "—"
    queue="Solo / Duo" if h["playlist"]=="ranked-solo" else "Flex"
    rp=mapping(h.get("ranked_solo_session" if h["playlist"]=="ranked-solo" else "ranked_session")).get("rank_points_delta")
    return {"username":username,"outcome":"Victory" if s["outcome"]=="win" else "Defeat",
            "queue":queue,"map":str(h.get("map") or "Unknown").replace("-"," ").title(),
            "kda":f"{n('kills')} / {n('deaths')} / {n('assists')}",
            "score":f"{n('round_wins')}–{n('round_losses')}" if type(s.get("round_wins")) is int and type(s.get("round_losses")) is int else None,
            "rp":f"{rp:+d} RP" if type(rp) is int else "Unavailable","ended_at":h["ended_at"],
            "match_url":match_page_url(h.get("id"))}


def report_fields(r):
    """Short, aggregate-only display shared by manual and automatic reviews."""
    if r.get("status")!="reviewed":
        return [("Integrity review","No completed ranked match available.")]
    if r.get("context_version") in (1,2):
        return context_report_fields(r)
    n=r.get("account_evidence_n",0)
    changes=r.get("historical_change_count")
    index=r.get("account_anomaly_index")
    if changes is None:
        finding="Not enough historical data to assess changes."
    elif changes:
        finding=f"**{changes} of {n}** assessed accounts showed unusual historical changes."
    else:
        finding=f"No unusual historical changes found among {n} assessed accounts."
    if index is not None:
        qualifier="experimental" if r.get("account_descriptive_only") or r.get("empirical_account_evidence_n",0)<n else "statistical"
        finding+=f"\nAccount change index: **{index}/100** ({qualifier})"
    names={"historical_kd_jump":"K/D increase","historical_kpm_jump":"kills per match increase",
           "peak_rank_jump":"higher peak rank","rare_historical_change":"rare historical improvement"}
    recurring=[names[k] for k in r.get("aggregate_signal_types",[]) if k in names]
    if recurring and changes is not None and changes>0:
        finding+="\nRecurring changes: "+", ".join(recurring)+"."
    fields=[("Account history",finding),
            ("History coverage",f"**{n}/5** opponents assessed")]
    kd=r.get("season_kd_median")
    if kd is not None:
        fields.append(("Opponent season K/D",f"{kd:.2f} median"))
    match_count=r.get("elevated_match_signal_count")
    fields.append(("Match performance (context only)",
        f"{match_count} of {r.get('match_evidence_n',0)} opponents with unusual match stats." if match_count is not None else "Not enough match reference data."))
    notes=[]
    if r.get("cross_queue_accounts"):
        notes.append(f"Used older Flex history for {r['cross_queue_accounts']} Solo/Duo accounts; cross-queue context only.")
    coverage=r.get("history_coverage",{})
    if n<3 and coverage:
        labels={"few_current_matches":"too few current games","few_prior_matches":"too few previous games","missing_current_stats":"missing current stats"}
        notes.append("Unavailable: "+", ".join(f"{v} {labels[k]}" for k,v in coverage.items() if k in labels)+".")
    if r.get("cohort")=="unresolved_ranked":
        notes.append("API queue labels disagree; match comparison is approximate.")
    if r.get("held_out") is False or any("held-out" in x for x in r.get("coverage_notes",[])):
        notes.append("Previously reviewed/baseline match; not an independent comparison.")
    if notes:
        fields.append(("Data limitations","\n".join(notes)))
    return fields


def context_report_fields(r):
    n=r["context_history_n"]
    changes=r["context_history_changes"]
    profiles=r["context_profiles"]
    indicators=r["indicators"]
    pooled=r.get("context_version")==2
    fields=[("Accounts reviewed",f"**{profiles}/5** profiles available"),
            ("Historical comparison",f"**{changes}/{n}** showed changes meeting the experimental rules." if n
                else "No comparable historical records yet.")]
    if pooled and r.get("context_prior_profiles"):
        fields.append(("Prior ranked games",f"**{r['context_prior_games']:,.0f}** observed across {r['context_prior_profiles']} profiles"))
    if n:
        details=[]
        for key,label in (("historical_kd_jump","K/D increase"),("historical_kpm_jump","Kills/game increase"),("peak_rank_jump","Peak rank +2 tiers")):
            if key in indicators:
                item=indicators[key]
                details.append(f"{label}: **{item['count']}/{item['assessed']}**")
        if details:
            label,value=fields[1]
            fields[1]=(label,value+"\n"+" · ".join(details))
    present=[]
    for key,label in (("high_season_kd",f"Season K/D ≥{HIGH_SEASON_KD:g}"),
                      ("high_season_kpm",f"Kills/game ≥{HIGH_SEASON_KPM:g}"),
                      ("limited_history_high_stats","Limited observed history + high stats"),
                      ("high_stats_history_unavailable","High stats; prior history unavailable"),
                      ("high_stats_history_volume_unknown","High stats; prior game count incomplete")):
        if key in indicators:
            item=indicators[key]
            present.append(f"{label}: **{item['count']}/{item['assessed']}**")
    fields.append(("Season indicators","\n".join(present) if present else "Not enough current games for seasonal thresholds."))
    if r.get("season_kd_median") is not None:
        fields.append(("Opponent season K/D",f"{r['season_kd_median']:.2f} median"+(" (both queues)" if pooled else "")))
    if "low_level" in indicators:
        item=indicators["low_level"]
        fields.append(("Account experience (context)",f"Level below {LOW_LEVEL}: **{item['count']}/{item['assessed']}**"))
    match_count=r.get("elevated_match_signal_count")
    if match_count is not None:
        fields.append(("Match performance (context only)",f"{match_count}/{r['match_evidence_n']} opponents with unusual match stats."))
    notes=[]
    if r["early_season_profiles"]:
        notes.append(f"{r['early_season_profiles']} with fewer than {MIN_CONTEXT_CURRENT} current games.")
    if r["unknown_history_profiles"]:
        notes.append(f"{r['unknown_history_profiles']} without observed prior ranked records.")
    if pooled:
        notes.append("Account indicators pool Flex and Solo/Duo; queue differences may affect comparisons.")
        if r.get("history_volume_unknown"):
            notes.append(f"{r['history_volume_unknown']} with incomplete historical game counts.")
    elif r["context_cross_queue"]:
        notes.append(f"Older Flex context for {r['context_cross_queue']} Solo/Duo accounts.")
    if r.get("cohort")=="unresolved_ranked":
        notes.append("API queue mismatch affects match comparison.")
    if r.get("held_out") is False:
        notes.append("Previously reviewed match; reference not independent.")
    if profiles<5:
        notes.append(f"{5-profiles} opponent profiles not available.")
    if notes:
        fields.append(("Coverage notes","\n".join(notes)))
    return fields


def format_report(result):
    return "\n".join(f"{k}: {v}" for k,v in report_fields(result))


def demo():
    reference={"kills_per_round":[[5,95],[14,5]],"opening_kills_per_round":[[0,100]],"survival_pct":[[5,100]]}
    summary={"kills":10,"deaths":5,"rounds":6,"opening_kills":3,"round_survivals":4}
    assert match_signal(summary,reference)["index"]>=95
    p={"platform":"pc","season_mode_records":{"s":{"ranked-bomb":{"matches":30,"kills":240,"deaths":120}},
       "old":{"ranked-bomb":{"matches":100,"kills":400,"deaths":400}}}}
    assert account_signal(p,"s","ranked",{})["index"]==60
    assert account_signal(p,"s","ranked-solo",{})["index"] is None
    print("PASS: empirical match signals, historical queue isolation, sample gating. Zero API calls.")


def main():
    parser=argparse.ArgumentParser(description=__doc__)
    group=parser.add_mutually_exclusive_group(required=True)
    group.add_argument("--export-baseline",action="store_true")
    group.add_argument("--demo",action="store_true")
    a=parser.parse_args()
    if a.demo:
        demo()
    else:
        value=export_baseline()
        print("Private aggregate baseline exported:",BASELINE.name)
        print("Season:",value["season"])
        for cohort,g in value["groups"].items():
            print(cohort,g["matches"],g["observations"])
        print("No seed, opponent or match IDs included. Do not commit this file.")


if __name__=="__main__":
    main()
