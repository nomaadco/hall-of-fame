"""update_players.py - refresh this season's player points, transactions and draft points
in extra_data.json from Sleeper.

Run by the weekly GitHub workflow right after pull_sleeper.py (it reads sleeper_current.json
for the league id and the last finished week). Older seasons in extra_data.json are left
exactly as they are; only the current season's rows are rebuilt.

What it writes for the current season:
  players[].per  rows [season, owner, weeks rostered, weeks started, points while rostered,
                 best week points, best week number]; players[].big = best game ever
  tx             one entry per completed transaction (add, drop, add/drop, trade, commish)
  draft[season]  'p' = points scored in started weeks for the owner who drafted him
"""
import json, os, re, sys, unicodedata
from collections import defaultdict
from datetime import datetime, timezone, timedelta

from pull_sleeper import j as sleeper_get
from sleeper_games import NAME   # Sleeper user id -> owner name used on the site

LAST_WEEK = 17   # the CFFFL season (playoffs included) ends in week 17


def norm(name):
    """Loose key so 'Luther Burden III' and 'Luther Burden' land on the same player."""
    s = unicodedata.normalize('NFKD', name).encode('ascii', 'ignore').decode().lower()
    s = re.sub(r"[.'’,-]", '', s)
    s = re.sub(r'\b(jr|sr|ii|iii|iv|v)\b', '', s)
    return ' '.join(s.split())


def eastern_date(ms):
    """Sleeper times are UTC milliseconds; the site shows dates in Eastern time."""
    t = datetime.fromtimestamp(ms / 1000, timezone.utc)
    # US Eastern: daylight time from the 2nd Sunday in March to the 1st Sunday in November.
    y = t.year
    mar = datetime(y, 3, 8, 7, tzinfo=timezone.utc)
    nov = datetime(y, 11, 1, 6, tzinfo=timezone.utc)
    start = mar + timedelta(days=(6 - mar.weekday()) % 7)
    end = nov + timedelta(days=(6 - nov.weekday()) % 7)
    return (t - timedelta(hours=4 if start <= t < end else 5)).strftime('%Y-%m-%d')


def player_name(pid, P):
    p = P.get(pid) or {}
    if p.get('position') == 'DEF' or (not p and not pid.isdigit()):
        return (' '.join(x for x in (p.get('first_name'), p.get('last_name')) if x)) or pid
    return p.get('full_name') or ' '.join(x for x in (p.get('first_name'), p.get('last_name')) if x) or pid


def main(get=sleeper_get, cur_path='sleeper_current.json', extra_path='extra_data.json'):
    if not os.path.exists(cur_path):
        print('no', cur_path, '- player data left as it is')
        return
    cur = json.load(open(cur_path, encoding='utf-8'))
    season, league, lw = int(cur['season']), cur['id'], cur['lw']
    last = LAST_WEEK if cur['status'] == 'complete' else min(lw, LAST_WEEK)
    if last < 1:
        print('season', season, 'has no finished weeks; player data left as it is')
        return
    owner = {r[0]: NAME.get(r[1], r[1]) for r in cur['rosters']}   # roster id -> owner name
    P = get('/players/nfl') or {}

    X = json.load(open(extra_path, encoding='utf-8'))
    players = X['players']
    by_key = {}
    for p in players:
        by_key.setdefault((norm(p['n']), p['pos']), p)

    def position(pid):
        return (P.get(pid) or {}).get('position') or ('DEF' if not pid.isdigit() else '')

    def site_name(pid):
        """Name already used on the site for this player, else Sleeper's name."""
        n = player_name(pid, P)
        hit = by_key.get((norm(n), position(pid)))
        return hit['n'] if hit else n

    # ---- weekly rosters and points ----
    agg = {}   # (name, owner) -> [rostered, started, pts, best, best week, started pts]
    pos = {}
    for w in range(1, last + 1):
        for m in get(f'/league/{league}/matchups/{w}') or []:
            o = owner.get(m['roster_id'])
            if not o:
                continue
            starters = set(m.get('starters') or [])
            pp = m.get('players_points') or {}
            for pid in m.get('players') or []:
                n = site_name(pid)
                pos[n] = position(pid)
                pts = round(float(pp.get(pid) or 0), 2)
                a = agg.setdefault((n, o), [0, 0, 0.0, None, 0, 0.0])
                a[0] += 1
                a[2] += pts
                if pid in starters:
                    a[1] += 1
                    a[5] += pts
                if a[3] is None or pts > a[3]:
                    a[3], a[4] = pts, w

    if not agg:
        print('Sleeper sent no rosters for', season, '- player data left as it is')
        return
    touched = {id(p) for p in players if any(r[0] == season for r in p['per'])}
    for p in players:
        p['per'] = [r for r in p['per'] if r[0] != season]
    for (n, o), a in agg.items():
        p = by_key.get((norm(n), pos.get(n, '')))
        if not p:
            p = {'n': n, 'pos': pos.get(n, ''), 'per': [], 'big': None}
            players.append(p)
            by_key[(norm(n), p['pos'])] = p
        touched.add(id(p))
        p['per'].append([season, o, a[0], a[1], round(a[2], 2), round(a[3] or 0, 2), a[4]])
        p['per'].sort(key=lambda r: -r[0])
    X['players'] = players = [p for p in players if p['per']]
    for p in players:
        if id(p) not in touched:
            continue      # older seasons only: keep the best game as it was
        b = max(p['per'], key=lambda r: r[5])
        p['big'] = [str(b[0]), b[6], b[5]]

    # ---- draft: points in started weeks for the drafting owner ----
    for d in X['draft'].get(str(season), []):
        hit = by_key.get((norm(d['n']), d['pos']))
        a = agg.get((hit['n'] if hit else d['n'], d['o']))
        d['p'] = round(a[5], 2) if a else 0

    # ---- transactions ----
    tx = []
    for w in range(1, min(last + 1, LAST_WEEK) + 1):
        for t in get(f'/league/{league}/transactions/{w}') or []:
            if t.get('status') != 'complete':
                continue
            adds, drops = t.get('adds') or {}, t.get('drops') or {}
            if not adds and not drops:
                continue      # pick or FAAB-only trade
            a, x = defaultdict(list), defaultdict(list)
            for pid, rid in adds.items():
                a[owner.get(rid, str(rid))].append(site_name(pid))
            for pid, rid in drops.items():
                x[owner.get(rid, str(rid))].append(site_name(pid))
            typ = t.get('type')
            if typ == 'trade':
                ty, x = 'trade', {}
            elif typ == 'commissioner':
                ty = 'commish'
            else:
                ty = 'add/drop' if adds and drops else 'add' if adds else 'drop'
            by = [owner.get(r, str(r)) for r in (t.get('roster_ids') or [])]
            tx.append((t.get('created') or 0, {'s': season, 'w': t.get('leg') or w, 'ty': ty,
                       'd': eastern_date(t.get('created') or 0), 'by': by, 'a': dict(a), 'x': dict(x)}))
    tx.sort(key=lambda e: (e[1]['w'], e[0]))
    X['tx'] = [t for t in X['tx'] if t['s'] != season] + [t for _, t in tx]

    json.dump(X, open(extra_path, 'w', encoding='utf-8'), ensure_ascii=False, separators=(',', ':'))
    print('players updated for', season, 'through week', last, '-', len(agg), 'player rows,', len(tx), 'transactions')


if __name__ == '__main__':
    main()
