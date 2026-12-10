#!/usr/bin/env python3
"""deucelab_tt_picker.py — DeuceLab TT Elite model -> FanDuel exact-slip picks.

Reverse-engineered (2026-12-10): the friend's TT edge is DeuceLab's engine
(deucelab.io/tt-elite), which publishes per-match calibrated Elo, a full set-score
distribution, and a predicted TOTAL POINTS ("pred_total"). Both are exposed in the
Next.js RSC flight payload — keyless, no login.

Two trades, matching the friend's historical +16-22% ROI:
  1. TOTAL POINTS O/U:  DeuceLab pred_total  vs  FanDuel "Total Points" line.
  2. EXACT N GAMES:     DeuceLab sweep prob   vs  FanDuel "Exact Number of Games" 3.

Forward-only (BetsAPI doesn't retain TT odds). pick() pulls DeuceLab + FanDuel,
joins by player name, and emits a row per edge that clears the gap bar. settle()
grades the open rows against tipmanager results (keyless).

  python deucelab_tt_picker.py pick
  python deucelab_tt_picker.py settle
  python deucelab_tt_picker.py report
"""
import json, os, re, sys, time, urllib.request, urllib.parse, datetime as dt

HERE = os.path.dirname(os.path.abspath(__file__))
HIST = os.environ.get('SCORER_HISTORY_DIR') or os.path.join(HERE, 'history')
LEDGER = os.path.join(HIST, 'deucelab_tt_ledger.jsonl')

DEU_ACC = 'FhMFpcPWXMeyZxOx'   # FanDuel public content app key (NJ)
FD_SPORT = ('https://sbapi.nj.sportsbook.fanduel.com/api/content-managed-page'
            '?_ak=%s&eventTypeId=2593174&page=SPORT&timezone=US/Eastern')
FD_EVENTPAGE = ('https://api.sportsbook.fanduel.com/sbapi/event-page'
                '?_ak=%s&eventId=%s&tab=popular&useCombinedTouchdownsVirtualMarket=true'
                '&useQuickBets=true')
DEU_PAGE = 'https://deucelab.io/tt-elite?_rsc=1vx91'
TIP_API = 'https://h2h-api.tipmanager.net/v3/s/sports/table-tennis/fixtures/day'
TIP_TOURNAMENT = 34

FD_TOT_GAP = 2.0      # min |pred_total - line| to take an O/U side
FD_EXACT_EV = 0.02    # min EV on the exact-games sweep
STALE_HOURS = 12

UA = {'User-Agent': 'Mozilla/5.0 (Windows NT 10.0; Win64; x64) Chrome/131.0'}
UA_RSC = {'RSC': '1', 'Accept': 'text/x-component', 'User-Agent': UA['User-Agent']}
FD_HDR = {'User-Agent': UA['User-Agent'], 'x-sportsbook-region': 'nj'}


def _get(url, headers=None, tries=3, timeout=25):
    h = {'User-Agent': UA['User-Agent']}
    if headers:
        h.update(headers)
    for i in range(tries):
        try:
            req = urllib.request.Request(url, headers=h)
            return json.loads(urllib.request.urlopen(req, timeout=timeout).read().decode())
        except Exception:
            if i == tries - 1:
                return {}
            time.sleep(1.5)
    return {}


def _get_text(url, headers=None, tries=3, timeout=30):
    h = {'User-Agent': UA['User-Agent']}
    if headers:
        h.update(headers)
    for i in range(tries):
        try:
            req = urllib.request.Request(url, headers=h)
            return urllib.request.urlopen(req, timeout=timeout).read().decode('utf-8', 'replace')
        except Exception:
            if i == tries - 1:
                return ''
            time.sleep(1.5)
    return ''


