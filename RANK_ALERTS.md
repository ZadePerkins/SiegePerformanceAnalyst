# Siege Gremlin v0.3 — Rank alerts

Update for the v0.2 bot (PC / Xbox / PlayStation support).
Copy discord_bot.py, rank_alerts.py and test_rank_alerts.py into the existing project.
Keep your current .env, matches.db, game_config.json and other files.
No new packages required. Run python test_rank_alerts.py from the project before deploying.
The test uses a temporary database and makes no API or Discord calls.

## Use
1. A member with Manage Server permission runs /rankalerts channel and picks a text channel.
   Give the bot View Channel, Send Messages and Embed Links permissions there.
2. /rankalerts subscribe username:Example platform:PC playlist:Solo / Duo
   Platform and playlist default to PC and Solo; subscribe again for Flex if desired.
3. /rankalerts list shows the server's current subscriptions.
4. /rankalerts unsubscribe username:Example platform:PC playlist:Solo / Duo
   The original subscriber or a server manager can remove it.

The bot observes profiles every 15 minutes while running, using its existing API cache,
rate limit cooldown and quota safeguards. A profile is checked once per cycle even
when several servers or both playlists monitor it. A subscription starts with a silent
baseline. Promotions are detected by division changes, including within one tier.
Ordinary RP gains and demotions do not post. Re-promotions after a demotion do post.
No alert for first placement or first observation in a new season. Maintain the
game_config.json current season and rank definitions as you already do for /stats.
Keep the current config when installing this update. No API calls if nobody subscribes.
Limits: 20 subscriptions per server, 20 distinct monitored profiles across the bot.
15-minute checks may miss brief promotions between samples and data can be delayed
by Stats.cc, API quota or caching. RP gained is since the last observed snapshot,
not necessarily the amount from a single match.
Undelivered messages are saved to SQLite and retried. A crash after Discord accepts
a message but before the database records delivery can cause a rare duplicate.
