import unittest
from stats_api import normalize_username, StatsAPI

class UsernameTests(unittest.TestCase):
    def test_ellipsis(self):
        self.assertEqual(normalize_username('pri\u2026.'), 'pri....')
    def test_plain_dots(self):
        self.assertEqual(normalize_username('pri....'), 'pri....')
    def test_whitespace(self):
        self.assertEqual(normalize_username('  pri\u2026.  '), 'pri....')
    def test_other_characters(self):
        self.assertEqual(normalize_username('Player-name_1'), 'Player-name_1')
    def test_same_cache_path(self):
        self.assertEqual(StatsAPI.name_path('pc', 'PRI\u2026.'), StatsAPI.name_path('pc', 'pri....'))
    def test_console_path(self):
        self.assertEqual(StatsAPI.name_path('xbox', 'Player\u2026'), '/profiles/xbox/player...')

if __name__ == '__main__':
    unittest.main()
