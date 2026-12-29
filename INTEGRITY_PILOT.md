# Gremlin Integrity — research pilot

Drop the two Python files into the existing repository (the test goes in tests/).
No current bot files, dependencies or services need changes.

## Offline first

From the repository root in PowerShell:

    .\.venv\Scripts\python.exe integrity_research.py
    .\.venv\Scripts\python.exe -m unittest tests.test_integrity_research -v

The demo uses fabricated profiles and a fake HTTP transport, not Stats.cc or Discord.
Expected: two matches, ten distinct opponents, five simulated calls, four aggregate groups.
The SQLite snapshot is integrity_demo.sqlite (already covered by v0.7.2's .gitignore).

## Live pilot — only once Stats.cc approves this research use

Confirm the provider permits opponent-derived anonymous benchmark research under the approved
application description, and check the current dashboard quotas. Run on the same server as the
bot, from the same project directory, to share api_usage.sqlite. Don't run simultaneous pilot
processes or from multiple machines. The shared local budget and server quota headers are
additional safeguards, not a substitute for the provider's global quota. Use only your own
consenting PC profile as the seed. No Discord command or scheduled task is installed.

Example syntax (replace UUID and use actual dashboard figures):

    python integrity_research.py --live --approved-use --profile-id YOUR_UUID --daily-remaining 100 --monthly-remaining 2000

One most recent completed game per ranked queue; up to ten distinct visible PC opponents;
skip hidden/private players and missing data. Two history calls, two detail calls, one batch
profile call maximum, plus the quota-exempt config call. Existing pacing and quota guard apply.
The output is intentionally aggregate only, with a minimum of five observations per metric.
There is no player-level export, no identification, no player monitoring, and no suspicion score.
The last aggregate snapshot replaces the preceding one (integrity_pilot.sqlite); repeated
runs are not independent samples. Unavailable values stay missing. Official active ban indicators
and third-party ban indicators are distinct; absence is not proof of legitimacy. Small label
counts are suppressed. A pilot of this size cannot validate a detection model.

Delete the pilot database if approval is withdrawn or the data is no longer needed. Do not
commit databases or keys. Provider terms: https://developers.stats.cc/terms
API data attribution: Stats.cc. See https://developers.stats.cc/docs/reference

Next step after approved sampling: design representative rank/playlist/season cohorts and a
privacy-preserving retention and opt-out policy before scaling. The pilot intentionally does
not implement longitudinal opponent tracking or raw CSV exports.
