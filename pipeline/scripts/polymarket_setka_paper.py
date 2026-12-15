#!/usr/bin/env python3
"""polymarket_setka_paper.py — PAPER-trade DeuceLab's Setka Cup edge against
Polymarket US moneyline, forward-graded to CALIBRATE DeuceLab's win% vs realized.

Mechanism: DeuceLab publishes a calibrated Setka Cup win% + pred_total (keyless,
deucelab.io homepage RSC). Polymarket US lists the SAME matches (Setka Cup
Ukraine/Czechia/Moldova + WTT) with probability-priced moneyline markets on
gateway.polymarket.us/v1/events/slug/<slug>. This cross-checks DeuceLab win% vs the
Polymarket de-vigged implied, paper-logs the side where the edge clears the bar, and
scores it when the market resolves — so we calibrate how much of DeuceLab's edge is
real (it over-claims; ~58% headline accuracy) before any real money.

Paper only — no orders. Runs in the SANDBOX (not the render site — keeps its 512MB free).

  python3 polymarket_setka_paper.py pick     # fetch + cross-check + log edges
  python3 polymarket_setka_paper.py settle   # grade open picks vs resolved winners
  python3 polymarket_setka_paper.py report   # summary
  python3 polymarket_setka_paper.py cycle    # pick + settle

Slug discovery: Polymarket US's sports feed has no clean REST list endpoint (the
gateway /v1/events returns an unrelated 'aec' default; tag filters are ignored), so
the match slugs are held in <HIST>/polymarket_setka_slugs.txt (one per line), refreshed
by a browser scrape of polymarket.us/sports/table-tennis. Re-scrape to refresh.
"""
import datetime as dt
import json, os, re, sys, time, urllib.request

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
import deucelab_tt_picker as _du

HIST = os.environ.get('SCORER_HISTORY_DIR') or os.path.join(HERE, 'history')
LEDGER = os.path.join(HIST, 'polymarket_setka_paper.jsonl')
SLUGFILE = os.path.join(HIST, 'polymarket_setka_slugs.txt')
EDGE_BAR = 0.05          # min DeuceLab-vs-Poly edge (5 pct-pt) to paper-bet a side
STAKE = 10.0             # flat paper stake per pick (for the calibration tally)
GW = 'https://gateway.polymarket.us'
UA = {'User-Agent': 'Mozilla/5.0', 'Accept': 'application/json'}


def _get(url, tries=3):
    for i in range(tries):
        try:
            req = urllib.request.Request(url, headers=UA)
            return json.loads(urllib.request.urlopen(req, timeout=25).read())
        except Exception:
            if i == tries - 1:
                return {}
            time.sleep(1.2)
    return {}


def words_of(n):
    return set(re.sub(r'[^a-z ]', ' ', (n or '').lower()).split())


def deuce_map():
    _du.DEU_PAGE = 'https://deucelab.io/?_rsc=1vx91'   # homepage = Setka Cup (NOT tt-elite)
    d = {}
    for o in _du.deuce_predictions():
        d[frozenset(words_of(o['player1']) | words_of(o['player2']))] = o
    return d


def read_slugs():
    if not os.path.exists(SLUGFILE):
        return []
    return [l.strip() for l in open(SLUGFILE) if l.strip() and not l.startswith('#')]


def moneyline(ev):
    for m in ev.get('markets', []):
        q = (m.get('question') or '').lower()
        if 'will win' in q or m.get('sportsMarketType') == 'MONEYLINE':
            try:
                out = json.loads(m.get('outcomes') or '[]')
                px = [float(p) for p in json.loads(m.get('outcomePrices') or '[]')]
            except Exception:
                continue
            if len(out) >= 2 and len(px) >= 2:
                return dict(zip(out, px)), m
    return None, None


def _load():
    if not os.path.exists(LEDGER):
        return []
    out = []
    for l in open(LEDGER):
        l = l.strip()
        if l.startswith('{'):
            try:
                out.append(json.loads(l))
            except Exception:
                pass
    return out


def _save(rows):
    with open(LEDGER, 'w', encoding='utf-8') as f:
        for r in rows:
            f.write(json.dumps(r) + '\n')


