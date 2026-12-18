#!/usr/bin/env python3
"""fd_h2h_picks.py — FanDuel FIFA/esoccer picks: underdog fade + favorite -0.5 + totals.

Three edges, all off the same per-game event-page (tab=popular) feed
(competition 12730404 = eSoccer H2H GG League 2x4mins, under the Esports
eventTypeId 27454571):

1. UNDERDOG FADE (Moneyline 3 way): the h2h winner market mean-reverts —
   higher-Elo (recent-winning) players win <40% walk-forward (n=3842). Bet the
   underdog when FanDuel prices it far below the ~40% base rate.
2. FAVORITE -0.5 (2 Way Spread): bet the favorite at -0.5 instead of the 3-way
   moneyline — same "favorite wins" outcome, better odds (2-way market carries
   no draw juice).
3. TOTALS (Total Goals): player goals-per-game (gpg) predicts over/under;
   h2h totals carry a real edge (67% at the 3.5 line). Uses esb_model_h2h.

Each pick emits a Flat addToBetslip deeplink (marketId + selectionId).

Usage:
  python fd_h2h_picks.py            # print current value
  python fd_h2h_picks.py pick       # append to ledger (paper)
"""
import json, os, re, sys, time, math, calendar
import urllib.request
from collections import defaultdict

HERE = os.path.dirname(os.path.abspath(__file__))
HIST = os.environ.get('SCORER_HISTORY_DIR') or os.path.join(HERE, 'history')
# real_games.json (the Elo/training corpus) is seeded and ledger-restored to
# <HIST>/history/real_games.json (start.sh + scheduler ledgers_restore both put
# it in the history/ subdir). Reading <HIST>/real_games.json misses it, which
# empties mean_reversion_elo() -> elo_gap=0 for every pick -> flat p_est=0.5025
# and no confidence scaling. Read the SAME file the rest of the stack uses.
REAL = os.path.join(HIST, 'history', 'real_games.json')
LEDGER = os.path.join(HIST, 'fd_h2h_picks_ledger.jsonl')

FD_ACC = 'FhMFpcPWXMeyZxOx'
FD_HDRS = {'User-Agent': 'Mozilla/5.0 (Windows NT 10.0; Win64; x64)', 'x-sportsbook-region': 'nj'}
FD_SPORT = ('https://sbapi.nj.sportsbook.fanduel.com/api/content-managed-page'
            '?_ak=%s&eventTypeId=27454571&page=SPORT&timezone=US/Eastern' % FD_ACC)
FD_EV = ('https://api.sportsbook.fanduel.com/sbapi/event-page'
         '?_ak=%s&eventId=%s&tab=popular&useCombinedTouchdownsVirtualMarket=true&useQuickBets=true')
ESOC_CID = '12730404'
ALIAS = re.compile(r'\(([A-Za-z0-9 ]+)\)\s*$')

BASE = 1500.0
UNDERDOG_BAR = 0.06   # min base-rate edge (0.40 - implied) to fade the underdog
TOTALS_BAR = 0.04         # min gpg edge vs no-vig before taking the UNDER
TOTALS_BAR_OVER = 0.08    # overs need a richer edge: settled record shows overs bleed
OVERS_ON = False          # 2026-12 gate: FIFA totals_over settled -40.7% (n=20, 30% WR)
                          # even at the 0.08 bar — the h2h gpg over-bias bleeds. Overs off.
UNDERDOG_ON = True        # 2026-12-17: re-enable the underdog MIRROR — bet the book's dog ONLY when
                          # the non-draw Elo actually favors the dog (p_und >= CONF_FLOOR). That is
                          # the +EV 'book misprices WHO the favorite is' play, NOT the old gpg
                          # mean-reversion fade (which bet deep +600+ dogs and bled 8/73). The Elo
                          # gate naturally excludes those deep dogs.
TOTALS_ON = False         # 2026-12 gate: leave winner side (favorite + underdog) as active picks.
FAV_SPREAD_DEC_MIN = 1.5  # sanity floor only — the REAL gate is EV (p_outright * dec - 1 > EV_MIN).
                          # FanDuel re-sharpened the -0.5 line 2026-12-17 (now dec ~1.65-2.54, down
                          # from the old 2.6-3.0 loose leak), so a hard dec>2.6 gate fired ~nothing.
                          # The mispricing is still there (Elo favorite realizes ~57-60% outright vs
                          # the book's ~41-48% implied) — capture it with EV, not a price band.
