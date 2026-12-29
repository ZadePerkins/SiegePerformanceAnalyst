"""Private own-account match benchmark: resumable, aggregate-only, no Discord integration."""
import argparse
import asyncio
from collections import Counter
from contextlib import closing
from datetime import datetime, timezone
from hashlib import sha256
import json
import math
import os
from pathlib import Path
import sqlite3
from tempfile import TemporaryDirectory
from urllib.parse import quote, parse_qs, urlsplit
from uuid import UUID

from stats_api import StatsAPI, LookupErrorMessage, match_history_path
from api_budget import Budget
from integrity_research import identifier, mapping, number

ROOT = Path(__file__).resolve().parent
DB = ROOT / "integrity_backfill.sqlite"
QUEUES = {"ranked": 1, "ranked-solo": 2}
MODE = {"ranked": "ranked-bomb", "ranked-solo": "ranked-solo-bomb"}
PAGE_SIZE = 20
DAILY_LIMIT = 20  # Normal daily cap, including config.
FINISH_DAILY_LIMIT = 80  # Explicit manual finish only; never changes provider limits.
STEPS = {"kd": .1, "kills_per_round": .1, "deaths_per_round": .1,
         "headshot_pct": 5, "opening_kills_per_round": .1,
         "survival_pct": 5, "multikill_round_pct": 5}


def digest(value):
    return sha256(value.encode()).hexdigest()


def today():
    return datetime.now(timezone.utc).date().isoformat()


def connect(path):
    c = sqlite3.connect(path, timeout=15)
    c.executescript("""
        CREATE TABLE IF NOT EXISTS meta (key TEXT PRIMARY KEY, value TEXT NOT NULL);
        CREATE TABLE IF NOT EXISTS scans (queue TEXT PRIMARY KEY, cursor TEXT, pages INTEGER NOT NULL DEFAULT 0, done INTEGER NOT NULL DEFAULT 0);
        CREATE TABLE IF NOT EXISTS matches (digest TEXT PRIMARY KEY, pending_id TEXT, mask INTEGER NOT NULL, state TEXT NOT NULL DEFAULT 'pending');
        CREATE TABLE IF NOT EXISTS groups (cohort TEXT PRIMARY KEY, matches INTEGER NOT NULL, observations INTEGER NOT NULL);
        CREATE TABLE IF NOT EXISTS hist (cohort TEXT, metric TEXT, bucket INTEGER, count INTEGER NOT NULL, PRIMARY KEY(cohort,metric,bucket));
        CREATE TABLE IF NOT EXISTS requests (day TEXT PRIMARY KEY, used INTEGER NOT NULL);
        CREATE TABLE IF NOT EXISTS cursors (queue TEXT, cursor_digest TEXT, PRIMARY KEY(queue,cursor_digest));
    """)
    return c


def initialise(c, seed, season):
    expected = {"seed_hash": digest(seed), "season": season}
    with c:
        for k,v in expected.items():
            row = c.execute("SELECT value FROM meta WHERE key=?", (k,)).fetchone()
            if row and row[0] != v:
                raise ValueError("Database belongs to another seed or season; archive/delete it before starting a different backfill.")
            c.execute("INSERT OR IGNORE INTO meta VALUES (?,?)", (k,v))
        for queue in QUEUES:
            c.execute("INSERT OR IGNORE INTO scans(queue) VALUES (?)", (queue,))


def remaining(c, daily_limit=DAILY_LIMIT):
    row = c.execute("SELECT used FROM requests WHERE day=?", (today(),)).fetchone()
    return max(0, daily_limit-(row[0] if row else 0))


def reserve(c, daily_limit=DAILY_LIMIT):
    with c:
        c.execute("BEGIN IMMEDIATE")
        if remaining(c, daily_limit) <= 0:
            raise ValueError("Daily research cap reached.")
        c.execute("INSERT INTO requests VALUES (?,1) ON CONFLICT(day) DO UPDATE SET used=used+1", (today(),))


