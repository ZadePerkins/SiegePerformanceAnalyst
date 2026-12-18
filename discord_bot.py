import asyncio
import sqlite3
import json
from contextlib import closing
import os
import time
from pathlib import Path
from urllib.parse import quote, urlencode
import discord
from discord import app_commands, TextChannel
from discord.ext import tasks
import rank_alerts as alerts
from dotenv import load_dotenv
import requests
from season_report import build_report
from match_report import read_json

load_dotenv(Path(__file__).resolve().parent / '.env')
TOKEN = os.getenv('DISCORD_BOT_TOKEN', '').strip()
KEY = os.getenv('STATS_API_KEY', '').strip()
BASE = 'https://api.stats.cc/siege/v2'
cache = {}
lock = asyncio.Lock()
blocked_until = 0.0
last_request = 0.0
quota_remaining = None
quota_reset = 0.0

class LookupErrorMessage(Exception):
    pass

class SiegeBot(discord.Client):
    def __init__(self):
        super().__init__(intents=discord.Intents.default())
        self.tree = app_commands.CommandTree(self)
    async def setup_hook(self):
        synced = await self.tree.sync()
        print(f'Synced {len(synced)} slash commands.')
        rank_alert_poll.start()
    async def close(self):
        rank_alert_poll.cancel()
        await super().close()
    async def on_ready(self):
        print(f'Logged in as {self.user}')
        await self.change_presence(activity=discord.Game(name='Rainbow Six Siege Stats'))

bot = SiegeBot()

async def fetch(path):
    global blocked_until, last_request, quota_remaining, quota_reset
    async with lock:
        now = time.monotonic()
        if path in cache and now - cache[path][0] < 900:
            return cache[path][1]
        if now < blocked_until:
            raise LookupErrorMessage(f'API cooldown: {int(blocked_until-now)+1} seconds remaining.')
        if quota_remaining is not None and quota_remaining <= 2 and time.time() < quota_reset:
            raise LookupErrorMessage('API quota nearly exhausted; try again after reset.')
        await asyncio.sleep(max(0, 1.2 - (time.monotonic() - last_request)))
        last_request = time.monotonic()
        try:
            r = await asyncio.to_thread(requests.get, BASE+path, headers={'x-api-key':KEY,'Accept':'application/json','User-Agent':'SiegePerformanceAnalyst/0.3'}, timeout=30)
        except requests.RequestException:
            raise LookupErrorMessage('Could not reach Stats.cc. Try again later.')
        try:
            quota_remaining = int(r.headers['x-quota-remaining'])
            quota_reset = float(r.headers['x-quota-reset'])
        except (KeyError, ValueError):
            pass
        if r.status_code == 429:
            retry = r.headers.get('Retry-After','')
            blocked_until = time.monotonic()+max(60,int(retry) if retry.isdigit() else 900)
            raise LookupErrorMessage('Stats.cc rate limit reached. Try again after the cooldown.')
        if r.status_code == 403:
            raise LookupErrorMessage('API access denied. This profile may need to be added to the application test profiles.')
        if r.status_code == 404:
            raise LookupErrorMessage('Profile or match history not found. Check the current username and platform and try again later.')
        if r.status_code != 200:
            raise LookupErrorMessage(f'Stats.cc returned HTTP {r.status_code}.')
        try:
            data = r.json()
        except ValueError:
            raise LookupErrorMessage('Stats.cc returned an invalid response.')
        if len(cache) >= 256:
            cache.pop(next(iter(cache)))
        cache[path] = (time.monotonic(),data)
        return data

PLATFORMS = {'pc': 'PC', 'xbox': 'Xbox', 'playstation': 'PlayStation'}
PLATFORM_CHOICES = [app_commands.Choice(name=v, value=k) for k,v in PLATFORMS.items()]
POOL_CHOICES = [app_commands.Choice(name='PC', value='pc'), app_commands.Choice(name='Console', value='console')]

def pool(platform):
    return 'pc' if platform == 'pc' else 'console'