DOG_DEC_MAX = 4.0         # underdog price ceiling (safety net; the Elo gate does the real filtering
                          # and excludes the +600+ deep dogs the old fade lane bet).
EV_MIN = 0.03             # minimum positive edge (3%) to fire a winner-side pick.
ELO_K_SLOPE = 0.003190    # logistic fit of win-prob vs mean-reversion Elo gap (n=396): p_est = sigmoid(slope*gap + int)
ELO_K_INT = 0.010200      #   gap +100 -> 58%, 0 -> 50%, -100 -> 42%. Used to KELLY-size, not hard-gate.
# 2026-12-16: favorite_spread sizing is keyed to the favorite's OUTRIGHT win rate, not the Elo
# gap (the gap is flat; the win-rate LEVEL separates — see WINRATE_THRESHOLD). A draw earns NO
# credit ("no elo for a tie"): outright win = one side outscores, a draw counts as nobody winning.
WINRATE_THRESHOLD = 0.42  # above this shrunk outright-win-rate the favorite is a REAL favorite
WINRATE_P_LOW  = 0.48     # below threshold: coin-flip favorite (48% realized, n=327)
WINRATE_P_HIGH = 0.74     # above threshold: strong favorite (74% realized, n=82)
WINRATE_SIGMA  = 0.04     # steepness of the LOW->HIGH confidence sweep around the threshold:
                          # a smooth p_est (0.48->0.74) so the stake sizes with confidence, not a binary band
WINRATE_SHRINK = 15.0     # shrinkage prior weight toward the global mean (new/unknown players)
CONF_FLOOR = 0.65         # non-draw Elo win-prob floor for the -0.5 favorite. Only fire when Elo
                          # is >=65% sure the favorite wins OUTRIGHT. Backtest (post-Dec-7, n=860):
                          # conf>=0.65 -> 59.6% win / +78.3% ROI (0.70 = +94% but fires too sparse
                          # live). Lowered from 0.70 to raise the fire rate for forward testing.
KELLY_FRAC = 0.5          # half-Kelly (user sizes half-Kelly, not full)
MIN_STAKE = 5.0
EXPIRE_AFTER_S = 15 * 60   # esoccer games run ~8 min; drop a pick 15 min past kickoff
PREGAME_LEAD_S = 120       # only pick games with >=2min to kickoff — never already-live
                           # (before this, picks() scanned the whole slate incl. started games,
                           # so FIFA picks kept landing on the board AFTER kickoff)


def _p_outright(p_fav):
    """non-draw Elo win-prob -> outright (draw=LOSS) win prob.

    The draw rate is NOT uniform ~27%: a lopsided game (clear favorite) draws far
    less than a coin-flip. Measured post-Dec-7 on the aligned corpus (draw=lose):
    a side the non-draw Elo rates >=0.65 wins outright ~57.5%, >=0.70 ~59.3%,
    plateauing ~60%. Encode that as a linear map capped at 0.60, so a confident
    favorite's true outright probability is honest (never the raw p_fav, which
    over-states by forgetting ~15% of lopsided games still end level).
    """
    return min(0.60, 0.5 * p_fav + 0.25)


def _ts(s):
    """ISO 'YYYY-MM-DDTHH:MM:SS...' -> unix ts (0 on parse failure)."""
    try:
        return time.mktime(time.strptime((s or '')[:19], '%Y-%m-%dT%H:%M:%S')) - time.timezone
    except Exception:
        return 0


def _get(url):
    req = urllib.request.Request(url, headers=FD_HDRS)
    return json.loads(urllib.request.urlopen(req, timeout=25).read().decode())


def _alias(name):
    m = ALIAS.search(name or '')
    return m.group(1).strip().upper() if m else (name or '').strip().upper()


def esoccer_events():
    """-> {eventId: openDate} for the esoccer competition (fresh/pre-match)."""
    d = _get(FD_SPORT)
    evs = (d.get('attachments') or {}).get('events') or {}
    return {eid: (e.get('openDate') or '') for eid, e in evs.items()
            if isinstance(e, dict) and str(e.get('competitionId')) == ESOC_CID}


