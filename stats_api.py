"""Shared Stats.cc cache and quota-aware batched profile requests."""
import asyncio
import time
from collections import OrderedDict
from urllib.parse import quote, urlencode


def normalize_username(username: str) -> str:
    """Undo smart punctuation in user-entered Ubisoft names."""
    return username.strip().replace("\u2026", "...")


class LookupErrorMessage(Exception):
    pass


class StatsAPI:
    def __init__(self, base, key, request, request_error, ttl=900, interval=1.2, reserve=20, budget=None):
        self.base = base
        self.key = key
        self.request = request
        self.request_error = request_error
        self.ttl = ttl
        self.interval = interval
        self.reserve = reserve
        self.budget = budget
        self.lock = asyncio.Lock()
        self.cache = OrderedDict()
        self.aliases = OrderedDict()
        self.blocked_until = 0.0
        self.last_request = 0.0
        self.quota_remaining = None
        self.quota_reset = 0.0

    @staticmethod
    def id_path(pid):
        return '/profiles/' + quote(str(pid), safe='')

    @staticmethod
    def name_path(platform, username):
        return '/profiles/' + platform + '/' + quote(normalize_username(username).casefold(), safe='')

    def _get(self, path):
        key = self.aliases.get(path, path)
        entry = self.cache.get(key)
        if entry is None:
            return None
        stamp, data = entry
        if time.monotonic() - stamp >= self.ttl:
            self.cache.pop(key, None)
            return None
        self.cache.move_to_end(key)
        return data

    def _put(self, path, data):
        self.cache[path] = (time.monotonic(), data)
        self.cache.move_to_end(path)
        while len(self.cache) > 256:
            self.cache.popitem(last=False)

    def _remember_profile(self, data):
        if not isinstance(data, dict) or not data.get('id'):
            raise LookupErrorMessage('Unexpected profile response.')
        path = self.id_path(data['id'])
        # Replace old username aliases if the profile has been renamed.
        for alias, target in list(self.aliases.items()):
            if target == path:
                del self.aliases[alias]
        platform, username = data.get('platform'), data.get('username')
        if platform in ('pc', 'xbox', 'playstation') and isinstance(username, str) and username:
            self.aliases[self.name_path(platform, username)] = path
        while len(self.aliases) > 256:
            self.aliases.popitem(last=False)
        self._put(path, data)

    def _check_budget(self, background, quota_exempt=False):
        now = time.monotonic()
        if now < self.blocked_until:
            raise LookupErrorMessage(f'API cooldown: {int(self.blocked_until-now)+1} seconds remaining.')
        if not quota_exempt and self.quota_remaining is not None and time.time() < self.quota_reset:
            threshold = self.reserve if background else 2
            if self.quota_remaining <= threshold:
                raise LookupErrorMessage('API quota reserved for manual commands.' if background
                                         else 'API quota nearly exhausted; try again after reset.')

    async def _request(self, method, path, payload=None, background=False):
        # Caller owns lock, so GET and POST share cooldown, rate pacing and quota.
        self._check_budget(background, quota_exempt=(method == 'GET' and path == '/config'))
        await asyncio.sleep(max(0, self.interval - (time.monotonic() - self.last_request)))
        if self.budget is not None and not (method == 'GET' and path == '/config'):
            if not await asyncio.to_thread(self.budget.consume, background):
                raise LookupErrorMessage('Local API budget reserved for manual commands.' if background else 'Local API budget exhausted until UTC reset.')
        self.last_request = time.monotonic()
        kwargs = dict(headers={'x-api-key': self.key, 'Accept': 'application/json',
                               'User-Agent': 'SiegePerformanceAnalyst/0.7'}, timeout=30)
        if payload is not None:
            kwargs['json'] = payload
        try:
            response = await asyncio.to_thread(self.request, method, self.base+path, **kwargs)
        except self.request_error:
            raise LookupErrorMessage('Could not reach Stats.cc. Try again later.') from None
        try:
            remaining = int(response.headers['x-quota-remaining'])
            reset = float(response.headers['x-quota-reset'])
            self.quota_remaining, self.quota_reset = remaining, reset
            if self.budget is not None and not (method == 'GET' and path == '/config'):
                limit = int(response.headers['x-quota-limit'])
                await asyncio.to_thread(self.budget.reconcile, limit, remaining)
        except (KeyError, ValueError, TypeError):
            pass
        if response.status_code == 429:
            retry = str(response.headers.get('Retry-After', ''))
            self.blocked_until = time.monotonic()+max(60, int(retry) if retry.isdigit() else 900)
            raise LookupErrorMessage('Stats.cc rate limit reached. Try again after the cooldown.')
        if response.status_code == 403:
            raise LookupErrorMessage('API access denied. Check test profiles and approved scopes.')
        if response.status_code == 404:
            raise LookupErrorMessage('Profile or match history not found. Check username and platform.')
        if response.status_code != 200:
            raise LookupErrorMessage(f'Stats.cc returned HTTP {response.status_code}.')
        try:
            return response.json()
        except ValueError:
            raise LookupErrorMessage('Stats.cc returned an invalid response.') from None

    async def config(self):
        """Config requests are quota-exempt but still use shared rate pacing."""
        async with self.lock:
            return await self._request('GET', '/config')

    async def invalidate(self):
        """Discard stale profile and match snapshots after a season transition."""
        async with self.lock:
            self.cache.clear()
            self.aliases.clear()

    async def fetch(self, path, background=False):
        async with self.lock:
            cached = self._get(path)
            if cached is not None:
                return cached
            data = await self._request('GET', path, background=background)
            parts = path.split('/')
            is_id = len(parts) == 3 and parts[1] == 'profiles' and '?' not in path
            is_name = len(parts) == 4 and parts[1] == 'profiles' and parts[2] in ('pc','xbox','playstation')
            if is_id or is_name:
                if not isinstance(data, dict) or not data.get('id'):
                    raise LookupErrorMessage('Unexpected profile response.')
                if is_id and self.id_path(data['id']) != path:
                    raise LookupErrorMessage('Profile ID mismatch.')
                if is_name and data.get('platform') != parts[2]:
                    raise LookupErrorMessage('Profile platform mismatch.')
                self._remember_profile(data)
            else:
                self._put(path, data)
            return data

    async def profiles(self, profile_ids, background=False):
        """Return (profiles keyed by requested ID, issues). Up to 10 IDs per POST.

        Missing/hidden profiles stay absent. Earlier successful chunks are retained
        if a later request fails. No per-ID fallback (would burn quota).
        """
        ids = list(dict.fromkeys(str(pid) for pid in profile_ids if pid))
        found, issues = {}, []
        # Group only cache misses, not total IDs. Re-check each batch under lock.
        async with self.lock:
            for pid in ids:
                p = self._get(self.id_path(pid))
                if p is not None:
                    found[pid] = p
        missing = [pid for pid in ids if pid not in found]
        for i in range(0, len(missing), 10):
            async with self.lock:
                chunk = []
                for pid in missing[i:i+10]:
                    p = self._get(self.id_path(pid))
                    if p is None:
                        chunk.append(pid)
                    else:
                        found[pid] = p
                if not chunk:
                    continue
                try:
                    data = await self._request('POST', '/profiles/batch',
                                               {'profile_ids': chunk}, background=background)
                    if not isinstance(data, list):
                        raise LookupErrorMessage('Unexpected batch profile response.')
                    valid = {}
                    for p in data:
                        if isinstance(p, dict) and str(p.get('id')) in chunk:
                            valid[str(p['id'])] = p
                    for pid, p in valid.items():
                        self._remember_profile(p)
                        found[pid] = p
                    if len(valid) < len(chunk):
                        issues.append(f'{len(chunk)-len(valid)} profile(s) were unavailable.')
                except LookupErrorMessage as e:
                    issues.append(str(e))
                    break
        return found, issues


def match_history_path(profile_id, season, playlist, limit=20, before=None):
    params = dict(season=season, playlist=playlist, limit=limit)
    if before:
        params['before'] = before
    return '/profiles/' + quote(str(profile_id), safe='') + '/matches?' + urlencode(params)


def next_poll_group(profile_ids, offset):
    """One batch per polling cycle, rotating across at most 20 monitored IDs."""
    ids = sorted(set(profile_ids))
    if not ids:
        return [], 0
    if offset >= len(ids):
        offset = 0
    group = ids[offset:offset+10]
    return group, (offset + len(group)) % len(ids)
