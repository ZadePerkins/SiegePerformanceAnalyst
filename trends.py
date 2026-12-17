import io
import json
import sqlite3
from contextlib import closing
from datetime import datetime
from matplotlib.figure import Figure
from matplotlib.backends.backend_agg import FigureCanvasAgg


def load_matches(db, profile_id, playlist, games, season_start=None):
    mode = 'ranked-solo' if playlist == 'solo' else 'ranked'
    with closing(sqlite3.connect(db, timeout=15)) as conn:
        rows = conn.execute('SELECT data FROM player_matches WHERE profile_id=?', (str(profile_id),)).fetchall()
    matches = [json.loads(r[0]) for r in rows]
    matches = [m for m in matches if m.get('playlist') == mode and (m.get('player_summary') or {}).get('outcome') in ('win','loss')]
    matches.sort(key=lambda m: datetime.fromisoformat(m['ended_at'].replace('Z','+00:00')))
    if season_start:
        start = datetime.fromisoformat(season_start.replace("Z", "+00:00"))
        matches = [m for m in matches if datetime.fromisoformat(m["ended_at"].replace("Z", "+00:00")) >= start]
    return matches[-games:] if games else matches


def metrics(matches):
    s = [m['player_summary'] for m in matches]
    def total(k):
        values = [x.get(k) for x in s]
        return sum(values) if all(isinstance(v,(int,float)) for v in values) else None
    def ratio(a,b,scale=1):
        return a/b*scale if a is not None and b else None
    return [ratio(total('kills'),total('deaths')), ratio(sum(x['outcome']=='win' for x in s),len(s),100),ratio(total('round_survivals'),total('rounds'),100)]


def recover_rp(matches, key):
    # Only reconstruct bounded gaps whose deltas reconcile both known endpoints.
    sessions = [m.get(key) or {} for m in matches]
    raw = [s.get('rank_points') for s in sessions]
    rp = [v if isinstance(v, (int,float)) and v >= 0 else None for v in raw]
    first_positive = next((i for i,v in enumerate(rp) if v is not None and v > 0), len(rp))
    suppressed = {i for i in range(first_positive) if rp[i] == 0}
    for i in suppressed: rp[i] = None
    recovered = set()
    anchors = [i for i,v in enumerate(rp) if v is not None]
    for a,b in zip(anchors,anchors[1:]):
        if b == a+1: continue
        ds = [sessions[i].get('rank_points_delta') for i in range(a+1,b+1)]
        if not all(isinstance(d,(int,float)) for d in ds): continue
        if rp[a]+sum(ds) != rp[b]: continue
        v = rp[a]; candidates = []
        for d in ds[:-1]:
            v += d; candidates.append(v)
        if any(v < 0 for v in candidates): continue
        for i,v in enumerate(candidates,a+1): rp[i]=v; recovered.add(i)
    return rp,recovered,suppressed


