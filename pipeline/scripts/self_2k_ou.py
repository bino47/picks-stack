#!/usr/bin/env python3
"""self_2k_ou.py — the WORKING 2K O/U model, priced against FanDuel's live 2K totals.

Model = ridge_engine (scorer/ridge_engine.py): the O/D ridge (player + brand skill)
fit walk-forward (min_train=400, refit_every=50, lam=30), with paired out-of-sample
residuals enumerating an exact P(total > line). This is the model behind the user's
self_picks_results.json fair_p calibration (51.8% -> 57.0% -> 63.7% -> 76.5%).

Odds = FanDuel eBasketball H2H GG totals via coupon 34936 in the public
content-managed-page feed (eventTypeId=7522, page=SPORT). The couple 34936 is a
layout key in the SAME feed the esb_bb lane already pulls — NOT a separate walled
endpoint. Parse rules mirror self_picks_site.fd_nba_totals: prematch OPEN only
(inPlay/marketStatus gated), line = runner handicap, price = americanOdds -> decimal,
join key = gamer (TAG) suffix on the Moneyline runners.

Picks are emitted to self_2k_ou_ledger.jsonl as EV-ranked rows; the board surfaces
them with a FanDuel addToBetslip deeplink. The user places on FanDuel manually (no
FanDuel placement API).

Commands:
  python self_2k_ou.py pick      # refit if corpus grew, then emit +EV picks
  python self_2k_ou.py report    # summary
"""
import datetime as dt
import json, os, re, sys, time, urllib.request
import numpy as np

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(HERE, 'scorer'))
import ridge_engine as re_in

# The scorer writes real_games.json to <HIST>/history/real_games.json (scorer_cycle
# passes SCORER_HISTORY_DIR=<HIST>/history to its subprocesses), while run_job hands
# THIS picker SCORER_HISTORY_DIR=<HIST>. Repoint ridge_engine at the real corpus path.
_re_games = os.path.join(os.environ.get('SCORER_HISTORY_DIR', os.path.join(HERE, 'history')), 'history', 'real_games.json')
if os.path.exists(_re_games):
    re_in.GAMES = _re_games

HIST = os.environ.get('SCORER_HISTORY_DIR') or os.path.join(HERE, 'history')
LEDGER = os.path.join(HIST, 'self_2k_ou_ledger.jsonl')
FC_CACHE = os.path.join(HIST, 'self_2k_ou_fc.json')
SEED_FC = os.path.join(os.path.dirname(HERE), 'seed', 'self_2k_ou_fc.json')  # committed, BLAS-built

FD_ACC = 'FhMFpcPWXMeyZxOx'
FD_URL = ('https://sbapi.nj.sportsbook.fanduel.com/api/content-managed-page'
          '?_ak=%s&eventTypeId=7522&page=SPORT&timezone=US/Eastern' % FD_ACC)

MIN_GAMES = 5        # min corpus games per gamer-pair before pricing (thin-pool guard —
                     # the +71%-EV junk came from 1-game pairs). Faithful to the desktop
                     # in every other respect; this only skips pairs with no real history.
EV_BAR = 0.03        # min EV to log a pick (3% — surfaces the real edge, trims noise)
# Line rule (backtested 2026-12-14 on the 2K totals, +3.6% ROI vs -2.0% raw): the total
# mean-reverts. OVER only on a LOW line [100,105); UNDER only on a HIGH line (>110).
# Never OVER a sub-100 phantom line (that bucket is -53%). Skip the middle vig grind.
OU_OVER_LO = 100.0
OU_OVER_HI = 105.0
OU_UNDER_LO = 110.0
FD_TTL = 240.0       # cache the FD feed 4 min (the desktop uses the same TTL)


# ---------------------------------------------------------------- FanDuel ----
_FD = {'at': 0.0, 'out': {}}


