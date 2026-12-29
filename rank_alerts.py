"""Persistent rank alert subscriptions and delivery queue (no network dependencies)."""
import json
import sqlite3
from contextlib import contextmanager, closing

LIMIT = 20
MODES = {'solo': 'ranked_solo_season_records', 'flex': 'ranked_season_records'}
MODE_LABELS = {'solo': 'Solo / Duo', 'flex': 'Flex'}
PLATFORM_LABELS = {'pc': 'PC', 'xbox': 'Xbox', 'playstation': 'PlayStation'}


def snapshot(profile, config, season, mode):
    """Use actual API rank slug, not RP rounding. Unknown ranks are ignored."""
    rank = (profile.get(MODES[mode]) or {}).get(season) or {}
    slug = rank.get('rank')
    ranks = config.get('seasons', {}).get(season, {}).get('ranks', [])
    info = config.get('ranks', {}).get(slug)
    if not info or slug not in ranks:
        return None
    rp = rank.get('rank_points')
    if type(rp) is not int or rp < 0:
        return None
    return {'slug': slug, 'name': info.get('display', slug), 'rp': rp,
            'order': ranks.index(slug), 'unranked': info.get('tier') == 'unranked'}


@contextmanager
def database(path):
    with closing(sqlite3.connect(path, timeout=15)) as c, c:
        c.row_factory = sqlite3.Row
        c.execute('PRAGMA foreign_keys=ON')
        c.execute('''CREATE TABLE IF NOT EXISTS rank_alert_channels (
            guild_id TEXT PRIMARY KEY, channel_id TEXT NOT NULL)''')
        c.execute('''CREATE TABLE IF NOT EXISTS rank_alert_subscriptions (
            id INTEGER PRIMARY KEY AUTOINCREMENT, guild_id TEXT NOT NULL,
            profile_id TEXT NOT NULL, username TEXT NOT NULL, platform TEXT NOT NULL,
            playlist TEXT NOT NULL, owner_id TEXT NOT NULL, season TEXT NOT NULL,
            baseline TEXT, UNIQUE(guild_id, profile_id, playlist))''')
        c.execute('''CREATE TABLE IF NOT EXISTS rank_alert_pending (
            id INTEGER PRIMARY KEY AUTOINCREMENT, subscription_id INTEGER NOT NULL,
            payload TEXT NOT NULL,
            FOREIGN KEY(subscription_id) REFERENCES rank_alert_subscriptions(id) ON DELETE CASCADE)''')
        yield c


def set_channel(db, guild, channel):
    with database(db) as c:
        c.execute('INSERT INTO rank_alert_channels VALUES (?,?) ON CONFLICT(guild_id) DO UPDATE SET channel_id=excluded.channel_id',
                  (str(guild), str(channel)))


def get_channel(db, guild):
    with database(db) as c:
        row = c.execute('SELECT channel_id FROM rank_alert_channels WHERE guild_id=?', (str(guild),)).fetchone()
        return row[0] if row else None


def upgrade_existing(db):
    """Add a silent baseline for missing modes; preserve all existing rows and queue IDs."""
    with database(db) as c:
        c.execute('BEGIN IMMEDIATE')
        return c.execute("""INSERT OR IGNORE INTO rank_alert_subscriptions
            (guild_id, profile_id, username, platform, playlist, owner_id, season, baseline)
            SELECT guild_id, profile_id, username, platform,
                CASE playlist WHEN 'solo' THEN 'flex' ELSE 'solo' END,
                owner_id, season, NULL
            FROM rank_alert_subscriptions WHERE playlist IN ('solo', 'flex')""").rowcount


def subscribe(db, guild, profile, owner, season, config):
    """Subscribe an account to both modes in one transaction."""
    with database(db) as c:
        c.execute('BEGIN IMMEDIATE')
        guild, pid = str(guild), str(profile['id'])
        if not c.execute('SELECT 1 FROM rank_alert_channels WHERE guild_id=?', (guild,)).fetchone():
            raise ValueError('A server manager must set /rankalerts channel first.')
        existing = c.execute('SELECT playlist, owner_id FROM rank_alert_subscriptions WHERE guild_id=? AND profile_id=?',
                             (guild, pid)).fetchall()
        if not existing and c.execute('SELECT COUNT(DISTINCT profile_id) FROM rank_alert_subscriptions WHERE guild_id=?', (guild,)).fetchone()[0] >= LIMIT:
            raise ValueError(f'This server is limited to {LIMIT} monitored profiles.')
        if not c.execute('SELECT 1 FROM rank_alert_subscriptions WHERE profile_id=?', (pid,)).fetchone():
            if c.execute('SELECT COUNT(DISTINCT profile_id) FROM rank_alert_subscriptions').fetchone()[0] >= LIMIT:
                raise ValueError('The bot has reached its monitored profile limit.')
        owner = existing[0]['owner_id'] if existing else str(owner)
        added = 0
        for mode in MODES:
            baseline = snapshot(profile, config, season, mode)
            added += c.execute("""INSERT OR IGNORE INTO rank_alert_subscriptions
                (guild_id, profile_id, username, platform, playlist, owner_id, season, baseline)
                VALUES (?,?,?,?,?,?,?,?)""",
                (guild, pid, profile['username'], profile['platform'], mode, owner,
                 season, json.dumps(baseline) if baseline is not None else None)).rowcount
        return bool(added)