def _parse_market(m):
    """-> list of {name, alias, handicap, dec, sel} for a market."""
    out = []
    for r in m.get('runners') or []:
        dec = None
        try:
            dec = float(r['winRunnerOdds']['trueOdds']['decimalOdds']['decimalOdds'])
        except Exception:
            dec = None
        out.append({'name': r.get('runnerName') or '', 'alias': _alias(r.get('runnerName')),
                    'handicap': r.get('handicap'), 'dec': dec,
                    'sel': r.get('selectionId'), 'marketId': m.get('marketId')})
    return out


def event_markets(event_id):
    """-> {'three_way': [...], 'total_goals': [...], 'spread3': [...] }"""
    ep = _get(FD_EV % (FD_ACC, event_id))
    mk = (ep.get('attachments') or {}).get('markets') or {}
    out = {}
    for mid, m in mk.items():
        nm = (m.get('marketName') or '')
        if nm == 'Moneyline (3 way)':
            out['three_way'] = _parse_market(m)
        elif nm == 'Total Goals':
            out['total_goals'] = _parse_market(m)
        elif nm == '2 Way Spread':
            out['spread2'] = _parse_market(m)
    return out


def mean_reversion_elo():
    """-> {alias: Elo} from h2hggl history (win/loss; the LOWER Elo = fade target)."""
    if not os.path.exists(REAL):
        return {}
    real = json.load(open(REAL, encoding='utf-8'))
    hist = []
    for day, gs in real.get('by_date', {}).items():
        for g in gs:
            if g.get('league') != 'fifa':
                continue
            al = g.get('aliases') or []; sc = g.get('score') or []
            if len(al) != 2 or len(sc) != 2:
                continue
            hist.append((al[0], al[1], int(sc[0]), int(sc[1]), g.get('start') or ''))
    hist.sort(key=lambda x: x[4])
    K = 24.0
    elo = {}
    for a, b, sa, sb, _ in hist:
        ra = elo.get(a, BASE); rb = elo.get(b, BASE)
        ea = 1.0 / (1.0 + 10.0 ** ((rb - ra) / 400.0))
        if sa > sb:      xa, xb = 1.0, 0.0
        elif sa < sb:    xa, xb = 0.0, 1.0
        else:            xa, xb = 0.5, 0.5
        kg = K * (1.0 + min(abs(sa - sb), 5.0) / 5.0)
        elo[a] = ra + kg * (xa - ea)
        elo[b] = rb + kg * (xb - (1.0 - ea))
    return elo


def non_draw_elo(recent_days=14):
    """-> {alias: Elo} rating players on OUTRIGHT wins only (draws skipped).

    The -0.5 favorite bet pays on 'wins outright, draw loses', so the rating that
    predicts it must be built on non-draw results only -- a draw carries no signal
    about who wins outright, and mixing it in (0.5/0.5) is what made
    mean_reversion_elo anti-predictive. Fit on the RECENT window: the scoring regime
    changed 2026-12-07 (winner dynamics flipped), so full-history mixes eras.
    """
    if not os.path.exists(REAL):
        return {}
    real = json.load(open(REAL, encoding='utf-8'))
    hist = []
    for day, gs in (real.get('by_date') or {}).items():
        for g in gs:
            if g.get('league') != 'fifa':
                continue
            al = g.get('aliases_feed') or g.get('aliases') or []
            sc = g.get('score') or []
            if len(al) != 2 or len(sc) != 2:
                continue
            try:
                sa, sb = int(sc[0]), int(sc[1])
            except Exception:
                continue
            if sa == sb:
                continue  # draw: no outright-winner signal
            hist.append((str(al[0]).upper(), str(al[1]).upper(), sa, sb, g.get('start') or ''))
    hist.sort(key=lambda x: x[4])
    if recent_days and hist:
        last_ts = _ts(hist[-1][4])
        if last_ts:
            cutoff = last_ts - recent_days * 86400
            hist = [h for h in hist if _ts(h[4]) >= cutoff]
    K = 24.0
    elo = {}
    for a, b, sa, sb, _ in hist:
        ra = elo.get(a, BASE); rb = elo.get(b, BASE)
        ea = 1.0 / (1.0 + 10.0 ** ((rb - ra) / 400.0))
        kg = K * (1.0 + min(abs(sa - sb), 5.0) / 5.0)
        xa = 1.0 if sa > sb else 0.0
        elo[a] = ra + kg * (xa - ea)
        elo[b] = rb + kg * ((1.0 - xa) - (1.0 - ea))
    return elo


def _elo_win_prob(elo, a, b):
    ra = elo.get(a, BASE); rb = elo.get(b, BASE)
    return 1.0 / (1.0 + 10.0 ** ((rb - ra) / 400.0))


