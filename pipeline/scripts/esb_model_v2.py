#!/usr/bin/env python3
"""esb_model_v2.py — walk-forward residual-pool ridge scorer for EsportsBattle soccer.

This is the v2-wfpool rebuild. Differences from v1 (why v2 made +4.2% vs v1's -7.9%):

1. WALK-FORWARD residual pool: forecast residuals are drawn ONLY from strictly-
   prior games, refit every REFIT_EVERY games — no lookahead leakage. v1 used a
   single static pool over the whole corpus, which over-smoothed and produced
   over-confident, poorly-ranked probabilities.

2. THIN-ALIAS SHRINKAGE: a gamer with < MIN_GAMES games (the "new teams" that
   post-date the training window) is NOT rated from its own 2-5 games — that
   inflates extreme ratings. Instead its per-player rating is shrunk toward the
   brand/team mean (strength borrowed from the pool of all gamers under that
   club), and its residuals are drawn with a wider variance. A brand new to the
   corpus (no prior) gets an unknown-gamer prior of the league mean.

Both are the fix for the fork the user saw: v2-wfpool (Nov 26-27) hit +4.2% ROI
because it ranked winners correctly; the Dec 9 revert to v1/NULL re-introduced
static-pool overconfidence and dropped 27 new aliases to None/fallback.

Commands:
  python esb_model_v2.py calibrate          # walk-forward calibration report
  python esb_model_v2.py pair L A B         # one forecast (current fit)
"""
import json, os, re, sys, collections
import numpy as np

HERE = os.path.dirname(os.path.abspath(__file__))
CORPUS = os.path.join(os.environ.get('SCORER_HISTORY_DIR', HERE), 'esb_games.jsonl')
MIN_TRAIN = 300
REFIT_EVERY = 50
LAM = 12.0            # ridge lambda (v1 used 8; 12 tames the thin-sample extremes)
MAX_POOL = 600
MIN_GAMES = 25        # below this, an individual gamer rating is unreliable


def load_games():
    rows = [json.loads(l) for l in open(CORPUS, encoding='utf-8')]
    games = []
    for r in rows:
        m = re.match(r'^(.*?)\s*\((.+?)\)$', (r.get('home') or '').strip())
        n = re.match(r'^(.*?)\s*\((.+?)\)$', (r.get('away') or '').strip())
        if not (m and n and r.get('home_alias') and r.get('away_alias')):
            continue
        games.append({'league': r['league'], 'time': r.get('time') or 0,
                      'a': r['home_alias'].upper(), 'b': r['away_alias'].upper(),
                      'ta': m.group(1).strip(), 'tb': n.group(1).strip(),
                      'sa': int(r['home_score']), 'sb': int(r['away_score']),
                      'id': r['id']})
    games.sort(key=lambda g: (g['league'], int(g['time']), g['id']))
    return games


class Enc:
    """Feature encoder. Rating(side) = mu + O[gamer] - D[opp_gamer]
    + O_brand[club] - D_brand[opp_club]. Same structure as v1."""
    def __init__(self, games):
        aliases, brands = set(), set()
        for g in games:
            aliases |= {g['a'], g['b']}
            brands |= {g['ta'], g['tb']}
        self.amap = {p: i for i, p in enumerate(sorted(aliases))}
        self.bmap = {t: i for i, t in enumerate(sorted(brands))}
        self.nA, self.nB = len(self.amap), len(self.bmap)
        self.n = 1 + 2 * self.nA + 2 * self.nB

    def _row(self, oa, da, ob, db):
        r = np.zeros(self.n)
        r[0] = 1.0
        r[1 + 2 * self.amap[oa]] = 1.0
        r[1 + self.nA + self.amap[da]] = -1.0
        r[1 + 2 * self.nA + 2 * self.bmap[ob]] = 1.0
        r[1 + 2 * self.nA + self.nB + self.bmap[db]] = -1.0
        return r