async def profile_for(username, platform='pc'):
    username = username.strip()
    if not username or len(username)>100:
        raise LookupErrorMessage('Enter a valid Ubisoft username.')
    if platform not in PLATFORMS:
        raise LookupErrorMessage('Unsupported platform.')
    p = await fetch('/profiles/'+platform+'/'+quote(username.casefold(),safe=''))
    if not isinstance(p,dict) or not p.get('id'):
        raise LookupErrorMessage('Unexpected profile response.')
    if p.get('platform') != platform:
        raise LookupErrorMessage('Stats.cc returned a different platform profile. Check the selected platform.')
    return p

DB = Path(__file__).resolve().parent / 'matches.db'

def store_matches(profile_id, data):
    with closing(sqlite3.connect(DB, timeout=15)) as conn, conn:
        conn.execute("""CREATE TABLE IF NOT EXISTS player_matches (
            profile_id TEXT NOT NULL, match_id TEXT NOT NULL,
            ended_at TEXT NOT NULL, data TEXT NOT NULL,
            PRIMARY KEY(profile_id, match_id))""")
        def save(m, pid):
            s = m.get('player_summary') or {}
            if not m.get('id') or not m.get('ended_at') or not pid:
                return
            if m.get('playlist') not in ('ranked','ranked-solo') or s.get('outcome') not in ('win','loss'):
                return
            if s.get('profile_id') and str(s['profile_id']) != str(pid):
                return
            conn.execute('INSERT OR IGNORE INTO player_matches VALUES (?,?,?,?)',
                         (str(pid),str(m['id']),m['ended_at'],json.dumps(m)))
        # Copy legacy records without changing the original table.
        if conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='matches'").fetchone():
            for (raw,) in conn.execute('SELECT data FROM matches'):
                m = json.loads(raw)
                save(m,(m.get('player_summary') or {}).get('profile_id'))
        before = conn.total_changes
        for m in data:
            save(m,profile_id)
        added = conn.total_changes - before
        total = conn.execute('SELECT COUNT(*) FROM player_matches WHERE profile_id=?',(str(profile_id),)).fetchone()[0]
        rows = conn.execute('SELECT data FROM player_matches WHERE profile_id=? ORDER BY ended_at DESC, match_id DESC LIMIT 5',(str(profile_id),)).fetchall()
        return [json.loads(r[0]) for r in rows], added, total


def season_info():
    config = read_json('game_config.json')
    season = config['constants']['slugs']['current_season']
    return season, config['seasons'][season]['started_at']

async def sync_season(profile_id, playlists):
    season, start = season_info()
    added = 0
    notes = []
    for playlist in playlists:
        before = None
        seen = set()
        for page in range(40):
            params = dict(season=season, playlist=playlist, limit=20)
            if before:
                params['before'] = before
            try:
                data = await fetch('/profiles/'+quote(str(profile_id),safe='')+'/matches?'+urlencode(params))
                if not isinstance(data,list):
                    raise LookupErrorMessage('Unexpected match history response.')
                if not data:
                    break
                cursor = data[-1].get('id')
                if not cursor or cursor in seen:
                    raise LookupErrorMessage('Pagination did not advance.')
                seen.add(cursor)
                _, count, _ = await asyncio.to_thread(store_matches, str(profile_id), data)
                added += count
                before = cursor
                if len(data) < 20:
                    break
            except LookupErrorMessage as e:
                notes.append(f'{playlist}: {e}')
                break
        else:
            notes.append(f'{playlist}: safety limit of 40 pages reached.')
    return added, notes

def styled_stats(raw, profile):
    fields = {f['name']: f['value'] for f in raw.get('fields', [])}
    current = fields.get('Current rank', 'N/A')
    colors = {'copper':0xB87333, 'bronze':0xA97142, 'silver':0xA8B5C4,
              'gold':0xE6B94E, 'platinum':0x42B8B0, 'emerald':0x28B879,
              'diamond':0x8B9CFF, 'champion':0xD64B83}
    color = next((v for k,v in colors.items() if k in current.lower()), 0x5865F2)
    e = discord.Embed(title=profile.get('username','Player'),
        description=f"**{PLATFORMS.get(profile.get('platform'), 'Unknown platform')} · {raw['title']}**\n## {current}\nPeak: {fields.get('Peak rank','N/A')}", color=color)
    for key in ('K/D','Win rate','Matches','Wins','Losses','Abandons'):
        e.add_field(name=key,value=f"**{fields.get(key,'N/A')}**",inline=True)
    e.add_field(name='Combat totals',value='  •  '.join(f"**{fields.get(k,'N/A')}** {k.lower()}" for k in ('Kills','Deaths','Assists')),inline=False)
    for key in ('Kills / match','Headshot %'):
        e.add_field(name=key,value=f"**{fields.get(key,'N/A')}**",inline=True)
    e.set_footer(text='SIEGE ANALYST  •  Data provided by Stats.cc')
    return e