def outright_win_rates():
    """-> (dict alias->shrunk outright-win-rate, global_mean).

    Draw = NO credit to either side ("no elo for a tie"): the metric is the share of games a
    player WINS OUTRIGHT, which is what the -0.5 favorite bet pays on. Small samples are shrunk
    toward the global mean so an unknown player reads ~coin-flip, never an extreme.
    """
    if not os.path.exists(REAL):
        return {}, 0.40
    real = json.load(open(REAL, encoding='utf-8'))
    wins = {}; games = {}
    for day, gs in real.get('by_date', {}).items():
        for g in gs:
            if g.get('league') != 'fifa':
                continue
            al = g.get('aliases') or []; sc = g.get('score') or []
            if len(al) != 2 or len(sc) != 2:
                continue
            try:
                sa, sb = int(sc[0]), int(sc[1])
            except Exception:
                continue
            a, b = str(al[0]).upper(), str(al[1]).upper()
            games[a] = games.get(a, 0) + 1
            games[b] = games.get(b, 0) + 1
            if sa > sb:
                wins[a] = wins.get(a, 0) + 1
            elif sb > sa:
                wins[b] = wins.get(b, 0) + 1
    tw = sum(wins.values()); tg = sum(games.values())
    gmean = (tw / tg) if tg else 0.40
    out = {}
    for a, n in games.items():
        out[a] = (wins.get(a, 0) + gmean * WINRATE_SHRINK) / (n + WINRATE_SHRINK)
    return out, gmean


def _gpg():
    """Load h2h gpg state (via esb_model_h2h) for the totals model."""
    try:
        sys.path.insert(0, HERE)
        import esb_model_h2h as h2h
        st = h2h.load_state()
        if st is None:
            h2h.build()
            st = h2h.load_state()
        return st
    except Exception:
        return None


def _link(market_id, sel, handicap=None):
    if not sel:
        return None
    # FLAT params on nj.* — bracket-index format is dead on this host
    return ('https://nj.sportsbook.fanduel.com/addToBetslip?marketId=%s&selectionId=%s'
            % (market_id, sel))


