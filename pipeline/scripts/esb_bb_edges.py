#!/usr/bin/env python
"""esb_bb_edges.py — model vs FanDuel real pre-match lines for eBasketball GG 4x5.

Model = per-gamer ridge (esb_bb_picker) score-pair distribution.
Prices = FanDuel eBasketball 2K GG (competitionId 12687908) — read off the single
unauthenticated content-managed-page SPORT feed (eventTypeId 7522). Fixtures,
Moneyline, Spread AND Total Points are all on that one feed; no MGM, no per-event
event-page round-trip.

MGM was the original sharp line source, but it 403-blocks datacenter IPs (the "no 2K
picks on the board" outage). FanDuel replaced it because (a) it is NOT IP-blocked,
and (b) it is the SOFT book where the 2K O/U edge actually clears and where the user
bets ($30-capped). Outputs one JSON line per scan to history/esb_bb_edges.jsonl +
stdout table of EV-ranked edges. This is the Kelly input: p_model vs real odds.

  python esb_bb_edges.py
"""
import json, os, re, sys, time, urllib.parse, urllib.request
import numpy as np

HERE = os.path.dirname(os.path.abspath(__file__))
HIST = os.environ.get('SCORER_HISTORY_DIR') or os.path.join(HERE, 'history')
CORPUS = os.path.join(HIST, 'esb_bb_games.jsonl')
OUT = os.path.join(HIST, 'esb_bb_edges.jsonl')
TOTAL_SHRINK = 0.70   # shrink totals toward the league mean — tail over-confidence
                      # fix (settled: overs over-shoot -3, unders +3.6).
TOT_BIAS = 1.5        # FanDuel OVER-LINES the 2K total by +1.49 (measured: book line -
                      # actual = +1.49 over 167 settled). Subtract it from the model total
                      # so "over" needs to clear a true line, not an inflated one. This is
                      # the same level de-bias as TT's TOT_BIAS=3.2; re-measure before retune.
ML_FAV_MAX = 50.0     # ML gate: only take the Elo favorite within +50 (mild favorite).
                      # Settled: fav 0-50 +22.5% (n=159) is the edge; fav>50 -5.1% and
                      # big dogs -27.1% bleed, so both tails are gated off.
sys.path.insert(0, HERE)
import esb_bb_picker as bb  # reuse corpus loader, ridge fit, prob_home


# ---- FanDuel eBasketball 2K GG feed (public, unauthenticated) ----
FD_ACC = 'FhMFpcPWXMeyZxOx'
FD_SPORT_URL = ('https://sbapi.nj.sportsbook.fanduel.com/api/content-managed-page'
                '?_ak=%s&eventTypeId=7522&page=SPORT&timezone=US/Eastern' % FD_ACC)
FD_COMP_2K = 12687908         # FanDuel eBasketball 2K GG competition id
FD_HDRS = {'User-Agent': 'Mozilla/5.0 (Windows NT 10.0; Win64; x64)',
           'x-sportsbook-region': 'nj'}


def _fd_get(url):
    req = urllib.request.Request(url, headers=FD_HDRS)
    with urllib.request.urlopen(req, timeout=20) as r:
        return json.loads(r.read().decode())


def _am(r):
    """american odds from a FanDuel runner's nested winRunnerOdds."""
    return ((r.get('winRunnerOdds') or {})
            .get('americanDisplayOdds') or {}).get('americanOdds')


def _tags(name):
    m = re.match(r'^(.*?)\s*\((.+?)\)$', (name or '').strip())
    return (m.group(1).strip(), m.group(2).strip()) if m else (None, None)


def am_to_dec(am):
    return 1 + (am / 100.0 if am > 0 else 100.0 / abs(am))