@bot.tree.command(name='ping',description='Check bot connectivity')
async def ping(interaction: discord.Interaction):
    await interaction.response.send_message(f'Bot is online! Latency: {round(bot.latency*1000)}ms')

@bot.tree.command(name='stats',description='Look up a Siege player')
@app_commands.describe(username='Current Ubisoft username',playlist='Ranked playlist')
@app_commands.choices(playlist=[app_commands.Choice(name='Solo / Duo',value='solo'),app_commands.Choice(name='Flex',value='flex'),app_commands.Choice(name='Both',value='both')])
@app_commands.choices(platform=PLATFORM_CHOICES)
async def stats(interaction: discord.Interaction, username: str, playlist: str='solo', platform: str='pc'):
    await interaction.response.defer(thinking=True)
    try:
        p = await profile_for(username, platform)
        config = read_json('game_config.json')
        season = config['constants']['slugs']['current_season']
        embeds = []
        for mode in (['solo','flex'] if playlist=='both' else [playlist]):
            try:
                embeds.extend(styled_stats(e,p) for e in build_report(p,config,season,mode)['embeds'])
            except SystemExit:
                embeds.append(discord.Embed(title=f'{p.get("username",username)} | {mode.title()}',description='No ranked records for this season.'))
        await interaction.followup.send(embeds=embeds,allowed_mentions=discord.AllowedMentions.none())
    except LookupErrorMessage as e:
        await interaction.followup.send(str(e))
    except (Exception,SystemExit) as e:
        print(type(e).__name__)
        await interaction.followup.send('Could not build statistics report.')

@bot.tree.command(name='matches',description='Look up recent ranked matches for a player')
@app_commands.describe(username='Current Ubisoft username')
@app_commands.choices(platform=PLATFORM_CHOICES)
async def matches(interaction: discord.Interaction,username: str, platform: str='pc'):
    await interaction.response.defer(thinking=True)
    try:
        p = await profile_for(username, platform)
        added, notes = await sync_season(p['id'], ['ranked-solo','ranked'])
        await asyncio.to_thread(store_matches, str(p['id']), [])
        from trends import load_matches
        season, start = season_info()
        solo = await asyncio.to_thread(load_matches, DB, p['id'], 'solo', 0, start)
        flex = await asyncio.to_thread(load_matches, DB, p['id'], 'flex', 0, start)
        total = len(solo)+len(flex)
        rows = sorted(solo+flex, key=lambda m:m['ended_at'], reverse=True)[:5]
        embed = discord.Embed(title=f'{p.get("username",username)}',description=f'**{PLATFORMS[platform]} · RECENT RANKED MATCHES**\n{total} stored  •  +{added} newly saved\nLatest five · Solo & Flex',color=0x5865F2)
        embed.set_footer(text='SIEGE ANALYST  •  Data provided by Stats.cc')
        for m in rows[:5]:
            s=m['player_summary']; rp=(m.get('ranked_solo_session') or m.get('ranked_session') or {}).get('rank_points_delta')
            mode='Solo' if m['playlist']=='ranked-solo' else 'Flex'
            delta=f'{rp:+} RP' if isinstance(rp,(int,float)) else 'RP unavailable'
            outcome = '🟢 VICTORY' if s['outcome']=='win' else '🔴 DEFEAT'
            map_name = str(m.get('map','Unknown')).replace('-',' ').title()
            embed.add_field(name=f'{outcome}  ·  {map_name}',
                value=f'{mode} ranked  •  **{delta}**\n**{s.get("kills",0)} / {s.get("deaths",0)} / {s.get("assists",0)}** K / D / A',inline=False)
        if not rows: embed.description='No stored ranked results for this player this season.'
        embed.add_field(name='Season history',value=f'{season} · {len(solo)} Solo / {len(flex)} Flex completed matches',inline=False)
        if notes: embed.add_field(name='Partial sync',value='\n'.join(notes)[:1024],inline=False)
        await interaction.followup.send(embed=embed,allowed_mentions=discord.AllowedMentions.none())
    except LookupErrorMessage as e:
        await interaction.followup.send(str(e))
    except Exception as e:
        print(type(e).__name__)
        await interaction.followup.send('Could not build match history.')

