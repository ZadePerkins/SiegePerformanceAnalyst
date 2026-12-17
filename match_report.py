import json
import os
from pathlib import Path
from datetime import datetime
import requests
from dotenv import load_dotenv

ROOT = Path(__file__).resolve().parent
load_dotenv(ROOT / '.env')

def read_json(name):
    return json.loads((ROOT / name).read_text(encoding='utf-8'))

def build_report(match, config, target=4000):
    p = match['player_summary']
    solo = match['playlist'] == 'ranked-solo'
    session = match['ranked_solo_session' if solo else 'ranked_session']
    k, d, a = (p[x] for x in ('kills', 'deaths', 'assists'))
    rounds = p['rounds']
    def ratio(n, denominator, percent=False):
        if not denominator:
            return 'N/A'
        return f'{n / denominator:.1%}' if percent else f'{n / denominator:.2f}'
    map_name = config['maps'].get(match['map'], {}).get('display', match['map'])
    rank = config['ranks'].get(session['rank'], {}).get('display', session['rank'])
    rp = session['rank_points']
    win = p['outcome'] == 'win'
    fields = []
    def add(name, value, inline=True):
        fields.append({'name': name, 'value': str(value), 'inline': inline})
    add('K / D / A', f'{k} / {d} / {a}')
    add('K/D', ratio(k,d))
    add('RP change', f"{session['rank_points_delta']:+d}")
    add('Kills per round', ratio(k,rounds))
    add('Survival', ratio(p['round_survivals'],rounds,True))
    add('Headshots', ratio(p['headshots'],k,True))
    add('Opening K / D', f"{p['opening_kills']} / {p['opening_deaths']}")
    add('Closing kills', p['closing_kills'])
    add('Multi-kills', ' | '.join(f"{i}K: {p[f'kills_{i}k']}" for i in range(2,6)))
    add('Clutches', ' | '.join(f"1v{i}: {p[f'clutch_1v{i}_wins']}W/{p[f'clutch_1v{i}_losses']}L" for i in range(1,6)),False)
    add('Rank progression', f'{rank} — {rp:,} RP\n{max(0,target-rp):,} RP to target ({target:,})',False)
    return {'username':'Siege Performance Analyst','allowed_mentions':{'parse':[]},'embeds':[{'title':f"{'Victory' if win else 'Defeat'} — {map_name}",'description':f"{'Solo ranked' if solo else 'Regular ranked'} | {p['round_wins']}–{p['round_losses']}",'color':5763719 if win else 15548997,'fields':fields,'timestamp':match['ended_at'],'footer':{'text':f"{p['username']} | Saved match report | {match['id'][:8]}"}}]}

def main():
    matches = read_json('match_data.json')
    config = read_json('game_config.json')
    eligible = [m for m in matches if m.get('playlist') == 'ranked-solo' and m.get('end_reason') == 'finished' and m.get('ranked_solo_session') and m.get('player_summary',{}).get('outcome') in ('win','loss')]
    if not eligible:
        raise SystemExit('No completed solo ranked matches found.')
    match = max(eligible, key=lambda m: datetime.fromisoformat(m['ended_at'].replace('Z','+00:00')))
    payload = build_report(match,config,int(os.getenv('TARGET_RP','4000')))
    url = os.getenv('DISCORD_WEBHOOK_URL')
    if not url:
        raise SystemExit('Missing DISCORD_WEBHOOK_URL in .env')
    try:
        response = requests.post(url,json=payload,timeout=20)
    except requests.RequestException:
        raise SystemExit('Discord connection failed. Check your connection and webhook settings.')
    if not response.ok:
        raise SystemExit(f'Discord returned HTTP {response.status_code}')
    print('Match report sent successfully!')

if __name__ == '__main__':
    main()