def fd_nba_totals():
    """{pair: {'line','over','under','mid','over_sel','under_sel','event_id',
    'tip_iso','tip_ts'}} from coupon 34936, prematch OPEN only. `over`/`under` are
    DECIMAL prices; mid/over_sel/under_sel feed the addToBetslip deeplink.
    event_id = FD eventId (true GAME identity — a pair rematching later is a new
    eventId); marketTime on the Total market = tip-off."""
    now = time.time()
    if _FD['out'] and now - _FD['at'] < FD_TTL:
        return _FD['out']
    out = {}
    try:
        req = urllib.request.Request(FD_URL, headers={
            'User-Agent': 'Mozilla/5.0 Chrome/120 Safari/537.36', 'Accept': 'application/json'})
        raw = json.loads(urllib.request.urlopen(req, timeout=25).read())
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
                        line = over = under = ov_sel = un_sel = None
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
                                line, over, ov_sel = (hc or line), dec, x.get('selectionId')
                            elif nm.startswith('under'):
                                line, under, un_sel = (hc or line), dec, x.get('selectionId')
                        if line and over and under:
                            tot = {'line': float(line), 'over': over, 'under': under,
                                   'mid': mid, 'over_sel': ov_sel, 'under_sel': un_sel}
                if len(als) == 2 and tot:
                    tip_ts = None
                    if tip_iso:
                        try:
                            tip_ts = dt.datetime.strptime(tip_iso[:19], '%Y-%m-%dT%H:%M:%S')\
                                .replace(tzinfo=dt.timezone.utc).timestamp()
                        except Exception:
                            tip_ts = None
                    tot.update({'event_id': event_id, 'tip_iso': tip_iso, 'tip_ts': tip_ts})
                    out[tuple(sorted(als))] = tot
    except Exception as e:
        print('fd_nba_totals err:', e)
    _FD['out'] = out
    _FD['at'] = now
    return out


# ---------------------------------------------------------------- model -----
def _load_fc(games):
    """Load cached walk-forward forecasts + final-fit `current` ratings. The refit
    is slow on Render (BLAS-less numpy ~15min) so it must NOT run in the cycle:
    load the committed seed / cache as-is (weights are stable on a 15k-game
    corpus), and refresh only via `self_2k_ou.py refit` (run where numpy has BLAS).

    Cache format (v2): {'n_games', 'built', 'fc': [...], 'current': {'A|B': {...}}}
    `current` = one ridge fit over ALL games -> deterministic mu per pair. Pricing
    an UPCOMING game with a historical forecast snapshot (first- or last-match)
    swung p_over by +-0.3 between implementations; final-fit mu is the fix."""
    n = len(games)
    # prefer whichever of (live cache, committed seed) was built on MORE games —
    # a freshly deployed seed then auto-upgrades a stale live cache with no
    # manual cleanup, and a Render-side refit that saw more games still wins.
    src, best = None, -1
    for cand in (FC_CACHE, SEED_FC):
        try:
            ng = json.load(open(cand)).get('n_games', -1)
        except Exception:
            continue
        if ng > best:
            src, best = cand, ng
    if src is not None:
        try:
            c = json.load(open(src))
            if c.get('n_games') != n:
                print('self2k_ou: fc %s is for %d games, corpus now %d — using committed weights'
                      % (os.path.basename(src), c.get('n_games'), n))
            return {'fc': c.get('fc') or [], 'current': c.get('current') or {}}
        except Exception:
            pass
    out = _refit(games)
    return {'fc': out, 'current': json.load(open(FC_CACHE)).get('current', {})}


def _refit(games):
    fc = re_in.walk_forward(games, min_train=400, refit_every=50, lam=30.0)
    # cache only what market_probs/pool need (drop the datetime 'start' — not JSON-safe)
    slim = [{'a': f['a'], 'b': f['b'], 'sa_hat': f['sa_hat'], 'sb_hat': f['sb_hat'],
             'eA': f['eA'], 'eB': f['eB']} for f in fc]
    # final fit on ALL games -> deterministic current mu per alias pair
    enc = re_in.Encoder(games)
    w = re_in.fit_ridge(enc, games, lam=30.0)
    seen, current = set(), {}
    for g in games:
        key = tuple(sorted((g['a'], g['b'])))
        if key in seen:
            continue
        seen.add(key)
        gg = {'a': key[0], 'b': key[1], 'ta': g['ta'], 'tb': g['tb'],
              'sa': 0, 'sb': 0, 'start': g['start']}
        sa_h, sb_h = re_in.predict(w, enc, gg)
        current['%s|%s' % key] = {'a': key[0], 'b': key[1],
                                  'sa_hat': float(sa_h), 'sb_hat': float(sb_h)}
    json.dump({'n_games': len(games),
               'built': time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime()),
               'fc': slim, 'current': current}, open(FC_CACHE, 'w'))
    return slim


def _am(dec):
    if dec is None:
        return None
    return round(100 * (dec - 1)) if dec >= 2 else round(-100 / (dec - 1))