@bot.tree.command(name='trends',description='Graph performance over stored ranked matches')
@app_commands.describe(username='Current Ubisoft username',playlist='Ranked playlist',games='Maximum stored matches to analyse')
@app_commands.choices(playlist=[app_commands.Choice(name='Solo / Duo',value='solo'),app_commands.Choice(name='Flex',value='flex')],games=[app_commands.Choice(name='Full season',value=0)]+[app_commands.Choice(name=str(n),value=n) for n in (10,20,50,100)])
@app_commands.choices(platform=PLATFORM_CHOICES)
async def trends_command(interaction: discord.Interaction, username: str, playlist: str='solo', games: int=0, platform: str='pc'):
    await interaction.response.defer(thinking=True)
    try:
        from trends import load_matches, report
        p = await profile_for(username, platform)
        await asyncio.to_thread(store_matches, str(p['id']), [])
        season, start = season_info()
        rows = await asyncio.to_thread(load_matches, DB, p['id'], playlist, games, start)
        if not rows:
            await interaction.followup.send(f'Only {len(rows)} stored matches in this playlist. Run /matches for this username and platform first. At least one is needed.')
            return
        image, _, _ = await asyncio.to_thread(report, rows, f"{p.get('username',username)} · {PLATFORMS[platform]}", playlist)
        await interaction.followup.send(file=discord.File(image,filename='trends.png'),allowed_mentions=discord.AllowedMentions.none())
    except LookupErrorMessage as e:
        await interaction.followup.send(str(e))
    except Exception as e:
        print(type(e).__name__)
        await interaction.followup.send('Could not generate trends. Check that matplotlib is installed and try again.')

@bot.tree.command(name='compare',description='Compare two players across the current ranked season')
@app_commands.describe(player1='First Ubisoft username',player2='Second Ubisoft username',playlist='Ranked playlist')
@app_commands.choices(playlist=[app_commands.Choice(name='Solo / Duo',value='solo'),app_commands.Choice(name='Flex',value='flex')])
@app_commands.choices(platform1=PLATFORM_CHOICES, platform2=PLATFORM_CHOICES)
async def compare_command(interaction: discord.Interaction, player1: str, player2: str, playlist: str='solo', platform1: str='pc', platform2: str='pc'):
    await interaction.response.defer(thinking=True)
    try:
        from comparison import season_stats, comparison_report
        if pool(platform1) != pool(platform2):
            raise ValueError('Choose two PC profiles or two console profiles to compare the same matchmaking pool.')
        a = await profile_for(player1, platform1)
        b = await profile_for(player2, platform2)
        if a['id'] == b['id']:
            await interaction.followup.send('Choose two different players.')
            return
        config = read_json('game_config.json')
        season = config['constants']['slugs']['current_season']
        left = season_stats(a, config, season, playlist)
        right = season_stats(b, config, season, playlist)
        image = await asyncio.to_thread(comparison_report, left, right, season, playlist)
        await interaction.followup.send(file=discord.File(image,filename='comparison.png'),allowed_mentions=discord.AllowedMentions.none())
    except (LookupErrorMessage, ValueError) as e:
        await interaction.followup.send(str(e),allowed_mentions=discord.AllowedMentions.none())
    except Exception as e:
        print(type(e).__name__)
        await interaction.followup.send('Could not generate player comparison.')

leaderboard = app_commands.Group(name='leaderboard', description='Manage and view this server’s ranked leaderboard', guild_only=True)

