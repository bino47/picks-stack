#!/usr/bin/env python
"""hr_feed.py -- Hard Rock Bet public feed fetcher (no auth, no API key, plain urllib).

Usage:
  python hr_feed.py --once                 # print all league events as normalized JSON
  python hr_feed.py --comp <compId>        # one competition
  python hr_feed.py --watch [N]            # poll every N sec (default 60), append to history/hr_prices.jsonl

Feed shape (recon 2026-11-28, see skill: picks-pipeline/references/hard-rock-feed.md):
  1) tree:        GET api.hardrocksportsbook.com/java-graphql/events/tree?...&operationName=GetEventTree
  2) events:      GET api.hardrocksportsbook.com/java-graphql/operation/GetEvents?...&compIds=<id>&limit=N
  3) prices:      selection.rootIdx -> decimal, from cached GET sportsbook/v1/api/getRootLadder
Only market.state == 'OPEN' is bettable (SUSPENDED rows skipped).
"""
import argparse
import json
import os
import re
import sys
import time
import urllib.request

API = 'https://api.hardrocksportsbook.com'
Q = 'channel=NEW_JERSEY_ONLINE&segment=nj&region=us&language=enus'  # NJ geo params
HERE = os.path.dirname(os.path.abspath(__file__))
_HIST_ROOT = os.environ.get('SCORER_HISTORY_DIR', os.path.join(HERE, 'history'))
HISTORY = os.path.join(_HIST_ROOT, 'hr_prices.jsonl')
LADDER_CACHE = os.path.join(_HIST_ROOT, 'hr_ladder.json')
LADDER_TTL = 24 * 3600

OUR_LEAGUES = [
    'eBasketball - GG League',
    'eSoccer - GG League',
    'TT Elite Series',
    'Czech Liga Pro',
]
UA = {'User-Agent': 'Mozilla/5.0 (Windows NT 10.0; Win64; x64) Chrome/131.0 Safari/537.36',
      'Accept': 'application/json'}


def _get(url, retries=3):
    last = None
    for attempt in range(retries):
        try:
            with urllib.request.urlopen(urllib.request.Request(url, headers=UA), timeout=25) as f:
                return json.loads(f.read().decode('utf-8', 'replace'))
        except Exception as e:
            last = e
            time.sleep(2 * (attempt + 1))
    raise RuntimeError(f'fetch failed {url}: {last!r}')


def fetch_ladder(max_age=LADDER_TTL):
    """rootIdx -> decimal price; cached to disk (static table with occasional updates)."""
    try:
        if os.path.exists(LADDER_CACHE):
            blob = json.load(open(LADDER_CACHE))
            if time.time() - blob['at'] < max_age:
                return {int(k): v for k, v in blob['map'].items()}
    except Exception:
        pass
    d = _get(f'{API}/sportsbook/v1/api/getRootLadder')
    lad = d['PriceAdjustmentDetailsResponse']['rootLadder']
    m = {int(x['rootIndex']): x['decimal'] for x in lad}
    os.makedirs(os.path.dirname(LADDER_CACHE), exist_ok=True)
    json.dump({'at': time.time(), 'map': {str(k): v for k, v in m.items()}}, open(LADDER_CACHE, 'w'))
    return m


def fetch_comps():
    """name -> compId for the tree's competitions (all sports)."""
    tree = _get(f'{API}/java-graphql/events/tree?{Q}&operationName=GetEventTree')
    out = {}
    for sport in tree.get('sports', []):
        for cat in sport.get('categories', []):
            for comp in cat.get('competitions', []):
                out[comp.get('name', '')] = comp.get('id')
    return out