def subscriptions(db, guild=None):
    with database(db) as c:
        sql = 'SELECT * FROM rank_alert_subscriptions'
        rows = c.execute(sql + (' WHERE guild_id=?' if guild is not None else '') + ' ORDER BY id',
                         (str(guild),) if guild is not None else ()).fetchall()
        return [dict(r) for r in rows]


def unsubscribe(db, guild, username, platform, owner, manager=False):
    with database(db) as c:
        c.execute('BEGIN IMMEDIATE')
        rows = c.execute("""SELECT id, owner_id, profile_id FROM rank_alert_subscriptions
            WHERE guild_id=? AND username=? COLLATE NOCASE AND platform=?""",
            (str(guild), username.strip(), platform)).fetchall()
        if not rows:
            return False
        ids = {row['profile_id'] for row in rows}
        if len(ids) != 1:
            raise ValueError('Multiple profiles match that name; cannot safely remove.')
        pid = ids.pop()
        rows = c.execute('SELECT id, owner_id FROM rank_alert_subscriptions WHERE guild_id=? AND profile_id=?',
                         (str(guild), pid)).fetchall()
        if not manager and any(row['owner_id'] != str(owner) for row in rows):
            raise ValueError('Only the subscriber or a server manager can remove these alerts. If modes have different subscribers, ask a server manager.')
        c.execute('DELETE FROM rank_alert_subscriptions WHERE guild_id=? AND profile_id=?', (str(guild), pid))
        return True


def observe(db, subscription_id, profile, config, season):
    """Atomically update the observed baseline and queue each detected promotion."""
    with database(db) as c:
        c.execute('BEGIN IMMEDIATE')
        row = c.execute('SELECT * FROM rank_alert_subscriptions WHERE id=?', (subscription_id,)).fetchone()
        if not row or str(profile.get('id')) != row['profile_id'] or profile.get('platform') != row['platform']:
            return False
        current = snapshot(profile, config, season, row['playlist'])
        # Never replace valid rank with an unavailable/malformed snapshot.
        if current is None:
            if season != row['season']:
                c.execute('UPDATE rank_alert_subscriptions SET season=?, baseline=NULL WHERE id=?', (season, subscription_id))
            return False
        old = json.loads(row['baseline']) if row['baseline'] and season == row['season'] else None
        # First observation, initial rank placement, and season transition are silent.
        # Compare old slug in the current config, not its old stored ordinal.
        # A changed rank definition/order alone is not a promotion.
        ranks = config.get('seasons', {}).get(season, {}).get('ranks', [])
        promoted = bool(old and not old['unranked'] and not current['unranked']
                        and old.get('slug') in ranks and old['slug'] != current['slug']
                        and current['order'] > ranks.index(old['slug']) and current['rp'] > old['rp'])
        name = profile.get('username') or row['username']
        if promoted:
            payload = dict(username=name, platform=row['platform'], playlist=row['playlist'], season=season,
                           previous=old, current=current)
            c.execute('INSERT INTO rank_alert_pending (subscription_id,payload) VALUES (?,?)',
                      (subscription_id, json.dumps(payload)))
        c.execute('UPDATE rank_alert_subscriptions SET username=?, season=?, baseline=? WHERE id=?',
                  (name, season, json.dumps(current), subscription_id))
        return promoted


def pending(db):
    with database(db) as c:
        return [dict(r) for r in c.execute('''SELECT p.id, p.payload, s.guild_id, ch.channel_id
            FROM rank_alert_pending p JOIN rank_alert_subscriptions s ON s.id=p.subscription_id
            JOIN rank_alert_channels ch ON ch.guild_id=s.guild_id ORDER BY p.id''')]


def delivered(db, event_id):
    with database(db) as c:
        c.execute('DELETE FROM rank_alert_pending WHERE id=?', (event_id,))
