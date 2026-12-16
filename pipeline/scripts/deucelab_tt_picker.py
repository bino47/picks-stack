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
BETSAPI_KEY = (os.environ.get('BETSAPI_KEY') or '').strip()

FD_TOT_GAP = 2.0      # min |pred_total - line| to take an O/U side
TOT_BIAS = 3.2        # DeuceLab pred_total runs +3.2 HIGH vs actual (mean pred 76.3 vs
                      # actual 73.1 over n=797 settled TT Elite; live FD gap +2.67).
                      # Subtracted before the gap check so an O/U is a real edge, not
                      # the model's upward bias. Re-measure before retuning.
FD_EXACT_EV = 0.02    # min EV on the exact-games sweep
FD_ML_EDGE = 0.05     # min de-vigged model edge (5 pct-pts) to take a moneyline
FD_ML_DOG_FLOOR = 0.30  # min model win-prob to take a moneyline side. Backtest
                      # (n=2423 graded DeuceLab picks) shows deep dogs are -EV:
                      # 10-19% win 11.4%, 20-29% win 20.4% (DeuceLab over-rates by
                      # ~4-5pt) vs 30-39% win 36.4%, 40-49% win 48.0% (under-rated,
                      # +EV). Floor skips the over-rated longshots, keeps the mild
                      # dogs and every favorite (prob > 50% passes anyway).
STALE_HOURS = 12

# Staking (quarter-Kelly, same convention as the friend-board TT lane).
TT_BANK = 1000.0      # paper TT bankroll the stakes are sized against
TT_KELLY_FRAC = 0.25
TT_STAKE_FLOOR = 5.0
TT_STAKE_CAP = 40.0   # hard cap per pick
TT_P_TOTAL = 0.53     # total-points win rate (was 0.571 = ~7% implied edge the data
                      # refuted: 40.6% realized on the over-biased lane). 0.53 floors
                      # the Kelly stake to $5 until the de-biased lane proves itself.
TT_P_EXACT = 0.343    # calibrated exact-3-games win rate


def _kelly_stake(p_win, am):
    """Quarter-Kelly stake (>= floor, <= cap) for a pick with win prob p and
    American price am. p must be a fraction (0-1)."""
    if not am or not p_win:
        return TT_STAKE_FLOOR
    dec = _am_to_dec(am)
    if not dec or dec <= 1:
        return TT_STAKE_FLOOR
    b = dec - 1.0
    q = (p_win * dec - 1.0) / b if b > 0 else 0.0
    if q <= 0:
        return TT_STAKE_FLOOR
    stake = TT_BANK * q * TT_KELLY_FRAC
    return round(max(TT_STAKE_FLOOR, min(stake, TT_STAKE_CAP)), 2)


# DeuceLab ML moneyline: empirical win-prob calibration (raw model % -> observed
# win %), fit on 2,423 graded picks scraped 2026-12. Monotone piecewise-linear
# anchors at the 10-pt band midpoints. DeuceLab is ~identity for 30-90% (only a
# +1-3pt lift at 40-55%), over-rates deep dogs (15%->11%, 25%->20%), slightly
# under-confident in the 55-65% range. Kelly must see the CALIBRATED prob so the
# stake reflects observed behaviour, not the model's self-report.
_ML_CAL = (
    (0.15, 0.1136), (0.25, 0.2044), (0.35, 0.3640), (0.45, 0.4799),
    (0.55, 0.5858), (0.65, 0.6658), (0.75, 0.7598), (0.85, 0.8615),
)


def _ml_cal_prob(p):
    """Map DeuceLab raw win-prob -> band-calibrated win-prob (0-1). p>0.85
    returns unchanged (tiny n up there, don't over-correct)."""
    if p is None:
        return None
    if p <= _ML_CAL[0][0]:
        return p * (_ML_CAL[0][1] / _ML_CAL[0][0])
    for (x0, y0), (x1, y1) in zip(_ML_CAL, _ML_CAL[1:]):
        if p <= x1:
            return y0 + (y1 - y0) * (p - x0) / (x1 - x0)
    return p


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
def _deuce_refs(data):
    """Parse RSC flight records -> {ref_id: value}. Keys are hex-ish (9, a, 12, 1a);
    values are flat JSON objects or ref arrays."""
    recs = {}
    for m in re.finditer(r'\b([0-9a-zA-Z]+):(\{([^{}]*)\}|\[([^\[\]]*)\])', data):
        key = m.group(1)
        try:
            if m.group(3) is not None:
                recs[key] = json.loads('{' + m.group(3) + '}')
            else:
                recs[key] = json.loads('[' + m.group(4) + ']')
        except Exception:
            continue
    return recs