def fetch_comp(comp_id, ladder=None, limit=30):
    """Normalized events for one competition. Leagues resolved by name via fetch_comps()."""
    ladder = LAD if ladder is None else ladder
    d = _get(f'{API}/java-graphql/operation/GetEvents?{Q}&compIds={comp_id}&limit={limit}')
    evs = d.get('data', {}).get('betSync', {}).get('events', {}).get('data', [])
    out = []
    for e in evs:
        home = away = ''
        parts = (e.get('name') or '').split(' vs ')
        if len(parts) == 2:
            home, away = parts[0].strip(), parts[1].strip()
        markets = []
        for m in e.get('markets') or []:
            if m.get('state') != 'OPEN':
                continue
            sels = []
            for s in m.get('selection') or []:
                try:
                    dec = ladder[int(s['rootIdx'])]
                except (KeyError, ValueError, TypeError):
                    dec = None
                sels.append({'id': s.get('id'), 'name': s.get('name'),
                             'dec': float(dec) if dec else None})
            if not sels:
                continue
            markets.append({'id': m.get('id'), 'type': m.get('type'),
                            'name': m.get('name'), 'sels': sels})
        if not markets:
            continue
        out.append({'event_id': e.get('id'), 'name': e.get('name'), 'home': home, 'away': away,
                    'comp_id': comp_id, 'start_ts': float(e.get('eventTime', 0)) / 1000.0,
                    'inplay': bool(e.get('inplay')), 'markets': markets})
    return out


def _aliases(name):
    """H2H GG player aliases in parens, e.g. 'Lakers (ZION)' -> 'ZION'. Falls back to full name.
    Name matching MUST be case-insensitive against engine keys (lowercase both sides)."""
    al = re.findall(r'\(([^)]+)\)', name or '')
    return [a.strip() for a in al]


def _newest_events_per_pair(events):
    """FD/HR boards repeat the same pairing as consecutive windows; keep the earliest upcoming."""
    return events


def snapshot(comp_ids=None, leagues=None):
    ladder = fetch_ladder()
    if comp_ids is None:
        comps = fetch_comps()
        if leagues is None:
            leagues = OUR_LEAGUES
        comp_ids = [comps[n] for n in leagues if comps.get(n)]
    rows = []
    for cid in comp_ids:
        try:
            rows.extend(fetch_comp(cid, ladder))
        except Exception as ex:
            print(f'ERR comp {cid}: {ex!r}', file=sys.stderr)
    return rows


def append_history(rows):
    if not rows:
        return 0
    os.makedirs(os.path.dirname(HISTORY), exist_ok=True)
    n = 0
    with open(HISTORY, 'a', encoding='utf-8') as f:
        ts = int(time.time())
        for r in rows:
            f.write(json.dumps({'at': ts, **r}, separators=(',', ':')) + '\n')
            n += 1
    return n


if __name__ == '__main__':
    ap = argparse.ArgumentParser()
    ap.add_argument('--once', action='store_true', help='print snapshot and exit')
    ap.add_argument('--snap', action='store_true', help='one-shot: append snapshot to history and exit (scheduler job)')
    ap.add_argument('--comp', action='append', default=None, help='compId (repeatable)')
    ap.add_argument('--watch', nargs='?', const=60, type=int, metavar='SECONDS')
    args = ap.parse_args()

    if args.snap:
        try:
            rows = snapshot(args.comp)
            n = append_history(rows)
            print(f'hr_feed: {len(rows)} events appended ({n} lines)')
        except Exception as ex:
            print(f'HR FEED ERRORS: {ex!r}', file=sys.stderr)
            sys.exit(1)
        sys.exit(0)

    if args.once or not args.watch:
        rows = snapshot(args.comp)
        print(json.dumps(rows, indent=1)[:20000])
        print(f'{len(rows)} events', file=sys.stderr)
    if args.watch:
        while True:
            t0 = time.time()
            try:
                rows = snapshot(args.comp)
                n = append_history(rows)
                print(f'{time.strftime("%H:%M:%S")} {len(rows)} events appended', file=sys.stderr)
            except Exception as ex:
                print(f'{time.strftime("%H:%M:%S")} ERR {ex!r}', file=sys.stderr)
            time.sleep(max(5, args.watch - (time.time() - t0)))