@leaderboard.command(name='add', description='Add a Ubisoft player to this server leaderboard')
@app_commands.checks.has_permissions(manage_guild=True)
@app_commands.choices(platform=PLATFORM_CHOICES)
async def leaderboard_add(interaction: discord.Interaction, username: str, platform: str='pc'):
    await interaction.response.defer(thinking=True, ephemeral=True)
    try:
        from leaderboard import roster
        p = await profile_for(username, platform)
        await asyncio.to_thread(roster, DB, interaction.guild_id, 'add', p['id'], p.get('username',username), platform)
        await interaction.followup.send(f"{p.get('username',username)} ({PLATFORMS[platform]}) is on this server leaderboard.", allowed_mentions=discord.AllowedMentions.none())
    except (LookupErrorMessage, ValueError) as e:
        await interaction.followup.send(str(e), allowed_mentions=discord.AllowedMentions.none())
    except Exception as e:
        print(type(e).__name__)
        await interaction.followup.send('Could not add player.')

@leaderboard.command(name='remove', description='Remove a player by their registered Ubisoft username')
@app_commands.checks.has_permissions(manage_guild=True)
@app_commands.choices(platform=PLATFORM_CHOICES)
async def leaderboard_remove(interaction: discord.Interaction, username: str, platform: str='pc'):
    await interaction.response.defer(thinking=True, ephemeral=True)
    try:
        from leaderboard import roster
        count = await asyncio.to_thread(roster, DB, interaction.guild_id, 'remove', None, username.strip(), platform)
        await interaction.followup.send('Player removed.' if count else 'Player not found on this server leaderboard.')
    except Exception as e:
        print(type(e).__name__)
        await interaction.followup.send('Could not remove player.')

@leaderboard.command(name='view', description='View current-season server rankings')
@app_commands.choices(playlist=[app_commands.Choice(name='Solo / Duo',value='solo'),app_commands.Choice(name='Flex',value='flex')], sort=[app_commands.Choice(name='Rank points',value='rp'),app_commands.Choice(name='K/D',value='kd'),app_commands.Choice(name='Win rate',value='wr'),app_commands.Choice(name='Games played',value='matches')])
@app_commands.choices(matchmaking_pool=POOL_CHOICES)
async def leaderboard_view(interaction: discord.Interaction, playlist: str='solo', sort: str='rp', matchmaking_pool: str='pc'):
    await interaction.response.defer(thinking=True)
    try:
        from leaderboard import roster, leaderboard_report
        from comparison import season_stats
        members = await asyncio.to_thread(roster, DB, interaction.guild_id, matchmaking_pool=matchmaking_pool)
        if not members:
            await interaction.followup.send('No players registered. A server manager can use /leaderboard add.')
            return
        config = read_json('game_config.json')
        season = config['constants']['slugs']['current_season']
        rows, missing = [], []
        for pid, name, platform in members:
            try:
                p = await fetch('/profiles/'+quote(str(pid),safe=''))
                if p.get('platform') != platform:
                    raise ValueError('Profile platform mismatch')
                rows.append(season_stats(p, config, season, playlist))
            except (LookupErrorMessage, ValueError):
                missing.append(name)
        if not rows:
            await interaction.followup.send('No season statistics available for registered players. Check API access, cooldown and playlist.')
            return
        image = await asyncio.to_thread(leaderboard_report, rows, season, playlist, sort, len(missing), matchmaking_pool)
        await interaction.followup.send(file=discord.File(image,filename='leaderboard.png'),allowed_mentions=discord.AllowedMentions.none())
    except Exception as e:
        print(type(e).__name__)
        await interaction.followup.send('Could not generate leaderboard.')

@leaderboard.error
async def leaderboard_error(interaction: discord.Interaction, error: app_commands.AppCommandError):
    if isinstance(error, app_commands.MissingPermissions):
        await interaction.response.send_message('You need Manage Server permission to change the leaderboard.', ephemeral=True)
    else:
        print(type(error).__name__)
        if not interaction.response.is_done():
            await interaction.response.send_message('Leaderboard command unavailable.', ephemeral=True)

bot.tree.add_command(leaderboard)


