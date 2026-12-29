# Siege Gremlin

Rainbow Six Siege Discord statistics bot powered by Stats.cc (v0.7.2).

## Commands

- `/stats`, `/matches`, `/trends`, `/compare`: ranked performance.
- `/leaderboard`: server rankings.
- `/rankalerts`: channel, subscribe, unsubscribe and list. One subscription per profile monitors both Solo / Duo and Flex automatically.
- `/apiusage`, `/ping`: quota and connectivity.

## Setup and tests

Create a Python virtual environment, install `pip install -r requirements.txt`, and copy `.env.example` to `.env` with your own credentials. Run `python -m unittest discover -v` for offline tests, then `python discord_bot.py` to start the bot.

Hourly rank polling shares batches of up to ten profiles. Daily season refresh and quota safeguards remain enabled. Optional match discovery uses the same polling cycle; set `MATCH_MONITORING=true` only after confirming subscriber consent and provider permission. It does not perform integrity scoring. See CHANGELOG.md for limitations and historical setup details.

## Deploy

Push tested changes to GitHub. On Oracle, stop `siege-analyst`, back up `matches.db`, pull with `git pull --ff-only`, and restart the service. Keep `.env`, database and cache files local. The entry point remains `discord_bot.py`.

Data provided by Stats.cc. Historical release notes: [CHANGELOG.md](CHANGELOG.md).
