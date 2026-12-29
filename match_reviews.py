"""Every completed opted-in game: durable discovery, review and Discord delivery."""
import asyncio
from contextlib import closing
from datetime import datetime, timedelta, timezone
import json
import os
import sqlite3

import discord
from discord import app_commands
from integrity_engine import LiveReference, load_baseline, review_match, format_report, hypothetical_rp
from integrity_research import identifier, mapping
from match_monitor import Monitor, match_count, utc
from stats_api import LookupErrorMessage

QUEUES=("ranked-solo","ranked")
OVERLAP=timedelta(hours=48)
RECHECK=timedelta(hours=6)
MAX_PER_TICK=12
MAX_DETAIL_ATTEMPTS=3


def now():
    return datetime.now(timezone.utc)


class ReviewQuota(LookupErrorMessage):
    pass


def own_history(h):
    """Only the consenting seed's match details; never persist opponent rows."""
    s=mapping(h.get("player_summary"))
    summary={k:s[k] for k in ("profile_id","outcome","kills","deaths","assists","rounds","round_survivals","round_wins","round_losses") if k in s}
    result={k:h[k] for k in ("id","playlist","ended_at","map","scores") if k in h}
    result["player_summary"]=summary
    for key in ("ranked_session","ranked_solo_session"):
        if isinstance(h.get(key),dict):
            result[key]={k:h[key][k] for k in ("rank_points_delta","rank_points") if k in h[key]}
    return result


def own_summary(h,username):
    s=h["player_summary"]
    def n(key): return str(s[key]) if type(s.get(key)) is int else "—"
    queue="Solo / Duo" if h["playlist"]=="ranked-solo" else "Flex"
    outcome="Victory" if s["outcome"]=="win" else "Defeat"
    rp=mapping(h.get("ranked_solo_session" if h["playlist"]=="ranked-solo" else "ranked_session")).get("rank_points_delta")
    return {"username":username,"outcome":outcome,"queue":queue,"map":str(h.get("map") or "Unknown"),
            "kda":f"{n('kills')} / {n('deaths')} / {n('assists')}",
            "score":f"{n('round_wins')}–{n('round_losses')}" if type(s.get("round_wins")) is int and type(s.get("round_losses")) is int else None,
            "rp":f"{rp:+d} RP" if type(rp) is int else "Unavailable",
            "ended_at":h["ended_at"]}