def pick():
    games = re_in.load_games(nba_only=True)
    if len(games) < 400:
        print('corpus too small:', len(games))
        return
    fc = _load_fc(games)
    pool = {}
    cnt = {}
    for f in fc['fc']:
        pair = tuple(sorted((f['a'], f['b'])))
        pool.setdefault(pair, []).append((f['eA'], f['eB']))
        cnt[pair] = cnt.get(pair, 0) + 1
    current = fc['current']

    fd = fd_nba_totals()
    known = set()
    ledger = []
    if os.path.exists(LEDGER):
        for l in open(LEDGER):
            l = l.strip()
            if not l:
                continue
            try:
                row = json.loads(l)
                ledger.append(row)
                known.add(row.get('key'))
            except Exception:
                pass

    rows = []
    for pair, tot in sorted(fd.items()):
        if cnt.get(pair, 0) < MIN_GAMES:
            continue
        # game already tipped? never price it (marketTime is tip-off)
        tip_ts = tot.get('tip_ts')
        tip_iso = tot.get('tip_iso')
        if tip_ts and tip_ts < time.time() + 30:
            continue
        f = current.get('%s|%s' % pair)
        if f is None:
            # fallback (old cache): most recent forecast snapshot for the pair
            for cand in fc['fc']:
                if tuple(sorted((cand['a'], cand['b']))) == pair:
                    f = cand
        if f is None:
            continue
        pr = re_in.market_probs(f, pool.get(pair, []))
        if not pr:
            continue
        line = tot['line']
        p_over = float(pr['total_over'](line)[0])
        ev_o = p_over * tot['over'] - 1.0
        ev_u = (1.0 - p_over) * tot['under'] - 1.0
        over = ev_o >= ev_u
        # Line rule: OVER only on a low line [100,105); UNDER only on a high line (>110).
        if over and not (OU_OVER_LO <= line < OU_OVER_HI):
            continue
        if (not over) and not (line > OU_UNDER_LO):
            continue
        side = 'Over' if over else 'Under'
        p = p_over if over else (1.0 - p_over)
        ev = ev_o if over else ev_u
        dec = tot['over'] if over else tot['under']
        sel = tot['over_sel'] if over else tot['under_sel']
        if ev < EV_BAR:
            continue
        # dedupe = exact bet identity: GAME (FD eventId) + side. A pair rematching
        # tomorrow is a NEW eventId -> appears again; the same game never doubles.
        eid = tot.get('event_id') or '%s-%s' % (pair[0], pair[1])
        key = 'self2kou:%s:%s' % (eid, 'O' if over else 'U')
        if key in known:
            continue
        # web = FLAT params on nj.* (bracket-index format is dead on this host);
        # app = account.* host with bracket-index params -> deep-links into the
        # installed FanDuel app (same two-part pattern as deucelab/scheduler).
        web = ('https://nj.sportsbook.fanduel.com/addToBetslip?marketId=%s&selectionId=%s'
               % (tot['mid'], sel)) if (tot.get('mid') and sel) else ''
        app = ('https://account.sportsbook.fanduel.com/sportsbook/addToBetslip'
               '?marketId[0]=%s&selectionId[0]=%s' % (tot['mid'], sel)) if web else ''
        rows.append({'key': key, 'league': '2k', 'book': 'fanduel',
                     'home': pair[0], 'away': pair[1],
                     'market': 'Total', 'side': '%s %s' % (side, line),
                     'line': line, 'fair_p': round(p, 4), 'ev': round(ev, 4),
                     'price_dec': round(dec, 3), 'price_am': _am(dec),
                     'event_id': eid, 'tip': tip_iso,
                     'time': tip_ts, 'start': tip_iso,
                     'status': 'open', 'placed': time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime()),
                     'placed_ts': time.time(),
                     'web': web, 'app': app})

    if rows:
        # migration: expire LEGACY pair-keyed open rows (self2kou:A:B) superseded
        # by a new-format per-game row for the same pair+side+line — otherwise
        # the same bet sits on the board twice (double stake).
        new_ids = {(r.get('home'), r.get('away'), str(r.get('side'))) for r in rows}
        for o in ledger:
            if o.get('status') != 'open':
                continue
            old_key = str(o.get('key') or '')
            if old_key.count(':') == 2 and old_key.startswith('self2kou:'):
                if (o.get('home'), o.get('away'), str(o.get('side'))) in new_ids:
                    o['status'] = 'expired'
                    o['note'] = 'superseded by per-game key'
        with open(LEDGER, 'a') as fh:
            for r in rows:
                fh.write(json.dumps(r) + '\n')
    print('self2k_ou: %d new pick(s)' % len(rows))
    for r in rows:
        print('  %s v %s  %s @%.2f  p=%.2f EV=%+.1f%%' % (
            r['home'], r['away'], r['side'], r['price_dec'], r['fair_p'], r['ev'] * 100))