# Rank up notifications: a separate SQLite queue, shared API cache/cooldown.
alert_lock = asyncio.Lock()
ALERT_PLAYLISTS = [app_commands.Choice(name=v, value=k) for k, v in alerts.MODE_LABELS.items()]
rankalerts = app_commands.Group(name='rankalerts', description='Subscribe to rank-up notifications', guild_only=True)


@rankalerts.command(name='channel', description='Set the channel for this server’s rank-up notifications')
@app_commands.checks.has_permissions(manage_guild=True)
async def rankalerts_channel(interaction: discord.Interaction, channel: TextChannel):
    me = interaction.guild.me
    perms = channel.permissions_for(me)
    if not (perms.view_channel and perms.send_messages and perms.embed_links):
        await interaction.response.send_message('I need View Channel, Send Messages and Embed Links in that channel.', ephemeral=True)
        return
    await interaction.response.defer(ephemeral=True)
    async with alert_lock:
        await asyncio.to_thread(alerts.set_channel, DB, interaction.guild_id, channel.id)
    await interaction.followup.send(f'Rank-up alerts will be posted in {channel.mention}.')


@rankalerts.command(name='subscribe', description='Track rank promotions for a Ubisoft player')
@app_commands.choices(platform=PLATFORM_CHOICES, playlist=ALERT_PLAYLISTS)
async def rankalerts_subscribe(interaction: discord.Interaction, username: str, platform: str='pc', playlist: str='solo'):
    await interaction.response.defer(thinking=True, ephemeral=True)
    try:
        if not await asyncio.to_thread(alerts.get_channel, DB, interaction.guild_id):
            raise ValueError('A server manager must set /rankalerts channel first.')
        p = await profile_for(username, platform)
        # Use the same ID endpoint/cache as polling so the baseline matches it.
        p = await fetch('/profiles/'+quote(str(p['id']), safe=''))
        if p.get('platform') != platform or not p.get('id') or not p.get('username'):
            raise ValueError('Unexpected profile response.')
        config = read_json('game_config.json')
        season = config['constants']['slugs']['current_season']
        baseline = alerts.snapshot(p, config, season, playlist)
        async with alert_lock:
            added = await asyncio.to_thread(alerts.subscribe, DB, interaction.guild_id, p, playlist,
                                           interaction.user.id, season, baseline)
        if not added:
            message = 'This player and playlist are already monitored in this server.'
        else:
            rank = f"{baseline['name']} ({baseline['rp']:,} RP)" if baseline else 'Awaiting first valid rank'
            message = f"Tracking **{p['username']}** · {PLATFORMS[platform]} · {alerts.MODE_LABELS[playlist]}\nCurrent rank: {rank}\nI’ll notify this server of future promotions."
        await interaction.followup.send(message, allowed_mentions=discord.AllowedMentions.none())
    except (LookupErrorMessage, ValueError) as e:
        await interaction.followup.send(str(e), allowed_mentions=discord.AllowedMentions.none())
    except Exception as e:
        print(f'Rank alert subscription failed: {type(e).__name__}', flush=True)
        await interaction.followup.send('Could not save rank alert.')


@rankalerts.command(name='unsubscribe', description='Stop tracking a player in this server')
@app_commands.choices(platform=PLATFORM_CHOICES, playlist=ALERT_PLAYLISTS)
async def rankalerts_unsubscribe(interaction: discord.Interaction, username: str, platform: str='pc', playlist: str='solo'):
    await interaction.response.defer(ephemeral=True)
    try:
        async with alert_lock:
            removed = await asyncio.to_thread(alerts.unsubscribe, DB, interaction.guild_id, username, platform,
                                              playlist, interaction.user.id, interaction.permissions.manage_guild)
        await interaction.followup.send('Rank alert removed.' if removed else 'No matching rank alert found.')
    except ValueError as e:
        await interaction.followup.send(str(e))