def picks():
    """-> list of pick dicts {type, side, dec, edge, deeplink, ...}"""
    elo = mean_reversion_elo()
    nd_elo = non_draw_elo()
    winrates, wr_gmean = outright_win_rates()
    gpg = _gpg()
    out = []
    starts = esoccer_events()
    now = time.time()
    for eid, open_date in starts.items():
        # pre-match gate: skip any game already kicked off or <2min out, so picks
        # surface before the (8-min) game starts — not after. openDate is UTC '...Z',
        # so parse UTC (calendar.timegm) rather than the local-tz _ts().
        try:
            ks = calendar.timegm(time.strptime(str(open_date)[:19], '%Y-%m-%dT%H:%M:%S'))
        except Exception:
            ks = 0
        if not ks or ks - now < PREGAME_LEAD_S:
            continue
        m = event_markets(eid)
        tw = m.get('three_way') or []
        home_nm = next((r['name'] for r in tw if r['name'].lower() != 'draw'), '')
        away_nm = next((r['name'] for r in tw if r['name'].lower() != 'draw' and r['name'] != home_nm), '')
        # ---------------- 1. underdog fade (3-way) ----------------
        tw = m.get('three_way') or []
        if len(tw) == 3:
            home = next((r for r in tw if r['name'].lower() != 'draw'), None)
            away = next((r for r in tw if r['name'].lower() != 'draw' and r is not home), None)
            draw = next((r for r in tw if r['name'].lower() == 'draw'), None)
            if home and away and draw and home['dec'] and away['dec'] and draw['dec']:
                iv = [1/home['dec'], 1/draw['dec'], 1/away['dec']]; t = sum(iv)
                ph, pd, pa = iv[0]/t, iv[1]/t, iv[2]/t
                # underdog = home/away side with lower implied
                if ph <= pa:
                    und, und_dec, und_impl, und_alias = home, home['dec'], ph, home['alias']
                else:
                    und, und_dec, und_impl, und_alias = away, away['dec'], pa, away['alias']
                # Underdog MIRROR: bet the book's dog (3-way ML) only when the non-draw Elo
                # actually favors the dog — the book misprices WHO the favorite is. p_und is
                # the dog's chance to win; convert to a draw-adjusted outright probability and
                # require a real +EV edge (not the raw p_und>implied test, which ignored the
                # ~15-27% draw tax). The Elo gate + dec ceiling excludes the +600+ deep dogs
                # the old gpg 'good team at +300' fade bet (which bled 8/73).
                fav_alias = home['alias'] if und_alias != home['alias'] else away['alias']
                p_und = _elo_win_prob(nd_elo, und_alias, fav_alias)
                p_out = _p_outright(p_und)
                ev = p_out * und_dec - 1.0
                if (UNDERDOG_ON and p_und >= CONF_FLOOR and und_dec <= DOG_DEC_MAX
                        and und_dec > 1.0 and ev > EV_MIN):
                    out.append({'type': 'underdog_3way', 'eventId': eid,
                                'home': home_nm, 'away': away_nm,
                                'side': und_alias, 'dec': und_dec,
                                'edge': round(ev, 4),
                                'implied': und_impl, 'p_fav': round(p_und, 4),
                                'p_out': round(p_out, 4), 'p_est': round(p_out, 4),
                                'deeplink': _link(und['marketId'], und['sel'])})
        # ---------------- 2. favorite -0.5 (2 Way Spread) ----------------
        sp = m.get('spread2') or []
        # ONLY the -0.5 line is "wins outright" (draw loses) — the same outcome as the
        # 3-way ML favorite. FanDuel shifts the spread to -1.5/-2.5 for STRONG favorites,
        # and "win by 2+" is a HARDER bet than "win outright"; grabbing any negative
        # handicap (old: handicap < 0) priced those -1.5/-2.5 spreads with the wins-outright
        # probability and mis-routed them over the (correct) ML. Filter to exactly -0.5.
        fav_spread = [r for r in sp if r['handicap'] is not None
                      and abs(float(r['handicap']) + 0.5) < 0.01]
        if fav_spread and tw:
            f = fav_spread[0]  # the -0.5 runner (favorite)
            fav3 = None
            for r in tw:
                if r['alias'] and r['alias'] == f['alias']:
                    fav3 = r
            if f['dec'] and f['dec'] > FAV_SPREAD_DEC_MIN:
                home_a = _alias(home_nm); away_a = _alias(away_nm)
                dog_alias = away_a if home_a == f['alias'] else home_a
                p_fav = _elo_win_prob(nd_elo, f['alias'], dog_alias)
                if p_fav < CONF_FLOOR:
                    continue  # coin-flip favorite: the non-draw Elo must be >=65% sure of the W
                gap = elo.get(f['alias'], BASE) - elo.get(dog_alias, BASE)
                # draw-adjusted outright win prob from the non-draw Elo (the matchup signal),
                # not the player-career win-rate sweep (which ignores who they're playing here).
                p_out = _p_outright(p_fav)
                # The -0.5 spread and the 3-way favorite ML are the SAME bet (favorite wins
                # outright, draw loses). Route to whichever pays MORE: when the ML is looser
                # than the spread, load the ML instead of dropping an otherwise +EV pick.
                # (type stays 'favorite_spread' so the existing settle still grades it; the
                # outcome is identical, only the market + price differ.)
                # Guard the ML switch: fav3 and f must be the SAME gamer's
                # "win outright" price. A gross gap means the alias matched a
                # different runner (book data glitch) — refuse to follow it.
                if fav3 and fav3['dec'] and f['dec'] and f['dec'] < fav3['dec'] <= f['dec'] * 2.0:
                    bet_dec, bet_mkt, bet_sel, via = fav3['dec'], fav3['marketId'], fav3['sel'], 'ml'
                else:
                    bet_dec, bet_mkt, bet_sel, via = f['dec'], f['marketId'], f['sel'], 'spread'
                ev = p_out * bet_dec - 1.0
                kelly = ev / (bet_dec - 1.0) if bet_dec > 1.0 else 0.0
                half = kelly * KELLY_FRAC
                if ev <= EV_MIN:
                    continue
                out.append({'type': 'favorite_spread', 'eventId': eid,
                            'home': home_nm, 'away': away_nm,
                            'side': f['alias'], 'dec': bet_dec, 'edge': round(ev, 4),
                            'hl3': (fav3['dec'] if fav3 else None), 'handicap': f['handicap'],
                            'via': via,
                            'elo_gap': round(gap, 0),
                            'p_fav': round(p_fav, 4), 'p_out': round(p_out, 4),
                            'p_est': round(p_out, 4),
                            'kelly': round(half, 4),
                            'deeplink': _link(bet_mkt, bet_sel)})
        # ---------------- 3. totals (Total Goals) ----------------
        tg = m.get('total_goals') or []
        if TOTALS_ON and gpg and len(tg) == 2 and tw:
            home_a = next((r['alias'] for r in tw if r['name'].lower() != 'draw'), '')
            away_a = None
            for r in tw:
                if r['name'].lower() != 'draw' and r['alias'] != home_a:
                    away_a = r['alias']
            over = next((r for r in tg if r['name'].lower() == 'over'), None)
            under = next((r for r in tg if r['name'].lower() == 'under'), None)
            if over and under and over['dec'] and under['dec'] and over['handicap'] is not None:
                line = float(over['handicap'])
                po = h2h_p_over(gpg, home_a, away_a, line)
                iv = [1/over['dec'], 1/under['dec']]; s = sum(iv)
                mk_over, mk_under = iv[0]/s, iv[1]/s
                if OVERS_ON and po - mk_over >= TOTALS_BAR_OVER:
                    out.append({'type': 'totals_over', 'eventId': eid,
                                'home': home_nm, 'away': away_nm, 'side': f'Over {line}',
                                'line': line,
                                'dec': over['dec'], 'edge': po - mk_over, 'p': po,
                                'deeplink': _link(over['marketId'], over['sel'], over['handicap'])})
                elif (1 - po) - mk_under >= TOTALS_BAR:
                    out.append({'type': 'totals_under', 'eventId': eid,
                                'home': home_nm, 'away': away_nm, 'side': f'Under {line}',
                                'line': line,
                                'dec': under['dec'], 'edge': (1 - po) - mk_under, 'p': 1 - po,
                                'deeplink': _link(under['marketId'], under['sel'], under['handicap'])})
    return out