def fd_2k_feed():
    """Scan the FanDuel 2K GG SPORT feed into home/away-labelled fixtures.

    Returns a list of dicts, one per pre-match fixture:
      event  -> "HOME_BRAND (HOME_TAG) - AWAY_BRAND (AWAY_TAG)"  (picker-compatible
                ' - ' join; the picker splits on ' - ' and treats sides[0] as home)
      start  -> openDate ISO string (kicker-off time)
      fid    -> FanDuel eventId
      ml     -> {'home_am','away_am'}          (may be missing if no line)
      spread -> {'home_am','home_line','away_am','away_line'}
      total  -> {'line','over_am','under_am'}   (game Total Points, line on handicap)

    Home/away is resolved from each runner's `result.type` (HOME/AWAY), which is the
    book's own canonical designation. It only matters for the emitted `event` string
    shape; the ridge has NO home-advantage term (shared intercept), so the model's
    predictions are invariant to the home/away label — only the (gamer, team) pairing,
    which the runner name carries directly. FanDuel team names are the NB 2K
    abbreviations ("CHI Bulls", "TOR Raptors") and match the BetsAPI corpus verbatim,
    so no name mapping is needed.
    """
    try:
        sport = _fd_get(FD_SPORT_URL)
    except Exception:
        return []
    att = sport.get('attachments') or {}
    events = att.get('events') or {}
    markets = att.get('markets') or {}
    by_ev = {}
    for m in markets.values():
        if m.get('competitionId') != FD_COMP_2K:
            continue
        # `events` is keyed by STRING eventId but market `eventId` is an int — normalize.
        by_ev.setdefault(str(m.get('eventId')), []).append(m)
    out = []
    for eid, ev in events.items():
        if ev.get('competitionId') != FD_COMP_2K:
            continue
        home = away = None
        ml = {}
        spread = {}
        total = None
        for m in by_ev.get(eid, []):
            nm = m.get('marketName')
            runners = m.get('runners') or []
            if nm == 'Moneyline':
                for r in runners:
                    rt = (r.get('result') or {}).get('type')
                    am = _am(r)
                    if rt == 'HOME':
                        home = r.get('runnerName'); ml['home_am'] = am
                    elif rt == 'AWAY':
                        away = r.get('runnerName'); ml['away_am'] = am
            elif nm == 'Spread':
                for r in runners:
                    rt = (r.get('result') or {}).get('type')
                    am = _am(r)
                    hc = float(r.get('handicap') or 0)
                    if rt == 'HOME':
                        spread['home_am'] = am; spread['home_line'] = hc
                    elif rt == 'AWAY':
                        spread['away_am'] = am; spread['away_line'] = hc
            elif nm == 'Total Points':
                line = ov = un = None
                for r in runners:
                    rn = (r.get('runnerName') or '').strip().lower()
                    am = _am(r)
                    if rn == 'over':
                        ov = am; line = r.get('handicap')
                    elif rn == 'under':
                        un = am
                if line is not None and ov is not None and un is not None:
                    total = {'line': float(line), 'over_am': ov, 'under_am': un}
        if not home or not away:
            continue
        out.append({'event': '%s - %s' % (home, away),
                    'start': ev.get('openDate'), 'fid': eid,
                    'home': home, 'away': away, 'ml': ml,
                    'spread': spread, 'total': total})
    return out