def discover(c, seed, queue, cursor, data):
    if not isinstance(data,list) or len(data)>PAGE_SIZE:
        raise ValueError("Unexpected match history page.")
    ids = []
    for m in data:
        if not isinstance(m,dict) or m.get("playlist") != queue:
            raise ValueError("History playlist mismatch; cursor not changed.")
        mid = identifier(m.get("id"))
        s = mapping(m.get("player_summary"))
        if not mid or (s.get("profile_id") and identifier(s["profile_id"]) != seed):
            raise ValueError("Invalid match or history owner; cursor not changed.")
        ids.append(mid)
    if len(ids)!=len(set(ids)) or (cursor and cursor in ids):
        raise ValueError("History page repeated IDs; cursor not changed.")
    done = len(data)<PAGE_SIZE
    nxt = None if done else ids[-1]
    with c:
        if nxt:
            if c.execute("SELECT 1 FROM cursors WHERE queue=? AND cursor_digest=?", (queue,digest(nxt))).fetchone():
                raise ValueError("Pagination cursor cycled; checkpoint unchanged.")
            c.execute("INSERT INTO cursors VALUES (?,?)", (queue,digest(nxt)))
        for m,mid in zip(data,ids):
            if mapping(m.get("player_summary")).get("outcome") not in ("win","loss"):
                continue
            c.execute("""INSERT INTO matches(digest,pending_id,mask) VALUES (?,?,?)
                        ON CONFLICT(digest) DO UPDATE SET mask=mask|excluded.mask""",
                      (digest(mid),mid,QUEUES[queue]))
        c.execute("UPDATE scans SET cursor=?,pages=pages+1,done=? WHERE queue=?", (nxt,int(done),queue))


def ratio(n,d,scale=1):
    n,d=number(n),number(d)
    return None if n is None or d is None or d<=0 else scale*n/d


def bounded_rate(n,d,scale=100):
    n,d=number(n),number(d)
    return None if n is None or d is None or n>d else ratio(n,d,scale)


def match_features(m):
    k,d,r = m.get("kills"),m.get("deaths"),m.get("rounds")
    if not number(r) or r>100:
        return {}
    # Sanity checks: at most five opponent kills per round, at most one death per round is not
    # assumed (some game modes or data corrections may differ). Invalid metrics stay absent.
    k=number(k,0,5*r)
    d=number(d,0,5*r)
    multikills=[number(m.get(f"kills_{n}k"),0,r) for n in (2,3,4,5)]
    multi=sum(multikills) if all(v is not None for v in multikills) else None
    values={"kd":ratio(k,d), "kills_per_round":ratio(k,r), "deaths_per_round":ratio(d,r),
            "headshot_pct":bounded_rate(m.get("headshots"),k),
            "opening_kills_per_round":bounded_rate(m.get("opening_kills"),r,1),
            "survival_pct":bounded_rate(m.get("round_survivals"),r),
            "multikill_round_pct":bounded_rate(multi,r)}
    return {key:value for key,value in values.items() if value is not None}


def extract(detail, seed, mid, mask):
    if not isinstance(detail,dict) or identifier(detail.get("id")) != mid:
        raise ValueError("Match detail ID mismatch; retry pending record.")
    queue = detail.get("playlist")
    mode = detail.get("mode")
    if queue not in QUEUES or mode not in MODE.values():
        return "skipped_non_ranked", []
    cohort = queue if QUEUES[queue] == mask and mode == MODE[queue] else "unresolved_ranked"
    players = detail.get("player_summaries")
    profiles = detail.get("profiles")
    if not isinstance(players,list) or not isinstance(profiles,list):
        raise ValueError("Unexpected match roster; retry pending record.")
    # Never store opponent IDs, usernames, raw rows, or match-level metric data.
    allowed={identifier(p.get("id")) for p in profiles if isinstance(p,dict)
             and not p.get("hidden") and p.get("platform")=="pc"}
    allowed.discard(None)
    own=[p for p in players if isinstance(p,dict) and identifier(p.get("profile_id"))==seed and not p.get("hidden")]
    if len(own)!=1 or type(own[0].get("team")) is not int or own[0]["team"] not in (0,1):
        return "skipped_unverified_team", []
    enemy=1-own[0]["team"]
    rows={}
    for p in players:
        if not isinstance(p,dict) or type(p.get("team")) is not int or p["team"]!=enemy or p.get("hidden") or p.get("privacy_username"):
            continue
        pid=identifier(p.get("profile_id"))
        if pid not in allowed or pid==seed:
            continue
        if pid in rows:
            return "skipped_ambiguous_roster", []
        rows[pid]=match_features(p)
    if len(rows)>5:
        return "skipped_ambiguous_roster", []
    return cohort,list(rows.values())


def commit_match(c,key,cohort,rows):
    # Atomic: histogram counts and completion marker update together.
    bins=Counter()
    for row in rows:
        for metric,value in row.items():
            bins[metric,math.floor(value/STEPS[metric]+1e-9)]+=1
    with c:
        row=c.execute("SELECT state FROM matches WHERE digest=?", (key,)).fetchone()
        if not row or row[0]!="pending":
            return
        if not cohort.startswith("skipped_"):
            c.execute("""INSERT INTO groups VALUES (?,1,?) ON CONFLICT(cohort)
                         DO UPDATE SET matches=matches+1,observations=observations+excluded.observations""",
                      (cohort,len(rows)))
            for (metric,bucket),count in bins.items():
                c.execute("""INSERT INTO hist VALUES (?,?,?,?) ON CONFLICT(cohort,metric,bucket)
                             DO UPDATE SET count=count+excluded.count""",(cohort,metric,bucket,count))
        # Only digest and queue mask remain; raw match ID no longer needed.
        c.execute("UPDATE matches SET state=?,pending_id=NULL WHERE digest=?", (cohort,key))