class ReviewStore:
    def __init__(self,path,limit=60):
        self.path,self.limit=path,limit

    def db(self):
        c=sqlite3.connect(self.path,timeout=10)
        c.row_factory=sqlite3.Row
        c.executescript("""
          CREATE TABLE IF NOT EXISTS channels(guild TEXT PRIMARY KEY,channel TEXT NOT NULL);
          CREATE TABLE IF NOT EXISTS shares(guild TEXT,user TEXT,seed TEXT,username TEXT,enrolled TEXT,PRIMARY KEY(guild,user));
          CREATE TABLE IF NOT EXISTS scans(guild TEXT,user TEXT,queue TEXT,season TEXT,seed TEXT,checked TEXT,match_count INTEGER,PRIMARY KEY(guild,user,queue));
          CREATE TABLE IF NOT EXISTS jobs(guild TEXT,match_id TEXT,user TEXT,seed TEXT,username TEXT,season TEXT,queue TEXT,ended TEXT,history TEXT,payload TEXT,attempts INTEGER NOT NULL DEFAULT 0,state TEXT NOT NULL DEFAULT 'pending',PRIMARY KEY(guild,match_id));
          CREATE TABLE IF NOT EXISTS quota(day TEXT PRIMARY KEY,used INTEGER NOT NULL);
        """)
        return c

    def channel(self,guild):
        with closing(self.db()) as c:
            r=c.execute("SELECT channel FROM channels WHERE guild=?",(str(guild),)).fetchone()
            return r[0] if r else None

    def set_channel(self,guild,channel):
        with closing(self.db()) as c,c:
            c.execute("INSERT OR REPLACE INTO channels VALUES (?,?)",(str(guild),str(channel)))

    def share(self,guild,user,seed,username):
        with closing(self.db()) as c,c:
            key=(str(guild),str(user))
            old=c.execute("SELECT seed FROM shares WHERE guild=? AND user=?",key).fetchone()
            if old and old[0]==seed:
                return
            c.execute("DELETE FROM scans WHERE guild=? AND user=?",key)
            c.execute("DELETE FROM jobs WHERE guild=? AND user=? AND state!='sent'",key)
            c.execute("INSERT OR REPLACE INTO shares VALUES (?,?,?,?,?)",(*key,seed,username,now().isoformat()))

    def unshare(self,guild,user):
        with closing(self.db()) as c,c:
            key=(str(guild),str(user))
            c.execute("DELETE FROM jobs WHERE guild=? AND user=? AND state!='sent'",key)
            c.execute("DELETE FROM scans WHERE guild=? AND user=?",key)
            return c.execute("DELETE FROM shares WHERE guild=? AND user=?",key).rowcount

    def shares(self):
        with closing(self.db()) as c:
            return [dict(r) for r in c.execute("SELECT * FROM shares ORDER BY enrolled")]

    def reserve(self,amount=1):
        day=now().date().isoformat()
        with closing(self.db()) as c,c:
            c.execute("BEGIN IMMEDIATE")
            row=c.execute("SELECT used FROM quota WHERE day=?",(day,)).fetchone()
            if (row[0] if row else 0)+amount>self.limit:
                return False
            c.execute("INSERT INTO quota VALUES (?,?) ON CONFLICT(day) DO UPDATE SET used=used+excluded.used",(day,amount))
            return True

    def due(self,sub,queue,season,count,clock):
        with closing(self.db()) as c:
            r=c.execute("SELECT * FROM scans WHERE guild=? AND user=? AND queue=?",(sub["guild"],sub["user"],queue)).fetchone()
        enrolled=utc(sub["enrolled"])
        if not r or r["seed"]!=sub["seed"] or r["season"]!=season:
            # For a season transition, request the current season from the original consent date.
            return enrolled
        checked=utc(r["checked"])
        if count is not None and count!=r["match_count"] or clock-checked>=RECHECK:
            return max(enrolled,checked-OVERLAP)
        return None

    def discovered(self,subs,queue,season,data,count,clock):
        """Commit queue entries and discovery checkpoint atomically."""
        with closing(self.db()) as c,c:
            for sub,cutoff in subs:
                old=c.execute("SELECT match_count FROM scans WHERE guild=? AND user=? AND queue=?",(sub["guild"],sub["user"],queue)).fetchone()
                for m in data:
                    if utc(m["ended_at"])<cutoff or not identifier(m.get("id")):
                        continue
                    # Unique per server and game, even when consenting friends play together.
                    c.execute("""INSERT OR IGNORE INTO jobs(guild,match_id,user,seed,username,season,queue,ended,history)
                        VALUES (?,?,?,?,?,?,?,?,?)""",(sub["guild"],m["id"],sub["user"],sub["seed"],sub["username"],season,queue,m["ended_at"],json.dumps(own_history(m))))
                c.execute("INSERT OR REPLACE INTO scans VALUES (?,?,?,?,?,?,?)",
                          (sub["guild"],sub["user"],queue,season,sub["seed"],clock.isoformat(),count if count is not None else old[0] if old else None))

    def jobs(self):
        with closing(self.db()) as c:
            return [dict(r) for r in c.execute("SELECT * FROM jobs WHERE state!='sent' ORDER BY CASE state WHEN 'ready' THEN 0 ELSE 1 END,ended LIMIT ?",(MAX_PER_TICK,))]

    def ready(self,row,payload):
        with closing(self.db()) as c,c:
            c.execute("UPDATE jobs SET state='ready',payload=? WHERE guild=? AND match_id=? AND state='pending'",
                      (json.dumps(payload),row["guild"],row["match_id"]))

    def failed(self,row):
        with closing(self.db()) as c,c:
            c.execute("UPDATE jobs SET attempts=attempts+1 WHERE guild=? AND match_id=?",(row["guild"],row["match_id"]))

    def sent(self,row):
        with closing(self.db()) as c,c:
            # Keep only dedupe metadata, not historical review contents/seed identity.
            c.execute("UPDATE jobs SET state='sent',history=NULL,payload=NULL,user='',seed='',username='' WHERE guild=? AND match_id=?",(row["guild"],row["match_id"]))

    def status(self,guild):
        with closing(self.db()) as c:
            states=dict(c.execute("SELECT state,COUNT(*) FROM jobs WHERE guild=? GROUP BY state",(str(guild),)))
            used=c.execute("SELECT used FROM quota WHERE day=?",(now().date().isoformat(),)).fetchone()
        return states,self.limit-(used[0] if used else 0)