def _deuce_resolve(ref, recs, depth=0):
    if depth > 12:
        return None
    r = str(ref or '').lstrip('$')
    v = recs.get(r)
    if isinstance(v, list):
        return [_deuce_resolve(x, recs, depth + 1) for x in v]
    return v


def _deuce_score_probs(match_obj, recs):
    """Resolve score_probs -> 6-outcome set-score dict {score: pct}.

    Two shapes in the payload:
      - inline:  "score_probs":[{"score":"1-3","pct":22}, ...]  (most matches)
      - ref:     "score_probs":"$a" -> a:["$b",...] -> b:{"score":..,"pct":..}
    DeuceLab lists 5 of the 6 best-of-5 outcomes; the omitted 6th (underdog's
    3-0 sweep) gets the residual = 100 - sum(shown)."""
    ref = match_obj.get('score_probs')
    if not ref:
        return {}
    sp = ref if isinstance(ref, list) else _deuce_resolve(ref, recs)
    dist = {}
    if isinstance(sp, list):
        for x in sp:
            if isinstance(x, dict) and x.get('score'):
                try:
                    dist[x['score']] = float(x.get('pct') or 0)
                except (TypeError, ValueError):
                    pass
    residual = max(0.0, 100.0 - sum(dist.values()))
    for sc in ('0-3', '3-0'):
        if sc not in dist:
            dist[sc] = residual
            break
    return dist


def _exact_n_games_probs(scores):
    """Exact-number-of-games probs from a 6-outcome set-score dist.

    Best-of-5: exactly 3 = 3-0/0-3; exactly 4 = 3-1/1-3; exactly 5 = 3-2/2-3.
    Returns {'3': p, '4': p, '5': p} as 0-1 fractions."""
    s3 = (scores.get('3-0') or 0) + (scores.get('0-3') or 0)
    s4 = (scores.get('3-1') or 0) + (scores.get('1-3') or 0)
    s5 = (scores.get('3-2') or 0) + (scores.get('2-3') or 0)
    tot = s3 + s4 + s5
    if tot <= 0:
        return {}
    return {'3': s3 / tot, '4': s4 / tot, '5': s5 / tot}


def deuce_predictions():
    """Pull + parse the DeuceLab TT Elite prediction payload.

    Returns a list of dicts: player1/player2, elo1/elo2, prob1 (win %),
    pred_score ('3-0'..), pred_total (int), h2h, start (ISO)."""
    data = _get_text(DEU_PAGE, UA_RSC)
    if not data:
        return []
    recs = _deuce_refs(data)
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
            mm = re.search(r'"%s":("([^"]+)"|(-?\d+(?:\.\d+)?)|(\[.*?\]))' % re.escape(k), obj)
            if not mm:
                return default
            if mm.group(2) is not None:
                return mm.group(2)
            if mm.group(4) is not None:
                try:
                    return json.loads(mm.group(4))
                except Exception:
                    return default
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
            'scores': _deuce_score_probs({'score_probs': g('score_probs')}, recs),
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
    """FanDuel TT Elite events -> {eventId: {'players':[a,b], 'start', 'in_play'}}
    via the Moneyline market. Pre-match only (drop inPlay rows) — live-shifted
    total lines compared against DeuceLab's pre-match pred_total fabricate the
    phantom 'Over 59.5' edges."""
    d = _get(FD_SPORT % DEU_ACC)
    mkts = (d.get('attachments') or {}).get('markets') or {}
    events = {}
    for mid, mm in mkts.items():
        if mm.get('marketName') != 'Moneyline':
            continue
        if mm.get('inPlay'):
            continue  # live line: skip (pre-match pricing only)
        rn = [r.get('runnerName') for r in mm.get('runners') or []]
        if len(rn) >= 2:
            runners = []
            for r in mm.get('runners') or []:
                am = (r.get('winRunnerOdds') or {}).get('americanDisplayOdds', {}).get('americanOdds')
                runners.append({'name': r.get('runnerName'), 'am': am, 'sel': r.get('selectionId')})
            events[mm.get('eventId')] = {
                'players': rn[:2], 'start': mm.get('marketTime'),
                'ml_market_id': mid, 'ml_runners': runners,
            }
    return events