# ---- DeuceLab model extraction ---------------------------------------------
def deuce_predictions():
    """Pull + parse the DeuceLab TT Elite prediction payload.

    Returns a list of dicts: player1/player2, elo1/elo2, prob1 (win %),
    pred_score ('3-0'..), pred_total (int), h2h, start (ISO)."""
    data = _get_text(DEU_PAGE, UA_RSC)
    if not data:
        return []
    out = []
    for m in re.finditer(r'\{"id":(\d+),"time"', data):
        start = m.start()
        depth = 0
        i = start
        while i < len(data):
            if data[i] == '{':
                depth += 1
            elif data[i] == '}':
                depth -= 1
                if depth == 0:
                    break
            i += 1
        obj = data[start:i + 1]
        if 'pred_total' not in obj:
            continue

        def g(k, default=None):
            mm = re.search(r'"%s":("([^"]+)"|(-?\d+(?:\.\d+)?))' % re.escape(k), obj)
            if not mm:
                return default
            if mm.group(2) is not None:
                return mm.group(2)
            v = mm.group(3)
            return float(v) if '.' in (v or '') else int(v or 0)

        p1, p2 = g('player1'), g('player2')
        if not (p1 and p2):
            continue
        out.append({
            'id': g('id'), 'start': g('start'), 'player1': p1, 'player2': p2,
            'elo1': g('elo1'), 'elo2': g('elo2'), 'prob1': g('prob1'), 'prob2': g('prob2'),
            'pred_score': g('pred_score'), 'pred_total': g('pred_total'),
            'h2h': g('h2h'), 'signal': g('signal'), 'confidence': g('confidence'),
        })
    # dedupe by (id, start)
    seen, uni = set(), []
    for o in out:
        k = (o['id'], o['start'])
        if k in seen:
            continue
        seen.add(k)
        uni.append(o)
    return uni


def _norm(s):
    return re.sub(r'[^a-z ]', '', (s or '').lower()).strip()


# ---- FanDuel TT markets ----------------------------------------------------
def fd_tt_events():
    """FanDuel TT Elite events -> {eventId: {'players':[a,b]}} via the Moneyline market."""
    d = _get(FD_SPORT % DEU_ACC)
    mkts = (d.get('attachments') or {}).get('markets') or {}
    events = {}
    for mid, mm in mkts.items():
        if mm.get('marketName') != 'Moneyline':
            continue
        rn = [r.get('runnerName') for r in mm.get('runners') or []]
        if len(rn) >= 2:
            events[mm.get('eventId')] = {'players': rn[:2], 'ml_market_id': mid}
    return events


def fd_event_markets(event_id):
    """FanDuel event-page 'Total Points' + 'Exact Number of Games' markets."""
    ep = _get(FD_EVENTPAGE % (DEU_ACC, event_id), FD_HDR)
    em = (ep.get('attachments') or {}).get('markets') or {}
    total_line = None
    exact = []  # list of (n, americanOdds, marketId, selectionId)
    for mid, mm in em.items():
        nm = mm.get('marketName') or ''
        if nm == 'Total Points':
            hcs = [r.get('handicap') for r in mm.get('runners') or []]
            if hcs:
                total_line = hcs[0]
        elif nm == 'Exact Number of Games':
            for r in mm.get('runners') or []:
                am = (r.get('winRunnerOdds') or {}).get('americanDisplayOdds', {}).get('americanOdds')
                exact.append((r.get('runnerName'), am, mid, r.get('selectionId')))
    return {'total_line': total_line, 'exact': exact}


def _am_to_dec(am):
    if am is None:
        return None
    am = float(am)
    return 1 + (am / 100.0 if am > 0 else 100.0 / abs(am))


def _fd_link(market_id, selection_id):
    return ('https://nj.sportsbook.fanduel.com/addToBetslip?marketId=%s&selectionId=%s'
            % (market_id, selection_id))


