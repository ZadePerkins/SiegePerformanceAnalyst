"""Hourly ranked history discovery using the existing profile batch and quota.
No lobby profile collection, accusations, or automatic reports in this release.
"""
import asyncio
from contextlib import closing
from datetime import datetime, timedelta, timezone
import sqlite3
from urllib.parse import quote, urlencode

MODES = {'ranked': 'ranked-bomb', 'ranked-solo': 'ranked-solo-bomb'}
RECHECK = timedelta(hours=6)
OVERLAP = timedelta(hours=48)
PAGE_SIZE = 20
MAX_PAGES = 10


def utc(value):
    d = datetime.fromisoformat(value.replace('Z', '+00:00'))
    if d.tzinfo is None:
        raise ValueError('Timestamp must include timezone')
    return d.astimezone(timezone.utc)


def match_count(profile, season, playlist):
    seasons = profile.get('season_mode_records')
    if not isinstance(seasons, dict):
        return None
    modes = seasons.get(season)
    if not isinstance(modes, dict):
        return None
    record = modes.get(MODES[playlist])
    if not isinstance(record, dict):
        return None
    count = record.get('matches')
    return count if type(count) is int and count >= 0 else None


class Monitor:
    def __init__(self, db, fetch, store, clock=None):
        self.db, self.fetch, self.store = db, fetch, store
        self.clock = clock or (lambda: datetime.now(timezone.utc))

    def connect(self):
        c = sqlite3.connect(self.db, timeout=15)
        c.execute('''CREATE TABLE IF NOT EXISTS monitor_state (
            profile_id TEXT, season TEXT, playlist TEXT, enrolled TEXT NOT NULL,
            checked TEXT NOT NULL, match_count INTEGER,
            PRIMARY KEY(profile_id, season, playlist))''')
        c.execute('''CREATE TABLE IF NOT EXISTS monitor_events (
            match_id TEXT PRIMARY KEY, playlist TEXT NOT NULL, ended_at TEXT NOT NULL)''')
        return c

    def state(self, pid, season, playlist, count, now):
        with closing(self.connect()) as c, c:
            key = (pid, season, playlist)
            row = c.execute('SELECT enrolled,checked,match_count FROM monitor_state WHERE profile_id=? AND season=? AND playlist=?', key).fetchone()
            if row is None:
                # First observation starts monitoring, not a historical backfill.
                c.execute('INSERT INTO monitor_state VALUES (?,?,?,?,?,?)', (*key, now.isoformat(), now.isoformat(), count))
            return row

    def commit(self, pid, season, playlist, count, now, matches):
        with closing(self.connect()) as c, c:
            added = 0
            for m in matches:
                added += c.execute('INSERT OR IGNORE INTO monitor_events VALUES (?,?,?)', (str(m['id']), playlist, m['ended_at'])).rowcount
            c.execute('UPDATE monitor_state SET checked=?,match_count=? WHERE profile_id=? AND season=? AND playlist=?', (now.isoformat(), count, pid, season, playlist))
            return added

    async def scan(self, pid, season, playlist, cutoff):
        before = None
        seen = set()
        found = {}
        previous = None
        for _ in range(MAX_PAGES):
            params = dict(season=season, playlist=playlist, limit=PAGE_SIZE)
            if before:
                params['before'] = before
            path = '/profiles/'+quote(pid,safe='')+'/matches?'+urlencode(params)
            data = await self.fetch(path, background=True)
            if not isinstance(data, list) or len(data) > PAGE_SIZE:
                raise ValueError('Unexpected match history response')
            if not data:
                return list(found.values())
            for m in data:
                if not isinstance(m, dict) or not m.get('id') or m.get('playlist') != playlist:
                    raise ValueError('Unexpected match record')
                end = utc(m['ended_at'])
                if previous is not None and end > previous:
                    raise ValueError('Match history not newest first')
                previous = end
                summary = m.get('player_summary') or {}
                if summary.get('profile_id') and str(summary['profile_id']) != pid:
                    raise ValueError('Match profile mismatch')
                if end >= cutoff and summary.get('outcome') in ('win','loss'):
                    found[str(m['id'])] = m
            if previous < cutoff or len(data) < PAGE_SIZE:
                return list(found.values())
            before = str(data[-1]['id'])
            if before in seen:
                raise ValueError('Pagination did not advance')
            seen.add(before)
        raise ValueError('Match pagination safety limit reached; checkpoint unchanged')

    async def observe(self, profile, season, playlist):
        pid = str(profile['id'])
        now = self.clock()
        count = match_count(profile, season, playlist)
        state = await asyncio.to_thread(self.state, pid, season, playlist, count, now)
        if state is None:
            return 0
        enrolled, checked, old_count = state
        # Missing counts are unknown, not zero. Reconcile periodically even if
        # counts do not change, to recover delayed match history publication.
        changed = count is not None and count != old_count
        recent = True
        if profile.get('last_played_at'):
            try:
                recent = now - utc(profile['last_played_at']) <= OVERLAP
            except (TypeError, ValueError, AttributeError):
                pass
        if not changed and (not recent or not (count or old_count) or now - utc(checked) < RECHECK):
            return 0
        cutoff = max(utc(enrolled), utc(checked) - OVERLAP)
        matches = await self.scan(pid, season, playlist, cutoff)
        # Existing per-player storage is idempotent. Global match event and
        # checkpoint commit together only after the complete scan succeeds.
        if matches:
            await asyncio.to_thread(self.store, pid, matches)
        return await asyncio.to_thread(self.commit, pid, season, playlist, count if count is not None else old_count, now, matches)
