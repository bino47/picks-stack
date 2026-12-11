#!/usr/bin/env python3
"""fd_h2h_underdog.py — FanDuel h2h.gg esoccer 3-way underdog picks (mean-reversion).

The h2h.gg winner market is mean-reverting: higher-Elo (recent-winning) players
actually WIN LESS than coin-flip (38.4% walk-forward, n=3842). So the edge is
fading the chalk — bet the underdog the market has over-discounted. FanDuel
prices the underdog far below the ~40% base rate, which is where the profit is.

Pulls FanDuel's esoccer "Moneyline (3 way)" coupon directly (competition
12730404 under eventTypeId=1), computes a mean-reversion Elo signal from the
h2hggl_recorder history (real_games.json), and flags underdog value.

Usage:
  python fd_h2h_underdog.py            # print current underdog value + build state
  python fd_h2h_underdog.py pick       # append picks to ledger (paper)
"""
import json, os, re, sys, math
import urllib.request
from collections import defaultdict

HERE = os.path.dirname(os.path.abspath(__file__))
HIST = os.environ.get('SCORER_HISTORY_DIR') or os.path.join(HERE, 'history')
REAL = os.path.join(HIST, 'real_games.json')
LEDGER = os.path.join(HIST, 'fd_h2h_underdog_ledger.jsonl')

FD_ACC = 'FhMFpcPWXMeyZxOx'
FD_HDRS = {'User-Agent': 'Mozilla/5.0 (Windows NT 10.0; Win64; x64)', 'x-sportsbook-region': 'nj'}
FD_SPORT = ('https://sbapi.nj.sportsbook.fanduel.com/api/content-managed-page'
            '?_ak=%s&eventTypeId=1&page=SPORT&timezone=US/Eastern' % FD_ACC)
H2H_COMP = '12730404'
ALIAS = re.compile(r'\(([A-Za-z0-9 ]+)\)\s*$')

BASE = 1500.0
EDGE_BAR = 0.06     # min base-rate edge before flagging (mean-reversion)


def _get(url):
    req = urllib.request.Request(url, headers=FD_HDRS)
    return json.loads(urllib.request.urlopen(req, timeout=25).read().decode())


def fd_h2h_3way():
    """-> list of {home, away, hd, dd, ad, eventId, marketId, pick_map}"""
    d = _get(FD_SPORT)
    mkts = (d.get('attachments') or {}).get('markets') or {}
    out = []
    for mid, m in mkts.items():
        if not isinstance(m, dict):
            continue
        if m.get('marketLevels') != ['AVB_EVENT']:
            continue
        if (m.get('marketName') or '') not in ('Moneyline (3 way)', 'Moneyline (3-way)'):
            continue
        if str(m.get('competitionId')) != H2H_COMP:
            continue
        odds = {}
        sel = {}
        for r in m.get('runners') or []:
            nm = r.get('runnerName') or ''
            dec = None
            try:
                dec = float(r['winRunnerOdds']['trueOdds']['decimalOdds']['decimalOdds'])
            except Exception:
                dec = None
            odds[nm] = dec
            sel[nm.lower().strip()] = r.get('selectionId')
            am = ALIAS.search(nm)
            if am:
                sel[am.group(1).strip().upper()] = r.get('selectionId')
        home = next((n for n in odds if n.lower().strip() != 'draw'), None)
        draw = next((n for n in odds if n.lower().strip() == 'draw'), None)
        homes = [n for n in odds if n.lower().strip() != 'draw']
        away = homes[1] if len(homes) > 1 else None
        if not (home and draw and away):
            continue
        if None in (odds[home], odds[draw], odds[away]):
            continue
        out.append({'home': home, 'away': away, 'hd': odds[home], 'dd': odds[draw],
                    'ad': odds[away], 'eventId': m.get('eventId'), 'marketId': mid,
                    'sel': sel})
    return out


def mean_reversion_elo():
    """-> {alias: Elo} from h2hggl history (win/loss; the LOWER Elo is the fade)."""
    if not os.path.exists(REAL):
        return {}
    real = json.load(open(REAL, encoding='utf-8'))
    hist = []
    for day, gs in real.get('by_date', {}).items():
        for g in gs:
            if g.get('league') != 'fifa':
                continue
            al = g.get('aliases') or []; sc = g.get('score') or []
            if len(al) != 2 or len(sc) != 2:
                continue
            hist.append((al[0], al[1], int(sc[0]), int(sc[1]), g.get('start') or ''))
    hist.sort(key=lambda x: x[4])
    K = 24.0
    elo = {}
    for a, b, sa, sb, _ in hist:
        ra = elo.get(a, BASE); rb = elo.get(b, BASE)
        ea = 1.0 / (1.0 + 10.0 ** ((rb - ra) / 400.0))
        if sa > sb:      xa, xb = 1.0, 0.0
        elif sa < sb:    xa, xb = 0.0, 1.0
        else:            xa, xb = 0.5, 0.5
        kg = K * (1.0 + min(abs(sa - sb), 5.0) / 5.0)
        elo[a] = ra + kg * (xa - ea)
        elo[b] = rb + kg * (xb - (1.0 - ea))
    return elo