def report():
    if not os.path.exists(LEDGER):
        print('no ledger')
        return
    rows = [json.loads(l) for l in open(LEDGER) if l.strip()]
    opened = [r for r in rows if r.get('status') == 'open']
    print('self2k_ou: %d total, %d open' % (len(rows), len(opened)))
    for r in opened[:10]:
        print('  %s v %s  %s  p=%.2f EV=%+.1f%%' % (r['home'], r['away'], r['side'], r['fair_p'], r['ev'] * 100))


def settle():
    """Grade open picks against realized totals (real_games.json), and expire
    picks whose game has left the pre-match coupons (no result yet / game ended).
    Source discipline: a pick ONLY holds while its game has a posted FD total; once
    the game is past with no matched score, it is stale — expire, don't price a
    phantom line."""
    if not os.path.exists(LEDGER):
        print('no ledger')
        return
    rows = [json.loads(l) for l in open(LEDGER) if l.strip()]
    games = re_in.load_games(nba_only=True)
    # index realized games by sorted alias pair (later games override = most recent)
    by_pair = {}
    for g in games:
        by_pair[tuple(sorted((g['a'], g['b'])))] = g

    now = time.time()
    changed = 0
    # legacy-format open rows (self2kou:PAIR) that a new-format open row for the
    # same game+side supersedes -> expire (the same bet sat on the board twice)
    def _keyfmt(k):
        p = str(k or '').split(':')
        if len(p) == 3 and p[0] == 'self2kou':
            return 'new' if p[1].isdigit() else 'legacy'
        return 'other'
    new_open = {(o.get('home'), o.get('away'), str(o.get('side')))
                for o in rows if o.get('status') == 'open' and _keyfmt(o.get('key')) == 'new'}
    for o in rows:
        if o.get('status') != 'open':
            continue
        if _keyfmt(o.get('key')) == 'legacy' and \
                (o.get('home'), o.get('away'), str(o.get('side'))) in new_open:
            o['status'] = 'expired'
            o['note'] = 'superseded by per-game key'
            changed += 1
            continue
        pair = tuple(sorted((o.get('home'), o.get('away'))))
        # match the REALIZED game: prefer tip-time proximity (a pair rematches
        # constantly — "most recent game" graded the wrong rematch), else corpus
        # games for the pair with the closest start.
        cands = [g for g in games if tuple(sorted((g['a'], g['b']))) == pair]
        tip = o.get('time')
        try:
            tip = float(tip) if tip else 0.0
        except (TypeError, ValueError):
            tip = 0.0
        g = None
        if cands:
            if tip:
                # CRITICAL: pairs rematch every ~30-60 min. Only grade against a
                # game that started at/after the pick's own tip (the pick's game
                # itself); an earlier finished rematch within 4h must NOT grade it.
                eligible = [x for x in cands if x['start'].timestamp() >= tip - 45 * 60]
                if eligible:
                    g = min(eligible, key=lambda x: abs(x['start'].timestamp() - tip))
            else:
                g = cands[-1]
        # parse line + side from 'Over 117.5' / 'Under 117.5'
        m = re.match(r'(Over|Under)\s+([\d.]+)', str(o.get('side') or ''))
        if not m or not g:
            # no realized game yet — expire once the game is well past tip
            # (tip known) or past the placement window (legacy rows)
            deadline = None
            if tip:
                deadline = tip + 3 * 3600
            else:
                try:
                    deadline = float(o.get('placed_ts') or 0) + 3 * 3600
                except (TypeError, ValueError):
                    deadline = None
            if deadline and now > deadline:
                o['status'] = 'expired'
                changed += 1
            continue
        over = m.group(1) == 'Over'
        line = float(m.group(2))
        real = float(g['sa']) + float(g['sb'])
        if real == line:
            o['status'] = 'push'; o['pnl'] = 0.0
        else:
            won = (real > line) if over else (real < line)
            o['status'] = 'win' if won else 'loss'
            dec = o.get('price_dec') or 0
            stake = o.get('stake') or 20.0
            o['pnl'] = round(stake * (dec - 1), 2) if won else -stake
        o['final'] = '%d-%d' % (int(g['sa']), int(g['sb']))
        changed += 1
    if changed:
        with open(LEDGER, 'w') as fh:
            for o in rows:
                fh.write(json.dumps(o) + '\n')
    print('self2k_ou settle: %d changed' % changed)


def refit():
    games = re_in.load_games(nba_only=True)
    fc = _refit(games)
    print('refit: %d forecasts cached over %d games' % (len(fc), len(games)))


def cycle():
    pick()
    settle()


if __name__ == '__main__':
    cmd = sys.argv[1] if len(sys.argv) > 1 else 'pick'
    {'pick': pick, 'report': report, 'refit': refit, 'settle': settle, 'cycle': cycle}.get(cmd, pick)()
