#!/usr/bin/env python3
"""esb_model_h2h.py — walk-forward TOTALS model for h2h.gg esoccer (h2hggl8).

h2h.gg is a LOW-scoring esoccer league (mean 3.18 goals) with a wide player
scoring spread (1.13 -> 3.50 goals/game). That spread is the edge: a rolling
per-player goals-per-game (gpg) predicts over/under and beats the base rate,
strongest at the 3.5 line (67.4% correct vs 62% blind).

This is a TOTALS-only model (the h2h 3-way winner is symmetric 40/20/40 — no
home advantage — so it's gated separately). Loads results straight from the
h2hggl_recorder output (real_games.json, the live auto-updating source), NOT
esb_games.jsonl.

Commands:
  python esb_model_h2h.py calibrate   # walk-forward edge report
  python esb_model_h2h.py build       # persist gpg state
"""
import json, os, sys, collections
from datetime import datetime, timedelta

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.environ.get('SCORER_HISTORY_DIR', HERE)
# betsapi_feed + the grader write real_games.json under $ROOT/history/, but the
# pickers run with SCORER_HISTORY_DIR=$ROOT — so the gpg was reading a non-existent
# $ROOT/real_games.json and silently falling back to the 1.6 default (the over-bias).
SRC = os.path.join(ROOT, 'history', 'real_games.json')
SRC_ALT = os.path.join(ROOT, 'real_games.json')   # manual/cold-start fallback
STATE = os.path.join(ROOT, 'esb_h2h_state.json')
RECENT_DAYS = 7   # build gpg on a recent window so it tracks the current ~2.4-goal
                  # rate, not the older ~3.2-era (scoring regime changed 2026-12-07)


def load_games():
    """-> list of {a,b,sa,sb,start} for h2h fifa (h2hggl8 ONLY), sorted by start.

    The 'fifa' tag in real_games.json also carries EsportsBattle's HIGHER-scoring
    battle8/volta6 formats (betsapi_feed tags them 'fifa' too). Those inflate the
    gpg and drove the totals over-bias. Filter to h2hggl8 (FanDuel's pool) plus a
    recent window so the gpg tracks the current ~2-goal rate, not the older
    ~3.2-goal era."""
    if not os.path.exists(SRC) and not os.path.exists(SRC_ALT):
        return []
    src = SRC if os.path.exists(SRC) else SRC_ALT
    real = json.load(open(src, encoding='utf-8'))
    cutoff = datetime.utcnow() - timedelta(days=RECENT_DAYS)
    games = []
    for day, gs in real.get('by_date', {}).items():
        for g in gs:
            if g.get('league') != 'fifa':
                continue
            src = g.get('src') or ''
            if 'battle8' in src or 'volta6' in src:
                continue   # higher-scoring EsportsBattle formats, not FanDuel's pool
            al = g.get('aliases') or []
            sc = g.get('score') or []
            if len(al) != 2 or len(sc) != 2:
                continue
            start = g.get('start') or ''
            try:
                if start and datetime.fromisoformat(start.replace('Z', '+00:00')) < cutoff:
                    continue   # drop the stale higher-scoring era
            except Exception:
                pass
            games.append({'a': al[0], 'b': al[1], 'sa': int(sc[0]), 'sb': int(sc[1]),
                          'start': start})
    games.sort(key=lambda g: g['start'])
    return games


def build_gpg(games):
    scored = collections.defaultdict(list)
    for g in games:
        scored[g['a']].append(g['sa'])
        scored[g['b']].append(g['sb'])
    return {a: sum(v) / len(v) for a, v in scored.items()}


def calibrate():
    games = load_games()
    n = len(games)
    if n < 1000:
        print(f"not enough h2h games: {n}")
        return
    cut = n // 2
    gpg = build_gpg(games[:cut])
    default = sum(gpg.values()) / len(gpg)
    test = games[cut:]

    def pred(g):
        return gpg.get(g['a'], default) + gpg.get(g['b'], default)

    print(f"h2h games: {n} (train {cut}, test {len(test)})")
    for line in [2.5, 3.5, 4.5]:
        w = b = 0
        base_over = 0
        for g in test:
            t = g['sa'] + g['sb']
            base_over += (t > line)
            p = pred(g)
            if p > line + 0.4:
                b += 1; w += (t > line)
            elif p < line - 0.4:
                b += 1; w += (t <= line)
        acc = w / b if b else float('nan')
        print(f"  line {line}: decisive acc {acc:.3f} (n={b})  base-over {base_over/len(test):.3f}")

    # spread of gpg
    gs = sorted(gpg.items(), key=lambda x: -x[1])
    print(f"  gpg spread: {gs[0][1]:.2f} ({gs[0][0]}) -> {gs[-1][1]:.2f} ({gs[-1][0]})")


def build():
    games = load_games()
    gpg = build_gpg(games)
    residual = []
    for g in games:
        pred = gpg.get(g['a'], 1.2) + gpg.get(g['b'], 1.2)
        residual.append((g['sa'] + g['sb']) - pred)
    import statistics
    sd = statistics.pstdev(residual) if residual else 1.4
    json.dump({'gpg': gpg, 'resid_sd': sd, 'n': len(games)},
              open(STATE, 'w', encoding='utf-8'), indent=1)
    print(f"saved {STATE}: {len(gpg)} players, resid_sd {sd:.2f} (n={len(games)})")


def load_state():
    """-> {'gpg': {alias: gpg}, 'resid_sd': float} or None."""
    if not os.path.exists(STATE):
        return None
    st = json.load(open(STATE, encoding='utf-8'))
    st.setdefault('resid_sd', 1.4)
    return st


def p_over(st, pa, pb, line):
    """P(total > line) via normal tail on (gpg_sum - line) / resid_sd."""
    import math
    gpg = st['gpg']; sd = st['resid_sd']
    default = sum(gpg.values()) / len(gpg) if gpg else 1.2
    mu = gpg.get(pa, default) + gpg.get(pb, default)
    z = (line - mu) / sd
    return 1.0 - 0.5 * (1.0 + math.erf(z / math.sqrt(2.0)))


if __name__ == '__main__':
    {'calibrate': calibrate, 'build': build}.get(sys.argv[1] if len(sys.argv) > 1 else 'calibrate', calibrate)()