def h2h_p_over(gpg, pa, pb, line):
    g = gpg['gpg']; sd = gpg.get('resid_sd', 1.4)
    default = sum(g.values()) / len(g) if g else 1.6
    mu = g.get(pa, default) + g.get(pb, default)
    z = (line - mu) / sd
    return 1.0 - 0.5 * (1.0 + math.erf(z / math.sqrt(2.0)))


def main():
    mode = sys.argv[1] if len(sys.argv) > 1 else ''
    if mode == 'pick':
        starts = esoccer_events()      # {eventId: openDate}
        now = time.time()
        rows = []
        if os.path.exists(LEDGER):
            rows = [json.loads(l) for l in open(LEDGER, encoding='utf-8') if l.strip()]
        seen = {r.get('key') for r in rows}
        expired = 0
        for r in rows:
            if r.get('status') != 'open':
                continue
            st = _ts(r.get('start') or '')
            if not st:
                st = _ts(r.get('placed') or '')   # legacy row: fall back to pick age
            if st and now - st > EXPIRE_AFTER_S:
                r['status'] = 'expired'
                expired += 1
        n = 0
        ps = picks()
        for p in ps:
            key = f"{p['eventId']}:{p['type']}:{p['side']}"
            if key in seen:
                continue
            row = {'key': key, 'book': 'fanduel', 'league': 'h2hggl8',
                   'eventId': p['eventId'], 'model': 'fd_h2h_all',
                   'type': p['type'], 'side': p['side'], 'price_dec': p['dec'],
                   'via': p.get('via'),
                   'home': p.get('home'), 'away': p.get('away'),
                   'start': starts.get(p['eventId'], ''),
                   'edge': round(p['edge'], 4), 'deeplink': p.get('deeplink'),
                   'elo_gap': p.get('elo_gap'), 'p_est': p.get('p_est'),
                   'p_fav': p.get('p_fav'),
                   'kelly': p.get('kelly'),
                   'status': 'open',
                   'placed': time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime())}
            rows.append(row)
            seen.add(key)
            n += 1
        with open(LEDGER, 'w', encoding='utf-8') as f:
            for r in rows:
                f.write(json.dumps(r) + '\n')
        print(f"fd_h2h_picks pick: {n} new, {expired} expired")
    else:
        ps = picks()
        print(f"esoccer events: {len({p['eventId'] for p in ps})}, picks: {len(ps)}")
        for p in ps:
            print(f"  {p['type']:18} {p['side']:10} @ {p['dec']:.2f}  edge={p['edge']:+.2f}  {p.get('deeplink') or ''}")


if __name__ == '__main__':
    main()