def quantile_bucket(counts,q):
    n=sum(count for _,count in counts)
    target=max(1,math.ceil(n*q))
    total=0
    for bucket,count in counts:
        total+=count
        if total>=target:
            return bucket
    return None


def report(c):
    scans=[dict(zip(("playlist","pages","complete"),(q,p,bool(d)))) for q,p,d in c.execute("SELECT queue,pages,done FROM scans ORDER BY queue")]
    counts=dict(c.execute("SELECT state,COUNT(*) FROM matches GROUP BY state"))
    groups=[]
    for cohort,matches,observations in c.execute("SELECT * FROM groups ORDER BY cohort"):
        metrics={}
        for metric,step in STEPS.items():
            bins=c.execute("SELECT bucket,count FROM hist WHERE cohort=? AND metric=? ORDER BY bucket",(cohort,metric)).fetchall()
            n=sum(v for _,v in bins)
            def interval(q,minimum):
                if n<minimum:
                    return None
                bucket=quantile_bucket(bins,q)
                upper=(bucket+1)*step
                if metric.endswith("_pct"):
                    upper=min(100,upper)
                return [round(bucket*step,4),round(upper,4)]
            metrics[metric]={"n":n,"median_bin":interval(.5,20),"p95_bin":interval(.95,100)}
        groups.append({"cohort":cohort,"matches":matches,"opponent_match_observations":observations,"metrics":metrics})
    return {"season":dict(c.execute("SELECT key,value FROM meta")).get("season"),
            "discovery":scans,"match_counts":counts,"research_requests_remaining_today_utc":remaining(c),"groups":groups}


async def advance(c,api,seed,season,available):
    initialise(c,seed,season)
    # Finish both history scans before sampling details, avoiding cross-queue double counting.
    while available()>0:
        scan=c.execute("SELECT queue,cursor FROM scans WHERE done=0 ORDER BY pages,queue LIMIT 1").fetchone()
        if not scan:
            break
        queue,cursor=scan
        data=await api.fetch(match_history_path(seed,season,queue,limit=PAGE_SIZE,before=cursor),background=True)
        discover(c,seed,queue,cursor,data)
    while available()>0:
        row=c.execute("SELECT digest,pending_id,mask FROM matches WHERE state='pending' ORDER BY rowid LIMIT 1").fetchone()
        if not row:
            break
        key,mid,mask=row
        detail=await api.fetch("/matches/"+quote(mid,safe=""),background=True)
        cohort,rows=extract(detail,seed,mid,mask)
        commit_match(c,key,cohort,rows)


async def demo():
    def u(i): return str(UUID(int=i))
    seed,mid,mid2=u(1),u(100),u(101)
    class Fake:
        calls=0
        async def fetch(self,path,background):
            self.calls+=1
            if path.startswith("/profiles/"):
                q=parse_qs(urlsplit(path).query)["playlist"][0]
                return [{"id":mid if q=="ranked" else mid2,"playlist":q,"player_summary":{"profile_id":seed,"outcome":"win"}}]
            match=path.rsplit("/",1)[-1]
            users=[u(i) for i in range(2,7)]
            return {"id":match,"playlist":"ranked","mode":"ranked-bomb",
                    "profiles":[{"id":v,"platform":"pc"} for v in users],
                    "player_summaries":[{"profile_id":seed,"team":0}]+[
                    {"profile_id":v,"team":1,"kills":5,"deaths":4,"rounds":6,"headshots":3,
                     "opening_kills":1,"round_survivals":2,"kills_2k":1,"kills_3k":0,"kills_4k":0,"kills_5k":0} for v in users]}
    with TemporaryDirectory() as tmp, closing(connect(Path(tmp)/"demo.sqlite")) as c:
        api=Fake()
        await advance(c,api,seed,"demo",lambda:2-api.calls)
        assert report(c)["match_counts"]=={"pending":2}
        await advance(c,api,seed,"demo",lambda:4-api.calls)
        r=report(c)
        assert r["match_counts"]=={"ranked":1,"unresolved_ranked":1}
        assert all(g["opponent_match_observations"]==5 for g in r["groups"])
        assert all(g["metrics"]["kd"]["median_bin"] is None for g in r["groups"])
        await advance(c,api,seed,"demo",lambda:10-api.calls)
        assert api.calls==4 and r==report(c)
        assert not c.execute("SELECT pending_id FROM matches WHERE pending_id IS NOT NULL").fetchall()
        assert u(2) not in json.dumps(r)
        print("PASS: discovery resume, cross-queue isolation, histograms and idempotency. Zero live requests.")