def report(matches, username, playlist):
    from pathlib import Path
    from matplotlib.ticker import MaxNLocator, PercentFormatter
    from matplotlib.ticker import FixedLocator, FixedFormatter
    from datetime import timedelta, timezone
    dates = [datetime.fromisoformat(m["ended_at"].replace("Z","+00:00")).astimezone(timezone.utc) for m in matches]
    n = len(matches)
    key = 'ranked_solo_session' if playlist == 'solo' else 'ranked_session'
    rp, recovered, suppressed = recover_rp(matches, key)
    rolling = [metrics(matches[max(0,i-4):i+1]) for i in range(n)]
    estimated = set()
    display_rp = rp.copy()
    anchors = [i for i,v in enumerate(rp) if v is not None]
    for a,b in zip(anchors,anchors[1:]):
        for i in range(a+1,b):
            display_rp[i] = rp[a]+(rp[b]-rp[a])*(i-a)/(b-a)
            estimated.add(i)
    series = [display_rp]+[[r[j] for r in rolling] for j in range(3)]
    recent = rolling[-1]
    valid = [v for i,v in enumerate(rp) if isinstance(v,(int,float)) and i not in recovered]
    def fmt(v, spec='.2f', suffix=''):
        return format(v,spec)+suffix if v is not None else 'N/A'
    fig = Figure(figsize=(14,10),facecolor='#17191e')
    FigureCanvasAgg(fig)
    fig.subplots_adjust(left=.075,right=.97,bottom=.13,top=.69,wspace=.23,hspace=.48)
    fig.text(.075,.955,'SIEGE ANALYST',color='#72d8d0',fontsize=12,fontweight='bold')
    fig.text(.97,.955,'PERFORMANCE REPORT',ha='right',color='#a1a1aa',fontsize=12)
    fig.text(.075,.905,username[:70],color='white',fontsize=23,fontweight='bold')
    fig.text(.075,.868,f'{playlist.upper()} RANKED  /  {n} STORED MATCHES  /  {dates[0]:%d %b} – {dates[-1]:%d %b %Y} UTC',color='#a1a1aa',fontsize=12)
    cards=[('LATEST STORED RP',fmt(rp[-1],',.0f'),f'Peak in sample: {max(valid):,.0f}' if valid else 'Unavailable'),('RECENT K/D',fmt(recent[0]),f'Last {min(n,5)} stored match(es)'),('RECENT WIN RATE',fmt(recent[1],'.0f','%'),f'Last {min(n,5)} stored match(es)')]
    for i,(label,value,sub) in enumerate(cards):
        x=.075+i*.31
        fig.text(x,.823,label,color='#a1a1aa',fontsize=12)
        fig.text(x,.776,value,color='white',fontsize=23,fontweight='bold')
        fig.text(x,.745,sub,color='#72d8d0',fontsize=11)
    thresholds={}
    try:
        config=json.loads(Path(__file__).with_name('game_config.json').read_text(encoding='utf-8'))
        for r in config.get('ranks',{}).values():
            if isinstance(r.get('min_points'),(int,float)) and r.get('display','').endswith(' V'):
                thresholds[r['min_points']]=r['display']
    except (OSError,ValueError,TypeError):
        pass
    axes=fig.subplots(2,2).flatten()
    for j,(ax,values,title,color) in enumerate(zip(axes,series,['Rank progression','Rolling K/D','Rolling win rate','Round survival'],['#72d8d0','#8b9cff','#57f287','#e6b94e'])):
        ax.set_facecolor('#20232a'); ax.set_title(title,color='white',loc='left',fontsize=15,pad=12)
        xs=list(range(n)); ys=[v if v is not None else float('nan') for v in values]
        if j == 0:
            confirmed = [v if i not in estimated else float('nan') for i,v in enumerate(ys)]
            ax.plot(xs,confirmed,color=color,linewidth=2,marker='o',markersize=3)
            for a,b in zip(anchors,anchors[1:]):
                if b>a+1: ax.plot(xs[a:b+1],ys[a:b+1],color=color,ls='--',linewidth=2)
            for i in recovered | estimated:
                ax.scatter(xs[i],ys[i],facecolors='#20232a',edgecolors=color,s=35,zorder=6)
        else:
            ax.plot(xs[:5],ys[:5],color=color,linewidth=2,linestyle='--',marker='o',markersize=3)
            if n >= 5:
                ax.plot(xs[4:],ys[4:],color=color,linewidth=2,marker='o',markersize=2.5)
        ax.set_xlim(-.3,max(n-1, .3)+.3)
        ticks=sorted(set(round(i*(n-1)/4) for i in range(5)))
        ax.xaxis.set_major_locator(FixedLocator(ticks))
        ax.xaxis.set_major_formatter(FixedFormatter([f'{dates[i]:%d %b}\n#{i+1}' for i in ticks]))
        ax.tick_params(colors='#c5c8ce',labelsize=11,length=0); ax.grid(axis='y',alpha=.09,color='white')
        for spine in ax.spines.values(): spine.set_visible(False)
        if j>=2:
            ax.set_ylim(0,100); ax.yaxis.set_major_formatter(PercentFormatter(100)); ax.set_yticks([0,25,50,75,100])
        if j==1:
            lo,hi=ax.get_ylim(); ax.set_ylim(min(lo,.95),max(hi,1.05))
        lo,hi=ax.get_ylim(); ax.fill_between(xs,ys,lo,color=color,alpha=.06); ax.set_ylim(lo,hi)
        refs=thresholds if j==0 else ({1:'1.0 K/D'} if j==1 else ({50:'50%'} if j==2 else {}))
        for v,label in sorted(refs.items()):
            if lo<v<hi:
                ax.axhline(v,color='#a1a1aa',ls='--',lw=.8,alpha=.65)
                ax.text(.98,v,label,transform=ax.get_yaxis_transform(),ha='right',va='bottom',fontsize=10,color='#b5bac1')
        if j==0 and valid:
            peak=max(valid); idx=next(i for i,v in enumerate(rp) if v==peak and i not in recovered)
            ax.scatter([idx],[peak],color=color,s=45,zorder=5,edgecolor='white')
            ax.annotate(f'{peak:,.0f}',(idx,peak),xytext=(0,9),textcoords='offset points',ha='center',color='white',fontsize=10)
        if not any(v is not None for v in values): ax.text(.5,.5,'Insufficient data',transform=ax.transAxes,ha='center',color='white')
    fig.text(.5,.055,'Equally spaced matches • Dates in UTC • Rolling window: up to 5 matches',ha='center',color='#a1a1aa',fontsize=11)
    fig.text(.5,.033,'RP: hollow markers = reconstructed or estimated; dashed gaps = interpolated • Initial zero RP omitted',ha='center',color='#a1a1aa',fontsize=10)
    fig.text(.075,.009,'Data provided by Stats.cc',color='#a1a1aa',fontsize=11)
    out=io.BytesIO(); fig.savefig(out,format='png',dpi=150); out.seek(0); fig.clear()
    comparison=[]
    if n>=20:
        old,new=metrics(matches[-20:-10]),metrics(matches[-10:])
        for name,a,b,unit in zip(['K/D','Win rate','Survival'],old,new,['','%','%']):
            if a is not None and b is not None: comparison.append(f'{name}: {a:.2f}{unit} → {b:.2f}{unit} ({b-a:+.2f}{" pp" if unit else ""})')
    insights=[]
    if estimated: insights.append(f"**RP data:** {len(estimated)} values interpolated for display only.")
    if recovered: insights.append(f"**RP data:** {len(recovered)} missing values reconstructed from reconciling deltas.")
    if suppressed: insights.append(f"**RP data:** {len(suppressed)} initial zero values omitted from chart (possible placement results).")
    if anchors and rp[-1] is not None:
        insights.append(f'**Rank:** {rp[-1]-rp[anchors[0]]:+,.0f} RP change between first and last available RP results.')
    if n>=10:
        old=metrics(matches[-10:-5])
        for label,a,b,unit in zip(['Combat K/D','Win rate','Survival'],old,recent,['',' pp',' pp']):
            if a is not None and b is not None:
                insights.append(f'**{label}:** {b-a:+.2f}{unit} vs previous 5 stored matches.')
    return out, comparison, insights