def fd_event_markets(event_id):
    """FanDuel event-page 'Total Points' + 'Exact Number of Games' markets."""
    ep = _get(FD_EVENTPAGE % (DEU_ACC, event_id), FD_HDR)
    em = (ep.get('attachments') or {}).get('markets') or {}
    total_line = None
    total_odds = None  # (over_am, under_am)
    exact = []  # list of (n, americanOdds, marketId, selectionId)
    for mid, mm in em.items():
        nm = mm.get('marketName') or ''
        if nm == 'Total Points':
            hcs = [r.get('handicap') for r in mm.get('runners') or []]
            if hcs:
                total_line = hcs[0]
            # capture the Over/Under prices for the display price
            ods = {}
            for r in mm.get('runners') or []:
                rn = (r.get('runnerName') or '').lower()
                am = (r.get('winRunnerOdds') or {}).get('americanDisplayOdds', {}).get('americanOdds')
                if rn == 'over':
                    ods['over'] = am
                elif rn == 'under':
                    ods['under'] = am
            if 'over' in ods and 'under' in ods:
                total_odds = (ods['over'], ods['under'])
        elif nm == 'Exact Number of Games':
            for r in mm.get('runners') or []:
                am = (r.get('winRunnerOdds') or {}).get('americanDisplayOdds', {}).get('americanOdds')
                exact.append((r.get('runnerName'), am, mid, r.get('selectionId')))
    return {'total_line': total_line, 'total_odds': total_odds, 'exact': exact}


def _am_to_dec(am):
    if am is None:
        return None
    am = float(am)
    return 1 + (am / 100.0 if am > 0 else 100.0 / abs(am))


def _dec_to_am(dec):
    if not dec:
        return None
    dec = float(dec)
    if dec >= 2.0:
        return int(round((dec - 1.0) * 100))
    return int(round(-100.0 / (dec - 1.0)))


def _fd_link(market_id, selection_id):
    # mirror scheduler.py's two-part link: `app` uses the account.* host with
    # bracket-index params so it deep-links into the installed FanDuel app.
    web = ('https://nj.sportsbook.fanduel.com/addToBetslip?marketId=%s&selectionId=%s'
           % (market_id, selection_id))
    app = ('https://account.sportsbook.fanduel.com/sportsbook/addToBetslip'
           '?marketId[0]=%s&selectionId[0]=%s' % (market_id, selection_id))
    return web, app


# ---- BetsAPI pricing (DK/Bet365/BWin/CloudBet, key-required) ---------------
def betsapi_tt_events():
    """Upcoming PRE-MATCH TT Elite Series events from BetsAPI sport_id 92 -> {id, players}."""
    if not BETSAPI_KEY:
        return []
    d = _get('https://api.betsapi.com/v1/events/upcoming?token=%s&sport_id=92' % BETSAPI_KEY)
    out = []
    for e in (d.get('results') or []):
        if e.get('time_status') != '0':
            continue  # 0 = pre-match, anything else is live/ended
        lg = (e.get('league') or {}).get('name') or ''
        if 'Elite' not in lg:
            continue
        out.append({
            'id': str(e.get('id')),
            'home': (e.get('home') or {}).get('name'),
            'away': (e.get('away') or {}).get('name'),
        })
    return out


def _betsapi_odds(event_id, source=None):
    """Raw /v1/event/odds results, flattened to {market: latest pre-match row}.

    BetsAPI returns {'92_1': [rows], '92_2': [rows], '92_3': [rows]} — keyed by
    MARKET. With `source=<book>` it narrows to that one book's line; without, it
    returns the aggregate. We query PER-BOOK so each book gets its own slip."""
    if not BETSAPI_KEY:
        return {}
    url = ('https://api.betsapi.com/v1/event/odds?token=%s&event_id=%s'
           % (BETSAPI_KEY, event_id))
    if source:
        url += '&source=%s' % urllib.parse.quote(source)
    d = _get(url)
    res = d.get('results') or {}
    out = {}
    if not isinstance(res, dict):
        return {}
    for mk, rows in res.items():
        if not isinstance(rows, list) or not rows:
            continue
        # latest pre-match row (ss is None) — live rows collapse lines
        prematch = [r for r in rows if r.get('ss') is None]
        if prematch:
            out[mk] = prematch[-1]
    return out