def plan_cap(c, args, local_headroom):
    """A manual finish can raise the self-imposed limit, never the provider reserves."""
    daily_limit=FINISH_DAILY_LIMIT if args.finish_backfill else DAILY_LIMIT
    headroom=min(remaining(c,daily_limit),args.daily_remaining-20,
                 args.monthly_remaining-500,local_headroom)
    if not args.finish_backfill:
        return max(0,min(args.requests,headroom)),daily_limit
    scans=c.execute("SELECT COUNT(*),COALESCE(SUM(done),0) FROM scans").fetchone()
    if scans!=(2,2):
        raise ValueError("Finish mode requires both history scans to be complete.")
    pending=c.execute("SELECT COUNT(*) FROM matches WHERE state='pending'").fetchone()[0]
    if pending==0:
        return 0,daily_limit
    needed=pending+1  # one config request plus one detail for each pending match
    if headroom<needed:
        raise ValueError(f"Finishing needs {needed} requests, but only {max(0,headroom)} are available within the safety reserves. No requests made.")
    return needed,daily_limit


async def live(args):
    if not args.approved_use or args.daily_remaining is None or args.monthly_remaining is None:
        raise ValueError("Approved research use and current dashboard remaining quotas required.")
    seed=identifier(args.profile_id)
    if not seed:
        raise ValueError("Enter your own consenting PC profile UUID.")
    import requests
    from dotenv import load_dotenv
    from season_config import season_info
    load_dotenv(ROOT/".env")
    key=os.getenv("STATS_API_KEY","").strip()
    if not key:
        raise ValueError("STATS_API_KEY missing from .env.")
    with closing(connect(DB)) as c:
        stored=c.execute("SELECT value FROM meta WHERE key='seed_hash'").fetchone()
        if stored and stored[0]!=digest(seed):
            raise ValueError("This first pilot only supports the original consenting seed.")
        shared=Budget(ROOT/"api_usage.sqlite")
        local_headroom=min(limit-used-reserve for _,used,limit,reserve in shared.snapshot())
        cap,daily_limit=plan_cap(c,args,local_headroom)
        if cap<=0:
            print("No research allowance remaining; no requests made.")
            print(json.dumps(report(c),indent=2))
            return
        sent=0
        print("Planned maximum requests (including config):",cap)
        # StatsAPI executes HTTP in a thread; use a short-lived separate SQLite connection
        # for reserving research quota there (the main connection is thread-bound).
        def safe_request(method,url,**kw):
            nonlocal sent
            if sent>=cap:
                raise OSError("Backfill request cap reached.")
            with closing(connect(DB)) as quota_conn:
                reserve(quota_conn,daily_limit)
            sent+=1
            return requests.request(method,url,**kw)
        api=StatsAPI("https://api.stats.cc/siege/v2",key,safe_request,(requests.RequestException,OSError,ValueError),budget=shared)
        try:
            season,_=season_info(await api.config())
            await advance(c,api,seed,season,lambda:cap-sent)
        finally:
            print("API requests attempted (including config):",sent)
            print(json.dumps(report(c),indent=2))
            print("Private aggregate research only. No opponent IDs or raw profiles stored. No cheating score.")


def main():
    p=argparse.ArgumentParser(description=__doc__)
    mode=p.add_mutually_exclusive_group(required=True)
    mode.add_argument("--demo",action="store_true")
    mode.add_argument("--status",action="store_true")
    mode.add_argument("--live",action="store_true")
    p.add_argument("--approved-use",action="store_true")
    p.add_argument("--profile-id")
    p.add_argument("--requests",type=int,choices=range(1,DAILY_LIMIT+1),default=10)
    p.add_argument("--finish-backfill",action="store_true",help="Manual one-time attempt to finish discovered matches, up to 80 backfill requests total today.")
    p.add_argument("--daily-remaining",type=int)
    p.add_argument("--monthly-remaining",type=int)
    a=p.parse_args()
    try:
        if a.demo:
            asyncio.run(demo())
        elif a.status:
            if not DB.exists():
                print("No backfill database yet.")
            else:
                with closing(connect(DB)) as c:
                    print(json.dumps(report(c),indent=2))
        else:
            asyncio.run(live(a))
    except (ValueError,LookupErrorMessage,sqlite3.Error) as exc:
        p.exit(1,f"Backfill stopped safely: {exc}\n")


if __name__=="__main__":
    main()
