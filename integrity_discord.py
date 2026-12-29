"""Opt-in private Discord integration for Gremlin Integrity."""
import asyncio
from contextlib import closing
from datetime import datetime,timezone
import os
import sqlite3
import time

import discord
from discord import app_commands
from integrity_engine import LiveReference, load_baseline, review_latest, format_report, format_history_diagnostic
from match_monitor import match_count
from match_reviews import MatchReviews, install_match_commands, review_embed
from stats_api import LookupErrorMessage, normalize_username

QUEUES=("ranked-solo","ranked")
DAILY_ALLOWANCE = int(os.getenv("INTEGRITY_MANUAL_DAILY_LIMIT", "30"))  # conservative reservation: 3 calls/review, max 6 reviews/day


def enabled(name):
    return os.getenv(name,"false").strip().lower() in ("1","true","yes")


class IntegrityService:
    def __init__(self,bot,api,root,config_store,season_info,subscriptions):
        self.bot,self.api,self.config_store,self.season_info=bot,api,config_store,season_info
        self.subscriptions=subscriptions
        self.path=root/"integrity_runtime.sqlite"
        self.baseline=root/"integrity_baseline.json"
        self.reference=LiveReference(root/"integrity_live_reference.sqlite")
        self.lock=asyncio.Lock()
        self.manual_enabled=enabled("INTEGRITY_ENABLED")
        self.auto_enabled=self.manual_enabled and enabled("INTEGRITY_AUTO_ALERTS")

    def db(self):
        c=sqlite3.connect(self.path,timeout=10)
        c.row_factory=sqlite3.Row
        c.executescript("""
          CREATE TABLE IF NOT EXISTS consent(guild TEXT,user TEXT,seed TEXT,PRIMARY KEY(guild,user));
          CREATE TABLE IF NOT EXISTS checkpoints(guild TEXT,user TEXT,queue TEXT,season TEXT,seed TEXT,match_count INTEGER,last_digest TEXT,checked REAL NOT NULL,PRIMARY KEY(guild,user,queue));
          CREATE TABLE IF NOT EXISTS research_quota(day TEXT PRIMARY KEY,used INTEGER NOT NULL);
        """)
        return c

    def consent(self,guild,user):
        with closing(self.db()) as c:
            r=c.execute("SELECT seed FROM consent WHERE guild=? AND user=?",(str(guild),str(user))).fetchone()
            return r[0] if r else None

    def enroll(self,guild,user,seed):
        with closing(self.db()) as c,c:
            old=c.execute("SELECT seed FROM consent WHERE guild=? AND user=?",(str(guild),str(user))).fetchone()
            if old and old[0]==seed:
                return
            c.execute("DELETE FROM checkpoints WHERE guild=? AND user=?",(str(guild),str(user)))
            c.execute("INSERT OR REPLACE INTO consent VALUES (?,?,?)",(str(guild),str(user),seed))

    def remove(self,guild,user):
        with closing(self.db()) as c,c:
            c.execute("DELETE FROM checkpoints WHERE guild=? AND user=?",(str(guild),str(user)))
            return c.execute("DELETE FROM consent WHERE guild=? AND user=?",(str(guild),str(user))).rowcount

    def reserve(self):
        day=datetime.now(timezone.utc).date().isoformat()
        with closing(self.db()) as c,c:
            c.execute("BEGIN IMMEDIATE")
            r=c.execute("SELECT used FROM research_quota WHERE day=?",(day,)).fetchone()
            used=r[0] if r else 0
            if used+3>DAILY_ALLOWANCE:
                return False
            c.execute("INSERT INTO research_quota VALUES (?,3) ON CONFLICT(day) DO UPDATE SET used=used+3",(day,))
            return True

    def check_state(self,guild,user,seed,queue,season,count):
        with closing(self.db()) as c,c:
            key=(guild,user,queue)
            r=c.execute("SELECT * FROM checkpoints WHERE guild=? AND user=? AND queue=?",key).fetchone()
            if r is None or r["seed"]!=seed or r["season"]!=season or r["match_count"] is None or (count is not None and count<r["match_count"]):
                c.execute("INSERT OR REPLACE INTO checkpoints VALUES (?,?,?,?,?,?,?,?)",(*key,season,seed,count,None,time.time()))
                return None
            return dict(r)

    def commit(self,row,count,token):
        with closing(self.db()) as c,c:
            c.execute("UPDATE checkpoints SET match_count=?,last_digest=?,checked=? WHERE guild=? AND user=? AND queue=? AND seed=? AND season=?",
                      (count,token,time.time(),row["guild"],row["user"],row["queue"],row["seed"],row["season"]))

    def owned(self,rows,guild,user,seed=None):
        return [r for r in rows if str(r["guild_id"])==str(guild) and str(r["owner_id"])==str(user)
                and r["platform"]=="pc" and (seed is None or str(r["profile_id"])==seed)]

    async def manual(self,interaction,queue,diagnostics=False):
        if not self.manual_enabled:
            raise ValueError("Integrity research is disabled on this bot.")
        async with self.lock:
            guild,user=interaction.guild_id,interaction.user.id
            seed=await asyncio.to_thread(self.consent,guild,user)
            if not seed:
                raise ValueError("First use /integrity enable for your own PC rank-alert account.")
            rows=await asyncio.to_thread(self.subscriptions,guild)
            if not self.owned(rows,guild,user,seed):
                await asyncio.to_thread(self.remove,guild,user)
                raise ValueError("Matching rank-alert subscription no longer exists. Integrity opt-in removed.")
            season=self.season_info()[0]
            baseline=await asyncio.to_thread(load_baseline,self.baseline,season)
            if not await asyncio.to_thread(self.reserve):
                raise ValueError("Integrity's daily review budget is used up.")
            return await review_latest(self.api,seed,season,queue,baseline,self.config_store.get()["ranks"],live_reference=self.reference,diagnostics=diagnostics)

    def enrollments(self):
        with closing(self.db()) as c:
            return [dict(r) for r in c.execute("SELECT * FROM consent ORDER BY guild,user")]

    async def prune(self,rows):
        if not self.manual_enabled or not self.path.exists():
            return
        async with self.lock:
            for sub in await asyncio.to_thread(self.enrollments):
                if not self.owned(rows,sub["guild"],sub["user"],sub["seed"]):
                    await asyncio.to_thread(self.remove,sub["guild"],sub["user"])

    async def poll(self,profiles,groups):
        """Reuse the existing hourly rank profile batch. At most one new match reviewed per tick."""
        if not self.auto_enabled:
            return
        async with self.lock:
            season=self.season_info()[0]
            try:
                baseline=await asyncio.to_thread(load_baseline,self.baseline,season)
            except ValueError:
                return
            candidates=[]
            for sub in await asyncio.to_thread(self.enrollments):
                guild,user,seed=sub["guild"],sub["user"],sub["seed"]
                if seed not in groups:
                    continue  # Could be outside this rotation of rank-alert profiles.
                if not self.owned(groups[seed],guild,user,seed):
                    await asyncio.to_thread(self.remove,guild,user)
                    continue
                p=profiles.get(seed)
                if not p or p.get("platform")!="pc" or p.get("hidden"):
                    continue
                for queue in QUEUES:
                    count=match_count(p,season,queue)
                    state=await asyncio.to_thread(self.check_state,guild,user,seed,queue,season,count)
                    if state and count is not None and count>state["match_count"]:
                        candidates.append((state["checked"],state,count))
            if not candidates:
                return
            _,row,count=min(candidates,key=lambda x:x[0])
            if not await asyncio.to_thread(self.reserve):
                return
            try:
                result=await review_latest(self.api,row["seed"],season,row["queue"],baseline,
                                           self.config_store.get()["ranks"],row["last_digest"],self.reference)
                if result.get("status")!="reviewed":
                    # Don't keep one unchanged, delayed match at the front of the rotation.
                    # Preserve the old count so a later publication can still be reviewed.
                    await asyncio.to_thread(self.commit,row,row["match_count"],row["last_digest"])
                    return
                # At-most-once alert attempt, even if sending fails; no retry spam.
                await asyncio.to_thread(self.commit,row,count,result["match_digest"])
                if result["notify"]:
                    try:
                        user=self.bot.get_user(int(row["user"])) or await self.bot.fetch_user(int(row["user"]))
                        await user.send(embed=embed_review(result,automatic=True),allowed_mentions=discord.AllowedMentions.none())
                    except discord.HTTPException:
                        print("Integrity private alert unavailable; no retry.",flush=True)
            except (LookupErrorMessage,ValueError,discord.HTTPException) as exc:
                await asyncio.to_thread(self.commit,row,row["match_count"],row["last_digest"])
                # No opponent, match, or API response data in logs.
                print(f"Integrity review deferred: {type(exc).__name__}",flush=True)


