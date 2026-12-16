#!/usr/bin/env python3
"""esb_model_elo.py — two-signal rating model for EsportsBattle + H2H GG soccer.

Replaces the ridge scorer (esb_model.py). Two INDEPENDENT signals, because they
predict two different things (validated 2026-12 against the 8.4k-game corpus):

  1. WIN PROBABILITY -> Elo rating per (league, gamer alias), K=24 margin-scaled.
     Elo margin predicts the WINNER (rank-corr ~+0.23 out-of-sample). A new gamer
     gets a live rating from game 1 (no ridge thin-sample skip).

  2. EXPECTED TOTAL -> per-gamer GOAL RATE (avg total goals in that gamer's games).
     This predicts Over/Under, NOT Elo (Elo margin corr with totals ~0). The
     goal-rate model ranks totals at +0.585 out-of-sample (+0.655 recent) and
     backtests +19-22% ROI on the board's O/U bets (walk-forward, no lookahead).

State is persisted to JSON so the live picker resumes without a full replay;
the corpus is replayed only when backfill lands new games.

Commands:
  python esb_model_elo.py build
  python esb_model_elo.py pair L A B     # -> P(home/draw/away) + expected total
"""
import json, os, re, sys, math
import numpy as np

HERE = os.path.dirname(os.path.abspath(__file__))
CORPUS = os.path.join(os.environ.get('SCORER_HISTORY_DIR', HERE), 'esb_games.jsonl')
STATE = os.path.join(os.environ.get('SCORER_HISTORY_DIR', HERE), 'esb_elo_state.json')

BASE = 1500.0
K = 24.0
K_MARGIN_SCALE = 5.0
MIN_GPG = 5          # min games before a gamer's goal-rate is trusted (5, not 25)
RECENT_DAYS = 7      # goal-rate window: the scoring regime changed 2026-12-07
                     # (league mean 3.23 -> 2.44 goals/match), so a full-history gpg
                     # averages the old era into the current one and fires Over into
                     # a now-Under market. Fit gpg + resid_std on recent only; Elo
                     # (win prob) still walks the full history for stable ratings.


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
                      'sa': int(r['home_score']), 'sb': int(r['away_score'])})
    games.sort(key=lambda g: g['time'])
    return games


def expected(ra, rb):
    return 1.0 / (1.0 + 10.0 ** ((rb - ra) / 400.0))


def _elu_update(ra, rb, sa, sb):
    ea = expected(ra, rb)
    sa_s, sb_s = ((1.0, 0.0) if sa > sb else ((0.0, 1.0) if sa < sb else (0.5, 0.5)))
    k = K * (1.0 + min(abs(sa - sb), K_MARGIN_SCALE) / K_MARGIN_SCALE)
    return ra + k * (sa_s - ea), rb + k * (sb_s - (1.0 - ea))