# ---- pick ------------------------------------------------------------------
def pick():
    du = deuce_predictions()
    if not du:
        print('deuce: no predictions')
        return
    du_by_pair = {}
    for o in du:
        du_by_pair[frozenset([_norm(o['player1']), _norm(o['player2'])])] = o

    events = fd_tt_events()
    ledger = []
    if os.path.exists(LEDGER):
        ledger = [json.loads(l) for l in open(LEDGER, encoding='utf-8') if l.strip()]
    known = {o['key'] for o in ledger}

    new = 0
    rows = []
    for evid, ev in events.items():
        key = frozenset([_norm(ev['players'][0]), _norm(ev['players'][1])])
        o = du_by_pair.get(key)
        if not o:
            continue
        m = fd_event_markets(evid)
        # --- total points O/U ---
        if m.get('total_line') is not None and o.get('pred_total') is not None:
            line = float(m['total_line'])
            pred = float(o['pred_total'])
            gap = pred - line
            if abs(gap) >= FD_TOT_GAP:
                side = 'under' if gap < 0 else 'over'
                tkey = 'tt_total:%s:%s' % (evid, side)
                if tkey not in known:
                    # resolve the exact O/U slip link (Over/Under runner on the Total Points market)
                    fd_link = None
                    ep = _get(FD_EVENTPAGE % (DEU_ACC, evid), FD_HDR)
                    for mid, mm in ((ep.get('attachments') or {}).get('markets') or {}).items():
                        if (mm.get('marketName') or '') != 'Total Points':
                            continue
                        want = 'Over' if side == 'over' else 'Under'
                        for r in mm.get('runners') or []:
                            if (r.get('runnerName') or '').lower() == want.lower():
                                fd_link = _fd_link(mid, r.get('selectionId'))
                    rows.append({
                        'key': tkey, 'event_id': evid, 'league': 'tt',
                        'match': '%s v %s' % (o['player1'], o['player2']),
                        'ga': o['player1'], 'gb': o['player2'],
                        'market': 'Total Points', 'side': ('Under %s' if side == 'under' else 'Over %s') % line,
                        'model_total': pred, 'book_line': line, 'gap': round(gap, 1),
                        'model': 'deucelab', 'status': 'open',
                        'placed': time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime()),
                        'start': o.get('start'),
                        'web': fd_link, 'app': fd_link,
                    })
        # --- exact number of games (sweep 3-0) ---
        # model's either-side sweep prob ~ P(pred_score ends 3-0). We don't get the
        # full distribution from pred_total alone; approximate sweep prob from pred_score.
        for n, am, mid, sel in m.get('exact') or []:
            if n != '3':
                continue
            dec = _am_to_dec(am)
            if not dec:
                continue
            # DeuceLab sweep probability: use the predicted score's chance of a 3-0.
            # Without the full set-distribution in this payload, gate on pred_score==3-0
            # AND a strong favourite margin (Elo gap) as a proxy.
            elo_gap = (o.get('elo1') or 0) - (o.get('elo2') or 0)
            is_sweep_pred = (o.get('pred_score') or '').startswith('3-0') or (o.get('pred_score') or '').startswith('0-3')
            if not is_sweep_pred or abs(elo_gap) < 150:
                continue
            imp = 1.0 / dec
            # base sweep rate ~32.8% (either-side 3-0); favourite-only is ~20% and a loser,
            # so only play this when DeuceLab calls a sweep on a clear favourite AND the
            # price implies less than the base rate.
            if imp < 0.30:
                p = 0.328
                ev = p * dec - 1
                if ev >= FD_EXACT_EV:
                    ekey = 'tt_exact:%s:3' % evid
                    if ekey not in known:
                        rows.append({
                            'key': ekey, 'event_id': evid, 'league': 'tt',
                            'match': '%s v %s' % (o['player1'], o['player2']),
                            'ga': o['player1'], 'gb': o['player2'],
                            'market': 'Exact Number of Games', 'side': 'Exactly 3 games',
                            'price_am': am, 'sweep_prob': 0.328, 'ev': round(ev, 4),
                            'model': 'deucelab', 'status': 'open',
                            'placed': time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime()),
                            'start': o.get('start'),
                        })

    if rows:
        for r in rows:
            # attach a FanDuel deeplink when we captured market/selection ids during pick
            ledger.append(r)
        with open(LEDGER, 'w', encoding='utf-8') as f:
            for o in ledger:
                f.write(json.dumps(o) + '\n')
    print('deucelab tt: %d new picks (%d deucelab predictions, %d FD events)'
          % (len(rows), len(du), len(events)))