def main():
    print('edges: start', flush=True)
    games = bb.load_games()
    if len(games) < 250:
        print('edges: corpus too small'); return
    print('edges: corpus=%d, forecasting...' % len(games), flush=True)
    t0 = time.time()
    enc, w, pool = bb.forecast(games)
    print('edges: forecast %.1fs (nA=%d)' % (time.time() - t0, enc.nA), flush=True)
    elo = bb.elo_ratings(games)     # per-gamer Elo — the ML skill signal (not the ridge)
    mean_tot = 2.0 * float(w[0])   # ridge intercept = mean team score -> mean total
    t0 = time.time()
    fxs = fd_2k_feed()
    print('edges: feed %.1fs (%d fixtures)' % (time.time() - t0, len(fxs)), flush=True)
    now = time.time()
    # minimum corpus sample per gamer — thin samples inflate extreme probs
    cnt = {}
    for g in games:
        cnt[g['a']] = cnt.get(g['a'], 0) + 1
        cnt[g['b']] = cnt.get(g['b'], 0) + 1
    MIN_GAMES = 25
    rows = []
    for f in fxs:
        start = f.get('start') or ''
        try:
            ts = time.mktime(time.strptime(start[:19], '%Y-%m-%dT%H:%M:%S')) - time.timezone
        except Exception:
            continue
        if ts < now + 60 or ts > now + 3600 * 3:
            continue
        ta, ga = _tags(f['home'])   # home brand, home gamer tag
        tb, gb = _tags(f['away'])   # away brand, away gamer tag
        if not (ga and gb and ta and tb):
            continue
        if (ga not in enc.amap or gb not in enc.amap
                or ta not in enc.bmap or tb not in enc.bmap):
            continue
        if cnt.get(ga, 0) < MIN_GAMES or cnt.get(gb, 0) < MIN_GAMES:
            rows.append({'event': f['event'], 'start': start,
                         'skipped': 'thin sample', 'edges': []})
            continue
        mu_a = bb.side_pred(w, enc, ga, gb, ta, tb)
        mu_b = bb.side_pred(w, enc, gb, ga, tb, ta)
        idx = np.arange(0, len(pool), max(1, len(pool) // 600))[:600]
        sa = np.round(mu_a + np.array([pool[j][0] for j in idx]))
        sb = np.round(mu_b + np.array([pool[j][1] for j in idx]))
        marg = sa - sb
        tot = sa + sb
        tot = mean_tot + TOTAL_SHRINK * (tot - mean_tot) - TOT_BIAS   # shrink + de-bias the over-lined total
        row = {'event': f['event'], 'start': start, 'fid': f['fid'],
               'mu': [round(mu_a, 1), round(mu_b, 1)], 'edges': []}
        # Moneyline — Elo skill signal, gated to the mild favorite (0..50 Elo delta).
        ml = f.get('ml') or {}
        delta = elo.get(ga, bb.ELO_START) - elo.get(gb, bb.ELO_START)
        if 0 <= delta <= ML_FAV_MAX and ml.get('home_am') is not None:
            p = bb.elo_prob(elo, ga, gb)
            dec = am_to_dec(ml['home_am'])
            row['edges'].append({'mkt': 'ML', 'side': f['home'], 'am': ml['home_am'],
                                 'p': round(p, 4), 'ev': round(p * dec - 1, 4),
                                 'book': 'fanduel'})
        elif -ML_FAV_MAX <= delta < 0 and ml.get('away_am') is not None:
            p = bb.elo_prob(elo, gb, ga)
            dec = am_to_dec(ml['away_am'])
            row['edges'].append({'mkt': 'ML', 'side': f['away'], 'am': ml['away_am'],
                                 'p': round(p, 4), 'ev': round(p * dec - 1, 4),
                                 'book': 'fanduel'})
        # Spread (gated off in the picker — record the edges for completeness)
        sp = f.get('spread') or {}
        if sp.get('home_am') is not None:
            line = sp['home_line']
            p = float(np.mean(marg > -line))
            dec = am_to_dec(sp['home_am'])
            row['edges'].append({'mkt': 'SPREAD', 'side': '%s (%+g)' % (f['home'], line),
                                 'am': sp['home_am'], 'p': round(p, 4),
                                 'ev': round(p * dec - 1, 4), 'book': 'fanduel'})
        if sp.get('away_am') is not None:
            line = sp['away_line']
            p = float(np.mean(marg < line))
            dec = am_to_dec(sp['away_am'])
            row['edges'].append({'mkt': 'SPREAD', 'side': '%s (%+g)' % (f['away'], line),
                                 'am': sp['away_am'], 'p': round(p, 4),
                                 'ev': round(p * dec - 1, 4), 'book': 'fanduel'})
        # Total Points (game O/U on the SOFT FanDuel line)
        tm = f.get('total')
        if tm:
            lt = tm['line']
            for s_, p_, a_ in (('O', float(np.mean(tot > lt)), tm['over_am']),
                               ('U', float(np.mean(tot < lt)), tm['under_am'])):
                d_ = am_to_dec(a_)
                row['edges'].append({'mkt': 'TOTAL', 'side': '%s %s' % (s_, lt),
                                     'am': a_, 'p': round(p_, 4),
                                     'ev': round(p_ * d_ - 1, 4), 'book': 'fanduel'})
        row['edges'].sort(key=lambda x: -x['ev'])
        rows.append(row)
    with open(OUT, 'a') as fh:
        fh.write(json.dumps({'at': time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime()),
                             'rows': rows}) + '\n')
    # stdout: top edges
    flat = []
    for r in rows:
        for e in r['edges'][:2]:
            flat.append((e['ev'], r['event'], e))
    flat.sort(reverse=True)
    for ev, evm, e in flat[:10]:
        print(f"EV {ev * 100:+6.1f}%  {evm[:44]:<44} {e['mkt']:<7} {e['side'][:28]:<28} @{e['am']}  p={e['p']:.3f}")
    print(f"rows: {len(rows)} (with odds: {sum(1 for r in rows if r['edges'])})")


if __name__ == '__main__':
    main()