def pick():
    du = deuce_map()
    if not du:
        print('deuce: no predictions')
        return
    ledger = _load()
    known = {(r.get('slug'), r.get('side')) for r in ledger}
    slugs = read_slugs()
    new = 0
    for slug in slugs:
        try:
            ev = _get(f'{GW}/v1/events/slug/{slug}').get('event') or {}
        except Exception:
            continue
        if ev.get('live') or ev.get('ended'):
            continue  # pre-match only
        price, m = moneyline(ev)
        if not price or not m:
            continue
        ewords = set()
        for o in price:
            ewords |= words_of(o)
        best, best_ov = None, 0
        for key, val in du.items():
            ov = len(ewords & key)
            if ov > best_ov:
                best, best_ov = val, ov
        if not best or best_ov < max(2, len(ewords) - 1):
            continue
        d1 = float(best.get('prob1') or 0) / 100.0
        d2 = float(best.get('prob2') or 0) / 100.0 or (1 - d1)
        if not (0 < d1 < 1) or not (0 < d2 < 1):
            continue
        def side_of(name):
            w = words_of(name)
            w1 = words_of(best['player1']); w2 = words_of(best['player2'])
            return 1 if len(w & w1) >= len(w & w2) else 2
        t = sum(price.values())
        # paper-log the DeuceLab-FAVORED side (one row per match) for calibration —
        # we log every matched pre-match game (not just edge>bar) so the settle builds
        # a realized-vs-DeuceLab curve, which is the whole point before real money.
        fav_side = fav_dp = fav_imp = fav_raw = fav_edge = None
        for o, p in price.items():
            sd = side_of(o)
            dp = d1 if sd == 1 else d2
            imp = p / t if t else 0
            edge = dp - imp
            if fav_side is None or dp > fav_dp:
                fav_side, fav_dp, fav_imp, fav_raw, fav_edge = o, dp, imp, p, edge
        key = (slug, fav_side)
        if fav_side is None or key in known:
            continue
        entry = m.get('slug') or m.get('id')
        ledger.append({
            'key': '%s:%s' % (slug, sorted(words_of(fav_side))[0]),
            'slug': slug, 'side': fav_side, 'market_id': str(m.get('id')),
            'entry': entry, 'title': ev.get('title'),
            'deuce_p': round(fav_dp, 4), 'poly_imp': round(fav_imp, 4),
            'poly_raw': round(fav_raw, 4), 'edge': round(fav_edge, 4),
            'stake': STAKE, 'status': 'open',
            'start': ev.get('startDate'),
            'picked': time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime()),
        })
        known.add(key)
        new += 1
    _save(ledger)
    print('poly-setka: %d new paper picks (%d slugs, %d deuce pairs)' % (new, len(slugs), len(du)))


def settle():
    ledger = _load()
    changed = 0
    for r in ledger:
        if r.get('status') != 'open':
            continue
        slug = r.get('slug')
        try:
            ev = _get(f'{GW}/v1/events/slug/{slug}').get('event') or {}
        except Exception:
            continue
        price, m = moneyline(ev)
        if not price or not m:
            continue
        # resolved when the ML outcomes carry a '1' winner
        try:
            out = json.loads(m.get('outcomes') or '[]')
            px = json.loads(m.get('outcomePrices') or '[]')
        except Exception:
            continue
        if len(out) != len(px):
            continue
        winner = None
        for o, p in zip(out, px):
            try:
                if abs(float(p) - 1.0) < 1e-3:
                    winner = o
            except Exception:
                continue
        if winner is None:
            continue  # not resolved yet
        side = r.get('side')
        # side matches winner by fuzzy word overlap (transliteration safety)
        ww = words_of(winner); ws = words_of(side)
        won = len(ww & ws) >= max(1, min(len(ww), len(ws)) - 1)
        r['status'] = 'win' if won else ('loss' if not won else 'push')
        r['winner'] = winner
        dec = 1.0 / r.get('poly_raw', 0.5) if r.get('poly_raw') else 2.0
        r['pnl'] = round(STAKE * (dec - 1), 2) if won else -STAKE
        r['settled'] = time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime())
        changed += 1
    _save(ledger)
    print('poly-setka: settled %d' % changed)


def report():
    rows = _load()
    s = [r for r in rows if r.get('status') in ('win', 'loss')]
    w = sum(1 for r in s if r.get('status') == 'win')
    l = sum(1 for r in s if r.get('status') == 'loss')
    pnl = sum(r.get('pnl') or 0 for r in s)
    # calibration: realized win% vs avg deuce_p, bucketed
    print('poly-setka paper: %d picks, %d settled (%dW-%dL), pnl $%.2f' % (len(rows), len(s), w, l, pnl))
    if s:
        meanp = sum((r.get('deuce_p') or 0) for r in s) / len(s)
        print('  avg deuce_p %.1f%% vs realized %.1f%%' % (100 * meanp, 100 * w / (w + l)))
        # edge-bucket calibration
        buckets = {}
        for r in s:
            b = int((r.get('edge') or 0) * 1000) // 50 * 5  # 5pt buckets
            buckets.setdefault(b, [0, 0])
            buckets[b][0] += 1 if r.get('status') == 'win' else 0
            buckets[b][1] += 1
        for b in sorted(buckets):
            wb, nb = buckets[b]
            print('  edge %+d..%+dpt: %dW-%dL (%.0f%%)' % (b, b + 5, wb, nb - wb, 100 * wb / nb if nb else 0))


if __name__ == '__main__':
    cmd = sys.argv[1] if len(sys.argv) > 1 else 'cycle'
    if cmd == 'cycle':
        pick()
        settle()
    else:
        {'pick': pick, 'settle': settle, 'report': report}.get(cmd, pick)()
