"""Persistent conservative request budget for the Stats.cc Free plan (UTC)."""
from contextlib import closing
from datetime import datetime, timezone
import sqlite3


class Budget:
    def __init__(self, path, daily=250, monthly=5000, daily_reserve=20,
                 monthly_reserve=500, clock=None):
        self.path = path
        self.daily, self.monthly = daily, monthly
        self.daily_reserve, self.monthly_reserve = daily_reserve, monthly_reserve
        self.clock = clock or (lambda: datetime.now(timezone.utc))

    def _windows(self):
        now = self.clock().astimezone(timezone.utc)
        return [('day:'+now.strftime('%Y-%m-%d'), self.daily, self.daily_reserve),
                ('month:'+now.strftime('%Y-%m'), self.monthly, self.monthly_reserve)]

    def _connect(self):
        c = sqlite3.connect(self.path, timeout=5)
        c.execute('CREATE TABLE IF NOT EXISTS budget (window TEXT PRIMARY KEY, used INTEGER NOT NULL)')
        return c

    @staticmethod
    def _used(c, key):
        row = c.execute('SELECT used FROM budget WHERE window=?', (key,)).fetchone()
        return row[0] if row else 0

    def consume(self, background=False):
        """Reserve one request before sending; return False if over budget."""
        windows = self._windows()
        with closing(self._connect()) as c, c:
            c.execute('BEGIN IMMEDIATE')
            for key, limit, reserve in windows:
                if self._used(c, key) >= limit - (reserve if background else 0):
                    return False
            for key, _, _ in windows:
                c.execute('INSERT INTO budget VALUES (?, 1) ON CONFLICT(window) DO UPDATE SET used=used+1', (key,))
            return True

    def reconcile(self, limit, remaining):
        """Headers describe only the nearest exhausted window; never lower estimates."""
        with closing(self._connect()) as c, c:
            for key, cap, _ in self._windows():
                if limit == cap and 0 <= remaining <= cap:
                    c.execute('INSERT INTO budget VALUES (?, ?) ON CONFLICT(window) DO UPDATE SET used=max(used, excluded.used)', (key, cap-remaining))

    def snapshot(self):
        with closing(self._connect()) as c:
            return [(key, self._used(c, key), limit, reserve) for key, limit, reserve in self._windows()]
