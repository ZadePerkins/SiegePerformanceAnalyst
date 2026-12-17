"""Render a current-season comparison using Stats.cc profile snapshots."""
import io
import math
from threading import Lock
from matplotlib.figure import Figure
from matplotlib.backends.backend_agg import FigureCanvasAgg
from matplotlib.patches import Rectangle

_RENDER_LOCK = Lock()


def season_stats(profile, config, season, playlist):
    mode, key = ('ranked-solo-bomb', 'ranked_solo_season_records') if playlist == 'solo' else ('ranked-bomb', 'ranked_season_records')
    stats = profile.get('season_mode_records', {}).get(season, {}).get(mode) or {}
    rank = profile.get(key, {}).get(season) or {}
    if not stats.get('matches'):
        raise ValueError(f"{profile.get('username', 'Player')} has no ranked matches in this playlist this season.")
    slug = rank.get('rank')
    return dict(stats, platform_label={'pc':'PC','xbox':'Xbox','playstation':'PlayStation'}.get(profile.get('platform'),'Unknown'), name=profile.get('username','Player'), rp=rank.get('rank_points'), peak=rank.get('max_rank_points'), rank=config.get('ranks', {}).get(slug, {}).get('display', slug or 'Rank unavailable'))


def comparison_report(a, b, season, playlist):
    with _RENDER_LOCK:
        return _render(a,b,season,playlist)


def _render(a,b,season,playlist):
    bg='#17191e'; panel='#23262d'; muted='#a6aab5'; white='#f4f5f8'; colors=['#72d8d0','#a5a8ff']
    fig=Figure(figsize=(10,8.3),dpi=160,facecolor=bg)
    canvas=FigureCanvasAgg(fig)
    ax=fig.add_axes([0,0,1,1]); ax.set_xlim(0,1); ax.set_ylim(0,1); ax.axis('off')
    def text(x,y,s,size=13,color=white,ha='left',weight='normal'):
        ax.text(x,y,str(s),fontsize=size,color=color,ha=ha,va='center',fontweight=weight)
    def rect(x,y,w,h,color):
        ax.add_patch(Rectangle((x,y),w,h,facecolor=color,edgecolor='none'))
    def num(v): return isinstance(v,(int,float)) and math.isfinite(v) and v>=0
    def fmt(v,spec,suffix=''): return format(v,spec)+suffix if num(v) else '—'
    text(.05,.951,'SIEGE ANALYST',12,colors[0],weight='bold'); text(.95,.951,'HEAD TO HEAD',10,muted,'right')
    text(.05,.904,'Player comparison',24,weight='bold')
    text(.05,.858,f"{season.replace('-',' ').title()}  •  {'Solo / Duo' if playlist=='solo' else 'Flex'} ranked  •  Full season",11,muted)
    for i,p in enumerate((a,b)):
        x=.05+i*.46; rect(x,.675,.44,.145,panel); rect(x,.675,.004,.145,colors[i]);
        name=str(p['name']); text(x+.022,.792,name,15 if len(name)<=22 else 11,colors[i],weight='bold')
        text(x+.022,.753,p['rank']+' · '+p.get('platform_label',''),11,muted); text(x+.022,.706,fmt(p.get('rp'),',.0f',' RP'),23,weight='bold')
    rows=[('K/D','kd','.2f','',1),('Win rate','wr','.1f','%',100),('Kills / match','kpm','.2f','',1),('Headshot %','hs','.1f','%',100),('Peak RP','peak',',.0f','',1),('Matches played','matches',',.0f','',1),('Wins','wins',',.0f','',1)]
    for i,(label,key,spec,suffix,base) in enumerate(rows):
        y=.635-i*.078; vals=[a.get(key),b.get(key)]; scale=max([base]+[v for v in vals if num(v)])
        text(.05,y,fmt(vals[0],spec,suffix),14,colors[0],weight='bold'); text(.5,y,label,12,muted,'center'); text(.95,y,fmt(vals[1],spec,suffix),14,colors[1],'right','bold')
        for j,v in enumerate(vals):
            x=.05+j*.46; rect(x,y-.032,.44,.009,'#353941')
            if num(v):
                w=.44*v/scale; rect(x+.44-w if j==0 else x,y-.032,w,.009,colors[j])
    text(.05,.055,'Data provided by Stats.cc',10,muted); text(.95,.055,'— = unavailable  •  Bars share a scale per metric',9,muted,'right')
    out=io.BytesIO(); canvas.print_png(out); out.seek(0); return out