def build(games=None):
    games = games or load_games()
    # Elo: walk-forward over FULL history (ratings stabilize over months). The
    # win/draw/away split is unchanged by the Dec-7 scoring change, so Elo is
    # still valid and needs the long window it already had.
    elo = {}
    for g in games:
        lg = g['league']
        ra = elo.get((lg, g['a']), BASE)
        rb = elo.get((lg, g['b']), BASE)
        na, nb = _elu_update(ra, rb, g['sa'], g['sb'])
        elo[(lg, g['a'])] = na
        elo[(lg, g['b'])] = nb
    # GOAL RATE + residual: RECENT window only (see RECENT_DAYS). The per-gamer
    # goal rate must track the current ~2.44-goal regime, not the old ~3.23 era.
    max_t = max((g['time'] for g in games), default=0)
    cutoff = max_t - RECENT_DAYS * 86400
    recent = [g for g in games if g['time'] >= cutoff] or games
    gpg = {}          # (league, gamer) -> {'n':int, 'sum':float}
    for g in recent:
        lg = g['league']
        actual = g['sa'] + g['sb']
        for gm in ((lg, g['a']), (lg, g['b'])):
            e = gpg.get(gm)
            if e is None:
                e = gpg[gm] = {'n': 0, 'sum': 0.0}
            e['n'] += 1
            e['sum'] += actual
    cal = {}
    for lg in {g['league'] for g in recent}:
        rr = []
        for g in recent:
            if g['league'] != lg:
                continue
            ga = gpg.get((lg, g['a'])); gb = gpg.get((lg, g['b']))
            if ga and gb and ga['n'] >= MIN_GPG and gb['n'] >= MIN_GPG:
                pred = (ga['sum'] / ga['n'] + gb['sum'] / gb['n']) / 2.0
                rr.append((g['sa'] + g['sb']) - pred)
        cal[lg] = {'resid_std': float(np.std(rr)) if len(rr) >= 30 else 2.5}
    state = {
        'elo': {'%s::%s' % (lg, a): r for (lg, a), r in elo.items()},
        'gpg': {'%s::%s' % (lg, a): v for (lg, a), v in gpg.items()},
        'cal': cal,
    }
    json.dump(state, open(STATE, 'w'))
    return state


def _load_state():
    if os.path.exists(STATE):
        try:
            return json.load(open(STATE))
        except Exception:
            pass
    return build()


def forecast(state, lg, a, b, ta=None, tb=None):
    ra = state['elo'].get('%s::%s' % (lg, a), BASE)
    rb = state['elo'].get('%s::%s' % (lg, b), BASE)
    marg = ra - rb
    e_home = expected(ra, rb)
    out = {'margin': round(marg, 1), 'elo_home': round(ra, 1), 'elo_away': round(rb, 1)}

    draw_p = max(0.0, min(0.35, 0.20 * 2.0 * (1.0 - e_home)))
    p_home = e_home * (1.0 - draw_p)
    p_away = (1.0 - e_home) * (1.0 - draw_p)
    s = p_home + p_away + draw_p
    out['p_home'] = round(p_home / s, 4)
    out['p_draw'] = round(draw_p / s, 4)
    out['p_away'] = round(p_away / s, 4)

    ga = state['gpg'].get('%s::%s' % (lg, a))
    gb = state['gpg'].get('%s::%s' % (lg, b))
    if ga and gb and ga['n'] >= MIN_GPG and gb['n'] >= MIN_GPG:
        out['xg_total'] = round((ga['sum'] / ga['n'] + gb['sum'] / gb['n']) / 2.0, 2)
    else:
        out['xg_total'] = None
    out['total_std'] = state.get('cal', {}).get(lg, {}).get('resid_std', 2.5)
    return out


def p_over_line(out, line):
    if out.get('xg_total') is None:
        return None
    sd = max(0.5, out['total_std'])
    return 1.0 - _phi((line + 0.5 - out['xg_total']) / sd)


def p_under_line(out, line):
    if out.get('xg_total') is None:
        return None
    sd = max(0.5, out['total_std'])
    return _phi((line - 0.5 - out['xg_total']) / sd)


def _phi(z):
    return 0.5 * (1.0 + math.erf(z / math.sqrt(2.0)))


if __name__ == '__main__':
    cmd = sys.argv[1] if len(sys.argv) > 1 else 'build'
    if cmd == 'build':
        st = build()
        print('built: %d elo, %d gpg, leagues %s' % (
            len(st['elo']), len(st['gpg']), list(st.get('cal', {}).keys())))
    elif cmd == 'pair' and len(sys.argv) >= 4:
        st = _load_state()
        print(json.dumps(forecast(st, sys.argv[2], sys.argv[3].upper(), sys.argv[4].upper()), indent=1))
    else:
        st = _load_state()
        print('state: %d elo, %d gpg, leagues %s' % (
            len(st['elo']), len(st['gpg']), list(st.get('cal', {}).keys())))