class MatchReviews:
    def __init__(self,bot,api,root,config_store,season_info,integrity):
        self.bot,self.api,self.config_store,self.season_info,self.integrity=bot,api,config_store,season_info,integrity
        try:
            limit=int(os.getenv("INTEGRITY_REVIEW_DAILY_LIMIT","60"))
            if not 1<=limit<=120:
                raise ValueError
        except ValueError:
            limit=60
            print("Invalid Integrity review limit; using 60 requests/day.",flush=True)
        self.store=ReviewStore(root/"integrity_reviews.sqlite",limit)
        self.on=integrity.manual_enabled and os.getenv("INTEGRITY_MATCH_REVIEWS","false").strip().lower() in ("1","true","yes")
        self.reference=LiveReference(root/"integrity_live_reference.sqlite")
        self.baseline=root/"integrity_baseline.json"
        self.lock=asyncio.Lock()
        self.scanner=Monitor(root/"matches.db",self.fetch,None)

    async def fetch(self,path,background=True):
        if not await asyncio.to_thread(self.store.reserve):
            raise ReviewQuota("Daily match review budget exhausted.")
        return await self.api.fetch(path,background=True)

    async def discover(self,profiles,groups):
        season=self.season_info()[0]
        clock=now()
        grouped={}
        for sub in await asyncio.to_thread(self.store.shares):
            guild,user,seed=sub["guild"],sub["user"],sub["seed"]
            if not self.integrity.owned(groups.get(seed,[]),guild,user,seed) or await asyncio.to_thread(self.integrity.consent,guild,user)!=seed:
                await asyncio.to_thread(self.store.unshare,guild,user)
                continue
            p=profiles.get(seed)
            if not p or p.get("hidden") or p.get("platform")!="pc":
                continue
            for queue in QUEUES:
                count=match_count(p,season,queue)
                cutoff=await asyncio.to_thread(self.store.due,sub,queue,season,count,clock)
                if cutoff is not None:
                    grouped.setdefault((seed,queue,count),[]).append((sub,cutoff))
        for (seed,queue,count),subs in grouped.items():
            data=await self.scanner.scan(seed,season,queue,min(c for _,c in subs))
            await asyncio.to_thread(self.store.discovered,subs,queue,season,data,count,clock)

    async def prepare(self,row):
        h=json.loads(row["history"])
        basic=own_summary(h,row["username"])
        try:
            baseline=await asyncio.to_thread(load_baseline,self.baseline,row["season"])
        except ValueError:
            return {"basic":basic,"review":None,"note":"Baseline unavailable for this season; normal match stats only."}
        if not await asyncio.to_thread(self.store.reserve,2):
            raise ReviewQuota("Daily match review budget exhausted; pending games retained.")
        try:
            result=await review_match(self.api,row["seed"],row["season"],row["queue"],baseline,
                                      self.config_store.get()["ranks"],h,live_reference=self.reference)
            return {"basic":basic,"review":result,"note":None}
        except ValueError:
            return {"basic":basic,"review":None,"note":"Match detail could not be verified; normal match stats only."}
        except LookupErrorMessage as e:
            if row["attempts"]+1>=MAX_DETAIL_ATTEMPTS:
                return {"basic":basic,"review":None,"note":"Detailed analysis unavailable after retries; normal match stats only."}
            raise e

    async def deliver(self):
        for row in await asyncio.to_thread(self.store.jobs):
            if await asyncio.to_thread(self.integrity.consent,row["guild"],row["user"])!=row["seed"]:
                await asyncio.to_thread(self.store.unshare,row["guild"],row["user"])
                continue
            channel_id=await asyncio.to_thread(self.store.channel,row["guild"])
            if not channel_id:
                continue
            if row["state"]=="pending":
                try:
                    payload=await self.prepare(row)
                except ReviewQuota:
                    break
                except LookupErrorMessage:
                    await asyncio.to_thread(self.store.failed,row)
                    break  # respect shared API cooldown
                await asyncio.to_thread(self.store.ready,row,payload)
            else:
                payload=json.loads(row["payload"])
            try:
                channel=self.bot.get_channel(int(channel_id)) or await self.bot.fetch_channel(int(channel_id))
                if str(channel.guild.id)!=row["guild"]:
                    continue
                await channel.send(embed=review_embed(payload),allowed_mentions=discord.AllowedMentions.none())
                await asyncio.to_thread(self.store.sent,row)
            except discord.HTTPException:
                # Ready payload remains durable; retry without repeating API calls.
                print("Match review delivery pending.",flush=True)

    async def prune(self,rows):
        if not self.on or not self.store.path.exists():
            return
        async with self.lock:
            for sub in await asyncio.to_thread(self.store.shares):
                if not self.integrity.owned(rows,sub["guild"],sub["user"],sub["seed"]) or await asyncio.to_thread(self.integrity.consent,sub["guild"],sub["user"])!=sub["seed"]:
                    await asyncio.to_thread(self.store.unshare,sub["guild"],sub["user"])

    async def poll(self,profiles,groups):
        if not self.on:
            return
        async with self.lock:
            # Give existing jobs first use of quota, then discover. Don't retry a
            # failed Discord delivery twice in the same tick.
            waiting=bool(await asyncio.to_thread(self.store.jobs))
            if waiting:
                await self.deliver()
            try:
                await self.discover(profiles,groups)
            except (LookupErrorMessage,ValueError) as e:
                print(f"Match review discovery deferred: {type(e).__name__}",flush=True)
            if not waiting:
                await self.deliver()


