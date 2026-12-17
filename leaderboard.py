"""Server rosters and graphical season leaderboards."""
import sqlite3
from contextlib import closing
import io
import math
from matplotlib.figure import Figure
from matplotlib.patches import Rectangle
from matplotlib.backends.backend_agg import FigureCanvasAgg
from comparison import _RENDER_LOCK

LIMIT = 20
METRICS = {'rp': ('RP', ',.0f', ''), 'kd': ('K/D', '.2f', ''), 'wr': ('Win rate', '.1f', '%'), 'matches': ('Games', ',.0f', '')}

def roster(db, guild, action='list', pid=None, name=None, platform='pc', matchmaking_pool=None):
    with closing(sqlite3.connect(db, timeout=15)) as c, c:
        c.execute('CREATE TABLE IF NOT EXISTS leaderboard_players (guild_id TEXT, profile_id TEXT, username TEXT NOT NULL, PRIMARY KEY(guild_id, profile_id))')
        # Existing registrations were PC-only. Serialize migration across concurrent calls.
        c.execute('BEGIN IMMEDIATE')
        if 'platform' not in {r[1] for r in c.execute('PRAGMA table_info(leaderboard_players)')}:
            c.execute("ALTER TABLE leaderboard_players ADD COLUMN platform TEXT NOT NULL DEFAULT 'pc'")
        guild = str(guild)
        if action == 'add':
            exists = c.execute('SELECT 1 FROM leaderboard_players WHERE guild_id=? AND profile_id=?',(guild,str(pid))).fetchone()
            if not exists and c.execute('SELECT COUNT(*) FROM leaderboard_players WHERE guild_id=?',(guild,)).fetchone()[0] >= LIMIT:
                raise ValueError(f'Leaderboard is limited to {LIMIT} players.')
            c.execute('INSERT INTO leaderboard_players (guild_id,profile_id,username,platform) VALUES (?,?,?,?) ON CONFLICT(guild_id,profile_id) DO UPDATE SET username=excluded.username, platform=excluded.platform',(guild,str(pid),name,platform))
        elif action == 'remove':
            return c.execute('DELETE FROM leaderboard_players WHERE guild_id=? AND username=? COLLATE NOCASE AND platform=?',(guild,name,platform)).rowcount
        return c.execute('SELECT profile_id, username, platform FROM leaderboard_players WHERE guild_id=? ORDER BY username COLLATE NOCASE',(guild,)).fetchall() if matchmaking_pool is None else c.execute("SELECT profile_id, username, platform FROM leaderboard_players WHERE guild_id=? AND (platform=? OR (?='console' AND platform IN ('xbox','playstation'))) ORDER BY username COLLATE NOCASE",(guild,matchmaking_pool,matchmaking_pool)).fetchall()

def valid(v):
    return isinstance(v,(int,float)) and math.isfinite(v) and v>=0

def ranked(rows, metric):
    return sorted(rows,key=lambda p:(not valid(p.get(metric)), -p[metric] if valid(p.get(metric)) else 0, p['name'].casefold()))

def leaderboard_report(rows, season, playlist, metric, missing=0, matchmaking_pool='pc'):
    with _RENDER_LOCK:
        rows=ranked(rows,metric)
        n=len(rows); height=max(4,2.25+n*.62)
        fig=Figure(figsize=(10,height),dpi=150,facecolor='#17191e'); canvas=FigureCanvasAgg(fig)
        ax=fig.add_axes([0,0,1,1]); ax.set_xlim(0,10); ax.set_ylim(0,height); ax.axis('off')
        def txt(x,y,s,size=12,color='#f4f5f8',ha='left',weight='normal'):
            ax.text(x,y,str(s),fontsize=size,color=color,ha=ha,va='center',fontweight=weight)
        txt(.35,height-.32,'SIEGE ANALYST',12,'#72d8d0',weight='bold')
        txt(.35,height-.72,f'{matchmaking_pool.upper() if matchmaking_pool == "pc" else "Console"} server leaderboard',24,weight='bold')
        txt(.35,height-1.12,f"{season.replace('-',' ').title()}  •  {'Solo / Duo' if playlist=='solo' else 'Flex'} ranked  •  Sorted by {METRICS[metric][0]}",11,'#a6aab5')
        cols=[(6.05,'rp'),(7.15,'kd'),(8.35,'wr'),(9.6,'matches')]
        txt(.35,height-1.51,'#',10,'#a6aab5'); txt(.95,height-1.51,'PLAYER',10,'#a6aab5')
        for x,k in cols: txt(x,height-1.51,METRICS[k][0],10,'#72d8d0' if k==metric else '#a6aab5','right','bold')
        for i,p in enumerate(rows):
            y=height-1.91-i*.62
            ax.add_patch(Rectangle((.25,y-.27),9.5,.54,facecolor='#23262d',edgecolor='none'))
            txt(.4,y,i+1 if valid(p.get(metric)) else '—',15,['#e6b94e','#b8c1cc','#bc9068'][i] if i<3 else '#a6aab5',weight='bold')
            name=p['name']; txt(.95,y+.09,name if len(name)<=30 else name[:27]+'…',12,weight='bold'); txt(.95,y-.12,p.get('rank','')+' · '+p.get('platform_label',''),9,'#a6aab5')
            for x,k in cols:
                _,spec,suffix=METRICS[k]; v=p.get(k); txt(x,y,format(v,spec)+suffix if valid(v) else '—',13,'#72d8d0' if k==metric else '#f4f5f8','right','bold' if k==metric else 'normal')
        txt(.35,.23,f'{n} players shown • {missing} unavailable or unranked • Data provided by Stats.cc',10,'#a6aab5')
        out=io.BytesIO(); canvas.print_png(out); out.seek(0); return out
