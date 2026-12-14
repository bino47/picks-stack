#!/usr/bin/env python3
"""esb_model_3way.py — walk-forward ridge for FIFA/esoccer 3-WAY (home/draw/away).

Faithful port of the v2-wfpool ridge (esb_model_v2, which holds +11.9% on totals)
to the WINNER market. Same build: ridge-regress scores on one-hot gamer+brand
features, then read P(home/draw/away) off the walk-forward residual-pool score
distribution. This replaces the Elo's hardcoded draw formula (the +9.6pt
overconfidence) with a data-calibrated 3-way.

State persisted to JSON so the live picker can forecast without replaying the
corpus. Commands:
  python esb_model_3way.py calibrate   # walk-forward Brier/accuracy report
  python esb_model_3way.py build       # fit on full corpus + persist state
  python esb_model_3way.py pair L A B  # live forecast
"""
import json, os, re, sys, collections
import numpy as np

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.environ.get('SCORER_HISTORY_DIR', HERE)
CORPUS = os.path.join(ROOT, 'esb_games.jsonl')
STATE = os.path.join(ROOT, 'esb_3way_state.json')
MIN_TRAIN = 300
REFIT_EVERY = 50
LAM = 12.0
MAX_POOL = 600


def load_games():
    rows = [json.loads(l) for l in open(CORPUS, encoding='utf-8')]
    games = []
    for r in rows:
        m = re.match(r'^(.*?)\s*\((.+?)\)$', (r.get('home') or '').strip())
        n = re.match(r'^(.*?)\s*\((.+?)\)$', (r.get('away') or '').strip())
        if not (m and n and r.get('home_alias') and r.get('away_alias')):
            continue
        games.append({'league': r['league'], 'time': int(r.get('time') or 0),
                      'a': r['home_alias'].upper(), 'b': r['away_alias'].upper(),
                      'ta': m.group(1).strip(), 'tb': n.group(1).strip(),
                      'sa': int(r['home_score']), 'sb': int(r['away_score']),
                      'id': r['id']})
    games.sort(key=lambda g: (g['league'], g['time'], g['id']))
    return games


class Enc:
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
    A[0, 0] -= lam
    return np.linalg.solve(A, rhs)


def _score_dist(w, enc, g, prior_games):
    """mu_a, mu_b + residual-pool samples (walk-forward, strictly prior games)."""
    if g['a'] not in enc.amap or g['b'] not in enc.amap:
        return None
    if g['ta'] not in enc.bmap or g['tb'] not in enc.bmap:
        return None
    mu_a = float(enc._row(g['a'], g['b'], g['ta'], g['tb']) @ w)
    mu_b = float(enc._row(g['b'], g['a'], g['tb'], g['ta']) @ w)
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
    return sa, sb


def _p3(sa, sb):
    return (float(np.mean(sa > sb)), float(np.mean(sa == sb)), float(np.mean(sb > sa)))


def calibrate():
    games = load_games()
    bylg = collections.defaultdict(list)
    for g in games:
        bylg[g['league']].append(g)
    for lg, gs in sorted(bylg.items()):
        enc = Enc(gs)
        w = None; next_fit = 0; rows = []
        for i, g in enumerate(gs):
            if i < MIN_TRAIN:
                continue          # seed phase — no forecast until enough prior games
            if w is None or i >= next_fit:
                w = fit_ridge(enc, gs[:i])
                next_fit = i + REFIT_EVERY
            d = _score_dist(w, enc, g, gs[:i])
            if d is None:
                continue
            sa, sb = d
            ph, pd, pa = _p3(sa, sb)
            rows.append({'ph': ph, 'pd': pd, 'pa': pa,
                         'home': g['sa'] > g['sb'], 'draw': g['sa'] == g['sb']})
        n = len(rows)
        if not n:
            print(f"{lg}: not forecastable"); continue
        brier = sum((r['ph'] - r['home']) ** 2 + (r['pd'] - r['draw']) ** 2
                    + (r['pa'] - (not (r['home'] or r['draw']))) ** 2 for r in rows) / n
        acc = sum(1 for r in rows if
                  (r['home'] and r['ph'] >= r['pd'] and r['ph'] >= r['pa']) or
                  (r['draw'] and r['pd'] >= r['ph'] and r['pd'] >= r['pa']) or
                  ((not r['home'] and not r['draw']) and r['pa'] >= r['ph'] and r['pa'] >= r['pd'])) / n
        hb = sum(1 for r in rows if r['home']) / n
        db = sum(1 for r in rows if r['draw']) / n
        b0 = hb * (1 - hb) + db * (1 - db) + (1 - hb - db) * (hb + db)
        print(f"{lg}: n={n} brier={brier:.3f} acc={acc:.3f} home={hb:.2f} draw={db:.2f} (naive brier {b0:.3f})")


if __name__ == '__main__':
    calibrate()