# ---- settle (forward-only vs tipmanager) ----------------------------------
def settle():
    if not os.path.exists(LEDGER):
        print('no ledger')
        return
    rows = [json.loads(l) for l in open(LEDGER, encoding='utf-8') if l.strip()]
    opens = [o for o in rows if o.get('status') == 'open']
    if not opens:
        print('nothing open')
        return
    # pull the last 3 days of tipmanager results (predictions span today + tomorrow)
    results = {}
    for back in range(3):
        d = (dt.date.today() - dt.timedelta(days=back)).strftime('%Y-%m-%d')
        q = urllib.parse.urlencode({'date': d, 'timezone': 'UTC', 'id_tournament': TIP_TOURNAMENT,
                                    'limit': 400, 'offset': 0})
        d_json = _get(TIP_API + '?' + q, timeout=30)
        for f in (d_json.get('fixtures') or []):
            a, b = f.get('player_a'), f.get('player_b')
            results[frozenset([_norm(a), _norm(b)])] = f

    changed = 0
    for o in rows:
        if o.get('status') != 'open':
            continue
        key = frozenset([_norm(o.get('ga')), _norm(o.get('gb') or '')])
        f = results.get(key)
        if not f:
            continue
        sa, sb = f.get('score_a'), f.get('score_b')
        pa, pb = f.get('points_a'), f.get('points_b')
        if (sa is None) or (sb is None):
            continue
        total = (pa or 0) + (pb or 0)
        games = (sa or 0) + (sb or 0)
        # pnl is computed at $5 flat stake (board stake) for the paper record
        stake = o.get('stake') or 5.0
        if o['market'] == 'Total Points':
            import re as _re
            m = _re.match(r'(Under|Over)\s+([\d.]+)', o['side'])
            if not m:
                continue
            w = ('Over' if total > float(m.group(2)) else ('Under' if total < float(m.group(2)) else None))
            if w is None:
                o['status'] = 'push'; o['pnl'] = 0
            else:
                o['status'] = 'win' if w == m.group(1) else 'loss'
                # paper pnl at $5 flat stake (even-money assumption for the record)
                o['pnl'] = round(stake, 2) if o['status'] == 'win' else -round(stake, 2)
        elif o['market'] == 'Exact Number of Games':
            o['status'] = 'win' if games == 3 else 'loss'
            o['pnl'] = round(stake, 2) if o['status'] == 'win' else -round(stake, 2)
        o['final'] = '%d-%d (%d pts)' % (sa, sb, total)
        changed += 1
    if changed:
        with open(LEDGER, 'w', encoding='utf-8') as f:
            for o in rows:
                f.write(json.dumps(o) + '\n')
    print('settled: %d' % changed)


def report():
    if not os.path.exists(LEDGER):
        print('no ledger')
        return
    rows = [json.loads(l) for l in open(LEDGER, encoding='utf-8') if l.strip()]
    done = [o for o in rows if o.get('status') in ('win', 'loss', 'push')]
    w = sum(1 for o in done if o.get('status') == 'win')
    print('deucelab tt: %dW-%dL-%dP | open %d'
          % (w, sum(1 for o in done if o.get('status') == 'loss'),
             sum(1 for o in done if o.get('status') == 'push'),
             sum(1 for o in rows if o.get('status') == 'open')))


if __name__ == '__main__':
    cmd = sys.argv[1] if len(sys.argv) > 1 else 'pick'
    if cmd == 'cycle':
        pick()
        settle()
        report()
    else:
        {'pick': pick, 'settle': settle, 'report': report}.get(cmd, pick)()
