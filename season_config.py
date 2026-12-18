"""Validated reference-data snapshots with a persistent, Git-ignored SQLite cache."""
import json
import sqlite3
from contextlib import closing
from datetime import datetime
from pathlib import Path


def season_info(config):
    """Return season slug and canonical start timestamp; validate the active season."""
    try:
        slug = config['constants']['slugs']['current_season']
        if not isinstance(slug, str) or not slug:
            raise ValueError
        active = config['seasons'][slug]
        start = active['started_at']
        if not isinstance(start, str):
            raise ValueError
        dt = datetime.fromisoformat(start.replace('Z', '+00:00'))
        if dt.tzinfo is None:
            raise ValueError
        rank_slugs = active['ranks']
        ranks = config['ranks']
        maps = config['maps']
        if not isinstance(ranks, dict) or not isinstance(maps, dict) or not maps:
            raise ValueError
        if not isinstance(rank_slugs, list) or not rank_slugs:
            raise ValueError
        if not all(isinstance(r, str) and isinstance(ranks.get(r), dict)
                   and isinstance(ranks[r].get('display'), str)
                   and isinstance(ranks[r].get('tier'), str) for r in rank_slugs):
            raise ValueError
        if len(set(rank_slugs)) != len(rank_slugs):
            raise ValueError
    except (KeyError, TypeError, ValueError, AttributeError, OverflowError):
        raise ValueError('Invalid game config: missing active season, start date, maps or ranks.') from None
    return slug, start


def start_date(config):
    return datetime.fromisoformat(season_info(config)[1].replace('Z', '+00:00'))


class ConfigStore:
    def __init__(self, bundled_path, cache_path):
        self.bundled_path = Path(bundled_path)
        self.cache_path = Path(cache_path)
        self.warning = None
        self.source = 'bundled config'
        self.current = None
        try:
            data = json.loads(self.bundled_path.read_text(encoding='utf-8'))
            season_info(data)
            self.current = data
        except (OSError, ValueError):
            self.warning = 'Bundled game configuration unavailable or invalid.'
        if self.cache_path.exists():
            try:
                with closing(sqlite3.connect(self.cache_path, timeout=10)) as c:
                    row = c.execute('SELECT data FROM reference_config WHERE id=1').fetchone()
                if row:
                    data = json.loads(row[0])
                    season_info(data)
                    if self.current is None or start_date(data) >= start_date(self.current):
                        self.current, self.source = data, 'saved cache'
            except (OSError, ValueError, sqlite3.Error):
                self.warning = 'Saved game configuration unavailable or invalid; trying fallback.'
        if self.current is None:
            raise ValueError('No valid bundled or cached game configuration.')

    def get(self):
        """Treat snapshot as read-only; new updates replace rather than mutate it."""
        return self.current

    def install(self, candidate):
        """Validate before replacing. Returns (old season, new season, persisted)."""
        new_season, _ = season_info(candidate)
        old_season, _ = season_info(self.current)
        if start_date(candidate) < start_date(self.current):
            raise ValueError('Ignoring older game configuration.')
        if new_season != old_season and start_date(candidate) == start_date(self.current):
            raise ValueError('Ignoring conflicting season with the same start date.')
        persisted = True
        try:
            with closing(sqlite3.connect(self.cache_path, timeout=10)) as c, c:
                c.execute('CREATE TABLE IF NOT EXISTS reference_config (id INTEGER PRIMARY KEY CHECK(id=1), data TEXT NOT NULL)')
                c.execute('INSERT INTO reference_config VALUES (1,?) ON CONFLICT(id) DO UPDATE SET data=excluded.data',
                          (json.dumps(candidate),))
        except (OSError, sqlite3.Error):
            # The validated in-memory config is still useful if disk is unwritable.
            persisted = False
        self.current = candidate
        self.source = 'Stats.cc'
        return old_season, new_season, persisted
