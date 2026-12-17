"""Full season overview from Stats.cc profile records (not local match totals)."""
import argparse
import os
import json
import requests
from match_report import ROOT, read_json


def build_report(profile, config, season, playlist="solo"):
    modes = profile.get('season_mode_records', {}).get(season, {})
    embeds = []
    for label, mode, rank_key in [('Solo / Duo ranked', 'ranked-solo-bomb', 'ranked_solo_season_records'), ('Flex ranked', 'ranked-bomb', 'ranked_season_records')]:
        if playlist != "both" and playlist != ("solo" if mode == "ranked-solo-bomb" else "flex"):
            continue
        stats = modes.get(mode, {})
        rank = profile.get(rank_key, {}).get(season, {})
        if not stats and not rank:
            raise SystemExit(f"No {label} records in this profile snapshot for {season}.")
        def display_rank(key):
            slug = rank.get(key)
            return config.get('ranks', {}).get(slug, {}).get('display', slug or 'N/A')
        def fmt(key, spec='', suffix=''):
            v = stats.get(key)
            return 'N/A' if v is None else format(v, spec) + suffix
        fields = []
        def add(name, value):
            fields.append({'name':name, 'value':str(value), 'inline':True})
        add('Current rank', f"{display_rank('rank')} | {rank.get('rank_points', 'N/A')} RP")
        add('Peak rank', f"{display_rank('max_rank')} | {rank.get('max_rank_points', 'N/A')} RP")
        for name,key,spec,suffix in [('K/D','kd','.2f',''),('Win rate','wr','.1f','%'),('Matches','matches',',',''),('Wins','wins',',',''),('Losses','losses',',',''),('Abandons','abandons',',',''),('Kills','kills',',',''),('Deaths','deaths',',',''),('Assists','assists',',',''),('Kills / match','kpm','.2f',''),('Headshot %','hs','.1f','%')]:
            add(name,fmt(key,spec,suffix))
        embeds.append({'title':f'{label} | {season.replace("-"," ").title()}', 'description':f"{profile.get('username','Player')} — full season overview", 'color':5793266,'fields':fields,'footer':{'text':f"Stats.cc profile snapshot: {profile.get('fetched_at') or 'unknown'}"}})
    return {'username':'Siege Performance Analyst','allowed_mentions':{'parse':[]},'embeds':embeds}


def main():
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--refresh',action='store_true',help='Fetch one profile snapshot from Stats.cc')
    parser.add_argument('--send',action='store_true')
    parser.add_argument('--playlist', choices=['solo','flex','both'], default='solo')
    parser.add_argument('--season',help='Season slug; defaults to saved game config current season')
    args=parser.parse_args()
    config=read_json('game_config.json')
    if args.refresh:
        key=os.getenv('STATS_API_KEY','').strip(); player=os.getenv('PLAYER_ID','').strip()
        if not key or not player: raise SystemExit('Missing API key or player ID')
        try:
            r=requests.get(f'https://api.stats.cc/siege/v2/profiles/{player}',headers={'x-api-key':key,'Accept':'application/json','User-Agent':'SiegePerformanceAnalyst/0.1'},timeout=30)
            if r.status_code != 200: raise SystemExit(f'Profile HTTP {r.status_code}; saved snapshot unchanged. Retry later.')
            profile=r.json()
        except (requests.RequestException,ValueError): raise SystemExit('Profile request failed; saved snapshot unchanged.')
        if not isinstance(profile,dict) or not isinstance(profile.get('season_mode_records'),dict): raise SystemExit('Unexpected profile format; saved snapshot unchanged.')
        temp=ROOT/'player_profile.tmp'; temp.write_text(json.dumps(profile,indent=2),encoding='utf-8'); temp.replace(ROOT/'player_profile.json')
    else: profile=read_json('player_profile.json')
    season=args.season or config['constants']['slugs']['current_season']
    if season not in profile.get('season_mode_records',{}): raise SystemExit(f'No season records for {season}.')
    payload=build_report(profile,config,season,args.playlist)
    for e in payload['embeds']:
        print('\n'+e['title']+'\n'+e['description'])
        for f in e['fields']: print(f"{f['name']}: {f['value']}")
        print(e['footer']['text'])
    if args.send:
        url=os.getenv('DISCORD_WEBHOOK_URL','').strip()
        if not url: raise SystemExit('Missing Discord webhook')
        try: r=requests.post(url,json=payload,timeout=30)
        except requests.RequestException: raise SystemExit('Discord request failed.')
        if not 200<=r.status_code<300: raise SystemExit(f'Discord HTTP {r.status_code}')
        print('Season report sent.')

if __name__=='__main__': main()