def embed_review(result,automatic=False):
    if result.get("own_match"):
        return review_embed({"basic":result["own_match"],"review":result})
    title="Unusual match statistics" if automatic else "Gremlin Integrity · match review"
    e=discord.Embed(title=title,description=format_report(result),color=0xD89E42 if automatic else 0x5865F2)
    e.set_footer(text="Research preview • Not proof of cheating • Stats.cc")
    return e


def install(bot,api,root,config_store,season_info,subscriptions):
    svc=IntegrityService(bot,api,root,config_store,season_info,subscriptions)
    svc.match_reviews=MatchReviews(bot,api,root,config_store,season_info,svc)
    # Avoid sending redundant private anomaly DMs when server review mode is active.
    if svc.match_reviews.on:
        svc.auto_enabled=False
    group=app_commands.Group(name="integrity",description="Private anonymous match analytics",guild_only=True)

    @group.command(name="enable",description="Opt in using your own subscribed PC account")
    @app_commands.describe(username="Your own existing rank-alert account",confirm_own_account="Confirm this is your account and you consent to private match analytics")
    async def enable_command(interaction: discord.Interaction,username: str,confirm_own_account: bool):
        await interaction.response.defer(ephemeral=True)
        if not svc.manual_enabled or not confirm_own_account:
            await interaction.followup.send("Feature disabled or explicit own-account consent missing.",ephemeral=True)
            return
        async with svc.lock:
            rows=await asyncio.to_thread(subscriptions,interaction.guild_id)
            matches=svc.owned(rows,interaction.guild_id,interaction.user.id)
            ids={str(r["profile_id"]) for r in matches if r["username"].casefold()==normalize_username(username).casefold()}
            if len(ids)!=1:
                await interaction.followup.send("No unique PC rank-alert subscription owned by you.",ephemeral=True)
                return
            await asyncio.to_thread(svc.enroll,interaction.guild_id,interaction.user.id,ids.pop())
        await interaction.followup.send("Private match research enabled. Use /integrity share to explicitly share future games in this server's review channel. Use /integrity disable to withdraw.",ephemeral=True)

    @group.command(name="disable",description="Withdraw match analytics consent")
    async def disable_command(interaction: discord.Interaction):
        await interaction.response.defer(ephemeral=True)
        async with svc.lock:
            await asyncio.to_thread(svc.remove,interaction.guild_id,interaction.user.id)
        async with svc.match_reviews.lock:
            await asyncio.to_thread(svc.match_reviews.store.unshare,interaction.guild_id,interaction.user.id)
        await interaction.followup.send("Integrity opt-in, checkpoints and pending shared reviews removed.",ephemeral=True)

    @group.command(name="review",description="Review unusual statistics in your last ranked match")
    @app_commands.choices(queue=[app_commands.Choice(name="Solo / Duo",value="ranked-solo"),app_commands.Choice(name="Flex",value="ranked")])
    @app_commands.describe(public="Show this review in the channel (default: only you)",diagnostics="Private aggregate API history coverage diagnostic")
    async def review_command(interaction: discord.Interaction,queue: str="ranked-solo",public: bool=False,diagnostics: bool=False):
        # Debug output is always private and does not learn or notify.
        public=public and not diagnostics
        await interaction.response.defer(ephemeral=not public,thinking=True)
        try:
            result=await svc.manual(interaction,queue,diagnostics=diagnostics)
            if diagnostics:
                report=format_history_diagnostic(result)
                # Embed description is copyable, and permits up to 4096 characters.
                e=discord.Embed(title="Integrity · history diagnostics",description="```\n"+report+"\n```",color=0x5865F2)
                e.set_footer(text="Private aggregate coverage check • Data from stats.cc")
                await interaction.followup.send(embed=e,ephemeral=True,allowed_mentions=discord.AllowedMentions.none())
                return
            await interaction.followup.send(embed=embed_review(result),ephemeral=not public,allowed_mentions=discord.AllowedMentions.none())
        except (ValueError,LookupErrorMessage) as e:
            await interaction.followup.send("Review unavailable. Try privately for details." if public else str(e),ephemeral=not public)
        except Exception as e:
            print(f"Integrity command failed: {type(e).__name__}",flush=True)
            await interaction.followup.send("Integrity review unavailable.",ephemeral=not public)

    install_match_commands(group,svc.match_reviews)
    bot.tree.add_command(group)
    return svc
