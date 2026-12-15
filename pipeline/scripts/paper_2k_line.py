#!/usr/bin/env python3
"""paper_2k_line.py — PAPER-trade two 2K line-rule variants (V1, V2).

SELF-CONTAINED / numpy-free: inlines the FanDuel 2K totals fetch + BetsAPI settlement
instead of importing self_2k_ou / esb_bb_picker (which pull numpy + the ridge engine).
That lets it run in the SANDBOX without costing the Render site any of its 512MB.

V1: OVER when line in [100,105); UNDER when line > 110.
V2: OVER when line in [100,110); UNDER when line > 110.
Market = FanDuel 2K eBasketball totals (coupon 34936). Settlement vs BetsAPI ended
events (sport_id 18, league 25067). Paper only — no orders, no board push.

  python3 paper_2k_line.py cycle    # pick + settle
  python3 paper_2k_line.py report
"""
import datetime as dt
import json, os, re, sys, time, urllib.request

HERE = os.path.dirname(os.path.abspath(__file__))
HIST = os.environ.get('SCORER_HISTORY_DIR') or os.path.join(HERE, 'history')
V1_LEDGER = os.path.join(HIST, 'paper_2k_v1.jsonl')
V2_LEDGER = os.path.join(HIST, 'paper_2k_v2.jsonl')

FD_ACC = 'FhMFpcPWXMeyZxOx'
FD_URL = ('https://sbapi.nj.sportsbook.fanduel.com/api/content-managed-page'
          '?_ak=%s&eventTypeId=7522&page=SPORT&timezone=US/Eastern' % FD_ACC)
FD_TTL = 240.0
TOK = (os.environ.get('BETSAPI_KEY') or '').strip()
LEAGUE = 25067
TAG = re.compile(r'^(.*?)\s*\((.+?)\)$')
MATCH_WINDOW_S = 600
EXPIRE_AFTER_S = 30 * 3600
UA = {'User-Agent': 'Mozilla/5.0 Chrome/120 Safari/537.36', 'Accept': 'application/json'}

# (over_lo, over_hi, under_lo): OVER on [over_lo, over_hi), UNDER on > under_lo
VARIANTS = {'v1': (100.0, 105.0, 110.0), 'v2': (100.0, 110.0, 110.0)}


def _get(url, tries=3):
    for i in range(tries):
        try:
            req = urllib.request.Request(url, headers=UA)
            return json.loads(urllib.request.urlopen(req, timeout=25).read())
        except Exception:
            if i == tries - 1:
                return {}
            time.sleep(1.5)
    return {}


_FD = {'at': 0.0, 'out': {}}


def fd_nba_totals():
    """{pair: {'line','over','under','event_id','tip_iso','tip_ts'}} from coupon 34936,
    pre-match OPEN only; `over`/`under` are DECIMAL prices."""
    if _FD['out'] and time.time() - _FD['at'] < FD_TTL:
        return _FD['out']
    out = {}
    try:
        raw = _get(FD_URL)
        mk = raw.get('attachments', {}).get('markets', {}) or {}
        coup = (raw.get('layout', {}).get('coupons', {}) or {}).get('34936') or {}
        for disp in coup.get('display') or []:
            for r in disp.get('rows') or []:
                als, tot, event_id, tip_iso = set(), {}, r.get('eventId'), None
                for mid in (r.get('marketIds') or []):
                    m = mk.get(mid) or {}
                    mname = m.get('marketName') or ''
                    if 'moneyline' in mname.lower():
                        if m.get('inPlay') or (m.get('marketStatus') not in (None, 'OPEN')):
                            als = set()
                            break
                        for x in (m.get('runners') or []):
                            mm = re.search(r'\(([A-Za-z0-9]+)\)\s*$', (x.get('runnerName') or '').strip())
                            if mm:
                                als.add(mm.group(1).upper())
                    elif 'total' in mname.lower():
                        if m.get('inPlay') or (m.get('marketStatus') not in (None, 'OPEN')):
                            tot = {}
                            continue
                        line = over = under = None
                        tip_iso = m.get('marketTime') or tip_iso
                        for x in (m.get('runners') or []):
                            nm = (x.get('runnerName') or '').strip().lower()
                            p = ((x.get('winRunnerOdds') or {}).get('americanDisplayOdds') or {}).get('americanOdds')
                            try:
                                hc = float(x.get('handicap') or 0)
                            except (TypeError, ValueError):
                                hc = 0.0
                            if p in (None, ''):
                                continue
                            am = float(p)
                            dec = 1 + am / 100.0 if am > 0 else (1 + 100.0 / abs(am) if am < 0 else None)
                            if nm.startswith('over'):
                                line, over = (hc or line), dec
                            elif nm.startswith('under'):
                                line, under = (hc or line), dec
                        if line and over and under:
                            tot = {'line': float(line), 'over': over, 'under': under}
                if len(als) == 2 and tot:
                    tip_ts = None
                    if tip_iso:
                        try:
                            tip_ts = dt.datetime.strptime(tip_iso[:19], '%Y-%m-%dT%H:%M:%S').replace(tzinfo=dt.timezone.utc).timestamp()
                        except Exception:
                            tip_ts = None
                    tot.update({'event_id': event_id, 'tip_iso': tip_iso, 'tip_ts': tip_ts})
                    out[tuple(sorted(als))] = tot
    except Exception as e:
        print('fd_nba_totals err:', e)
    _FD['out'] = out
    _FD['at'] = time.time()
    return out


def fetch_ended(depth_pages=4):
    """newest ended league-25067 events, for settlement matching."""
    out = []
    for page in range(1, depth_pages + 1):
        d = _get('https://api.betsapi.com/v1/events/ended?token=%s&sport_id=18&league_id=%s&page=%d'
                 % (TOK, LEAGUE, page))
        rs = d.get('results') or []
        if not rs:
            break
        out += rs
        time.sleep(0.5)
    return out