def betsapi_total_line(event_id, source=None):
    """Latest PRE-MATCH total-points line (92_3) for a TT event, optionally from
    one book (`source`). Returns (handicap, over_od, under_od) or None."""
    o = _betsapi_odds(event_id, source)
    row = o.get('92_3')
    if not row:
        return None
    try:
        line = float(row.get('handicap') or 0)
        over = float(row.get('over_od') or 0)
        under = float(row.get('under_od') or 0)
    except (TypeError, ValueError):
        return None
    if line < 40 or not over or not under:
        return None  # in-play-collapsed artifact or missing side
    return (line, over, under)


def betsapi_moneyline(event_id, source=None):
    """Latest PRE-MATCH moneyline (92_1) -> {'home': odds, 'away': odds} or None.

    Decimal odds. `source` narrows to one book (e.g. DraftKings, Bet365)."""
    o = _betsapi_odds(event_id, source)
    row = o.get('92_1')
    if not row:
        return None
    try:
        h = float(row.get('home_od') or 0)
        a = float(row.get('away_od') or 0)
    except (TypeError, ValueError):
        return None
    if not h or not a:
        return None
    return {'home': h, 'away': a}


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

    def _prematch_ok(iso):
        """True if the given ISO start is in the future (game hasn't tipped off)."""
        if not iso:
            return False
        try:
            t = dt.datetime.fromisoformat(iso.replace('Z', '+00:00'))
            return t > dt.datetime.now(dt.timezone.utc) + dt.timedelta(minutes=-2)
        except Exception:
            return False

    new = 0
    rows = []
    for evid, ev in events.items():
        if not _prematch_ok(ev.get('start')):
            continue  # game tipped off or missing start — skip (pre-match pricing only)
        key = frozenset([_norm(ev['players'][0]), _norm(ev['players'][1])])
        o = du_by_pair.get(key)
        if not o or not _prematch_ok(o.get('start')):
            continue
        m = fd_event_markets(evid)
        # --- total points O/U ---
        if m.get('total_line') is not None and o.get('pred_total') is not None:
            line = float(m['total_line'])
            pred = float(o['pred_total']) - TOT_BIAS
            gap = pred - line
            if abs(gap) >= FD_TOT_GAP:
                side = 'under' if gap < 0 else 'over'
                tkey = 'tt_total:%s:%s' % (evid, side)
                if tkey not in known:
                    # resolve the exact O/U slip link (Over/Under runner on the Total Points market)
                    fd_link = (None, None)
                    ep = _get(FD_EVENTPAGE % (DEU_ACC, evid), FD_HDR)
                    for mid, mm in ((ep.get('attachments') or {}).get('markets') or {}).items():
                        if (mm.get('marketName') or '') != 'Total Points':
                            continue
                        want = 'Over' if side == 'over' else 'Under'
                        for r in mm.get('runners') or []:
                            if (r.get('runnerName') or '').lower() == want.lower():
                                fd_link = _fd_link(mid, r.get('selectionId'))
                    # display price from the captured O/U odds (no more "0")
                    am = None
                    if m.get('total_odds'):
                        am = m['total_odds'][0 if side == 'over' else 1]
                    rows.append({
                        'key': tkey, 'event_id': evid, 'league': 'tt',
                        'match': '%s v %s' % (o['player1'], o['player2']),
                        'ga': o['player1'], 'gb': o['player2'],
                        'market': 'Total Points', 'side': ('Under %s' if side == 'under' else 'Over %s') % line,
                        'model_total': pred, 'book_line': line, 'gap': round(gap, 1),
                        'price_am': am, 'stake': _kelly_stake(TT_P_TOTAL, am),
                        'model': 'deucelab', 'status': 'open', 'book': 'fanduel',
                        'placed': time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime()),
                        'start': o.get('start'),
                        'web': fd_link[0], 'app': fd_link[1],
                    })
        # --- exact number of games (3/4/5) ---
        # Use DeuceLab's FULL set-score distribution (6 outcomes) to compute the
        # exact-N-games probability, instead of the old pred_score==3-0 proxy.
        ex_probs = _exact_n_games_probs(o.get('scores') or {})
        for n, am, mid, sel in m.get('exact') or []:
            if n not in ('3', '4', '5'):
                continue
            p = ex_probs.get(n)
            if not p:
                continue
            dec = _am_to_dec(am)
            if not dec:
                continue
            exev = p * dec - 1.0
            if exev >= FD_EXACT_EV:
                ekey = 'tt_exact:%s:%s' % (evid, n)
                if ekey not in known:
                    w, a = _fd_link(mid, sel)
                    rows.append({
                        'key': ekey, 'event_id': evid, 'league': 'tt',
                        'match': '%s v %s' % (o['player1'], o['player2']),
                        'ga': o['player1'], 'gb': o['player2'],
                        'market': 'Exact Number of Games', 'side': 'Exactly %s games' % n,
                        'price_am': am, 'sweep_prob': round(p, 4), 'ev': round(exev, 4),
                        'stake': _kelly_stake(p, am),
                        'model': 'deucelab', 'status': 'open', 'book': 'fanduel',
                        'placed': time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime()),
                        'start': o.get('start'),
                        'web': w, 'app': a,
                    })
        # --- FanDuel moneyline (winner): DeuceLab prob1/prob2 vs FD win odds ---
        # DeuceLab publishes calibrated win % (prob1/prob2, ~60.5% pick accuracy),
        # already traded for DK/Bet365 via BetsAPI. FanDuel's moneyline odds are on
        # the SPORT feed; trade the winner when the de-vigged model edge clears the
        # same 5-pt bar (FD_ML_EDGE). Same row shape as the BetsAPI moneyline.
        if o.get('prob1') is not None and o.get('prob2') is not None and ev.get('ml_runners'):
            r0, r1 = ev['ml_runners'][0], ev['ml_runners'][1]
            odds1 = odds2 = None; d1 = d2 = None; sel1 = sel2 = None
            if _norm(r0['name']) == _norm(o['player1']) and _norm(r1['name']) == _norm(o['player2']):
                d1, d2 = float(o['prob1']), float(o['prob2'])
                odds1, odds2, sel1, sel2 = r0['am'], r1['am'], r0['sel'], r1['sel']
            elif _norm(r0['name']) == _norm(o['player2']) and _norm(r1['name']) == _norm(o['player1']):
                d1, d2 = float(o['prob2']), float(o['prob1'])
                odds1, odds2, sel1, sel2 = r0['am'], r1['am'], r0['sel'], r1['sel']
            if odds1 and odds2 and d1 is not None and d2 is not None:
                dec1, dec2 = _am_to_dec(odds1), _am_to_dec(odds2)
                if dec1 and dec2:
                    ip1, ip2 = 1.0 / dec1, 1.0 / dec2
                    tot = ip1 + ip2
                    m1, m2 = ip1 / tot, ip2 / tot
                    p1, p2 = d1 / 100.0, d2 / 100.0
                    e1, e2 = p1 - m1, p2 - m2
                    side = edge = pick_p = pick_am = sel = None
                    if e1 >= FD_ML_EDGE and e1 >= e2:
                        side, edge, pick_p, pick_am, sel = o['player1'], e1, p1, odds1, sel1
                    elif e2 >= FD_ML_EDGE and e2 > e1:
                        side, edge, pick_p, pick_am, sel = o['player2'], e2, p2, odds2, sel2
                    if side and pick_p is not None and pick_p >= FD_ML_DOG_FLOOR:
                        mkey = 'tt_fd_ml:%s:%s' % (evid, _norm(side))
                        if mkey not in known:
                            w, a = _fd_link(ev['ml_market_id'], sel)
                            rows.append({
                                'key': mkey, 'event_id': evid, 'league': 'tt',
                                'match': '%s v %s' % (o['player1'], o['player2']),
                                'ga': o['player1'], 'gb': o['player2'],
                                'market': 'Moneyline', 'side': side,
                                'elo': max(o.get('elo1') or 0, o.get('elo2') or 0),
                                'edge': round(edge, 4), 'price_am': pick_am,
                                'stake': _kelly_stake(_ml_cal_prob(pick_p), pick_am),
                                'model': 'deucelab', 'status': 'open', 'book': 'fanduel',
                                'placed': time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime()),
                                'start': o.get('start'),
                                'web': w, 'app': a,
                            })

    # ---- BetsAPI pricing pass (per-book rows + Kelly staking) ---------------
    # The user plays DK / Bet365 (and Fanatics/Caesars via browser). BetsAPI
    # aggregates their TT lines keyed by `source=`. Emit ONE ROW PER BOOK so
    # each book gets its own slip to mark placed — never a fused "BetsAPI" row.
    # Stakes are quarter-Kelly on DeuceLab's de-vigged edge, floored at $5.
    if BETSAPI_KEY:
        ba_events = betsapi_tt_events()
        for ev in ba_events:
            home, away = ev['home'], ev['away']
            if not (home and away):
                continue
            key = frozenset([_norm(home), _norm(away)])
            o = du_by_pair.get(key)
            if not o:
                continue
            for bk_src, bk_key in (('DraftKings', 'draftkings'), ('Bet365', 'bet365')):
                # --- total points O/U (92_3) ---
                if o.get('pred_total') is not None:
                    line_info = betsapi_total_line(ev['id'], bk_src)
                    if line_info:
                        line, over, under = line_info
                        pred = float(o['pred_total']) - TOT_BIAS
                        gap = pred - line
                        if abs(gap) >= FD_TOT_GAP:
                            side = 'under' if gap < 0 else 'over'
                            bkey = 'tt_ba:%s:%s:%s' % (ev['id'], bk_key, side)
                            if bkey not in known:
                                dec = over if side == 'over' else under
                                am = _dec_to_am(dec)
                                rows.append({
                                    'key': bkey, 'event_id': ev['id'], 'league': 'tt',
                                    'match': '%s v %s' % (o['player1'], o['player2']),
                                    'ga': o['player1'], 'gb': o['player2'],
                                    'market': 'Total Points',
                                    'side': ('Under %s' if side == 'under' else 'Over %s') % line,
                                    'model_total': pred, 'book_line': line,
                                    'gap': round(gap, 1), 'price_am': am,
                                    'stake': _kelly_stake(TT_P_TOTAL, am),
                                    'model': 'deucelab', 'status': 'open', 'book': bk_key,
                                    'placed': time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime()),
                                    'start': o.get('start'),
                                })
                # --- moneyline (92_1): DeuceLab Elo winner vs implied prob ---
                if o.get('prob1') is not None and o.get('prob2') is not None:
                    ml = betsapi_moneyline(ev['id'], bk_src)
                    if ml:
                        if _norm(home) == _norm(o['player1']) and _norm(away) == _norm(o['player2']):
                            d_home, d_away = float(o['prob1']), float(o['prob2'])
                            b_home, b_away = ml['home'], ml['away']
                        elif _norm(home) == _norm(o['player2']) and _norm(away) == _norm(o['player1']):
                            d_home, d_away = float(o['prob2']), float(o['prob1'])
                            b_home, b_away = ml['home'], ml['away']
                        else:
                            continue
                        ip_home = 1.0 / b_home
                        ip_away = 1.0 / b_away
                        tot = ip_home + ip_away
                        m_home = ip_home / tot
                        m_away = ip_away / tot
                        p_home = d_home / 100.0
                        p_away = d_away / 100.0
                        edge_home = p_home - m_home
                        edge_away = p_away - m_away
                        side, edge, pick_prob, pick_odds = None, 0.0, None, None
                        if edge_home >= FD_ML_EDGE and edge_home >= edge_away:
                            side, edge, pick_prob, pick_odds = o['player1'], edge_home, p_home, b_home
                        elif edge_away >= FD_ML_EDGE and edge_away > edge_home:
                            side, edge, pick_prob, pick_odds = o['player2'], edge_away, p_away, b_away
                        if side and pick_prob is not None and pick_prob >= FD_ML_DOG_FLOOR:
                            bkey = 'tt_ba_ml:%s:%s:%s' % (ev['id'], bk_key, _norm(side))
                            if bkey not in known:
                                am = _dec_to_am(pick_odds)
                                rows.append({
                                    'key': bkey, 'event_id': ev['id'], 'league': 'tt',
                                    'match': '%s v %s' % (o['player1'], o['player2']),
                                    'ga': o['player1'], 'gb': o['player2'],
                                    'market': 'Moneyline', 'side': side,
                                    'elo': max(o.get('elo1') or 0, o.get('elo2') or 0),
                                    'edge': round(edge, 4), 'price_am': am,
                                    'stake': _kelly_stake(_ml_cal_prob(pick_prob), am),
                                    'model': 'deucelab', 'status': 'open', 'book': bk_key,
                                    'placed': time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime()),
                                    'start': o.get('start'),
                                })

    if rows:
        # Dedupe on a STABLE signature, not on the key — FanDuel/BetsAPI rotate
        # event_ids between cycles, so the same match+side would otherwise
        # re-emit as a "new" pick every ~10 min. Also skip any pick whose key is
        # already marked PLACED on the board (the user's bookkeeper), so a bet
        # they logged never re-surfaces.
        # Signature = (player pair, market, side, ~start time). Including start
        # time means a LATER rematch between the same two players on the same
        # side is still treated as a fresh pick, not wrongly suppressed.
        def _start_bucket(iso):
            """ISO start -> 30-min bucket. Book times drift a couple minutes
            between pulls, so bucket to ~30 min so the same fixture stays one
            identity while a genuinely later rematch gets a different bucket."""
            try:
                t = dt.datetime.fromisoformat((iso or '').replace('Z', '+00:00'))
                return int(t.timestamp() // 1800)
            except Exception:
                return None

        def _sig(o):
            pair = frozenset([_norm(o.get('ga') or ''), _norm(o.get('gb') or '')])
            side = re.sub(r'\s+', ' ', (o.get('side') or '')).strip().lower()
            return (pair, (o.get('market') or '').lower(), side, o.get('book') or 'fanduel', _start_bucket(o.get('start')))

        seen_sigs = {_sig(o) for o in ledger}  # everything already journaled
        # board placed ledger (local mirror + live board)
        try:
            bp = {}
            mp = '/opt/data/pipeline-data/bestbook_placed_mirror.json'
            if os.path.exists(mp):
                bp.update(json.load(open(mp)))
            bp.update((json.loads(urllib.request.urlopen(
                'https://picks-pipeline-e1ac.onrender.com/board',
                timeout=10).read().decode()) or {}).get('bestbook_placed') or {})
            placed_keys = set(bp.keys())
        except Exception:
            placed_keys = set()

        fresh = []
        for r in rows:
            s = _sig(r)
            if s in seen_sigs:
                continue  # already journaled (event-id rotation dedupe)
            seen_sigs.add(s)
            # board-placed check: the board keys are market/scored ids, not our
            # signature; match loosely by event_id + any ledger key overlap
            if r.get('key') in placed_keys:
                continue
            fresh.append(r)
        rows = fresh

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
        stake = float(o.get('stake') or 5.0)
        # pnl uses the real American price, not an even-money assumption
        dec = _am_to_dec(o.get('price_am'))
        win_pnl = round(stake * (dec - 1.0), 2) if dec else round(stake, 2)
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
                o['pnl'] = win_pnl if o['status'] == 'win' else -stake
        elif o['market'] == 'Exact Number of Games':
            # side is 'Exactly N games'; win iff total games played == N
            mN = re.search(r'Exactly\s+(\d)\s+games', o.get('side') or '')
            if mN:
                want = int(mN.group(1))
                o['status'] = 'win' if games == want else 'loss'
            else:
                # legacy 'Exactly 3 games' rows without the number parse
                o['status'] = 'win' if games == 3 else 'loss'
            o['pnl'] = win_pnl if o['status'] == 'win' else -stake
        elif o['market'] == 'Moneyline':
            # win if the player we bet (side) won the match
            picked = _norm(o.get('side'))
            a, b = _norm(f.get('player_a')), _norm(f.get('player_b'))
            if picked == a:
                won = sa > sb
            elif picked == b:
                won = sb > sa
            else:
                continue  # can't map the picked player to the result
            o['status'] = 'win' if won else 'loss'
            o['pnl'] = win_pnl if won else -stake
        o['final'] = '%d-%d (%d pts)' % (sa, sb, total)
        changed += 1
    # expire open picks whose result window has passed (tipmanager only retains a
    # few days, and a TT game not settled within STALE_HOURS almost certainly never
    # will — missed result, name mismatch, or a cancelled match). Without this the
    # ledger leaks 'open' rows forever (the Dec-1 orphan backlog).
    _now = time.time()
    for o in rows:
        if o.get('status') != 'open':
            continue
        try:
            _st = dt.datetime.fromisoformat(str(o.get('start') or '').replace('Z', '+00:00')).timestamp()
        except (ValueError, TypeError):
            continue
        if _now - _st > STALE_HOURS * 3600:
            o['status'] = 'expired'
            o['pnl'] = 0.0
            o['note'] = ((o.get('note') or '').rstrip() + ' [expired: no tipmanager result after %dh]' % STALE_HOURS)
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
