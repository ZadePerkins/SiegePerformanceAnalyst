# Gremlin Integrity v0.8.7 — all-ranked account context

This update introduces the anonymous, opt-in match anomaly workflow. It is **not a cheating
classifier** and does not label individual people. No ban probability, public accusation,
opponent username or opponent ID is returned in a report.

## Install and test on the PC with the completed backfill

Extract the ZIP into the existing project (replace only the included source files).
Keep `integrity_backfill.sqlite`; don't delete your completed baseline. Check
`git diff` before committing; the included discord_bot.py is based on the v0.7.2
rank alerts version. If you've independently changed it, merge rather than overwrite.

    python -m unittest discover -s tests -v
    python integrity_engine.py --demo
    python integrity_engine.py --export-baseline

Export uses no API and creates `integrity_baseline.json`. Only aggregate histograms,
cohort counts, the season and export timestamp are exported. No match hashes, raw profiles,
username or seed identifiers are exported. Keep the export private and out of Git.

## Deployment

Stage source files explicitly (the included .gitignore excludes all SQLite files and
the baseline export):

    git add discord_bot.py integrity_engine.py integrity_discord.py integrity_research.py integrity_backfill.py match_reviews.py .gitignore .env.example INTEGRITY.md tests/test_integrity_engine.py tests/test_integrity_discord_state.py tests/test_integrity_research.py tests/test_match_reviews.py
    git commit -m "Add private Integrity research preview"
    git push

On your PC, copy the private aggregate file through SSH, replacing the key path and
server destination if they differ:

    scp -i "C:\path\to\your-private-key.key" .\integrity_baseline.json ubuntu@152.67.126.36:~/SiegePerformanceAnalyst/integrity_baseline.json

On the Oracle server, in your existing clone:

    cd ~/SiegePerformanceAnalyst
    git pull
    nano .env

Add these lines after ensuring the provider approves the specific research workflow.
Enable completed-game server reviews after confirming provider permission and participant consent:

    INTEGRITY_ENABLED=true
    INTEGRITY_MATCH_REVIEWS=true
    INTEGRITY_AUTO_ALERTS=false
    INTEGRITY_REVIEW_DAILY_LIMIT=60

The new mode replaces optional private anomaly notifications while enabled, and
keeps the private /integrity review command.

Then restart your existing service:

    sudo systemctl restart siege-analyst
    sudo systemctl status siege-analyst --no-pager
    sudo journalctl -u siege-analyst -n 40 --no-pager

If you use a different service name or installation directory, use your existing one.
No new dependencies. A reconnect and slash command sync should register /integrity.

## Commands

- /integrity enable username confirm_own_account:true — use your own PC account that
  you subscribed to rank alerts in the same server. Rank alert ownership is not proof
  of Ubisoft ownership; the account holder must explicitly confirm and consent.
- /integrity review queue public:false — private latest-match summary by default. Set public:true to post the review in the current channel. No opponent names.
- /integrity disable — remove consent and seed checkpoints. If rank alert ownership
  changes, the hourly loop prunes the consent.
- /integrity channel — server manager selects the channel.
- /integrity share confirm:true — explicitly authorise sharing future completed Solo/Duo
  and Flex matches from your opted-in account in that server.
- /integrity unshare — stops future posts and deletes pending jobs for your share.
- /integrity status — pending, prepared and sent counts for this server.
- Every discovered completed game since the share was created is enqueued, not just the
  latest. One post per unique game per server, even when consenting players play together;
  the first consenting seed's own match stats are displayed. Opponents are not identified.
  Discovery reuses the existing hourly profile rotation (up to two hours with >10
  monitored profiles); changed counts trigger a scan, with a six-hour reconciliation for
  delayed/unknown counts. It is not in-game or instant.
- Persistent integrity_reviews.sqlite records the consent, checkpoints, daily quota and
  delivery jobs. Budget exhaustion or API cooldown leaves pending jobs queued. If a detail
  response is invalid, the baseline is unavailable, or the detail API repeatedly fails,
  post an explicitly basic report from the seed's known match stats. Ready Discord posts
  retry on delivery failure without repeating API requests. A crash after sending but
  before recording delivery can produce a duplicate; delivery cannot be exactly-once
  across Discord and SQLite. Discovery is for the active season, and excludes incomplete
  games and games before sharing consent. Previously delivered messages remain server
  messages even after consent withdrawal; a server manager can remove them.
- The job queue sends up to 12 posts per processing tick. At high volume, backlog can take
  additional ticks or days.

## What the score means

- Match score is the largest conservative empirical upper percentile among kills per
  round, opening kills, survival and headshot percentage (the last requires >=8 kills).
  No assumption of independent metrics. At least 100 reference observations per
  metric and >=3 usable opponent comparisons are required for a combined result.
- Account score compares current records (>=25 matches) against pooled prior records
  (>=60 matches), preferring the same selected queue. When prior Solo/Duo history
  is insufficient, use prior-season Flex history as explicitly marked context, never
  current-season Flex. Keep those deltas in separate reference bins; do not award
  rank-jump points or trigger anomaly alerts solely from cross-queue comparisons.
  Initially provisional change rules:
  K/D increase >=0.4 and >=40%, or kills/match increase >=1.5 and >=30%;
  those overlapping signals contribute at most 60 heuristic points, a >=2-tier
  increase above prior peak contributes 40. Once there are 100 eligible historical
  delta observations for each of K/D and kills/match in the same cohort, the strongest
  positive empirical delta percentile replaces the provisional heuristic.
- Account 70% + match 30% is an exploratory index; report only the maximum combined
  value rounded to five points, never individual results. Show the aggregate historical
  account index separately even when the match reference is too small. The combined index is not shown in the compact Discord report. No probability calibration.
