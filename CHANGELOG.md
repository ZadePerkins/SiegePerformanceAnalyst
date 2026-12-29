# Siege Gremlin changelog

## v0.7.2 — Rank alert simplification

Subscribe/unsubscribe by account and platform, covering both ranked playlists. Startup adds missing playlist rows silently, preserving existing baselines and queued promotions. Limits count distinct profiles, and the list groups ranks by profile. If legacy playlist owners differ, a server manager must remove the combined subscription. No schema changes or additional scheduled API calls.

## v0.7.1 — Maintenance

Organised tests, extracted match storage, shared match history URL construction, and updated documentation and ignored runtime files. No changes to commands, polling cadence, database schema or deployment entry point.

Historical release notes below are preserved for reference; their installation instructions and old polling intervals are superseded by README.md.

# Siege Gremlin v0.7 — Hourly match discovery

Apply over v0.6.1. Includes only changed files and new tests. Existing hourly rank alert task, username normalization, budget storage and daily season refresh remain in place. No new dependencies.

- Reuses the existing rank-alert subscription roster and batched profile requests (up to ten IDs per cycle; larger rosters retain existing rotation).
- Detects ranked Solo and Flex count changes from season_mode_records, then retrieves paginated history via the existing endpoint. First observation establishes a baseline without importing past games. Each season starts a fresh baseline.
- Six-hour reconciliation for recently active profiles with known nonzero ranked counts, overlapping up to 48 hours to catch late match records. Older delayed records may be missed; pagination is capped at 200 records per scan, and incomplete scans leave the checkpoint unchanged.
- Stores completed wins/losses in existing player_matches storage and unique match IDs in monitor_events. Same match can belong to several tracked players but is queued once globally. Checkpoints persist in matches.db. No opponent profile collection or integrity scoring yet.
- History requests respect background quota reserves. Actual API response freshness, limits and schema still require live validation. No guarantee of all games in the event of delayed records, a season rollover, or extended quota exhaustion.
- Background match monitoring is disabled by default. After confirming existing subscribers consent to this additional use and the API provider permits it, set MATCH_MONITORING=true in the server .env. No extra per-player list or command is required. Set false to pause. Rank notifications continue regardless.

## Test locally

    python -m unittest test_match_monitor test_username_normalization -v
    python -m unittest test_stats_api test_rank_alerts test_season_config test_api_budget test_username_normalization test_match_monitor -v

The first command passed 15 tests in the packaging environment; the full regression suite needs your repository (its older test modules and Discord dependencies were not available here).

## Deploy when SSH access is available

Commit the five files included in this ZIP, push to GitHub, back up matches.db while the service is stopped, pull and restart as in previous releases. Do not copy local databases or .env into GitHub. No change to live bot was made during packaging.

---

Siege Gremlin v0.6 — API budgeting

Requires existing v0.5 (daily season refresh). Replace discord_bot.py and stats_api.py; add api_budget.py and test_api_budget.py. Keep all other files, including .env, matches.db and the existing GitHub workflow.

Rank checks run once an hour, immediately on startup; one batch of up to 10 profiles per cycle, rotating if more than 10. Promotions that occur and disappear between checks may be missed. Delivery retries also occur hourly. Existing shared 15-minute profile cache and daily season refresh unchanged.

Local conservative request estimates persist in api_usage.sqlite. UTC calendar day/month windows use Free plan limits (250/5000) and protect 20 daily and 500 monthly requests from background work. The closest quota window reported by Stats.cc is used to raise estimates, never reduce them; earlier or external usage might not be counted until that window is reported. Counts include unsuccessful non-config attempts, even when the provider does not charge them, and therefore can overestimate. The existing provider cooldown and quota protections still apply. Config is exempt. /apiusage displays estimates privately; provider dashboard is authoritative. No secrets are stored in the budget file. Make sure *.sqlite* is ignored in Git.

Tests: python -m unittest test_stats_api test_rank_alerts test_season_config test_api_budget -v

No new dependencies or migration of matches.db. Live testing required. No integrity polling, adaptive polling or historical caching added yet.

---

# Siege Gremlin v0.5 — Automatic season detection

Requires the existing v0.4 project. Extract these files over the existing project.
Keep .env, matches.db, game_config.json, the .github workflow and other scripts.
No new pip dependencies. The bundled game_config.json is still required as a fallback;
the bot never edits it, so future git pulls won't conflict over runtime config.

## New behavior
- On startup and once every 24 hours, fetch GET https://api.stats.cc/siege/v2/config.
- Use Stats.cc's actual current season slug, start timestamp and rank definitions.
- The config request does not count toward Stats.cc's request quota (per the
  official plans and quotas docs), but it still obeys shared rate pacing and cooldown.
- Reject missing, malformed and older-season configs; retain the last valid copy.
- Save the last valid snapshot to game_config.cache.sqlite, ignored by the existing
  *.sqlite* rule in .gitignore. If this cache cannot be written, keep the live config
  in memory and log a warning. Do not add the cache to Git.
- All Discord stats, matches, trends, comparisons, leaderboards and rank alerts
  use the active validated config. A match-history sync keeps one season throughout.