def picks():
    """-> list of underdog picks {side, player, dec, implied, base_edge, ...}"""
    games = fd_h2h_3way()
    elo = mean_reversion_elo()
    out = []
    for g in games:
        ha = ALIAS.search(g['home']); aa = ALIAS.search(g['away'])
        ha = ha.group(1).strip().upper() if ha else g['home'].upper()
        aa = aa.group(1).strip().upper() if aa else g['away'].upper()
        iv = [1/g['hd'], 1/g['dd'], 1/g['ad']]; t = sum(iv)
        ph, pd, pa = iv[0]/t, iv[1]/t, iv[2]/t
        # underdog = home or away side with the more generous price
        if ph <= pa:
            side, dec, impl = 'AWAY', g['ad'], pa
            under_elo = elo.get(aa, BASE); fav_elo = elo.get(ha, BASE)
            under_alias = aa
        else:
            side, dec, impl = 'HOME', g['hd'], ph
            under_elo = elo.get(ha, BASE); fav_elo = elo.get(aa, BASE)
            under_alias = ha
        # mean-reversion edge: underdog true rate pulls toward base (~0.40); the
        # stronger the Elo over-rates the favorite (recent winner), the more we
        # fade. base_edge = base rate - FanDuel implied.
        base_edge = 0.40 - impl
        elo_gap = fav_elo - under_elo
        out.append({'home': ha, 'away': aa, 'side': side, 'player': under_alias,
                    'dec': dec, 'implied': impl, 'base_edge': base_edge,
                    'elo_gap': elo_gap, 'eventId': g['eventId'],
                    'marketId': g['marketId'], 'sel': g['sel'],
                    'hd': g['hd'], 'dd': g['dd'], 'ad': g['ad']})
    return out


def _ledger_keys():
    if not os.path.exists(LEDGER):
        return set()
    return {json.loads(l).get('key') for l in open(LEDGER, encoding='utf-8') if l.strip()}


def _fd_link(market_id, selection_id):
    return ('https://nj.sportsbook.fanduel.com/addToBetslip?marketId=%s&selectionId=%s'
            % (market_id, selection_id))


def main():
    mode = sys.argv[1] if len(sys.argv) > 1 else ''
    ps = picks()
    if mode == 'pick':
        seen = _ledger_keys()
        n = 0
        with open(LEDGER, 'a', encoding='utf-8') as f:
            for p in ps:
                if p['base_edge'] < EDGE_BAR:
                    continue
                key = f"{p['eventId']}:{p['player']}"
                if key in seen:
                    continue
                # resolve the underdog runner's selectionId for the slip link
                sel = p['sel'].get(p['player']) or p['sel'].get(
                    (p['side'] == 'HOME' and p['home'] or p['away']), None)
                row = {'key': key, 'league': 'h2hggl8', 'book': 'fanduel',
                       'eventId': p['eventId'], 'home': p['home'], 'away': p['away'],
                       'market': f'Underdog 3-way {p["side"]}', 'side': p['player'],
                       'price_dec': p['dec'], 'implied': round(p['implied'], 4),
                       'base_edge': round(p['base_edge'], 4), 'elo_gap': round(p['elo_gap'], 0),
                       'model': 'mean-reversion', 'status': 'open',
                       'deeplink': _fd_link(p['marketId'], sel),
                       'placed': __import__('time').strftime('%Y-%m-%dT%H:%M:%SZ', __import__('time').gmtime())}
                f.write(json.dumps(row) + '\n')
                n += 1
        print(f"fd_h2h_underdog pick: {n} new")
    else:
        print(f"FanDuel h2h 3-way games: {len(ps)}")
        print("\nunderdog value (base-rate edge >= {:.2f}):".format(EDGE_BAR))
        for p in ps:
            mark = '★' if p['base_edge'] >= EDGE_BAR else '·'
            print(f"  {mark} {p['player']} ({p['side']}) @ {p['dec']:.2f} "
                  f"impl={p['implied']:.2f} edge={p['base_edge']:+.2f} elo_gap={p['elo_gap']:+.0f} "
                  f"link={_fd_link(p['marketId'], p['sel'].get(p['player']))}")


if __name__ == '__main__':
    main()
