#!/usr/bin/env python
"""paper_2k_line.py — PAPER-trade two 2K line-rule variants (no board impact).

V1: OVER when line in [100,105); UNDER when line > 110.   (current rule, no EV bar)
V2: OVER when line in [100,110); UNDER when line > 110.   (widened over band)

Both variants are logged to separate ledgers and settled against BetsAPI ended
events -- purely for comparing the two rules. The live 2K gate is untouched by
this script. Run `pick` (every cycle) + `settle` + `report`.

Ledger: history/paper_2k_v1.jsonl and history/paper_2k_v2.jsonl
"""
import json, os, re, sys, time

HERE = os.path.dirname(os.path.abspath(__file__))
if HERE not in sys.path:
    sys.path.insert(0, HERE)   # scheduler runs with -I, which strips the script dir from sys.path

from self_2k_ou import fd_nba_totals
from esb_bb_picker import fetch_ended, _grade, _tags, TOK, LEAGUE

HIST = os.environ.get('SCORER_HISTORY_DIR') or os.path.join(HERE, 'history')
V1_LEDGER = os.path.join(HIST, 'paper_2k_v1.jsonl')
V2_LEDGER = os.path.join(HIST, 'paper_2k_v2.jsonl')
MATCH_WINDOW_S = 600
EXPIRE_AFTER_S = 30 * 3600

# variant definitions: (over_lo, over_hi, under_lo) — OVER on [over_lo, over_hi), UNDER on > under_lo
VARIANTS = {
    'v1': (100.0, 105.0, 110.0),
    'v2': (100.0, 110.0, 110.0),
}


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
            # determine side by the line rule
            if ov_lo <= line < ov_hi:
                ou, dec = 'O', tot.get('over')
            elif line > un_lo:
                ou, dec = 'U', tot.get('under')
            else:
                continue
            if dec is None:
                continue
            key = (escid, ou)
            if key in known:
                continue
            am = 100 * (dec - 1) if dec >= 2 else round(-100 / (dec - 1))
            ledger.append({
                'variant': vname, 'market': 'TOTAL', 'key': 'paper%s:%s:%s' % (vname, escid, ou),
                'event_id': escid, 'tag_a': tag_a, 'tag_b': tag_b,
                'line': line, 'ou': ou, 'side': ('Over %s' if ou == 'O' else 'Under %s') % line,
                'dec_odds': round(dec, 3), 'price_am': am,
                'tip_iso': tot.get('tip_iso'), 'start_ts': tot.get('tip_ts'),
                'status': 'open', 'at': time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime()),
            })
            known.add(key)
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
                    o['pnl'] = (round((o.get('stake', 20) if o.get('stake') else 20) * (o.get('dec_odds') - 1), 2)
                               if res == 'win' else (-(o.get('stake', 20) if o.get('stake') else 20) if res == 'loss' else 0))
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
        n = len(s)
        wins = sum(1 for o in s if o.get('result') == 'win')
        losses = sum(1 for o in s if o.get('result') == 'loss')
        pushes = sum(1 for o in s if o.get('result') == 'push')
        # flat $20 stake for comparison
        flat = sum(20 * (o.get('dec_odds', 1) - 1) if o.get('result') == 'win' else -20
                   for o in s if o.get('result') != 'push')
        staked = 20 * (wins + losses)
        roi = flat / staked * 100 if staked else 0
        print('paper2k %s: %d settled  %dW-%dL-%dP  win%%=%.0f  flat$20=%+.1f  ROI=%+.1f%%'
              % (vname.upper(), n, wins, losses, pushes,
                 wins / (wins + losses) * 100 if (wins + losses) else 0, flat, roi))


if __name__ == '__main__':
    cmd = sys.argv[1] if len(sys.argv) > 1 else 'cycle'
    if cmd == 'cycle':
        pick()
        settle()
    else:
        {'pick': pick, 'settle': settle, 'report': report}.get(cmd, pick)()