- Clear API response cache on actual season change.
- Rank-alert subscriptions keep their members and channels. Baselines are reset
  on the first observation of the new season, and first placement is silent.
  /rankalerts list displays Awaiting rank until a current-season rank is observed.
  Already queued real promotions still deliver with their original season in the footer.
- No match history or subscription data is deleted or migrated.

## Test locally (30 offline tests)
    python -m unittest test_season_config test_stats_api test_rank_alerts -v

## Deploy
Commit and sync all files, then SSH into Oracle:
    cd ~/SiegePerformanceAnalyst
    sudo systemctl stop siege-analyst
    cp matches.db "matches.db.backup-$(date +%Y%m%d-%H%M%S)"
    git pull --ff-only

Only if pull succeeds:
    sudo systemctl start siege-analyst
    sudo systemctl status siege-analyst --no-pager -l
    sudo journalctl -u siege-analyst -n 30 --no-pager

Expected log examples:
    Using season vital-signal (bundled config).
    Season config refreshed: vital-signal (unchanged).
    Synced ... slash commands.

If the API is temporarily offline, expect a refresh skipped message and the last
valid season to be used. Startup may wait up to the request timeout while checking.
The cache file is generated by the running bot, not included in this ZIP.
A real season change is only recognized after Stats.cc returns the new config,
so detection may take up to roughly 24 hours (or longer during API outages).
The startup/config refresh and actual Discord commands still require a live smoke test.

API docs:
https://developers.stats.cc/docs/slugs
https://developers.stats.cc/docs/plans-and-quotas

---

# Siege Gremlin v0.4 — Batch requests and development notifications

This patch builds on v0.3. Extract the ZIP into the existing project root, replacing
discord_bot.py and keeping the other existing files, especially .env, matches.db,
rank_alerts.py and game_config.json. No new Python packages are required.

## Offline tests

    python test_stats_api.py
    python test_rank_alerts.py

Expected: 10 and 7 tests passed respectively. They use fake API responses and a
temporary database, with no live network calls.

## API optimization

- ID lookups and username lookups now share cached profile data. Cache TTL remains
  15 minutes. Cache entries refresh when they expire, not on every command.
- Leaderboards retrieve up to 10 uncached profile IDs per POST /profiles/batch.
- Rank alerts request one group of up to 10 profiles every 15 minutes, rotating
  when there are more than 10 monitored profiles. For 11–20 profiles, each group
  normally runs every 30 minutes.
- All requests share the existing 1.2-second rate pacing and cooldown. Background
  requests pause when the reported unexpired quota reaches 20 or fewer remaining.
  Manual requests retain the pre-existing final-two-request safeguard.
- Missing profiles are omitted; partial results remain usable. Batch requests
  do not fall back to costly individual requests if a batch fails.
- Maximum scheduled rank monitor requests: 96/day or roughly 2,880/30 days, before
  cache savings. Other commands still consume quota. Sandbox access, shared quotas,
  upstream data availability and cached responses can delay or miss promotions.
- Automatic season config refresh is not part of this update. Keep game_config.json
  up to date when a season changes.

API documentation: https://developers.stats.cc/docs/reference/batch-profiles

## Discord development update notifications

1. Create a text channel such as #bot-updates in your Discord server.
2. Channel Settings > Integrations > Webhooks > New Webhook. Name it Siege Gremlin Dev
   and copy its webhook URL. Do not share or commit the URL.
3. In the GitHub repository, open Settings > Secrets and variables > Actions.
   Create a **repository secret** named DISCORD_WEBHOOK_URL with the copied URL.
4. Copy the entire .github folder from the update into the root of your repository.
   Ensure the file .github/workflows/discord-updates.yml is tracked by Git.
5. Commit and push. GitHub Actions should send an embed for a push to the default
   branch. It also posts when a GitHub release is published, not when a version is
   deployed to Oracle.
6. To manually test, go to repository Actions > Discord development updates >
   Run workflow, selecting the default branch. Look for the notification in Discord.
   If Actions is disabled, enable it in repository settings first.

This workflow uses GitHub-hosted runners; it does not require the bot or Oracle
VM to be online. It uses a repository secret, no bot token or Stats.cc key, no
third-party action and no checkout. Mentions are disabled. A missing webhook
secret results in a logged skip; HTTP errors are reported without printing the URL.
A workflow rerun can post a duplicate. If the URL is exposed, delete/regenerate
the Discord webhook and replace the GitHub secret.

## Deploy

After local tests and pushing the update, SSH to the Oracle VM:

    cd ~/SiegePerformanceAnalyst
    sudo systemctl stop siege-analyst
    cp matches.db "matches.db.backup-$(date +%Y%m%d-%H%M%S)"
    git pull --ff-only

If the pull succeeds, start the service and inspect status:

    sudo systemctl start siege-analyst
    sudo systemctl status siege-analyst

Existing subscriptions, leaderboard rosters and matches are unchanged.
Live smoke test: /stats, /leaderboard view, /rankalerts list, and the GitHub Actions
manual notification. Check the service logs if a batch request is refused.

---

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