def review_embed(payload):
    b=payload["basic"]
    score=f" · {b['score']}" if b.get("score") else ""
    e=discord.Embed(title=f"{b['outcome']} · {b['map']}{score}",description=f"{b['username']} · {b['queue']} ranked",
                    color=0x28B879 if b["outcome"]=="Victory" else 0xE05C5C)
    e.add_field(name="K / D / A",value=b["kda"])
    e.add_field(name="Ranked points",value=b["rp"])
    r=payload.get("review")
    if r and r.get("status")=="reviewed":
        # Aggregate only. Never name or identify opponents or imply guilt.
        e.add_field(name="Integrity analysis",value=format_report(r)[:1024],inline=False)
    else:
        e.add_field(name="Integrity analysis",value=payload.get("note") or "Insufficient data.",inline=False)
    e.set_footer(text=f"{b['ended_at']} • Data: Stats.cc • Statistical review, not a cheating accusation")
    return e


def install_match_commands(group,service):
    @group.command(name="channel",description="Choose the channel for automatic completed-game reviews")
    @app_commands.checks.has_permissions(manage_guild=True)
    async def channel_command(interaction: discord.Interaction,channel: discord.TextChannel):
        await interaction.response.defer(ephemeral=True)
        permissions=channel.permissions_for(interaction.guild.me)
        if not (permissions.view_channel and permissions.send_messages and permissions.embed_links):
            await interaction.followup.send("I need View Channel, Send Messages and Embed Links.",ephemeral=True)
            return
        async with service.lock:
            await asyncio.to_thread(service.store.set_channel,interaction.guild_id,channel.id)
        await interaction.followup.send(f"Match reviews will be sent to {channel.mention}.",ephemeral=True)

    @group.command(name="share",description="Opt in to sharing every completed ranked match with this server")
    async def share_command(interaction: discord.Interaction,confirm: bool):
        await interaction.response.defer(ephemeral=True)
        if not confirm or not service.on:
            await interaction.followup.send("Automatic reviews are disabled, or sharing was not confirmed.",ephemeral=True)
            return
        guild,user=interaction.guild_id,interaction.user.id
        async with service.lock:
            seed=await asyncio.to_thread(service.integrity.consent,guild,user)
            rows=await asyncio.to_thread(service.integrity.subscriptions,guild)
            owned=service.integrity.owned(rows,guild,user,seed) if seed else []
            if not owned or not await asyncio.to_thread(service.store.channel,guild):
                await interaction.followup.send("First enable Integrity for your own account and ask a server manager to set /integrity channel.",ephemeral=True)
                return
            await asyncio.to_thread(service.store.share,guild,user,seed,owned[0]["username"])
        await interaction.followup.send("Sharing enabled for future Solo/Duo and Flex games in this server. Use /integrity unshare to stop sharing.",ephemeral=True)

    @group.command(name="unshare",description="Stop public match reviews and remove pending posts")
    async def unshare_command(interaction: discord.Interaction):
        await interaction.response.defer(ephemeral=True)
        async with service.lock:
            await asyncio.to_thread(service.store.unshare,interaction.guild_id,interaction.user.id)
        await interaction.followup.send("Automatic server match sharing stopped.",ephemeral=True)

    @group.command(name="status",description="Show the server's pending match review count")
    async def status_command(interaction: discord.Interaction):
        states,remaining=await asyncio.to_thread(service.store.status,interaction.guild_id)
        await interaction.response.send_message(f"Pending: {states.get('pending',0)} · Ready: {states.get('ready',0)} · Sent: {states.get('sent',0)}\nReview budget remaining (UTC day): {remaining}",ephemeral=True)