def _tags(name):
    m = TAG.match((name or '').strip())
    return (m.group(1).strip(), m.group(2).strip()) if m else (None, None)


def _grade(o, ev):
    """win/loss/push for a TOTAL pick vs a matched BetsAPI ended event."""
    hm = (ev.get('home') or {}).get('name') or ''
    aw = (ev.get('away') or {}).get('name') or ''
    if not hm or not aw or not ev.get('ss') or '-' not in ev['ss']:
        return None
    try:
        hs, as_ = (int(x) for x in ev['ss'].split('-'))
    except Exception:
        return None
    ht, at = _tags(hm)[1], _tags(aw)[1]
    if not ht or not at:
        return None
    tot = hs + as_
    if tot == float(o['line']):
        return 'push'
    over = tot > float(o['line'])
    return 'win' if over == (o['ou'] == 'O') else 'loss'


def _load(path):
    if not os.path.exists(path):
        return []
    out = []
    for l in open(path):
        l = l.strip()
        if l.startswith('{'):
            try:
                out.append(json.loads(l))
            except Exception:
                pass
    return out


def _save(path, rows):
    with open(path, 'w', encoding='utf-8') as f:
        for r in rows:
            f.write(json.dumps(r) + '\n')


def pick():
    fd = fd_nba_totals()
    if not fd:
        print('paper2k: no FD totals')
        return
    for vname, (ov_lo, ov_hi, un_lo) in VARIANTS.items():
        path = V1_LEDGER if vname == 'v1' else V2_LEDGER
        ledger = _load(path)
        known = {(o.get('event_id'), o.get('ou')) for o in ledger}
        for pair, tot in fd.items():
            line = tot.get('line')
            tag_a, tag_b = pair
            escid = tot.get('event_id')
            if ov_lo <= line < ov_hi:
                ou, dec = 'O', tot.get('over')
            elif line > un_lo:
                ou, dec = 'U', tot.get('under')
            else:
                continue
            if dec is None or (escid, ou) in known:
                continue
            am = round(100 * (dec - 1)) if dec >= 2 else round(-100 / (dec - 1))
            ledger.append({
                'variant': vname, 'market': 'TOTAL', 'key': 'paper%s:%s:%s' % (vname, escid, ou),
                'event_id': escid, 'tag_a': tag_a, 'tag_b': tag_b,
                'line': line, 'ou': ou, 'side': ('Over %s' if ou == 'O' else 'Under %s') % line,
                'dec_odds': round(dec, 3), 'price_am': am,
                'tip_iso': tot.get('tip_iso'), 'start_ts': tot.get('tip_ts'),
                'status': 'open', 'at': time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime()),
            })
            known.add((escid, ou))
        _save(path, ledger)
        print('paper2k %s: %d open picks logged' % (vname.upper(), len(ledger)))


def settle():
    ended = fetch_ended()
    now = time.time()
    for vname in ('v1', 'v2'):
        path = V1_LEDGER if vname == 'v1' else V2_LEDGER
        ledger = _load(path)
        if not ledger:
            continue
        settled = expired = 0
        for o in ledger:
            if o.get('status') != 'open':
                continue
            want = {o.get('tag_a'), o.get('tag_b')}
            best, bd = None, None
            for ev in ended:
                hm = (ev.get('home') or {}).get('name') or ''
                aw = (ev.get('away') or {}).get('name') or ''
                if {_tags(hm)[1], _tags(aw)[1]} != want:
                    continue
                d = abs(int(ev.get('time') or 0) - (o.get('start_ts') or 0))
                if d <= MATCH_WINDOW_S and (bd is None or d < bd):
                    best, bd = ev, d
            if best is not None:
                res = _grade(o, best)
                if res:
                    o['status'] = 'settled'
                    o['result'] = res
                    try:
                        hs, as_ = (int(x) for x in best['ss'].split('-'))
                        o['final'] = '%d-%d' % (hs, as_)
                    except Exception:
                        pass
                    o['pnl'] = round(20 * (o.get('dec_odds') - 1), 2) if res == 'win' else (-20 if res == 'loss' else 0)
                    settled += 1
                    continue
            if now - (o.get('start_ts') or 0) > EXPIRE_AFTER_S:
                o['status'] = 'expired'
                o['pnl'] = 0
                expired += 1
        _save(path, ledger)
        print('paper2k %s: settled %d, expired %d' % (vname.upper(), settled, expired))


def report():
    for vname in ('v1', 'v2'):
        path = V1_LEDGER if vname == 'v1' else V2_LEDGER
        ledger = _load(path)
        s = [o for o in ledger if o.get('status') == 'settled']
        wins = sum(1 for o in s if o.get('result') == 'win')
        losses = sum(1 for o in s if o.get('result') == 'loss')
        pushes = sum(1 for o in s if o.get('result') == 'push')
        n = wins + losses
        flat = sum(20 * (o.get('dec_odds', 1) - 1) if o.get('result') == 'win' else -20 for o in s if o.get('result') != 'push')
        roi = flat / (20 * n) * 100 if n else 0
        print('paper2k %s: %d settled  %dW-%dL-%dP  win%%=%.0f  flat$20=%+.1f  ROI=%+.1f%%'
              % (vname.upper(), len(s), wins, losses, pushes,
                 wins / n * 100 if n else 0, flat, roi))


if __name__ == '__main__':
    cmd = sys.argv[1] if len(sys.argv) > 1 else 'cycle'
    if cmd == 'cycle':
        pick()
        settle()
    elif cmd == 'report':
        report()
    else:
        pick()