@rankalerts.command(name='list', description='Show the players monitored in this server')
async def rankalerts_list(interaction: discord.Interaction):
    await interaction.response.defer(ephemeral=True)
    rows = await asyncio.to_thread(alerts.subscriptions, DB, interaction.guild_id)
    channel = await asyncio.to_thread(alerts.get_channel, DB, interaction.guild_id)
    e = discord.Embed(title='Rank-up alerts', description=f'Notifications: <#{channel}>' if channel else 'No notification channel configured.', color=0x28B879)
    if not rows:
        e.description += '\nNo players subscribed. Use /rankalerts subscribe.'
    for row in rows:
        rank = json.loads(row['baseline']) if row['baseline'] else None
        e.add_field(name=f"{row['username']} · {PLATFORMS[row['platform']]}",
                    value=f"{alerts.MODE_LABELS[row['playlist']]} · {rank['name'] if rank else 'Awaiting rank'}", inline=False)
    e.set_footer(text='Checks every 15 minutes · Stats.cc data availability may vary')
    await interaction.followup.send(embed=e, allowed_mentions=discord.AllowedMentions.none())


@rankalerts.error
async def rankalerts_error(interaction: discord.Interaction, error: app_commands.AppCommandError):
    message = 'You need Manage Server permission to set the alert channel.' if isinstance(error, app_commands.MissingPermissions) else 'Rank alert command unavailable.'
    print(f'Rank alerts command: {type(error).__name__}', flush=True)
    if interaction.response.is_done():
        await interaction.followup.send(message, ephemeral=True)
    else:
        await interaction.response.send_message(message, ephemeral=True)


def rank_alert_embed(payload):
    old, new = payload['previous'], payload['current']
    e = discord.Embed(title='🏆  RANK UP!', color=0x28B879,
        description=f"**{payload['username']}** has been promoted!\n{alerts.PLATFORM_LABELS[payload['platform']]} · {alerts.MODE_LABELS[payload['playlist']]} ranked\n\n**{old['name']}**  →  **{new['name']}**")
    e.add_field(name='Ranked points', value=f"**{new['rp']:,} RP**")
    e.add_field(name='RP since last check', value=f"**{new['rp']-old['rp']:+,} RP**")
    e.set_footer(text='SIEGE GREMLIN  •  Data provided by Stats.cc')
    return e


async def send_pending_rank_alerts():
    async with alert_lock:
        rows = await asyncio.to_thread(alerts.pending, DB)
        for row in rows:
            try:
                channel = bot.get_channel(int(row['channel_id'])) or await bot.fetch_channel(int(row['channel_id']))
                if str(channel.guild.id) != row['guild_id']:
                    continue
                await channel.send(embed=rank_alert_embed(json.loads(row['payload'])), allowed_mentions=discord.AllowedMentions.none())
                await asyncio.to_thread(alerts.delivered, DB, row['id'])
            except Exception as e:
                # Retain queued alerts for retry; one unavailable channel does not block others.
                print(f"Rank alert delivery pending: {type(e).__name__}", flush=True)


@tasks.loop(minutes=15)
async def rank_alert_poll():
    try:
        await send_pending_rank_alerts()
        rows = await asyncio.to_thread(alerts.subscriptions, DB)
        if not rows:
            return
        config = read_json('game_config.json')
        season = config['constants']['slugs']['current_season']
        groups = {}
        for row in rows:
            groups.setdefault(row['profile_id'], []).append(row)
        for pid, subscriptions in groups.items():
            try:
                p = await fetch('/profiles/'+quote(pid, safe=''))
                async with alert_lock:
                    for row in subscriptions:
                        await asyncio.to_thread(alerts.observe, DB, row['id'], p, config, season)
            except LookupErrorMessage as e:
                print(f'Rank alert check skipped: {e}', flush=True)
                if time.monotonic() < blocked_until or (quota_remaining is not None and quota_remaining <= 2 and time.time() < quota_reset):
                    break
            except Exception as e:
                print(f'Rank alert check failed: {type(e).__name__}', flush=True)
        await send_pending_rank_alerts()
    except Exception as e:
        print(f'Rank alert poll failed: {type(e).__name__}', flush=True)


@rank_alert_poll.before_loop
async def before_rank_alert_poll():
    await bot.wait_until_ready()


bot.tree.add_command(rankalerts)

if __name__=='__main__':
    if not TOKEN or not KEY: raise SystemExit('Missing DISCORD_BOT_TOKEN or STATS_API_KEY in .env')
    bot.run(TOKEN)