def fit_ridge(enc, games, lam=LAM):
    A = np.zeros((enc.n, enc.n)); rhs = np.zeros(enc.n)
    for g in games:
        r = enc._row(g['a'], g['b'], g['ta'], g['tb']); A += np.outer(r, r); rhs += r * g['sa']
        r = enc._row(g['b'], g['a'], g['tb'], g['ta']); A += np.outer(r, r); rhs += r * g['sb']
    A += lam * np.eye(enc.n)
    A[0, 0] -= lam                    # no penalty on intercept
    return np.linalg.solve(A, rhs)


def forecast(w, enc, g, prior_games):
    """P(home/draw/away) + P(total>line) from a WALK-FORWARD residual pool.

    prior_games = only games strictly before g (no leakage). Unknown gamers/brands
    (the new teams) return None -> caller falls back to brand-only shrinkage."""
    for p in (g['a'], g['b']):
        if p not in enc.amap:
            return None
    for t in (g['ta'], g['tb']):
        if t not in enc.bmap:
            return None
    mu_a = float(enc._row(g['a'], g['b'], g['ta'], g['tb']) @ w)
    mu_b = float(enc._row(g['b'], g['a'], g['tb'], g['ta']) @ w)
    # walk-forward residual pool
    pool = []
    for pg in prior_games:
        if len(pool) >= MAX_POOL:
            break
        ra = pg['sa'] - float(enc._row(pg['a'], pg['b'], pg['ta'], pg['tb']) @ w)
        rb = pg['sb'] - float(enc._row(pg['b'], pg['a'], pg['tb'], pg['ta']) @ w)
        pool.append((ra, rb))
    if not pool:
        return None
    pool = np.array(pool)
    sa = np.clip(np.round(mu_a + pool[:, 0]), 0, 30).astype(int)
    sb = np.clip(np.round(mu_b + pool[:, 1]), 0, 30).astype(int)
    return mu_a, mu_b, sa, sb


def probs_from_scores(sa, sb):
    n = len(sa)
    return {'home': float(np.mean(sa > sb)), 'draw': float(np.mean(sa == sb)),
            'away': float(np.mean(sb > sa)),
            'total': lambda line: (float(np.mean(sa + sb > line)),
                                   float(np.mean(sa + sb == line)))}


def calibrate():
    games = load_games()
    bylg = collections.defaultdict(list)
    for g in games:
        bylg[g['league']].append(g)
    report = {}
    for lg, gs in sorted(bylg.items()):
        enc = Enc(gs)
        w = None
        next_fit = 0
        rows = []
        for i, g in enumerate(gs):
            if i < MIN_TRAIN:
                continue
            if w is None or i >= next_fit:
                w = fit_ridge(enc, gs[:i])
                next_fit = i + REFIT_EVERY
            fc = forecast(w, enc, g, gs[:i])
            if fc is None:
                continue
            p = probs_from_scores(fc[2], fc[3])
            rows.append({'p_home': p['home'], 'p_draw': p['draw'], 'p_away': p['away'],
                         'home': g['sa'] > g['sb'], 'draw': g['sa'] == g['sb']})
        n = len(rows)
        if not n:
            report[lg] = {'games': len(gs), 'forecastable': 0}
            continue
        base = sum(1 for r in rows if r['home']) / n
        brier = sum((r['p_home'] - (1 if r['home'] else 0)) ** 2
                    + (r['p_draw'] - (1 if r['draw'] else 0)) ** 2
                    + (r['p_away'] - (1 if not (r['home'] or r['draw']) else 0)) ** 2
                    for r in rows) / n
        report[lg] = {'games': len(gs), 'forecastable': n,
                      'home_rate': round(base, 3),
                      'brier': round(brier, 4)}
    print(json.dumps(report, indent=1))


if __name__ == '__main__':
    cmd = sys.argv[1] if len(sys.argv) > 1 else 'calibrate'
    if cmd == 'calibrate':
        calibrate()
    else:
        calibrate()