- An elevated indication requires a held-out match, at least three usable historical
  same-queue account comparisons, no profile batch issues and an elevated same-queue historical account change.
  Exceptional performance in that match is not required and cannot alone trigger an alert. A completed-game channel report is posted regardless of that indication;
  insufficient evidence is explicitly marked. A match at or before baseline export or
  previously learned is descriptive only.
- A disagreement between the history's queue and detail's queue is kept in
  unresolved_ranked; comparisons use only that cohort. Account history uses the
  requested history queue as context and the result is marked provisional.
- Hypothetical RP reversal is only the exact recorded RP lost in the user's own
  defeat, if present. It is not expected rollback, not proof of illegitimate play,
  and not an entitlement. Compact reports show actual RP change, not hypothetical reversal.
- Private manual reviews reserve 3 requests out of their existing 18-request daily
  feature allowance. Server reviews have a separate daily allowance of 60 requests
  by default (configurable 1–120): one per discovery page and two per detailed review
  (match detail and batch profiles). They reuse the shared API client, pacing, provider
  quota and bot budget; actual API charges can be lower due to caching. Backfill retains
  its separate explicit limit. Do not run extra collectors simultaneously.

## Growing the reference

After a held-out review, the bot can add anonymous opponent match distributions and
historical change distributions to integrity_live_reference.sqlite. It scores first,
then learns. It deduplicates seed match digests across opted-in friends so repeat reviews
or matches shared by friends do not re-add observations. The digest is for the seed's
match bookkeeping only, never opponent tracking. Historical friend backfill is not
automated in this release; their future reviewed matches expand the reference.
The exported baseline is immutable; a new export or season resets the live learning
namespace to avoid overlapping old contributions. Repeated encounters with the same
opponent are still repeated match observations, not independent players.

## Limits and data use

The baseline is drawn from your match pool, can be biased, and is not a properly
validated model. A high index is statistical rarity only; legitimate play, smurfs,
short games, account changes, patch changes and tracking errors can produce outliers.
Absence of a signal does not prove somebody is legitimate. We have no labelled
validation data. The PC baseline excludes hidden/private and non-PC profiles.
No persistent individual opponent information is created; transient API responses
use the bot's existing TTL cache. If approval is withdrawn or an aggregate reference
must be removed, disable the feature and delete the research DBs and private exports
on each machine. Consent removal deletes the seed tracking records; aggregate
histograms cannot be attributed back to individuals. Do not expose or distribute them.
Follow Stats.cc developer terms and attribution: https://developers.stats.cc/terms.

Offline tests exercise mocked API and Discord service state. Real slash synchronization,
DM permissions and live response variation need a deployment smoke test.

## Match roster links (v0.8.4)

Each manual or opted-in shared review includes a neutral View match profiles link
to the public stats.cc match summary, using the existing match UUID. It is present
regardless of any finding, including when historical analysis is unavailable.
No names, opponent IDs, individual scores or extra API calls are added to Gremlin.
The provider's page controls which profiles are visible. Existing sharing and
privacy settings are unchanged. Previously sent Discord messages are not edited.

## Partial-data account review (v0.8.5)

The Discord review now reports each available indicator independently, with the
number assessed as its denominator. It displays descriptive historical comparisons
even with only one comparable account, but never names an individual opponent.
Provisional seasonal rules are K/D >=1.8 and kills/game >=7.5 after 10 current
queue games; a two-tier increase in recorded peak rank is evaluated separately
when records exist for the same queue. Limited observed prior history (<60
ranked games across both queues) plus high seasonal statistics is contextual.
Absent prior records are reported as unknown, not proof of a new account. Level
below 100 is context only. These are unvalidated research thresholds, not
cheating probabilities. Partial historical K/D and kills/game comparisons need
10 current and 20 observed prior games; prior Flex is only a marked fallback.
The original 25/60 sample gates and same-queue alert requirement remain for
scoring, learning and experimental DM alerts. Partial descriptions do not train
the existing reference histograms or activate alerts. Match performance remains
secondary. No new API calls, opponent storage, configuration or database changes.

## Private history diagnostics (v0.8.6)

Run /integrity review queue:Solo / Duo diagnostics:true on a consenting account
whose latest completed match showed incomplete history. The diagnostic replaces
the usual embed for that one review and is always ephemeral, even if public:true
is selected. It uses the same existing review requests and quota reservation.
No extra API requests, individual opponent values, filenames, or raw response dumps
are produced. It does not add to the live reference or trigger alerts. Counts
for each queue compare all observed prior games with games retained by the strict
raw-total filter; rank history and ratio coverage are separately reported. Prior
season observations are summed across profiles and are not unique people or seasons.
A row exclusion counts the first failed eligibility condition. Paste the aggregate
output to diagnose whether the source or parsing is limiting coverage. Normal
reviews retain v0.8.5 partial-data presentation. No existing data is migrated.

## All-ranked account context (v0.8.7)

Diagnostics showed extensive older Flex data but no previous Solo/Duo seasons.
Normal account context now pools current and prior observed games separately
across both queues before applying the 10-current/20-prior descriptive gates.
K/D uses total kills divided by total deaths; a sole published ratio can be
used if raw counts are missing, but multiple incomplete ratios are not averaged.
Kills/game uses summed kills over games, or match-weighted published KPM where
necessary. Peak rank compares the best available current and prior ranked tier
in either queue. The report includes total observed prior games and coverage.
Missing counts, including seasons with rank records but no game counts, are not
interpreted as low experience. Account context is cross-queue and provisional;
differences between queue populations can explain changes. The original strict
queue-specific comparisons, alert gate, learning histograms, match reference,
privacy settings and API budget remain unchanged. No database migration.
