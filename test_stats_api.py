"""Offline API tests. No Discord, Stats.cc or other network activity."""
import time
import unittest
from stats_api import StatsAPI, LookupErrorMessage, next_poll_group


class Response:
    def __init__(self, data=None, status=200, headers=None):
        self.data = data
        self.status_code = status
        self.headers = headers or {}

    def json(self):
        return self.data


class APIClientTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.calls = []
        self.replies = []
        self.api = StatsAPI('https://example.invalid/siege/v2', 'test', self.request, OSError, interval=0)

    def request(self, method, url, **kw):
        self.calls.append((method, url, kw))
        if self.replies:
            return self.replies.pop(0)
        if method == 'POST':
            return Response([self.profile(pid) for pid in kw['json']['profile_ids']])
        return Response(self.profile('1'))

    def profile(self, pid, username=None):
        return {'id': str(pid), 'platform': 'pc', 'username': username or f'Player{pid}'}

    async def test_ten_profiles_one_post(self):
        ids = [str(i) for i in range(10)]
        rows, issues = await self.api.profiles(ids + ids)
        self.assertEqual(set(rows), set(ids))
        self.assertEqual(issues, [])
        self.assertEqual(len(self.calls), 1)
        method, url, kw = self.calls[0]
        self.assertEqual(method, 'POST')
        self.assertEqual(url, 'https://example.invalid/siege/v2/profiles/batch')
        self.assertEqual(kw['json'], {'profile_ids': ids})

    async def test_chunking_and_cache(self):
        ids = [str(i) for i in range(23)]
        rows, issues = await self.api.profiles(ids)
        self.assertEqual(len(rows), 23)
        self.assertEqual([len(c[2]['json']['profile_ids']) for c in self.calls], [10,10,3])
        self.assertEqual(await self.api.profiles(ids), (rows, []))
        self.assertEqual(len(self.calls), 3)

    async def test_alias_and_id_shared(self):
        first = await self.api.fetch('/profiles/pc/player1')
        self.assertEqual(first, await self.api.fetch('/profiles/1'))
        self.assertEqual(({'1': first}, []), await self.api.profiles(['1']))
        self.assertEqual(len(self.calls), 1)
        await self.api.profiles(['2'])
        self.assertEqual(await self.api.fetch('/profiles/pc/player2'), self.profile('2'))
        self.assertEqual(len(self.calls), 2)

    async def test_expiry_and_rename(self):
        await self.api.profiles(['1'])
        self.api.cache['/profiles/1'] = (time.monotonic()-901, self.profile('1'))
        self.replies.append(Response([self.profile('1','NewName')]))
        await self.api.profiles(['1'])
        self.assertNotIn('/profiles/pc/player1', self.api.aliases)
        self.assertEqual(await self.api.fetch('/profiles/pc/newname'), self.profile('1','NewName'))
        self.assertEqual(len(self.calls), 2)

    async def test_missing_and_unrequested_profiles(self):
        self.replies.append(Response([self.profile('1'), self.profile('999')]))
        rows, issues = await self.api.profiles(['1','2'])
        self.assertEqual(set(rows), {'1'})
        self.assertEqual(len(issues), 1)
        self.assertNotIn('/profiles/999', self.api.cache)

    async def test_shared_cooldown(self):
        self.replies.append(Response(status=429, headers={'Retry-After':'300'}))
        rows, issues = await self.api.profiles(['1'])
        self.assertEqual(rows, {})
        self.assertIn('cooldown', issues[0])
        with self.assertRaises(LookupErrorMessage):
            await self.api.fetch('/profiles/1')
        self.assertEqual(len(self.calls), 1)

    async def test_background_quota_reserve(self):
        self.api.quota_remaining = 20
        self.api.quota_reset = time.time()+3600
        rows, issues = await self.api.profiles(['1'], background=True)
        self.assertEqual(rows, {})
        self.assertIn('reserved', issues[0])
        self.assertEqual(len(self.calls), 0)
        await self.api.profiles(['1'])
        self.assertEqual(len(self.calls), 1)
        # Cached data can still be used without spending quota.
        rows, issues = await self.api.profiles(['1'], background=True)
        self.assertIn('1', rows)
        self.assertEqual(issues, [])

    async def test_partial_success_and_error(self):
        self.replies.extend([Response([self.profile(str(i)) for i in range(10)]),
                             Response(status=403)])
        rows, issues = await self.api.profiles([str(i) for i in range(15)])
        self.assertEqual(len(rows), 10)
        self.assertIn('denied', issues[0])
        self.assertEqual(len(self.calls), 2)

    async def test_quota_headers_shared(self):
        self.replies.append(Response([self.profile('1')], headers={
            'x-quota-remaining':'2', 'x-quota-reset':str(int(time.time()+3600))}))
        await self.api.profiles(['1'])
        with self.assertRaises(LookupErrorMessage):
            await self.api.fetch('/profiles/2')
        self.assertEqual(len(self.calls), 1)

    def test_poll_rotation(self):
        ids = [str(i) for i in range(20)]
        group, offset = next_poll_group(ids, 0)
        group2, offset = next_poll_group(ids, offset)
        self.assertEqual(len(group), 10)
        self.assertEqual(set(group+group2), set(ids))
        self.assertEqual(offset, 0)
        self.assertEqual(next_poll_group(['1'], 10), (['1'], 0))


if __name__ == '__main__':
    unittest.main(verbosity=2)
