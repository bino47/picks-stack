#!/usr/bin/env python
"""scheduler.py — in-process scheduler + status server for the cloud host.

Jobs (running-flag guarded, never overlap):
  esb_cycle      every 10 min: backfill (delta) -> picker pick -> settle -> report
  model_book     every 10 min: model sportsbook paper book pick+settle
  kalshi_recorder every 2h:   Kalshi esports quotes/settlements sweep

Web endpoints (for the local boards / any viewer to pull):
  GET /          status page
  GET /data      {esb_ledger, model_sb_ledger, kalshi state}
  GET /card      the board card (converted self_site picks shape)
  POST /card     desktop pushes its self_site_picks.json (?token=PIPE_CARD_TOKEN)
"""
import json, os, re, subprocess, sys, threading, time, calendar, base64
import datetime as dt
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

HERE = os.path.dirname(os.path.abspath(__file__))
HIST = os.environ.get('SCORER_HISTORY_DIR', os.path.join(HERE, 'data'))
PY = sys.executable
os.makedirs(HIST, exist_ok=True)

# ---- pipeline ledger backup (GitHub branch, mirrors the board shim) --------
# /var/data and the service fs are BOTH ephemeral on the Render free tier:
# every deploy/spin-down wipes the paper ledgers, permanently orphaning any
# board placement whose pick has not settled yet. Snapshot them to the
# board-db branch (distinct filenames; the board only restores board.db.bak)
# and restore on boot when a local ledger is fresh. No-op without the token.
GH_TOKEN  = (os.environ.get('GH_BACKUP_TOKEN') or '').strip()
GH_REPO   = (os.environ.get('GH_BACKUP_REPO') or 'bino47/picks-stack').strip()
GH_BRANCH = (os.environ.get('GH_BACKUP_BRANCH') or 'board-db').strip()
LEDGER_FILES = {                      # remote path -> local path
    'pipeline/ledgers/esb_paper_ledger.jsonl':    os.path.join(HIST, 'esb_paper_ledger.jsonl'),
    'pipeline/ledgers/esb_bb_paper_ledger.jsonl': os.path.join(HIST, 'esb_bb_paper_ledger.jsonl'),
    'pipeline/ledgers/bb_cycle_debug.log':       os.path.join(HIST, 'bb_cycle_debug.log'),
    'pipeline/ledgers/fifa_board_ledger.jsonl':   os.path.join(HIST, 'fifa_board_ledger.jsonl'),
    'pipeline/ledgers/fd_h2h_picks_ledger.jsonl': os.path.join(HIST, 'fd_h2h_picks_ledger.jsonl'),
    'pipeline/ledgers/model_sb_ledger.jsonl':     os.path.join(HERE, 'model_sb_ledger.jsonl'),
    # result corpora (the model TRAINING data) — wiped on every deploy, which
    # was stalling 2K (empty corpus) and freezing the FIFA gpg at the stale
    # seed. real_games.json is trimmed-to-recent before push (3.5MB > 1MB cap).
    'pipeline/corpus/real_games.json':            os.path.join(HIST, 'history', 'real_games.json'),
    'pipeline/corpus/esb_bb_games.jsonl':         os.path.join(HIST, 'esb_bb_games.jsonl'),
    # the desktop-pushed self-site card must survive redeploys too (else every
    # pipeline restart wipes /var/data/self_site_picks.json and empties the board)
    'pipeline/ledgers/self_site_picks.json':      os.path.join(HIST, 'self_site_picks.json'),
    'pipeline/ledgers/bestbook_placed.json':      os.path.join(HIST, 'bestbook_placed.json'),
    # TT rows mirror Roy's LIVE card, which drops a match the moment it goes
    # live/finishes — so the pick vanishes exactly when the user live-bets it.
    # Snapshot seen TT rows here so they survive Roy's card rotation AND our own
    # redeploys; the board grace window is then applied against this snapshot.
    'pipeline/ledgers/tt_picks.json':             os.path.join(HIST, 'tt_picks.json'),
    # friend's NBA (2K) + FIFA picks drop off his LIVE card the moment the game
    # tips off — snapshot them so they survive his rotation AND our redeploys,
    # exactly like tt_picks.json (the board grace window applies against this).
    'pipeline/ledgers/friend_picks.json':         os.path.join(HIST, 'friend_picks.json'),
}
_last_pushed = {}

def _gh(path, method='GET', body=None, timeout=30):
    req = urllib.request.Request('https://api.github.com' + path,
        headers={'Authorization': 'token ' + GH_TOKEN,
                 'Accept': 'application/vnd.github+json',
                 'Content-Type': 'application/json'},
        method=method, data=json.dumps(body).encode() if body is not None else None)
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return r.status, json.loads(r.read().decode() or '{}')

def ledgers_restore():
    """Boot: restore any ledger that is missing/empty locally."""
    if not GH_TOKEN:
        return
    for rpath, lpath in LEDGER_FILES.items():
        try:
            local = os.path.exists(lpath) and os.path.getsize(lpath) > 0
            if local:
                continue
            st, d = _gh(f'/repos/{GH_REPO}/contents/{rpath}?ref={GH_BRANCH}')
            raw = base64.b64decode(d.get('content') or b'')
            if not raw:
                continue
            os.makedirs(os.path.dirname(lpath), exist_ok=True)
            with open(lpath, 'wb') as f:
                f.write(raw)
            _last_pushed[rpath] = raw
            print('ledger restore:', rpath, '->', lpath)
        except Exception as e:
            print('ledger restore skipped:', rpath, e)

_CORPUS_TRIM = {   # rpath -> recent days to keep (result corpora exceed the 1MB Contents API cap;
                    # the seed merge in betsapi_feed restores full history locally, so the
                    # backup only needs a recent window)
    'pipeline/corpus/real_games.json': 6,
}

def _trim_bytes(rpath, lpath):
    """Bytes to back up, trimming large result corpora to a recent window so the
    push stays under GitHub's 1MB file cap. Non-corpus files pass through raw."""
    if rpath not in _CORPUS_TRIM:
        with open(lpath, 'rb') as f:
            return f.read()
    try:
        if lpath.endswith('.json'):   # real_games.json -> {'by_date': {day: [...]}}
            d = json.load(open(lpath, encoding='utf-8'))
            by = d.get('by_date', {})
            keep = sorted(by)[-_CORPUS_TRIM[rpath]:]
            d['by_date'] = {k: by[k] for k in keep}
            return json.dumps(d).encode()
    except Exception:
        pass
    with open(lpath, 'rb') as f:
        return f.read()


def _ledger_backup_loop():
    """Every 10 min: push ledgers whose bytes changed since the last push."""
    if not GH_TOKEN:
        return
    while True:
        time.sleep(600)
        for rpath, lpath in LEDGER_FILES.items():
            try:
                if not (os.path.exists(lpath) and os.path.getsize(lpath)):
                    continue
                raw = _trim_bytes(rpath, lpath)
                if _last_pushed.get(rpath) == raw:
                    continue
                sha = None
                try:
                    st, d = _gh(f'/repos/{GH_REPO}/contents/{rpath}?ref={GH_BRANCH}')
                    sha = d.get('sha')
                    if base64.b64decode(d.get('content') or b'') == raw:
                        _last_pushed[rpath] = raw
                        continue        # remote already matches local
                except Exception:
                    sha = None
                body = {'message': 'pipeline ledger backup ' + rpath,
                        'content': base64.b64encode(raw).decode(),
                        'branch': GH_BRANCH}
                if sha:
                    body['sha'] = sha
                _gh(f'/repos/{GH_REPO}/contents/{rpath}', method='PUT', body=body)
                _last_pushed[rpath] = raw
            except Exception as e:
                print('ledger backup failed:', rpath, e)


def _backup_one(rpath, lpath):
    """Push one local file to the board-db branch (used by the 10-min loop AND
    immediately by self_site_card_push so a push survives a restart before the
    next loop tick). Returns True on success."""
    if not GH_TOKEN:
        return False
    try:
        if not (os.path.exists(lpath) and os.path.getsize(lpath)):
            return False
        raw = _trim_bytes(rpath, lpath)
        if _last_pushed.get(rpath) == raw:
            return True
        sha = None
        try:
            st, d = _gh(f'/repos/{GH_REPO}/contents/{rpath}?ref={GH_BRANCH}')
            sha = d.get('sha')
            if base64.b64decode(d.get('content') or b'') == raw:
                _last_pushed[rpath] = raw
                return True
        except Exception:
            sha = None
        body = {'message': 'pipeline ledger backup ' + rpath,
                'content': base64.b64encode(raw).decode(),
                'branch': GH_BRANCH}
        if sha:
            body['sha'] = sha
        _gh(f'/repos/{GH_REPO}/contents/{rpath}', method='PUT', body=body)
        _last_pushed[rpath] = raw
        return True
    except Exception as e:
        print('backup_one failed:', rpath, e)
        return False


JOBS = [
    # (name, interval_s, script, args)
    ('esb_cycle', 600, 'esb_cycle.py', []),
    # esb backfill: separate, slower job (was part of the 10-min esb_cycle; the
    # 40-page deep walk was burning the 3600-req/hr BetsAPI budget). Hourly
    # keeps the training corpus fresh without hammering.
    ('esb_backfill', 3600, 'esb_backfill.py', []),
    ('bb_cycle', 600, 'esb_bb_cycle.py', []),
    ('deucelab_tt', 600, 'deucelab_tt_picker.py', ['cycle']),
    ('hr_recorder', 300, 'hr_feed.py', ['--snap']),   # Hard Rock Bet odds (public feed, no key)
    ('kalshi_recorder', 7200, 'kalshi_esports_recorder.py', []),
    ('scorer_cycle', 600, '', []),
    ('fd_h2h_picks', 180, 'fd_h2h_picks.py', ['pick']),   # 3min (was 10m): surface pre-match picks before the 8-min game kicks off
    ('self_2k_ou', 600, 'self_2k_ou.py', ['cycle']),   # ridge_engine fair_p vs FanDuel 2K O/U
]

def scorer_cycle():
    """Refresh H2H GG results, then re-score the source board's live card.

    Env notes: h2hggl_recorder reads SCORER_HISTORY_DIR/real_games.json, so it
    gets $HIST/history; source_observer reads $SCORER_DATA_ROOT/history/*, so it
    gets SCORER_DATA_ROOT=$HIST. Both converge on the files the model books read.
    """
    env = dict(os.environ,
               SCORER_HISTORY_DIR=os.path.join(HIST, 'history'),
               SCORER_DATA_ROOT=HIST,
               PYTHONPATH='', PYTHONHOME='')
    for script, args in (('h2hggl_recorder.py', ['--days', '3']),
                         ('betsapi_feed.py', ['--days', '3', '--pages', '3']),
                         ('source_observer.py', ['--live'])):
        try:
            r = subprocess.run([PY, '-I', os.path.join(HERE, 'scorer', script)] + args,
                               capture_output=True, text=True, timeout=280, env=env)
            out = (r.stdout or '').strip()
            print(f'[scorer:{script}] rc={r.returncode} {out[:400]}', flush=True)
            if r.returncode == 0:
                _last_ok['scorer_cycle'] = dt.datetime.utcnow().isoformat() + 'Z'
            elif r.stderr:
                print(f'[scorer:{script}] ERR {r.stderr[-500:]}', flush=True)
        except Exception as e:
            print(f'[scorer:{script}] EXC {e}', flush=True)
        time.sleep(2)
    # After the results feed refreshes, settle any FanDuel esoccer picks whose
    # games have finished (the picker expires them but never graded win/loss).
    fd_h2h_settle()
_running = {}
_last_ok = {}


def run_job(name, script, args):
    if _running.get(name):
        return
    _running[name] = True
    try:
        r = subprocess.run([PY, '-I', os.path.join(HERE, script)] + args,
                           capture_output=True, text=True, timeout=280,
                           env=dict(os.environ, SCORER_HISTORY_DIR=HIST,
                                    BETSAPI_KEY=os.environ.get('BETSAPI_KEY', ''),
                                    PYTHONPATH='', PYTHONHOME=''))
        out = (r.stdout or '').strip()
        print(f'[{name}] rc={r.returncode} {out[:400]}', flush=True)
        if r.returncode == 0:
            _last_ok[name] = dt.datetime.utcnow().isoformat() + 'Z'
        elif r.stderr:
            print(f'[{name}] ERR {r.stderr[-500:]}', flush=True)
    except Exception as e:
        print(f'[{name}] EXC {e}', flush=True)
    finally:
        _running[name] = False


def esb_cycle():
    """pick -> settle -> report, as one cycle (backfill is its own slower job)."""
    for script, args in (('esb_picker.py', ['pick']),
                         ('esb_picker.py', ['settle']), ('esb_picker.py', ['report'])):
        run_job('esb:' + script, script, args)
    _last_ok['esb_cycle'] = dt.datetime.utcnow().isoformat() + 'Z'


def loop():
    t0 = time.time()
    while True:
        for name, interval, script, args in JOBS:
            due = (time.time() - t0) % interval < 60 or (name not in _last_ok and _last_ok.get('_boot') is None)
            if name == 'esb_cycle' and due:
                threading.Thread(target=esb_cycle, daemon=True).start()
            elif name == 'scorer_cycle' and due:
                threading.Thread(target=scorer_cycle, daemon=True).start()
            elif due and not _running.get(name):
                threading.Thread(target=run_job, args=(name, script, args), daemon=True).start()
        time.sleep(55)


def read(path):
    try:
        return open(path, encoding='utf-8').read()
    except Exception:
        return None


def read_tail(path, n=400):
    """Last n lines of a jsonl ledger — ledgers grow unbounded and would
    bloat the /board payload; the Sims tab only needs recent + graded rows."""
    try:
        lines = open(path, encoding='utf-8').read().splitlines()
        return '\n'.join(lines[-n:])
    except Exception:
        return None


# ---------- board shim: serve bets/graded in the hosted board's format ----------
def _am2dec(v):
    """American odds -> decimal, or None."""
    try:
        v = float(v)
    except (TypeError, ValueError):
        return None
    if v > 0:
        return 1 + v / 100.0
    if v < 0:
        return 1 + 100.0 / abs(v)
    return None


def _ev_at(p, am):
    """EV FRACTION of betting price `am` at model prob p (0-1); None if unknown."""
    d = _am2dec(am)
    if d is None or p is None:
        return None
    return float(p) * d - 1.0


def _q_am(q):
    """bet365 quote -> American price, for either quote shape:
    esb quotes are (am, quote_time) tuples, bb quotes are {'am': ...} dicts."""
    if isinstance(q, dict):
        return q.get('am')
    if isinstance(q, (tuple, list)) and q:
        return q[0]
    return None


def _esb_note_ev(o, q):
    """EV fraction for a bet365 twin note: recompute at the REAL quoted price
    when bet365's odds differ from the card (the card's own ev is priced at the
    source book) — the displayed price and the displayed EV must agree.
    Works across ledger schemas: esb rows carry model_p, bb rows p_model."""
    am = _q_am(q)
    if am is not None:
        p = o.get('model_p')
        if p is None:
            p = o.get('p_model')
        ev = _ev_at(p, am)
        if ev is not None:
            return ev
    return o.get('ev') or 0


def _esb_iso(ts):
    try:
        return dt.datetime.fromtimestamp(int(ts), dt.timezone.utc).isoformat()
    except Exception:
        return ''


# --- FanDuel FIFA (esoccer) picks ---------------------------------------------
# The observer scores the friend board's FIFA rows (FIFA_<hash>_* keys). To put
# them on OUR board with one-click FanDuel slips, join those keys back to the
# friend's live /data, which carries the addToBetslip URLs, real club names and
# tip time. Bettable-only: no friend row = nothing to point at = no row.
FRIEND_BASE = "https://picks.001msk001.cc/p/ZKHxK1Wrkl88RjbayhBkSaUspEjM_fqw"
# 2026-12-01: the board mirrors the FRIEND board ONLY — the native 'brain'
# lanes (observer-model nba 2K, esb esoccer) are OFF; flip to False to
# restore model-generated rows.
# 2026-12-10: flipped OFF — run the USER'S OWN model (Elo+goal-rate esb, NBA
# model_sb), not the friend mirror, which went cold.
FRIEND_MIRROR_ONLY = False
# 2026-12-10: user asked to take the friend's picks OFF the board entirely.
# Gate every friend-mirror block (NBA singles/parlays, FIFA, TT) behind this.
FRIEND_PICKS = False
# 2026-12-15: 2K/NBA -> mirror the FRIEND's picks, paper the user's own. FIFA stays
# on the user's own model (the friend FIFA mirror stays gated by FRIEND_PICKS=False).
FRIEND_NBA = True       # relay the friend's NBA/2K singles + parlays
SELF_2K_ON = False      # user's own 2K (self2kou + esb_bb ridge) -> paper-only, off the board
# 2026-12-11: the desktop self-picks model is DEAD (goal-rate decay + new teams).
# Stop relaying its self_site_picks onto the board — the cloud models (elo 3-way,
# ridge totals) are the source now. Lane data (arb/kalshi/bestbook) is unaffected.
SELF_PICKS = False

_FRIEND = {'at': 0.0, 'data': None}


def _friend_card(max_age=120):
    now = time.time()
    if _FRIEND['data'] is not None and now - _FRIEND['at'] < max_age:
        return _FRIEND['data']
    try:
        req = urllib.request.Request(FRIEND_BASE + '/data',
                                     headers={'User-Agent': 'Mozilla/5.0'})
        data = json.loads(urllib.request.urlopen(req, timeout=25).read().decode())
        _FRIEND.update(at=now, data=data)
        return data
    except Exception:
        return None


def _grade_fifa(o, games_by_date):
    """win/loss/push for one posted FIFA pick, or None while ungraded.

    Matches the finished H2H-feed game by unordered alias pair + nearest start
    within 10 min (esoccer replays the same pairing several times a day).
    Finished-game entries store aliases SORTED, so they do NOT align with the
    score array — map each alias to its score index via the club brand in
    fdName ("Napoli (EXECUTIONER) ...") against the entry's teams.
    """
    try:
        st = dt.datetime.fromisoformat((o.get('start') or '').replace('Z', '+00:00'))
    except Exception:
        return None
    if st > dt.datetime.now(dt.timezone.utc) - dt.timedelta(minutes=20):
        return None  # tip + ~15 min match: not finished yet
    ga_u, gb_u = str(o.get('ga') or '').upper(), str(o.get('gb') or '').upper()
    if not ga_u or not gb_u or ga_u == gb_u:
        return None
    best = None
    # The feed buckets games under the SCHEDULE date (US Eastern), so a
    # late-night UTC start can sit in the previous day's bucket — check both.
    day = dt.timedelta(days=1)
    pool = (games_by_date.get(st.strftime('%Y-%m-%d')) or []) \
         + (games_by_date.get((st - day).strftime('%Y-%m-%d')) or []) \
         + (games_by_date.get((st + day).strftime('%Y-%m-%d')) or [])
    for g in pool:
        if set(g.get('aliases') or []) != {ga_u, gb_u}:
            continue
        if (g.get('status') or '') != 'MATCH_ENDED':
            continue
        try:
            gst = dt.datetime.fromisoformat(str(g.get('start') or '').replace('Z', '+00:00'))
        except Exception:
            continue
        dmin = abs((gst - st).total_seconds()) / 60.0
        if dmin <= 120 and (best is None or dmin < best[0]):
            best = (dmin, g)
    if not best:
        return None
    g = best[1]
    score = g.get('score') or []
    if len(score) != 2:
        return None
    fdn = str(o.get('fdName') or '')
    idx = {}
    # split on the versus separator so the second alias's brand text can't
    # swallow " v " — each half is "<Brand> (<Alias>)".
    for half in re.split(r'\s+v\s+', fdn):
        m = re.search(r'\(\s*([A-Za-z0-9 ]+)\s*\)', half)
        if not m:
            continue
        alias = m.group(1).strip().upper()
        brand = half[:m.start()].strip().upper()
        if alias in (ga_u, gb_u) and brand:
            for i, t in enumerate(g.get('teams') or []):
                if str(t).strip().upper() == brand:
                    idx[alias] = i
                    break
    if ga_u not in idx or gb_u not in idx or idx[ga_u] == idx[gb_u]:
        return None
    marg = score[idx[ga_u]] - score[idx[gb_u]]  # ga goals minus gb goals
    side = (o.get('side') or '').strip()
    m = re.match(r'(?i)^(Over|Under)\s+([\d.]+)$', side)
    if m:
        tot = score[idx[ga_u]] + score[idx[gb_u]]
        line = float(m.group(2))
        if tot > line:
            return 'win' if m.group(1).lower() == 'over' else 'loss'
        if tot < line:
            return 'loss' if m.group(1).lower() == 'over' else 'win'
        return 'push'
    m = re.match(r'(?i)^(%s|%s)\s+([+-]?[\d.]+)$' % (re.escape(ga_u), re.escape(gb_u)), side)
    if m:
        d = marg if m.group(1).upper() == ga_u else -marg
        adj = d + float(m.group(2))
        return 'win' if adj > 0 else ('push' if abs(adj) < 1e-9 else 'loss')
    m = re.match(r'(?i)^(%s|%s)\s+to\s+win$' % (re.escape(ga_u), re.escape(gb_u)), side)
    if m:
        d = marg if m.group(1).upper() == ga_u else -marg
        # 3-way 'to win': a DRAW loses the bet (FanDuel 3-way has no push;
        # the source ledger scores draw-to-win as loss — retro-verified).
        return 'win' if d > 0 else 'loss'
    return None


def fd_h2h_settle():
    """Grade open FanDuel esoccer picks (fd_h2h_picks_ledger) against the H2H
    feed results — closes the pick->settle gap that left every pick expiring
    unresolved. Reuses _grade_fifa (brand-mapped alias->score alignment), which
    is why it is a scheduler-side function rather than a subprocess.
    favorite_spread -> 'ALIAS -0.5', underdog_3way -> 'ALIAS to win', totals
    pass through. Flips status open->graded and stamps result + pnl."""
    lp = os.path.join(HIST, 'fd_h2h_picks_ledger.jsonl')
    raw = read(lp)
    if not raw:
        return
    rows = [json.loads(x) for x in raw.splitlines() if x.strip()]
    try:
        games = json.load(open(os.path.join(HIST, 'history', 'real_games.json'))).get('by_date', {})
    except Exception:
        games = {}
    if not games:
        return

    def _alias(s):
        m = re.search(r'\(([A-Za-z0-9 ]+)\)\s*$', str(s or '').strip())
        return m.group(1).strip().upper() if m else str(s or '').strip().upper()

    changed = 0
    for o in rows:
        # Grade anything not already settled. The picker expires picks 15 min
        # after kickoff, but the settle's 20-min finish-grace lands later — so
        # 'expired' rows must still be graded or every pick is lost to the
        # expire step and nothing ever settles.
        if o.get('status') in ('graded', 'win', 'loss', 'push') or 'result' in o:
            continue
        home, away = str(o.get('home') or ''), str(o.get('away') or '')
        ga, gb = _alias(home), _alias(away)
        if not ga or not gb or ga == gb:
            continue
        side = str(o.get('side') or '').strip()
        typ = o.get('type') or ''
        if typ == 'favorite_spread':
            side_n = '%s -0.5' % side
        elif typ == 'underdog_3way':
            side_n = '%s to win' % side
        else:
            side_n = side  # totals 'Over 1.5' / 'Under 1.5'
        pseudo = {'start': o.get('start'), 'ga': ga, 'gb': gb,
                  'fdName': '%s v %s' % (home, away), 'side': side_n}
        try:
            res = _grade_fifa(pseudo, games)
        except Exception:
            res = None
        if not res:
            continue
        o['status'] = 'graded'
        o['result'] = res
        dec = o.get('price_dec')
        if isinstance(dec, (int, float)) and dec > 0:
            stk = _fifa_spread_stake(dec, p_est=o.get('p_est')) if o.get('type') in ('favorite_spread', 'underdog_3way') else 5.0
            o['pnl'] = round(stk * (dec - 1), 2) if res == 'win' else (-stk if res == 'loss' else 0.0)
        o['graded_at'] = dt.datetime.utcnow().isoformat() + 'Z'
        changed += 1
    if changed:
        try:
            with open(lp, 'w', encoding='utf-8') as f:
                for o in rows:
                    f.write(json.dumps(o) + '\n')
        except Exception:
            pass
        print(f'fd_h2h_settle: graded {changed} pick(s)', flush=True)


# ---- bet365 deep-link resolver (Pulse Score; esoccer is in-play only) -------
# bet365 lists its esoccer (Battle / H2H GG) games essentially in-play only:
# Pulse Score returns fresh slugs for LIVE games via /live-events?sport=soccer
# (slug '/#/IP/EV…C1'), while pre-match esoccer is stale/empty in that feed.
# So the exact-game link resolves once the game is live; before kickoff the
# row falls back to the lobby link. Matches by gamer tags (the only stable
# identity across providers), never by club names.
_PS = {'at': 0.0, 'live': []}
_PS_LOCK = threading.Lock()

# bet365 NJ carries Esoccer H2H GG League + NBA2K (verified 2026-11-19 by
# rendering the live NJ site). The Esoccer quick link opens this EXACT league
# page, which lists games ~1h before kickoff — so a pre-match twin links HERE
# and the game is actually visible (lobby links left the user hunting).
# In-play: bet365 NJ shares the EV event ids with Pulse Score live slugs
# (verified: an in-site click on a live esoccer game went to /#/IP/EV…C1/,
# same ids the resolver serves), so live links are the slug on the NJ domain.
# www.bet365.com from the US bounces to a state picker and LOSES the hash —
# always link www.nj.bet365.com directly. iPhone universal links: the NJ AASA
# (6DYF8FJV35.com.bet365.bet365NJ) covers /* , so iOS opens the app natively.
# Android app is sideloaded (no Play package) — plain https links are correct.
B365 = 'https://www.nj.bet365.com'
B365_H2HGGL_LEAGUE = '/#/AC/B1/C1/D1002/E103371855/G40/N0/'
B365_NBA2K = '/#/AC/B18/C1/D1002/G1453/J97/Q1/F%5E24/'
# bet365 twins are FRESH-only: bet365 lists esoccer/NBA2K ~1h ahead, so a twin
# for a game further out opens a page where the game isn't there yet
# (user 2026-11-19: "if it's too far away game doesn't show").
B365_TWIN_WINDOW = 3600


def _bet365_live(ttl=90):
    """Pulse Score live bet365 soccer events, cached; [] on any failure."""
    key = (os.environ.get('PULSESCORE_KEY') or '').strip()
    if not key:
        return []
    now = time.time()
    if now - _PS['at'] < ttl:
        return _PS['live']
    if not _PS_LOCK.acquire(blocking=False):
        return _PS['live']
    try:
        req = urllib.request.Request(
            'https://api.pulsescore.net/api/v3/bet365/live-events?sport=soccer&limit=100',
            headers={'X-Secret': key, 'User-Agent': 'board-host/1.0'})
        d = json.loads(urllib.request.urlopen(req, timeout=12).read().decode())
        _PS['live'] = [{'home': e.get('home') or '', 'away': e.get('away') or '',
                        'league': e.get('league') or '', 'slug': e.get('slug') or ''}
                       for e in (d.get('events') or [])]
        _PS['at'] = now
    except Exception:
        _PS['at'] = now    # back off this cycle; lobby links serve
    finally:
        _PS_LOCK.release()
    return _PS['live']

def _bet365_slug(home, away):
    """bet365 deep-link slug for the LIVE esoccer game matching both tags."""
    want = set(_mgm_tags(home or '') + _mgm_tags(away or ''))
    want = {w for w in want if w}
    if not want:
        return ''
    for e in _bet365_live():
        lg = (e['league'] or '').lower()
        if not ('esoccer' in lg or 'battle' in lg or 'gg league' in lg):
            continue
        have = set(_mgm_tags(e['home'])) | set(_mgm_tags(e['away']))
        if want.issubset(have) and e.get('slug'):
            return e['slug']
    return ''


# ---- bet365 live quotes (BetsAPI prematch odds = the real bet365 prices) ----
# Twin rows used to clone the source book's price. The sims books don't arb
# each other, so bet365's line/price routinely diverges by the time the user
# opens the app (2026-11-18: MIST +8.5/-125 card vs bet365 -120; ABYSS +4.5
# card vs bet365 +6.5; Under 108.5 card vs bet365 104.5). Quote the real
# bet365 numbers and stamp the row with the quote time (BetsAPI snapshots lag
# a few minutes). Cached 10 min — the board re-polls /board constantly.
_BQ = {'at': 0.0, 'up': [], 'odds': {}}
_BQ_LOCK = threading.Lock()
_BQ_TTL = 600

def _bapi(path):
    tok = (os.environ.get('BETSAPI_KEY') or '').strip()
    if not tok:
        return {}
    sep = '&' if '?' in path else '?'
    req = urllib.request.Request('https://api.betsapi.com' + path + sep + 'token=' + tok,
                                 headers={'User-Agent': 'board-host/1.0'})
    return json.loads(urllib.request.urlopen(req, timeout=12).read().decode() or '{}')

def _b365_upcoming():
    """bet365 eBasketball GG 4x5 upcoming events (sport 18 / league 25067)."""
    now = time.time()
    if now - _BQ['at'] < _BQ_TTL or not _BQ_LOCK.acquire(blocking=False):
        return _BQ['up']
    try:
        out = []
        for page in (1, 2):
            rs = _bapi('/v1/events/upcoming?sport_id=18&league_id=25067&page=%d' % page).get('results') or []
            out += rs
            if len(rs) < 50:
                break
        _BQ['up'] = out
    except Exception:
        pass
    finally:
        _BQ['at'] = now
        _BQ_LOCK.release()
    return _BQ['up']

def _b365_odds(eid, ttl=None):
    """bet365 odds for one event. ttl: per-call override of the 10-min cache —
    callers pass a SHORT ttl for games near kickoff so the twin's price is
    fresh when the user is about to bet (volume is tiny: only the last ~15
    minutes of an event's life refresh faster)."""
    now = time.time()
    c = _BQ['odds'].get(eid)
    if c and now - c[0] < (ttl or _BQ_TTL):
        return c[1]
    try:
        r = _bapi('/v1/event/odds?event_id=%s' % eid).get('results') or {}
    except Exception:
        r = {}
    _BQ['odds'][eid] = (now, r)
    return r

def _dec2am(d):
    try:
        d = float(d)
    except (TypeError, ValueError):
        return None
    if not 1.01 <= d <= 50:
        return None
    return int(round((d - 1) * 100)) if d >= 2 else int(round(-100 / (d - 1)))

def _tag1(name):
    m = re.match(r'^(.*?)\s*\(([^()]+)\)$', (name or '').strip())
    return (m.group(2) or '').strip().upper() if m else ''

def _hm(add_time):
    try:
        return dt.datetime.fromtimestamp(int(add_time), dt.timezone.utc).strftime('%H:%M')
    except Exception:
        return ''

def _b365_esb_quote(o):
    """bet365 3-way refresh for an open esoccer pick: (am, 'HH:MM') or None."""
    eid = o.get('event_id')
    if not eid:
        return None
    # near kickoff: refresh the quote at most every 2.5 min instead of 10
    try:
        mins_to_start = (int(o.get('time') or 0) - time.time()) / 60.0
    except (TypeError, ValueError):
        mins_to_start = -99
    ttl = 150 if -15 <= mins_to_start <= 15 else None
    row = (_b365_odds(eid, ttl).get('1_1') or [{}])[0]
    od = row.get('home_od') if (o.get('side') or '') == (o.get('home') or '') else row.get('away_od')
    am = _dec2am(od)
    return (am, _hm(row.get('add_time'))) if am is not None else None

def _b365_bb_event(tags):
    """The bet365 GG event whose two gamer tags match (or None)."""
    want = {str(t or '').upper() for t in tags}
    want.discard('')
    if len(want) != 2:
        return None
    for e in _b365_upcoming():
        if {_tag1((e.get('home') or {}).get('name')),
                _tag1((e.get('away') or {}).get('name'))} == want:
            return e
    return None

def _b365_bb_quote(tags, market, side_tag, ou):
    """Real bet365 quote for an eBasketball GG pick; tags identify the game.

    market 'ML'|'SPREAD'|'TOTAL'. Returns {'am','line','desc','at'} or None
    when bet365 has no prematch odds for the fixture (the row then falls back
    to the source-book price with a verify flag).
    """
    ev = _b365_bb_event(tags)
    if not ev:
        return None
    # near kickoff: refresh the quote at most every 2.5 min instead of 10
    try:
        mins_to_start = (int(ev.get('time') or 0) - time.time()) / 60.0
    except (TypeError, ValueError):
        mins_to_start = -99
    r = _b365_odds(ev['id'], 150 if -15 <= mins_to_start <= 15 else None)
    mkt = (market or '').upper()
    stag = str(side_tag or '').upper()
    ht = _tag1((ev.get('home') or {}).get('name'))
    if mkt == 'ML':
        row = (r.get('18_1') or [{}])[0]
        am = _dec2am(row.get('home_od') if stag == ht else row.get('away_od'))
        return ({'am': am, 'line': None, 'desc': 'ML', 'at': _hm(row.get('add_time'))}
                if am is not None else None)
    if mkt == 'SPREAD':
        row = (r.get('18_2') or [{}])[0]
        try:
            hcp = float(str(row.get('handicap') or '').split(',')[0])
        except ValueError:
            return None
        if stag == ht:
            am, bl = _dec2am(row.get('home_od')), hcp
        else:
            am, bl = _dec2am(row.get('away_od')), -hcp
        if am is None:
            return None
        return {'am': am, 'line': bl, 'desc': '%+.1f' % bl, 'at': _hm(row.get('add_time'))}
    if mkt == 'TOTAL':
        row = (r.get('18_3') or [{}])[0]
        try:
            tot = float(str(row.get('handicap') or '').split(',')[0])
        except ValueError:
            return None
        over = str(ou or '').upper().startswith('O')
        am = _dec2am(row.get('over_od') if over else row.get('under_od'))
        if am is None:
            return None
        return {'am': am, 'line': tot,
                'desc': '%s %.1f' % ('Over' if over else 'Under', tot),
                'at': _hm(row.get('add_time'))}
    return None

def _b365_twin_note(q, card_price, card_line, howto):
    """Note fragment for a bet365 twin: live quote + moved-line/price flags."""
    if not q:
        return (' | bet365: not listed yet — it lists eBasketball only ~30 min '
                'before kickoff (about 5 games ahead). Check back closer to start; '
                'the price shown is the source book\'s. If it never appears by '
                'kickoff, bet365 pulled the game.'
                + howto)
    frag = " | bet365 now %s @ %s (quote %s UTC)" % (q['desc'], q['am'], q['at'])
    try:
        if card_line is not None and q['line'] is not None and abs(float(card_line) - float(q['line'])) > 0.01:
            frag += " — LINE MOVED (card %s)" % card_line
    except (TypeError, ValueError):
        pass
    try:
        if card_price is not None and int(card_price) != int(q['am']):
            frag += " (card %s)" % card_price
    except (TypeError, ValueError):
        pass
    return frag + howto


# ---- TT (table ping-pong) Kelly sizing ------------------------------------
# Roy's TT mirror used to pass his flat stakes straight through ($5 exact games,
# $10 totals). Size singles by Kelly instead, on a CALIBRATED per-market win
# rate from Roy's own graded history (tt_grades.jsonl) — NOT the observer's
# NBA-extrapolated model_win (reads ~90% on a +270 Exact-Games longshot, would
# bet nearly the whole roll). Calibration snapshot (2026-11-28):
#   Exact Games  138-264  -> 34.3%
#   Total         72- 54  -> 57.1%
TT_P_BY_MARKET = {'exact': 0.343, 'total': 0.571}
TT_KELLY_FRAC = 0.25         # quarter-Kelly (matches the user's standing preference)
TT_STAKE_CAP_PCT = 0.10      # hard ceiling: 10% of the TT roll
TT_STAKE_FLOOR = 5.0
# Per-market HARD dollar caps = the user's actual book limits (2026-11-29):
#   Exact Games ("3 games")  -> ~$37.5
#   Over/Under (total)       -> ~$30 (matches the 2K O/U limit)
# These override the 10%-of-roll ceiling when lower.
TT_STAKE_CAP = {'exact': 37.5, 'total': 30.0}


def _tt_kelly_stake(f, tt_bank):
    """Kelly stake for one TT row; keeps Roy's raw stake for parlays/unknown
    markets (no clean per-leg probability)."""
    if not tt_bank or tt_bank <= 0:
        return f.get('stake')
    if f.get('kind') == 'parlay':
        return f.get('stake')
    mkt = (f.get('market') or '').lower()
    if 'exact' in mkt:
        p = TT_P_BY_MARKET['exact']
        hard_cap = TT_STAKE_CAP['exact']
    elif 'total' in mkt or 'over' in mkt or 'under' in mkt:
        p = TT_P_BY_MARKET['total']
        hard_cap = TT_STAKE_CAP['total']
    else:
        return f.get('stake')
    try:
        am = float(f.get('price'))
    except (TypeError, ValueError):
        return f.get('stake')
    dec = 1 + am / 100.0 if am > 0 else 1 + 100.0 / abs(am)
    if dec <= 1:
        return f.get('stake')
    kelly = (p * dec - 1.0) / (dec - 1.0)
    if kelly <= 0:
        return TT_STAKE_FLOOR
    stake = tt_bank * kelly * TT_KELLY_FRAC
    cap = min(hard_cap, tt_bank * TT_STAKE_CAP_PCT)
    return round(max(TT_STAKE_FLOOR, min(stake, cap)), 2)


FIFA_SPREAD_P_WIN = 0.52      # favorite_spread win rate, relaxed from the old 0.48 shrink: realized
                              # 139W-119L = 0.539 over n=258 (avg dec 2.317, break-even 43.1%, edge
                              # +10.8pt ~3.5σ). Keep ~2pt below realized for regression safety.
FIFA_SPREAD_KELLY_FRAC = 0.50  # HALF-Kelly (user: full Kelly would get him limited at the book)
FIFA_SPREAD_FLOOR = 5.0
FIFA_SPREAD_CAP = 100.0      # happy medium (2026-12-18, was $50): fifa was sizing too small;
                             # bigger than the old cap, still ~$100 not $700. Half-Kelly still
                             # scales weaker favorites DOWN to the floor.
FIFA_KELLY_BANKROLL = 500.0  # Kelly reference so the $100 cap is the STRONG-confidence top:
                             # p_est ~0.48 -> ~$30, ~0.55 -> ~$55, ~0.61 -> ~$75, >=0.69 -> $100.


def _fifa_bankroll():
    try:
        return float(json.load(open(os.path.join(HIST, 'esb_paper_state.json'))).get('bankroll', 1000.0))
    except Exception:
        return 1000.0


def _fifa_spread_stake(dec, bankroll=None, p_est=None, cap=None):
    """Half-Kelly on the favorite_spread's win probability, floored and capped.
    p_est (optional) = the Elo-gap win prob from fd_h2h_picks (logistic fit n=396);
    it replaces the flat FIFA_SPREAD_P_WIN so the stake scales with confidence
    (deep-neg gap -> small, strong Elo favorite -> up to the cap). `cap` defaults
    to FIFA_SPREAD_CAP; Hard Rock passes HR_MAX_STAKE (its own higher ceiling)."""
    br = bankroll if bankroll is not None else FIFA_KELLY_BANKROLL
    cap = cap if cap is not None else FIFA_SPREAD_CAP
    if not dec or dec <= 1 or not br or br <= 0:
        return 20.0                 # fall back to the old flat
    p = p_est if (p_est is not None and 0 < p_est < 1) else FIFA_SPREAD_P_WIN
    kelly = (p * dec - 1.0) / (dec - 1.0)
    if kelly <= 0:
        return FIFA_SPREAD_FLOOR
    stake = br * kelly * FIFA_SPREAD_KELLY_FRAC
    return round(max(FIFA_SPREAD_FLOOR, min(stake, cap)), 2)


# ---- Hard Rock Bet deep-link resolver (public GraphQL feed, no key) --------
# HR carries the SAME GG slates (eBasketball GG / eSoccer GG) and TT Elite.
# Event deeplink format (verified 200): app.hardrock.bet/sports/{sport}/event/{id}
# where sport = basketball / soccer / table_tennis. Event `id` + alias pair come
# from the public GetEvents feed (hr_feed.py already records it). Match a pick's
# alias pair (nba/fifa GG names carry "(ALIAS)"; TT carries real player names).
HR_API = 'https://api.hardrocksportsbook.com'
HR_Q = 'channel=NEW_JERSEY_ONLINE&segment=nj&region=us&language=enus'
HR_COMP = {'nba': '2850079457773617416',   # eBasketball - GG League
           'fifa': '1565830772516716800',  # eSoccer - GG League
           'tt': '754964912222535699'}     # TT Elite Series
HR_SPORT = {'nba': 'basketball', 'fifa': 'soccer', 'tt': 'table_tennis'}
HR_SLATE = {'nba': 'https://app.hardrock.bet/leagues/esports/ebasketballGgLeague',
            'fifa': 'https://app.hardrock.bet/leagues/esports/esoccerGgLeague',
            'tt': 'https://app.hardrock.bet/leagues/table-tennis/ttEliteSeries'}
_HR_CACHE = {'at': 0.0, 'data': {}}


def _hr_events(lg):
    """Cached Hard Rock upcoming events for one league -> [{id, name, aliases, start}].
    5-min TTL; empty on feed failure."""
    now = time.time()
    if _HR_CACHE['data'].get(lg) and now - _HR_CACHE['at'] < 300:
        return _HR_CACHE['data'][lg]
    cid = HR_COMP.get(lg)
    if not cid:
        return []
    try:
        req = urllib.request.Request(
            f'{HR_API}/java-graphql/operation/GetEvents?{HR_Q}&compIds={cid}&limit=40',
            headers={'User-Agent': 'Mozilla/5.0 (Windows NT 10.0; Win64; x64) Chrome/131.0',
                     'Accept': 'application/json'})
        d = json.loads(urllib.request.urlopen(req, timeout=25).read().decode('utf-8', 'replace'))
        evs = d.get('data', {}).get('betSync', {}).get('events', {}).get('data', [])
        out = []
        for e in evs:
            name = e.get('name') or ''
            aliases = [a.strip().upper() for a in re.findall(r'\(([^)]+)\)', name)]
            out.append({'id': e.get('id'), 'name': name, 'aliases': aliases,
                        'start': float(e.get('eventTime', 0)) / 1000.0})
        _HR_CACHE['data'][lg] = out
        _HR_CACHE['at'] = now
        return out
    except Exception:
        return _HR_CACHE['data'].get(lg, [])


def _hr_event_link(lg, home, away):
    """Deeplink for a pick on Hard Rock, or '' if the fixture isn't listed there.
    nba/fifa match by the GG alias pair (extract "(ALIAS)" from either the bare
    tag or "Brand (ALIAS)" display form); tt matches by player surname tokens."""
    sport = HR_SPORT.get(lg)
    if not sport:
        return ''
    def _alias(s):
        m = re.search(r'\(([^)]+)\)\s*$', (s or '').strip())
        return (m.group(1).strip().upper() if m else (s or '').strip().upper())
    hu, au = _alias(home), _alias(away)
    for e in _hr_events(lg):
        if lg == 'tt':
            nm = (e.get('name') or '').replace(' vs. ', ' vs ')
            def _last(s):
                t = re.sub(r'[^a-z ]', '', (s or '').lower()).split()
                return t[-1] if t else ''
            if _last(home) and _last(away) and _last(home) in nm.lower() and _last(away) in nm.lower():
                return f'https://app.hardrock.bet/sports/{sport}/event/{e.get("id")}'
        else:
            pars = set(e.get('aliases') or [])
            if hu and au and hu in pars and au in pars:
                return f'https://app.hardrock.bet/sports/{sport}/event/{e.get("id")}'
    return ''


def _unbook(key):
    """Strip a trailing book suffix so twins share one base key for grading."""
    k = str(key or '')
    for suf in ('|bet365', '|betmgm', '|borgata', '|fanduel', '|draftkings', '|hardrock',
                '|caesars', '__BETMGM', '__BORGATA'):
        if k.endswith(suf):
            k = k[:-len(suf)]
            break
    return k


# Max suggested stake ($): flat ceiling on every bet. The user can't stake
# $700 (their real per-bet limits are tens of dollars — 2K O/U capped at ~$30),
# and a $700 top end is useless weighting to them, so keep the whole spread
# inside a bettable range. Higher-conviction picks still size above lower ones
# — just capped here instead of at $700.
MAX_STAKE = 50.0
HR_MAX_STAKE = 150.0   # Hard Rock never limits the user — its twins get a HIGHER ceiling
                       # than FanDuel's $100, but still a sane happy medium (not the old $700).

# ---- FanDuel exact-event resolver (public, unauthenticated feed) ------------
# 2026-12-10: FanDuel esoccer/eBasketball exact-event links ARE cloud-buildable.
# The public content-managed-page feed needs no login/session; slip links are
# flat addToBetslip URLs. Coupons:
#   esoccer 3-way  -> eventTypeId=1,  coupon 44607 (Moneyline 3-way, gamer tags)
#   eBasketball     -> eventTypeId=7522, coupon 34936 (Totals) / ML on event page
#   totals (both)   -> per-game event-page endpoint (x-sportsbook-region: nj)
# Slip: nj.sportsbook.fanduel.com/addToBetslip?marketId=<mid>&selectionId=<sel>
_FD_ACC = 'FhMFpcPWXMeyZxOx'
_FD_SPORT = ('https://sbapi.nj.sportsbook.fanduel.com/api/content-managed-page'
             '?_ak=%s&eventTypeId=%s&page=SPORT&timezone=US/Eastern')
_FD_EVENTPAGE = ('https://api.sportsbook.fanduel.com/sbapi/event-page'
                 '?_ak=%s&eventId=%s&tab=popular&useCombinedTouchdownsVirtualMarket=true'
                 '&useQuickBets=true')
_FD_HEADERS = {'x-sportsbook-region': 'nj'}
_FD_CACHE = {'at': 0.0, 'soccer': {}, 'bball': {}}
_FD_EP = {}              # eventId:tab -> (ts, event-page JSON)
_FD_EP_TTL = 600.0       # 10-min cache (was 120): fewer event-page round-trips, less RAM churn
_FD_EP_MAX = 300         # cap the in-memory event-page cache; evict oldest past this (stops the leak)
_BB_CACHE = {'at': 0.0, 'data': None}   # memoized board_bets() result
_FD_LOCK = threading.Lock()


def _fd_get(url, headers=None, tries=3):
    import urllib.request as _ur
    import urllib.error as _ue
    h = {'User-Agent': 'Mozilla/5.0 (Windows NT 10.0; Win64; x64)'}
    if headers:
        h.update(headers)
    for i in range(tries):
        try:
            req = _ur.Request(url, headers=h)
            with _ur.urlopen(req, timeout=20) as r:
                return json.loads(r.read().decode())
        except Exception:
            if i == tries - 1:
                return {}
            time.sleep(1.5)


def _fd_markets(event_type_id):
    """Cache the three-way market map for a FanDuel event type: alias-pair ->
    list of {marketId, marketName, runners:[{name,alias,selectionId}]}."""
    now = time.time()
    key = 'soccer' if event_type_id == 1 else 'bball'
    if now - _FD_CACHE['at'] < 300 and _FD_CACHE[key]:
        return _FD_CACHE[key]
    if not _FD_LOCK.acquire(blocking=False):
        return _FD_CACHE[key]
    try:
        d = _fd_get(_FD_SPORT % (_FD_ACC, event_type_id))
        attachments = (d or {}).get('attachments') or {}
        mkts = attachments.get('markets') or {}
        out = {}
        for mid, mm in mkts.items():
            # only pre-match AVB_EVENT 3-way / totals markets we can slip-link
            if mm.get('marketLevels') != ['AVB_EVENT']:
                continue
            runners = []
            for r in mm.get('runners') or []:
                name = r.get('runnerName') or ''
                al = ''
                am = re.search(r'\(([A-Za-z0-9 ]+)\)\s*$', name)
                if am:
                    al = am.group(1).strip().upper()
                runners.append({'name': name, 'alias': al,
                                'selectionId': r.get('selectionId'),
                                'handicap': r.get('handicap')})
            out.setdefault(str(mm.get('eventId')), []).append({
                'marketId': mid, 'marketName': mm.get('marketName'),
                'eventId': mm.get('eventId'), 'runners': runners})
        _FD_CACHE[key] = out
        _FD_CACHE['at'] = now
        return out
    except Exception:
        _FD_CACHE[key] = {}
        _FD_CACHE['at'] = now
        return {}
    finally:
        _FD_LOCK.release()


def _fd_tag(name):
    m = re.search(r'\(([A-Za-z0-9 ]+)\)\s*$', (name or '').strip())
    return m.group(1).strip().upper() if m else (name or '').strip().upper()


def _fd_slip_3way(home, away, side):
    """Return (web, app) addToBetslip links for an esoccer 3-way pick, or (None,None).

    home/away = full BetsAPI team names with (TAG); side = 'team (TAG)' or 'Draw'.
    Matches the FanDuel eSoccer H2H GG 3-way coupon by gamer-tag pair."""
    ha = _fd_tag(home); aa = _fd_tag(away)
    side_alias = _fd_tag(side)
    for evid, markets in _fd_markets(1).items():
        for m in markets:
            if (m.get('marketName') or '') not in ('Moneyline (3 way)', 'Moneyline (3-way)'):
                continue
            tags = {r['alias'] for r in m['runners']}
            if not ({ha, aa} <= tags):
                continue
            # resolve the side runner
            for r in m['runners']:
                if side.lower().strip() == 'draw':
                    if r['name'].lower().strip() == 'draw':
                        sel = r['selectionId']
                        return _fd_link(m['marketId'], sel)
                elif r['alias'] == side_alias and r['alias'] in (ha, aa):
                    sel = r['selectionId']
                    return _fd_link(m['marketId'], sel)
    return None, None


def _fd_link(market_id, selection_id, handicap=None):
    # web = FLAT params on nj.* (bracket-index format is dead on this host);
    # app = account.* host with bracket-index params -> deep-links into the app.
    web = ('https://nj.sportsbook.fanduel.com/addToBetslip?marketId=%s&selectionId=%s'
           % (market_id, selection_id))
    app = ('https://account.sportsbook.fanduel.com/sportsbook/addToBetslip'
           '?marketId[0]=%s&selectionId[0]=%s' % (market_id, selection_id))
    return web, app


def _fd_eventpage(event_id, tpl):
    """Cached event-page fetch (eventId-keyed, 2-min TTL). The board render resolves
    every fifa/2K row against FanDuel; without this a single load fires that many
    round-trips and the board feels slow."""
    key = '%s:%s' % (tpl, event_id)
    now = time.time()
    hit = _FD_EP.get(key)
    if hit and now - hit[0] < _FD_EP_TTL:
        return hit[1]
    ep = _fd_get(tpl % (_FD_ACC, event_id), _FD_HEADERS)
    _FD_EP[key] = (now, ep)
    if len(_FD_EP) > _FD_EP_MAX:          # bound the cache: drop the oldest entries (stops the RAM leak)
        for _k in sorted(_FD_EP, key=lambda _k: _FD_EP[_k][0])[:len(_FD_EP) - _FD_EP_MAX]:
            _FD_EP.pop(_k, None)
    return ep


def _fd_slip_for(o):
    """Resolve an esb esoccer pick to a FanDuel addToBetslip slip (web, app).

    o = ledger row with home/away (full names + TAG), market, side. Returns
    (None, None) when the pick has no FanDuel slip (usar/unknown side)."""
    home = o.get('home') or ''
    away = o.get('away') or ''
    market = (o.get('market') or '').strip()
    side = (o.get('side') or '').strip()
    if market == '3way':
        return _fd_slip_3way(home, away, side)
    # totals
    m = re.search(r'([\d.]+)\s*$', market)
    if m and ('Total' in market):
        return _fd_slip_total(home, away, side, float(m.group(1)))
    return None, None


def _fd_slip_total(home, away, side, line):
    """Return (web, app) for an esoccer Total Goals pick. Requires the eventId from
    the 3-way coupon, then the per-game event-page for the Total Goals market."""
    ha = _fd_tag(home); aa = _fd_tag(away)
    for evid, markets in _fd_markets(1).items():
        if any((m.get('marketName') or '') in ('Moneyline (3 way)',) and
               {ha, aa} <= {r['alias'] for r in m['runners']} for m in markets):
            # found the game's 3-way market -> eventId
            fd_event = evid
            ep = _fd_eventpage(fd_event, _FD_EVENTPAGE)
            am = (ep or {}).get('attachments') or {}
            em = am.get('markets') or {}
            want = 'over' if (side or '').strip().upper().startswith('O') else 'under'
            for mid, mm in em.items():
                if (mm.get('marketName') or '').lower().strip() != 'total goals':
                    continue
                # line on runner handicap; match the side
                for r in mm.get('runners') or []:
                    rn = (r.get('runnerName') or '').lower().strip()
                    if rn == want and abs(float(r.get('handicap') or 0) - float(line)) < 0.05:
                        return _fd_link(mid, r.get('selectionId'), r.get('handicap'))
            return None, None
    return None, None


# ---- eBasketball (2K) FanDuel resolver --------------------------------------
# eventTypeId=7522 carries the eBasketball H2H GG League (tag-named teams like
# "OKC Thunder (CHARM)"). ML/Spread markets are ON the SPORT page; "Total Points"
# (O/U) lives on the per-game event-page (tab=all). Same flat addToBetslip slip.
_FD_EVENTPAGE_ALL = ('https://api.sportsbook.fanduel.com/sbapi/event-page'
                     '?_ak=%s&eventId=%s&tab=all&useCombinedTouchdownsVirtualMarket=true'
                     '&useQuickBets=true')


def _fd_bb_event(home, away):
    """Find the FanDuel eventId + a marketId for an eBasketball GG tag pair, else None."""
    ha = _fd_tag(home); aa = _fd_tag(away)
    for evid, markets in _fd_markets(7522).items():
        for m in markets:
            if (m.get('marketName') or '') not in ('Moneyline', 'Spread'):
                continue
            if {ha, aa} <= {r['alias'] for r in m['runners']}:
                return evid
    return None


def _fd_slip_bb(o):
    """Resolve a bb (2K / eBasketball GG) pick to a FanDuel addToBetslip slip.

    o has home/away (full 'Brand (TAG)' names), market ('Moneyline'/'Spread'/'Total',
    from mkt map), side ('team (TAG)' / 'Over N pts' / 'Under N pts'), line, ou.
    Returns (web, app) or (None, None)."""
    home = o.get('home') or ''
    away = o.get('away') or ''
    evid = _fd_bb_event(home, away)
    if not evid:
        return None, None
    ep = _fd_eventpage(evid, _FD_EVENTPAGE_ALL)
    am = (ep or {}).get('attachments') or {}
    em = am.get('markets') or {}
    mkt = {'ML': 'Moneyline', 'SPREAD': 'Spread', 'TOTAL': 'Total'}.get(
        o.get('market'), o.get('market'))
    side = (o.get('side') or '').strip()
    for mid, mm in em.items():
        nm = (mm.get('marketName') or '')
        if mkt in ('Total', 'TOTAL') and nm.lower().strip() != 'total points':
            continue
        if mkt == 'Moneyline' and nm not in ('Moneyline',):
            continue
        if mkt == 'Spread' and nm not in ('Spread',):
            continue
        for r in mm.get('runners') or []:
            rn = (r.get('runnerName') or '').lower().strip()
            if mkt in ('Total', 'TOTAL'):
                want = 'over' if side.upper().startswith('O') else 'under'
                if rn == want:
                    # FanDuel totals is MOVING_HANDICAP — the line moves. Only link
                    # when the runner's handicap still matches the pick's line; a
                    # moved line would otherwise deep-link to the wrong total.
                    hc = r.get('handicap'); line = o.get('line')
                    if line is not None and hc is not None and abs(float(hc) - float(line)) > 0.5:
                        continue
                    return _fd_link(mid, r.get('selectionId'), r.get('handicap'))
            else:
                if _fd_tag(rn) and _fd_tag(rn) == _fd_tag(side):
                    return _fd_link(mid, r.get('selectionId'))
    return None, None



def _fd_slip_fd_h2h(o):
    """LIVE-resolve an fd_h2h pick to a FanDuel slip (web, app). Re-fetches the
    event-page so marketId/selectionId are CURRENT — the stored link goes stale as
    the 8-min esoccer games move/finish, which is why FIFA links 'didn't work' while
    the live-resolved 2K slips did. Returns (None,None) for a closed/moved market."""
    eid = o.get('eventId'); typ = o.get('type'); side = o.get('side') or ''
    if not eid or not typ:
        return None, None
    try:
        ep = _fd_eventpage(eid, _FD_EVENTPAGE)
    except Exception:
        return None, None
    em = (ep or {}).get('attachments', {}).get('markets', {})
    if typ in ('totals_over', 'totals_under'):
        want = 'over' if typ == 'totals_over' else 'under'
        for mid, mm in em.items():
            if (mm.get('marketName') or '').lower().strip() != 'total goals':
                continue
            for r in mm.get('runners') or []:
                if (r.get('runnerName') or '').lower().strip() == want:
                    return _fd_link(mid, r.get('selectionId'))
        return None, None
    target = {'underdog_3way': 'Moneyline (3 way)', 'favorite_spread': '2 Way Spread'}.get(typ)
    if not target:
        return None, None
    alias = _fd_tag(side)
    for mid, mm in em.items():
        if (mm.get('marketName') or '') != target:
            continue
        for r in mm.get('runners') or []:
            if _fd_tag(r.get('runnerName')) == alias:
                return _fd_link(mid, r.get('selectionId'))
    return None, None


def _board_game_pair(b):
    t = set(re.findall(r'\(([A-Za-z0-9]+)\)', str(b.get('ga') or ''))) | \
        set(re.findall(r'\(([A-Za-z0-9]+)\)', str(b.get('gb') or '')))
    if len(t) < 2:
        t = {str(b.get('ga') or '')[:14].upper(), str(b.get('gb') or '')[:14].upper()}
    return tuple(sorted(t))


def _board_total_side(b):
    m = re.match(r'(Over|Under)\b', str(b.get('side') or ''), re.I)
    return m.group(1).title() if m else None


def _board_mid(b):
    m = re.search(r'marketId(?:%5B0%5D|\[0\])?=([0-9.]+)', str(b.get('web') or ''))
    return m.group(1) if m else None


def _dedupe_board_bets(bets):
    """SAFETY NET (user: 'make sure I'm never betting both sides of the same
    game'). Applied to everything /board serves:
      1. identical key -> one row;
      2. same game + same total side + same marketId (or same line) -> one row
         (same bet twice = double stake, never a second opinion);
      3. same game offered BOTH Over and Under -> keep the self2kou (ridge)
         side when it is one of them, else keep the first; the loser is dropped.
      Rematches are different GAMES (different marketId) and survive."""
    out, seen_keys = [], set()
    others, totals = [], {}
    for b in bets:
        k = b.get('key') or ''
        if k and k in seen_keys:
            continue
        if k:
            seen_keys.add(k)
        if 'total' in str(b.get('market') or '').lower():
            side = _board_total_side(b)
            if side:
                totals.setdefault(_board_game_pair(b), {}).setdefault(side, []).append(b)
                continue
        others.append(b)
    for pair, sides in totals.items():
        keep_side = None
        if len(sides) > 1:
            ours = [s for s, rows in sides.items() if any(r.get('kind') == 'self2kou' for r in rows)]
            if len(ours) == 1:
                keep_side = ours[0]
        for side, rows in sides.items():
            if keep_side and side != keep_side:
                continue
            seen_ids, first = set(), None
            for r in rows:
                mid = _board_mid(r)
                # book-aware fallback so cross-book twins (bet365 vs hardrock etc.)
                # survive; only a same-BOOK duplicate is a genuine double-stake.
                ident = ('mid', mid) if mid else ('line', str(r.get('book') or '') + '|' + str(r.get('side') or ''))
                if ident in seen_ids:
                    continue
                seen_ids.add(ident)
                if first is None:
                    first = r
                out.append(r)
    out.extend(others)
    return out


def board_bets_cached(ttl=300.0):
    """Memoize board_bets(): the N FanDuel event-page lookups it performs run once
    per ttl, not on every /board poll — the 'board is slow' fix."""
    now = time.time()
    if _BB_CACHE['data'] is not None and now - _BB_CACHE['at'] < ttl:
        return _BB_CACHE['data']
    data = board_bets()
    _BB_CACHE['data'] = data
    _BB_CACHE['at'] = now
    return data


def board_bets():
    bets = []
    # ---- FanDuel H2H GG model picks (fd_h2h_picks) ----
    try:
        fh_rows = [json.loads(x) for x in (read(os.path.join(HIST, 'fd_h2h_picks_ledger.jsonl')) or '').splitlines() if x.strip()]
    except Exception:
        fh_rows = []
    for o in fh_rows:
        status = o.get('status')
        # 2026-12-17: recently-settled FIFA picks stay visible (dimmed, no slip)
        # for 45 min — the open window on 8-min games is so short the FIFA tab
        # looked empty even while the lane was firing every ~30 min.
        if status == 'graded':
            try:
                ga = dt.datetime.strptime(str(o.get('graded_at') or '')[:19], '%Y-%m-%dT%H:%M:%S')
                age_min = (dt.datetime.utcnow() - ga).total_seconds() / 60.0
            except Exception:
                continue
            if age_min > 45:
                continue
            dec = o.get('price_dec') or 0
            try:
                am = round(100 * (dec - 1)) if dec >= 2 else round(-100 / (dec - 1))
            except Exception:
                am = 0
            mt = {'underdog_3way': 'Moneyline (3 way)', 'favorite_spread': '2 Way Spread (-0.5)',
                  'totals_over': 'Total Goals', 'totals_under': 'Total Goals'}.get(o.get('type'), o.get('type'))
            pnl = o.get('pnl') or 0
            res = (o.get('result') or 'settled').upper()
            bets.append({'key': 'fdh2h:%s' % o.get('key'), 'kind': 'fd_h2h', 'league': 'fifa',
                         'lgName': 'FanDuel eSoccer H2H GG — model picks (settled)',
                         'match': '%s v %s' % (o.get('home'), o.get('away')),
                         'ga': o.get('home'), 'gb': o.get('away'),
                         'market': mt, 'side': o.get('side'),
                         'price': am, 'stake': 5, 'start': (o.get('start') or ''),
                         'note': 'settled %s %s$%.2f · %sZ' % (
                             res, '+' if pnl >= 0 else '\u2212', abs(pnl), str(o.get('graded_at'))[:16]),
                         'armed': False, 'book': 'fanduel', 'line': '', 'legs': [],
                         'web': '', 'app': ''})
            continue
        if status != 'open':
            continue
        dec = o.get('price_dec') or 0
        try:
            am = round(100 * (dec - 1)) if dec >= 2 else round(-100 / (dec - 1))
        except Exception:
            am = 0
        mt = {'underdog_3way': 'Moneyline (3 way)', 'favorite_spread': '2 Way Spread (-0.5)',
              'totals_over': 'Total Goals', 'totals_under': 'Total Goals'}.get(o.get('type'), o.get('type'))
        web = app = None
        try:
            web, app = _fd_slip_fd_h2h(o)
        except Exception:
            web = app = None
        if not web:
            continue   # live market gone (game finished/moved) — drop, don't render a dead button
        bets.append({'key': 'fdh2h:%s' % o.get('key'), 'kind': 'fd_h2h', 'league': 'fifa',
                     'lgName': 'FanDuel eSoccer H2H GG — model picks',
                     'match': '%s v %s' % (o.get('home'), o.get('away')),
                     'ga': o.get('home'), 'gb': o.get('away'),
                     'market': mt, 'side': o.get('side'),
                     'price': am, 'stake': (_fifa_spread_stake(dec, p_est=o.get('p_est')) if o.get('type') in ('favorite_spread', 'underdog_3way') else 5),
                     'hr_stake': (_fifa_spread_stake(dec, p_est=o.get('p_est'), cap=HR_MAX_STAKE) if o.get('type') in ('favorite_spread', 'underdog_3way') else 5),
                     'start': (o.get('start') or ''),
                     'note': 'model edge %+.1f%%' % (100 * (o.get('edge') or 0)),
                     'armed': True, 'book': 'fanduel', 'line': '', 'legs': [],
                     'web': web or '', 'app': app or ''})
    # ---- self 2K O/U (ridge_engine fair_p vs FanDuel totals) ----
    if not SELF_2K_ON:
        s2k_rows = []
    else:
        try:
            s2k_rows = [json.loads(x) for x in (read(os.path.join(HIST, 'self_2k_ou_ledger.jsonl')) or '').splitlines() if x.strip()]
        except Exception:
            s2k_rows = []
    for o in s2k_rows:
        if o.get('status') != 'open' or not o.get('web'):
            continue
        # repair legacy bracket-format links (dead on nj.*) baked into old ledger
        # rows: rebuild flat web + account.* app deeplink from the ids.
        _m = re.search(r'marketId(?:%5B0%5D|\[0\])=([^&]+).*?selectionId(?:%5B0%5D|\[0\])=([^&]+)',
                       o.get('web') or '')
        web_l, app_l = o.get('web') or '', o.get('app') or ''
        if _m and 'marketId[0]=' in (o.get('web') or ''):
            web_l = ('https://nj.sportsbook.fanduel.com/addToBetslip?marketId=%s&selectionId=%s'
                     % (_m.group(1), _m.group(2)))
        if _m:
            app_l = ('https://account.sportsbook.fanduel.com/sportsbook/addToBetslip'
                     '?marketId[0]=%s&selectionId[0]=%s' % (_m.group(1), _m.group(2)))
        _tip = str(o.get('tip') or o.get('start') or '')
        _tipshort = (_tip[11:16] + ' UTC') if len(_tip) >= 16 else ''
        bets.append({'key': 'self2kou:%s' % o.get('key'), 'kind': 'self2kou', 'league': 'nba',
                     'lgName': 'NBA 2K eBasketball — ridge O/U',
                     'match': '%s v %s' % (o.get('home'), o.get('away')),
                     'ga': o.get('home'), 'gb': o.get('away'),
                     'market': 'Total', 'side': o.get('side'),
                     'time': o.get('time'), 'start': o.get('start'),
                     'price': o.get('price_am'), 'stake': 20.0,
                     'note': ('tips %s · fair %.0f%% EV %+.0f%%' % (_tipshort, 100 * (o.get('fair_p') or 0), 100 * (o.get('ev') or 0))
                              if _tipshort else
                              'fair %.0f%% EV %+.0f%%' % (100 * (o.get('fair_p') or 0), 100 * (o.get('ev') or 0))),
                     'armed': True, 'book': 'fanduel', 'line': '', 'legs': [],
                     'web': web_l, 'app': app_l or web_l})
    # partner profile: live bankrolls from the books (the board header reads these)
    try: nba_br = json.load(open(os.path.join(HERE, 'model_paper_state.json'))).get('bankroll_now', 1000.0)
    except Exception: nba_br = 1000.0
    try: fifa_br = json.load(open(os.path.join(HIST, 'esb_paper_state.json'))).get('bankroll', 1000.0)
    except Exception: fifa_br = 1000.0
    partner = {"id": "model", "name": "The Model",
               "bankroll": round(nba_br, 2), "fifaBankroll": round(fifa_br, 2),
               "nflBankroll": 0, "cap": MAX_STAKE}
    # ESB soccer paper picks (open) — key must match /graded keys exactly
    try:
        rows = [json.loads(x) for x in (read(os.path.join(HIST, 'esb_paper_ledger.jsonl')) or '').splitlines() if x.strip()]
    except Exception:
        rows = []
    for o in rows:
        if o.get('status') != 'open':
            continue
        # Quarter-point totals ("Over 5.75") are a split-handicap averaging
        # artifact ("5.5,6.0" -> 5.75); MGM/Borgata/bet365 only carry whole or
        # half-point totals, so a quarter-point total has no bettable line. Drop.
        _mkt = (o.get('market') or '').strip()
        if _mkt.lower().startswith('total'):
            _mm = re.search(r'([\d.]+)\s*$', _mkt)
            if _mm and abs(float(_mm.group(1)) % 0.5) > 1e-9:
                continue
        # show games that haven't started yet, plus a ~9-min live grace so the
        # bet365 twin can still resolve the exact (in-play-only) esoccer game.
        # Stale picks past the grace expire, not display.
        st_ts = 0
        try:
            st_ts = int(o.get('time') or 0)
            if st_ts and st_ts + 540 < time.time():
                continue
        except Exception:
            pass
        # bet365 twin is FRESH-only (see B365_TWIN_WINDOW): bet365 lists these
        # games ~1h ahead; further out the game isn't on the site yet. The
        # MGM/Borgata twins below are NOT gated — Entain lists further ahead.
        b365_fresh = (not st_ts) or (st_ts - time.time() <= B365_TWIN_WINDOW)
        base = 'esb:%s:%s' % (o.get('event_id'), (o.get('side') or '').strip())
        if o.get('league') == 'h2hggl8':
            # bet365-only league ("Esoccer H2H GG League - 8 mins play"):
            # no MGM/Borgata twin row and no cds-api resolver (different
            # provider). Single bet365 row: pre-match opens bet365's OWN
            # league page (games list there ~1h before kickoff); once live,
            # the exact in-play game via the Pulse Score slug.
            if not b365_fresh:
                continue
            b365 = _bet365_slug(o.get('home'), o.get('away'))
            q = _b365_esb_quote(o)
            tgt = (B365 + b365) if b365 else (B365 + B365_H2HGGL_LEAGUE)
            bets.append({
                'key': base + '|bet365', 'kind': 'esb', 'league': o.get('league'),
                'lgName': 'bet365: Soccer > Esports > Esoccer H2H GG League - 8 mins play',
                'match': '%s v %s' % (o.get('home'), o.get('away')),
                'ga': o.get('home'), 'gb': o.get('away'),
                'market': o.get('market'), 'side': o.get('side'),
                'price': (q[0] if q else o.get('price_am')), 'stake': o.get('stake'),
                'start': _esb_iso(o.get('time')),
                'note': ('model %.1f%% EV %+.1f%%' % (100 * (o.get('model_p') or 0), 100 * _esb_note_ev(o, q))
                         + ((' | bet365 now @ %s (quote %s UTC, card %s)'
                             % (q[0], q[1], o.get('price_am'))) if q
                            else ' | bet365: no live quote — verify odds before betting')
                         + (' | bet365: opens the exact live game — check the odds match before betting.'
                            if b365 else
                            ' | bet365: opens bet365\'s Esoccer H2H GG League page — the game lists there '
                            '(games post ~1h before kickoff; if it says betting closed, check back near kickoff).')),
                'armed': True, 'book': 'bet365', 'line': '', 'legs': [],
                'web': tgt, 'app': tgt})
            # FanDuel twin: eSoccer H2H GG is FanDuel-carried. Resolve the exact
            # addToBetslip slip from the public feed; fall back to the FD esoccer
            # lobby (still placeable) when the resolver misses.
            fd_web, fd_app = _fd_slip_for(o)
            if fd_web:
                bets.append({
                    'key': base + '|fanduel', 'kind': 'esb', 'league': o.get('league'),
                    'lgName': 'FanDuel: Soccer > Esports (eSoccer H2H GG) — find the match',
                    'match': '%s v %s' % (o.get('home'), o.get('away')),
                    'ga': o.get('home'), 'gb': o.get('away'),
                    'market': o.get('market'), 'side': o.get('side'),
                    'price': o.get('price_am'), 'stake': o.get('stake'),
                    'start': _esb_iso(o.get('time')),
                    'note': ('model %.1f%% EV %+.1f%% | FanDuel: opens the exact '
                             'selection — check the odds match before betting.'
                             % (100 * (o.get('model_p') or 0), 100 * (o.get('ev') or 0))),
                    'armed': True, 'book': 'fanduel', 'line': '', 'legs': [],
                    'web': fd_web, 'app': fd_app or fd_web})
            continue
        # bet365 twin (user bettable there since 11-18): same pick at bet365's
        # odds (the BetsAPI feed prices these leagues off bet365). Exact-game
        # deep link once LIVE (Pulse Score esoccer is in-play only); before
        # kickoff the bet365 NJ lobby + manual match check (no verified league
        # page for the Battle/Volta comps yet). FRESH-only window applies.
        if b365_fresh:
            b365 = _bet365_slug(o.get('home'), o.get('away'))
            q = _b365_esb_quote(o)
            bets.append({
                'key': base + '|bet365', 'kind': 'esb', 'league': o.get('league'),
                'lgName': 'bet365: Soccer > Esports — find this league (e.g. Esoccer Battle - 8 mins play)',
                'match': '%s v %s' % (o.get('home'), o.get('away')),
                'ga': o.get('home'), 'gb': o.get('away'),
                'market': o.get('market'), 'side': o.get('side'),
                'price': (q[0] if q else o.get('price_am')), 'stake': o.get('stake'),
                'start': _esb_iso(o.get('time')),
                'note': ('model %.1f%% EV %+.1f%% | bet365: '
                         % (100 * (o.get('model_p') or 0), 100 * _esb_note_ev(o, q))
                         + (('now @ %s (quote %s UTC, card %s) — '
                             % (q[0], q[1], o.get('price_am'))) if q
                            else 'no live quote — verify odds. ')
                         + ('opens the exact live game — check the odds match before betting.'
                            if b365 else
                            'open bet365 (NJ) > Soccer > Esports, find the same match, check the '
                            'odds match before betting.')),
                'armed': True, 'book': 'bet365', 'line': '', 'legs': [],
                'web': (B365 + b365) if b365 else B365,
                'app': (B365 + b365) if b365 else B365})
        note = ('model %.1f%% EV %+.1f%%' % (100 * (o.get('model_p') or 0), 100 * (o.get('ev') or 0))
            + ' | Same game at BOTH books - place at one, then tap Skip on the other row. ')
        # exact-game deep link: resolve once, ids are shared across both books
        # (same Entain NJ platform). Unresolved picks are dropped from the
        # board (paper-only) unless the feed itself is down, in which case
        # lobby links serve as the fallback.
        epath = _mgm_event_path(108, o.get('home') or '', o.get('away') or '',
                                int(o.get('time') or 0))
        # bettable-only board: show a slip ONLY when the exact fixture is live
        # on the books' shared feed (ids are shared, so one hit covers both
        # rows). A miss with a healthy feed = neither book carries this game
        # tonight -> paper bet only, keep it off the board. If the feed itself
        # is down (empty fixture list) we can't tell, so keep the old
        # lobby-link rows rather than blanking the board.
        if not epath and _mgm_fixtures(108):
            continue
        note += ('Links open the exact match - check odds match before betting.' if epath
                 else 'The link opens the esoccer lobby: find the same match, check odds match before betting.')
        # 'app' = mobile-web (sports.*): plain web page, does NOT open the app
        # by itself. The BOARD front-end (index.html appHref()) rewrites these
        # per platform: Android intent:// deep links with the real package
        # names (com.playmgm.nj.sports / com.borgata.nj.sports); iPhone the
        # /*/sportsapp/* universal-link route on the www. domains (AASA covers
        # only that prefix; sports.* is Redirex-302'd so never used for iOS).
        p108 = epath or 'esoccer-108'
        for book, web, app in (
                ('betmgm', 'https://www.nj.betmgm.com/en/sports/' + p108,
                 'https://sports.betmgm.com/en/sports/' + p108),
                ('borgata', 'https://www.borgataonline.com/en/sports/' + p108,
                 'https://sports.borgataonline.com/en/sports/' + p108)):
            bets.append({
                'key': base + '|' + book, 'kind': 'esb', 'league': o.get('league'),
                'lgName': ('Esoccer Battle 2x4 (8 mins) — on the app: Soccer > Esoccer '
                           '(leagues named like "Battle Premier League 2x4" / "Battle La Liga 2x4")'),
                'match': '%s v %s' % (o.get('home'), o.get('away')),
                'ga': o.get('home'), 'gb': o.get('away'),
                'market': o.get('market'), 'side': o.get('side'),
                'price': o.get('price_am'), 'stake': o.get('stake'),
                'start': _esb_iso(o.get('time')),
                'note': note,
                'armed': True, 'book': book, 'line': '', 'legs': [],
                'web': web, 'app': app})
    # BB (eBasketball GG 4x5): OUR OWN ridge picks vs real MGM lines — the
    # friend card only posts a couple of totals fixtures a night, these supply
    # the 2K volume (ML/Spread/Total). Open paper-ledger rows only; twins at
    # both Entain books like the esoccer rows (ids shared, price is MGM's).
    if not SELF_2K_ON:
        bbrows = []
    else:
        try:
            bbrows = [json.loads(x) for x in (read(os.path.join(HIST, 'esb_bb_paper_ledger.jsonl')) or '').splitlines() if x.strip()]
        except Exception:
            bbrows = []
    for o in bbrows:
        if o.get('status') != 'open':
            continue
        try:
            if int(o.get('start_ts') or 0) < time.time():
                continue   # kicked off: stays paper-only, keep off the board
        except Exception:
            pass
        # exact fixture link from the MGM id captured at pick time; fall back
        # to the league lobby if the fixture rotated off the feed
        p119 = ''
        if o.get('fid'):
            slug = '-'.join(re.sub(r'[^a-z0-9]+', ' ', (o.get('event') or '').lower()).split())
            p119 = 'events/%s-%s' % (slug, o['fid'])
        if not p119:
            p119 = _mgm_event_path(119, o.get('home') or '', o.get('away') or '',
                                  int(o.get('start_ts') or 0))
        base = 'bb:%s' % o.get('bbid')
        mkt = {'ML': 'Moneyline', 'SPREAD': 'Spread', 'TOTAL': 'Total'}.get(
            o.get('market'), o.get('market'))
        if o.get('book') == 'fanduel':
            # FanDuel-priced O/U (the soft line the user actually bets): emit ONLY
            # the FanDuel row with the FD price + exact slip — no MGM/bet365 twins.
            fd_web, fd_app = _fd_slip_bb(o)
            bets.append({
                'key': base + '|fanduel', 'kind': 'nba', 'league': 'nba',
                'lgName': 'FanDuel: Basketball > E-Basketball (eBasketball H2H GG)',
                'match': '%s v %s' % (o.get('home'), o.get('away')),
                'ga': o.get('home'), 'gb': o.get('away'),
                'market': mkt, 'side': o.get('side'),
                'price': o.get('price_am'), 'stake': o.get('stake'),
                'start': o.get('start'),
                'note': ('our ridge: model %.1f%% EV %+.1f%% vs the FanDuel line%s'
                         % (100 * (o.get('p_model') or 0), 100 * (o.get('ev') or 0),
                            ' — FanDuel: opens the exact selection — check the line/odds match.'
                            if fd_web else
                            ' — FanDuel: find the match and match the line.')),
                'armed': True, 'book': 'fanduel', 'line': '', 'legs': [],
                'web': fd_web or NBA_BOOK_LINKS['fanduel'],
                'app': (fd_app or fd_web) or NBA_BOOK_APPS['fanduel']})
            continue
        for book in ('betmgm', 'borgata'):
            lobby = NBA_BOOK_LINKS.get(book, '')
            if p119:
                web = 'https://www.nj.betmgm.com/en/sports/' + p119 if book == 'betmgm' \
                    else 'https://www.borgataonline.com/en/sports/' + p119
                app = 'https://sports.betmgm.com/en/sports/' + p119 if book == 'betmgm' \
                    else 'https://sports.borgataonline.com/en/sports/' + p119
            else:
                web = lobby
                app = NBA_BOOK_APPS.get(book, lobby)
            bets.append({
                'key': base + '|' + book, 'kind': 'nba', 'league': 'nba',
                'lgName': 'eBasketball H2H GG League - 4x5 mins — on the app: Basketball > E-Basketball',
                'match': '%s v %s' % (o.get('home'), o.get('away')),
                'ga': o.get('home'), 'gb': o.get('away'),
                'market': mkt, 'side': o.get('side'),
                'price': o.get('price_am'), 'stake': o.get('stake'),
                'start': o.get('start'),
                'note': ('our ridge: model %.1f%% EV %+.1f%% vs the MGM line | check the '
                         'odds on the slip match before betting.'
                         % (100 * (o.get('p_model') or 0), 100 * (o.get('ev') or 0))),
                'armed': True, 'book': book, 'line': '', 'legs': [],
                'web': web, 'app': app})
        # bet365 twin (bettable there since 11-18): opens bet365 NJ's NBA2K /
        # eBasketball listing (verified quick-link URL, games post ~1h ahead),
        # so the twin is FRESH-only like the esoccer twins. Price is a REAL
        # bet365 quote (BetsAPI 18_1/18_2/18_3 on the tag-matched GG event)
        # whenever bet365 posts prematch odds; otherwise the MGM clone with a
        # verify flag.
        try:
            b365_fresh = (not int(o.get('start_ts') or 0)) or (
                int(o.get('start_ts') or 0) - time.time() <= B365_TWIN_WINDOW)
        except (TypeError, ValueError):
            b365_fresh = True
        if b365_fresh:
            q = _b365_bb_quote((o.get('tag_a'), o.get('tag_b')), o.get('market'),
                               o.get('side_tag'), o.get('ou'))
            tgt = B365 + B365_NBA2K
            bets.append({
                'key': base + '|bet365', 'kind': 'nba', 'league': 'nba',
                'lgName': 'bet365: Basketball > E-Basketball (eBasketball H2H GG League - 4x5 mins)',
                'match': '%s v %s' % (o.get('home'), o.get('away')),
                'ga': o.get('home'), 'gb': o.get('away'),
                'market': mkt, 'side': o.get('side'),
                'price': (q['am'] if q else o.get('price_am')), 'stake': o.get('stake'),
                'start': o.get('start'),
                'note': ('our ridge: model %.1f%% EV %+.1f%% vs the MGM line'
                         % (100 * (o.get('p_model') or 0), 100 * _esb_note_ev(o, q))
                         + _b365_twin_note(q, o.get('price_am'), o.get('line'),
                                           ' | bet365: opens the NBA2K (eBasketball GG 4x5) '
                                           'listing — find the same match.')),
                'armed': True, 'book': 'bet365', 'line': '', 'legs': [],
                'web': tgt, 'app': tgt})
        # FanDuel twin: OUR OWN ridge 2K pick at FanDuel's eBasketball H2H GG.
        # Resolve the exact addToBetslip slip from the public feed (tag-pair ->
        # event-page -> Total Points / Moneyline / Spread); fall back to the lobby
        # when the fixture isn't listed yet. price/EV shown are the MGM line the
        # ridge model priced against.
        fd_web, fd_app = _fd_slip_bb(o)
        bets.append({
            'key': base + '|fanduel', 'kind': 'nba', 'league': 'nba',
            'lgName': 'FanDuel: Basketball > E-Basketball (eBasketball H2H GG) — find the match',
            'match': '%s v %s' % (o.get('home'), o.get('away')),
            'ga': o.get('home'), 'gb': o.get('away'),
            'market': mkt, 'side': o.get('side'),
            'price': o.get('price_am'), 'stake': o.get('stake'),
            'start': o.get('start'),
            'note': ('our ridge: model %.1f%% EV %+.1f%% vs the MGM line%s'
                     % (100 * (o.get('p_model') or 0), 100 * (o.get('ev') or 0),
                        ' — FanDuel: opens the exact selection, VERIFY the line/odds on the slip match (price shown is the MGM line).'
                        if fd_web else
                        ' — FanDuel: opens the eBasketball lobby, find the match and match the line (no exact-event link yet; price shown is the MGM line).')),
            'armed': True, 'book': 'fanduel', 'line': '', 'legs': [],
            'web': fd_web or NBA_BOOK_LINKS['fanduel'],
            'app': (fd_app or fd_web) or NBA_BOOK_APPS['fanduel']})
    # NBA: mirror ALL upcoming singles from the user's own board, with the
    # observer's verdict attached (armed = in the profitable >=64% band).
    # (friend card fetched once here: FD nba rows join it by key for exact
    # slip links, and the fifa section below reuses the same lookup)
    friend = (_friend_card() if (FRIEND_PICKS or FRIEND_NBA) else {}) or {}
    fby = {b.get('key'): b for b in (friend.get('bets') or [])}
    # 2026-11-29: mirror the friend's LIVE nba (2K) + fifa bets directly, exactly
    # like the TT section below. The old path read scored_card.json (observer's
    # rescore) whose rows lag the friend's feed and dropped 2K/FIFA the moment his
    # fixtures rotated off his own still-live card. Each friend `bets` row already
    # carries book/price/stake/side/start + one-click links, so relay it verbatim
    # (collapse Entain twins to best price; FanDuel + bet365 keep their own rows).
    mirrored_keys = set()
    # merge friend nba+fifa rows into the snapshot FIRST, then mirror from the
    # SNAPSHOT (not the live list): his card drops a match the instant it tips,
    # so reading his live `bets` made a fresh pick vanish on tip-off. The
    # snapshot keeps every row seen until FRIEND_GRACE_MIN expires it.
    friend_gg = [b for b in (friend.get('bets') or [])
                 if (b.get('league') or '') in ('nba', 'fifa')]
    friend_snap = _friend_snapshot_merge(friend_gg) if (FRIEND_PICKS or FRIEND_NBA) else {}
    friend_nba = [f for f in friend_snap.values() if (f.get('league') or '') == 'nba'] if (FRIEND_PICKS or FRIEND_NBA) else []
    best_ff = {}
    fd_ff = {}
    best_parl = {}
    fd_parl = {}
    for fb in friend_nba:
        if _friend_stale(fb, FRIEND_GRACE_MIN['nba']):
            continue
        try:
            dec = 1 + (float(fb.get('price')) / 100.0 if float(fb.get('price')) > 0
                       else 100.0 / abs(float(fb.get('price'))))
        except (TypeError, ValueError):
            dec = 0
        book = (fb.get('book') or '').strip().lower()
        if fb.get('kind') == 'parlay':
            # parlays carry null ga/gb — key them by their leg signature instead
            sig = ((fb.get('side') or '').strip().upper(),
                   (fb.get('market') or '').strip().upper())
            if book == 'fanduel':
                if sig not in fd_parl or dec > fd_parl[sig][0]:
                    fd_parl[sig] = (dec, fb)
            elif book in ('betmgm', 'borgata'):
                if sig not in best_parl or dec > best_parl[sig][0]:
                    best_parl[sig] = (dec, fb)
            continue
        sig = (fb.get('ga'), fb.get('gb'), (fb.get('side') or '').strip().upper(),
               (fb.get('market') or '').strip().upper())
        if book == 'fanduel':
            if sig not in fd_ff or dec > fd_ff[sig][0]:
                fd_ff[sig] = (dec, fb)
        elif book in ('betmgm', 'borgata'):
            if sig not in best_ff or dec > best_ff[sig][0]:
                best_ff[sig] = (dec, fb)
    for dec, fb in list(fd_ff.values()) + list(best_ff.values()):
        ga, gb = fb.get('ga') or '', fb.get('gb') or ''
        book = (fb.get('book') or 'fanduel').strip().lower()
        key = fb.get('key') or ''
        mirrored_keys.add(key)
        bets.append({
            'key': key, 'kind': 'nba', 'league': 'nba',
            'lgName': ('FanDuel: Basketball > E-Basketball (eBasketball GG League)'
                       if book == 'fanduel'
                       else 'eBasketball H2H GG League - 4x5 mins — on the app: Basketball > E-Basketball'),
            'match': fb.get('fdName') or ('%s v %s' % (ga, gb)),
            'ga': ga, 'gb': gb, 'fdName': fb.get('fdName'),
            'market': fb.get('market'), 'side': fb.get('side'),
            'price': fb.get('price'), 'stake': fb.get('stake'),
            'start': (fb.get('start') or '').replace('Z', '+00:00'),
            'note': 'friend 2K pick — VERIFY the odds on the slip match the card before betting.',
            'armed': True, 'book': book,
            'line': '', 'legs': [],
            'web': fb.get('web') or '', 'app': fb.get('app') or fb.get('web') or ''})
        if book == 'fanduel':
            # bet365 twin of the friend's 2K pick (same pattern as the ridge 2K below)
            bets.append({
                'key': key + '|bet365', 'kind': 'nba', 'league': 'nba',
                'lgName': 'bet365: Basketball — find the same game (odds may differ)',
                'match': fb.get('fdName') or ('%s v %s' % (ga, gb)),
                'ga': ga, 'gb': gb,
                'market': fb.get('market'), 'side': fb.get('side'),
                'price': fb.get('price'), 'stake': fb.get('stake'),
                'start': (fb.get('start') or '').replace('Z', '+00:00'),
                'note': 'friend 2K pick at bet365 — open Basketball, find the match, check the odds match.',
                'armed': True, 'book': 'bet365',
                'line': '', 'legs': [],
                'web': B365 + B365_NBA2K, 'app': B365 + B365_NBA2K})
    # friend's NBA 2K PARLAYS — mirror them like the singles above, but as a
    # single multi-leg ticket (parlayCard renders b.legs). Collapse Entain twins
    # to best price; FanDuel keeps its own row. bet365 gets no twin: a 2-leg
    # spread+total parlay can't be reproduced there one-for-one.
    for dec, fb in list(fd_parl.values()) + list(best_parl.values()):
        book = (fb.get('book') or 'fanduel').strip().lower()
        key = fb.get('key') or ''
        if key in mirrored_keys:
            continue
        mirrored_keys.add(key)
        bets.append({
            'key': key, 'kind': 'parlay', 'league': 'nba',
            'lgName': ('FanDuel: Basketball > E-Basketball (eBasketball GG League)'
                       if book == 'fanduel'
                       else 'eBasketball H2H GG League - 4x5 mins — on the app: Basketball > E-Basketball'),
            'match': fb.get('match') or fb.get('side') or '',
            'ga': fb.get('ga') or '', 'gb': fb.get('gb') or '',
            'fdName': fb.get('fdName'),
            'market': fb.get('market'), 'side': fb.get('side'),
            'price': fb.get('price'), 'stake': fb.get('stake'),
            'start': (fb.get('start') or '').replace('Z', '+00:00'),
            'note': 'friend 2K parlay — VERIFY every leg and the parlay odds on the slip before betting.',
            'armed': True, 'book': book,
            'line': '', 'legs': fb.get('legs') or [],
            'web': fb.get('web') or '', 'app': fb.get('app') or fb.get('web') or ''})
    # the friend's partner profile carries his table-tennis bankroll ($1k);
    # display only — the stake scaler keeps its existing pot basis untouched.
    try:
        partner['ttBankroll'] = round(float(
            (friend.get('partner') or {}).get('ttBankroll') or 0), 2)
    except Exception:
        partner['ttBankroll'] = 0
    # 2026-11-29: mirror the friend's LIVE fifa (eSoccer H2H) bets directly too,
    # like nba + tt. The observer-scored fifa section below only picks up keys the
    # rescore has already digested; mirroring `friend.bets` verbatim keeps FIFA on
    # the board the moment he posts. Singles + parlays, with his one-click slips.
    for fb in (friend_snap.values() if FRIEND_PICKS else []):
        if (fb.get('league') or '') != 'fifa':
            continue
        if _friend_stale(fb, FRIEND_GRACE_MIN['fifa']):
            continue
        key = fb.get('key') or ''
        if not key or key in mirrored_keys:
            continue
        mirrored_keys.add(key)
        ga, gb = fb.get('ga') or '', fb.get('gb') or ''
        is_parlay = fb.get('kind') == 'parlay'
        match = fb.get('fdName') or ('%s v %s' % (ga, gb))
        bets.append({
            'key': key, 'kind': 'parlay' if is_parlay else 'fifa', 'league': 'fifa',
            'lgName': 'FanDuel: Soccer > Esports — esoccer clubs (H2H)',
            'match': match, 'ga': ga, 'gb': gb, 'fdName': fb.get('fdName'),
            'market': fb.get('market'), 'side': fb.get('side'),
            'price': fb.get('price'), 'stake': fb.get('stake'),
            'start': (fb.get('start') or '').replace('Z', '+00:00'),
            'note': 'friend esoccer pick — VERIFY the odds on the slip match before betting.',
            'armed': True, 'book': (fb.get('book') or 'fanduel').strip().lower(),
            'line': '', 'legs': fb.get('legs') or [],
            'web': fb.get('web') or '', 'app': fb.get('app') or fb.get('web') or ''})
        # bet365 twin of the friend's fifa single (same pattern as the observer fifa)
        if not is_parlay:
            b365 = _bet365_slug(ga, gb)
            bets.append({
                'key': key + '|bet365', 'kind': 'fifa', 'league': 'fifa',
                'lgName': 'bet365: Soccer > Esports — find the same match (odds may differ)',
                'match': match, 'ga': ga, 'gb': gb, 'fdName': fb.get('fdName'),
                'market': fb.get('market'), 'side': fb.get('side'),
                'price': fb.get('price'), 'stake': fb.get('stake'),
                'start': (fb.get('start') or '').replace('Z', '+00:00'),
                'note': ('friend esoccer pick at bet365 — '
                         + ('opens the exact live game — check the odds match before betting.'
                            if b365 else
                            'open Soccer > Esports, find the same match, check the odds match.')),
                'armed': True, 'book': 'bet365', 'line': '', 'legs': [],
                'web': (B365 + b365) if b365 else B365,
                'app': (B365 + b365) if b365 else B365})
    try:
        card = json.load(open(os.path.join(HIST, 'history', 'scored_card.json')))
    except Exception:
        card = {}
    nba_cands = []  # friend's 2K is now mirrored directly from `friend.bets` above (2026-11-29); the old scored_card path lags his live card and double-emitted.
    # collapse book mirrors: the Entain twins (betmgm/borgata) share a
    # platform and links -> keep the better price of the two. FanDuel gets
    # its OWN row: its prices differ and it has separate slip links, and a
    # single best-price collapse meant FD lost every tick-tie and never
    # reached the board at all.
    best = {}
    fd_row = {}
    for c, start in nba_cands:
        try:
            dec = 1 + (float(c.get('price')) / 100.0 if float(c.get('price')) > 0
                       else 100.0 / abs(float(c.get('price'))))
        except (TypeError, ValueError):
            dec = 0
        sig = (c.get('match'), (c.get('side') or '').strip().upper(), start.strftime('%Y%m%dT%H%M'))
        if (c.get('book') or '').strip().lower() == 'fanduel':
            if sig not in fd_row or dec > fd_row[sig][0]:
                fd_row[sig] = (dec, c, start)
            continue
        if sig not in best or dec > best[sig][0]:
            best[sig] = (dec, c, start)
    for dec, c, start in list(best.values()) + list(fd_row.values()):
        rec = bool(c.get('bet'))
        # the brain's own quarter-Kelly sizing, identical to the paper books'
        # formula, with a $5 floor and a flat MAX_STAKE ceiling (2026-11-29:
        # the bet max is $700 regardless of bankroll — was uncapped 11-15).
        # f = (p*dec - 1)/(dec - 1), quarter-Kelly, clamped to [$5, MAX_STAKE]
        try:
            p = float(c.get('model_win') or 0) / 100.0
            price = float(c.get('price') or -110)
            d2 = 1 + (price / 100.0 if price > 0 else 100.0 / abs(price))
            f = (p * d2 - 1) / (d2 - 1)
            f = max(0.0, 0.25 * f)
            kelly_stake = round(min(MAX_STAKE, max(5.0, partner['bankroll'] * f)), 2) if f > 0 else 0
        except Exception:
            kelly_stake = 0
        # exact eBasketball GG event link for the MGM books (shared ids);
        # FanDuel rows keep the plain lobby links (no resolver for FD yet).
        nb = (c.get('book') or 'fanduel').strip().lower()
        mparts = (c.get('match') or ' v ').split(' v ')
        # display names: the friend card's fdName carries the full club names
        # ("Oklahoma City Thunder (GENERAL) @ Boston Celtics (FRENZY)") while
        # the scored card keeps only the tags ("GENERAL v FRENZY") — without
        # this join every 2K totals row shows anonymous tags (2026-11-18).
        frow = fby.get(c.get('key')) or {}
        fdn = (frow.get('fdName') or '').split(' @ ')
        dn_a = fdn[0].strip() if len(fdn) > 1 else ''
        dn_b = fdn[1].strip() if len(fdn) > 1 else ''
        disp = ('%s v %s' % (dn_a, dn_b)) if (dn_a and dn_b) else (c.get('match') or '')
        epath = _mgm_event_path(119, mparts[0],
                                mparts[1] if len(mparts) > 1 else '',
                                start.timestamp()) if nb in ('betmgm', 'borgata') else ''
        links = _mgm_links(epath, nb)
        # FanDuel: join the friend card by key for the exact one-click slip
        # links (the scored card drops fdName/web/app/slipIds); fall back to
        # the plain lobby links when the friend row rotated off.
        web_link = links[0] if links else NBA_BOOK_LINKS.get(nb, '')
        app_link = links[1] if links else NBA_BOOK_APPS.get(nb, '')
        if nb == 'fanduel':
            f = fby.get(c.get('key'))
            if f:
                web_link = f.get('web') or web_link
                app_link = f.get('app') or f.get('web') or app_link
            # FRIEND_PICKS is off so the friend card no longer supplies the exact
            # slip ids; resolve them directly from the H2H GG feed via the same
            # tag-match resolver the 2K lane uses. Strip the trailing spread line
            # ("(2.5)") — _fd_slip_bb keys off the runner TAG, and the spread side
            # carries the handicap as a second parenthesized suffix.
            if 'addToBetslip' not in (web_link or ''):
                _side = re.sub(r'\s*\(\s*[+-]?[\d.]+\s*\)\s*$', '',
                               (c.get('side') or '').strip())
                _o = {'home': mparts[0] if len(mparts) else '',
                      'away': mparts[1] if len(mparts) > 1 else '',
                      'market': c.get('market'), 'side': _side}
                _fw, _fa = _fd_slip_bb(_o)
                if _fw:
                    web_link, app_link = _fw, _fa
        bets.append({
            'key': c.get('key'), 'kind': 'nba', 'league': 'nba',
            'lgName': ('eBasketball H2H GG League - 4x5 mins — on the app: Basketball > E-Basketball'
                       if nb in ('betmgm', 'borgata')
                       else 'FanDuel: Basketball > E-Basketball (eBasketball H2H GG)'),
            'match': disp, 'ga': disp.split(' v ')[0],
            'gb': disp.split(' v ')[1] if ' v ' in disp else '',
            'market': c.get('market'), 'side': c.get('side'),
            'price': c.get('price'), 'stake': kelly_stake if rec else 0,
            'start': start.isoformat(),
            'note': 'observer: model %.1f%% EV %s%% -> %s%s' % (
                float(c.get('model_win') or 0), c.get('ev'),
                'BET (profitable band)' if rec else 'skip (below 64%% band)',
                '' if not rec else ' | qKelly $%s' % ('%.0f' % kelly_stake)),
            'armed': rec, 'why': '' if rec else 'observer model: below the 64%% band',
            'book': nb,
            'web': web_link, 'app': app_link,
            'line': '', 'legs': []})
        if rec:
            # bet365 twin (bettable there since 11-18): the card's price is the
            # source book's. Quote bet365's REAL price/line (BetsAPI 18_x on
            # the tag-matched GG event) when it posts prematch odds; otherwise
            # keep the card price with a verify flag.
            mparts2 = (c.get('match') or ' v ').split(' v ')
            mtags = [_tag1(p) or p.strip().split()[0] if p.strip() else ''
                     for p in mparts2[:2]]
            mktu = (c.get('market') or '').strip().lower()
            q = stag = ou = card_line = None
            if mktu == 'moneyline':
                stag = _tag1(c.get('side')) or next((t for t in mtags if t and t.upper() in (c.get('side') or '').upper()), None)
                q = _b365_bb_quote(mtags, 'ML', stag, None)
            elif mktu == 'spread':
                msp = re.match(r'^(.*?)\s+([+-][\d.]+)$', (c.get('side') or '').strip())
                if msp:
                    card_line = float(msp.group(2))
                    stag = _tag1(msp.group(1)) or next((t for t in mtags if t and t.upper() in msp.group(1).upper()), None)
                    q = _b365_bb_quote(mtags, 'SPREAD', stag, None)
            elif mktu == 'total':
                mtot = re.match(r'^(Over|Under)\s+([\d.]+)$', (c.get('side') or '').strip(), re.I)
                if mtot:
                    ou = 'O' if mtot.group(1).lower() == 'over' else 'U'
                    card_line = float(mtot.group(2))
                    q = _b365_bb_quote(mtags, 'TOTAL', None, ou)
            bev = _b365_bb_event(mtags)
            if bev:
                bnm = '%s v %s' % ((bev.get('home') or {}).get('name') or '',
                                   (bev.get('away') or {}).get('name') or '')
            else:
                bnm = ''
            bdisp = bnm if ' v ' in bnm else disp
            # EV on the twin must match the price shown: recompute at bet365's
            # REAL quoted price when it differs from the card (observer ev is
            # percent units, priced at the source book's odds).
            _evq = (_ev_at(float(c.get('model_win') or 0) / 100.0, q['am'])
                    if q else None)
            _evpct = (100.0 * _evq) if _evq is not None else float(c.get('ev') or 0)
            bets.append({
                'key': c.get('key') + '|bet365', 'kind': 'nba', 'league': 'nba',
                'lgName': 'bet365: Basketball — find the same game (odds may differ)',
                'match': bdisp, 'ga': bdisp.split(' v ')[0],
                'gb': bdisp.split(' v ')[1] if ' v ' in bdisp else '',
                'market': c.get('market'), 'side': c.get('side'),
                'price': (q['am'] if q else c.get('price')), 'stake': kelly_stake if rec else 0,
                'start': start.isoformat(),
                'note': 'observer: model %.1f%% EV %.1f%% -> BET (profitable band)'
                        % (float(c.get('model_win') or 0), _evpct)
                        + _b365_twin_note(q, c.get('price'), card_line,
                                          ' | bet365: opens the NBA2K (eBasketball GG 4x5) '
                                          'listing — find the same match.'),
                'armed': True, 'book': 'bet365',
                'web': B365 + B365_NBA2K, 'app': B365 + B365_NBA2K,
                'line': '', 'legs': []})
    # FIFA (esoccer) singles: observer-scored rows joined to the friend's live
    # card for the one-click FanDuel slip links, club names and tip time.
    # Each posted key is appended to fifa_board_ledger.jsonl so /graded can
    # settle it against the H2H feed results later.
    led_path = os.path.join(HIST, 'fifa_board_ledger.jsonl')
    try:
        seen_led = {json.loads(x).get('key') for x in (read(led_path) or '').splitlines() if x.strip()}
    except Exception:
        seen_led = set()
    new_led = []
    for c in (card.get('card', []) if FRIEND_PICKS else []):
        if c.get('league') != 'fifa' or not c.get('bet'):
            continue
        if c.get('key') in mirrored_keys:
            continue  # already relayed verbatim from friend.bets above
        f = fby.get(c.get('key'))
        if not f or not f.get('start'):
            continue  # friend's card rotated: nothing to link -> off the board
        try:
            # ~9-min live grace so the bet365 twin can still resolve the exact
            # (in-play-only) esoccer game; stale picks past it drop off.
            if dt.datetime.fromisoformat(f['start']) < dt.datetime.now(dt.timezone.utc) - dt.timedelta(minutes=9):
                continue  # kicked off + grace elapsed
        except Exception:
            pass
        bets.append({
            'key': c.get('key'), 'kind': 'fifa', 'league': 'fifa',
            'lgName': 'FanDuel: Soccer > Esports — esoccer clubs (H2H)',
            'match': '%s v %s' % (f.get('ga') or '?', f.get('gb') or '?'),
            'ga': f.get('ga'), 'gb': f.get('gb'),
            'fdName': f.get('fdName'),
            'market': c.get('market'), 'side': c.get('side'),
            'price': c.get('price'), 'stake': c.get('stake'),
            'start': f.get('start'),
            'note': ('observer: model %.1f%% EV %+.1f%% -> BET (profitable band)'
                     ' | FanDuel: the button loads the exact selection - check'
                     ' the odds on the slip match before betting.'
                     % (float(c.get('model_win') or 0), float(c.get('ev') or 0))),
            'armed': True, 'book': 'fanduel', 'line': '', 'legs': [],
            'web': f.get('web') or '', 'app': f.get('app') or f.get('web') or ''})
        # bet365 twin (bettable there since 11-18): same pick, exact-game deep
        # link once LIVE, bet365 NJ lobby before kickoff. FRESH-only window
        # (bet365 lists esoccer ~1h ahead; further out the game isn't there).
        fresh_b365 = True
        try:
            if (dt.datetime.fromisoformat(f['start'])
                    - dt.datetime.now(dt.timezone.utc)).total_seconds() > B365_TWIN_WINDOW:
                fresh_b365 = False
        except Exception:
            pass
        if fresh_b365:
            b365 = _bet365_slug(f.get('ga'), f.get('gb'))
            tgt = (B365 + b365) if b365 else B365
            bets.append({
                'key': c.get('key') + '|bet365', 'kind': 'fifa', 'league': 'fifa',
                'lgName': 'bet365: Soccer > Esports — find the same match (odds may differ)',
                'match': '%s v %s' % (f.get('ga') or '?', f.get('gb') or '?'),
                'ga': f.get('ga'), 'gb': f.get('gb'),
                'fdName': f.get('fdName'),
                'market': c.get('market'), 'side': c.get('side'),
                'price': c.get('price'), 'stake': c.get('stake'),
                'start': f.get('start'),
                'note': ('observer: model %.1f%% EV %+.1f%% -> BET (profitable band) | bet365: '
                         % (float(c.get('model_win') or 0), float(c.get('ev') or 0))
                         + ('opens the exact live game — check the odds match before betting.'
                            if b365 else
                            'open Soccer > Esports, find the same match, check the odds '
                            'match before betting.')),
                'armed': True, 'book': 'bet365', 'line': '', 'legs': [],
                'web': tgt, 'app': tgt})
        if c.get('key') not in seen_led:
            seen_led.add(c.get('key'))
            new_led.append(json.dumps({
                'key': c.get('key'), 'ga': f.get('ga'), 'gb': f.get('gb'),
                'fdName': f.get('fdName'), 'start': f.get('start'),
                'market': c.get('market'), 'side': c.get('side'),
                'price': c.get('price'), 'stake': c.get('stake'),
                'posted': dt.datetime.now(dt.timezone.utc).isoformat()}))
    if new_led:
        try:
            with open(led_path, 'a', encoding='utf-8') as fh:
                fh.write('\n'.join(new_led) + '\n')
        except Exception:
            pass
    # TABLE TENNIS (TT Elite Series, Poland — FanDuel only): mirror ALL live
    # rows from the friend's card, singles AND parlays, with his one-click FD
    # slip links. Settles off HIS board: graded_rows() emits his settled
    # `mine` results for the same keys (pnl recomputed board-side from the
    # user's own stake/price). A pick he never places has no result source —
    # it ages out open (known gap, 2026-11-20).
    tt_scored = {c.get('key'): c for c in card.get('card', [])
                 if c.get('league') == 'tt'}
    # MERGE the friend card's current tt rows into the local snapshot, then
    # iterate the SNAPSHOT (not the live card): Roy's board drops a match the
    # instant it goes live/finishes, so mirroring it live means the pick
    # vanishes exactly when the user live-bets it. The snapshot keeps every
    # row seen until OUR grace window below expires it.
    tt_live = [b for b in (friend.get('bets') or []) if (b.get('league') or '') == 'tt']
    tt_rows = _tt_snapshot_merge(tt_live) if FRIEND_PICKS else {}
    try:
        tt_bank = float((friend.get('partner') or {}).get('ttBankroll') or 1000.0)
    except (TypeError, ValueError):
        tt_bank = 1000.0
    for key, f in tt_rows.items():
        if not isinstance(f, dict):
            continue
        try:
            fst = dt.datetime.fromisoformat((f.get('start') or '').replace('Z', '+00:00'))
        except Exception:
            continue
        # FanDuel TT Elite props are IN-PLAY ONLY (no pre-match market). Rows
        # expire 10 min after start (user 2026-11-27: the old 40 min/2h windows
        # left picks on the board far too long).
        now = dt.datetime.now(dt.timezone.utc)
        fd_stale = fst < now - dt.timedelta(minutes=10)
        # hide picks whose match doesn't start within ~1h (user 2026-12-12:
        # far-future TT rows cluttered the board)
        fd_too_far = fst > now + dt.timedelta(minutes=60)
        is_parlay = (f.get('kind') == 'parlay')
        # 2026-12-01 user: mirror the friend board EXACTLY — his raw stake
        # and price pass through untouched (the old Kelly recompute over-
        # sized TT vs the 2K lane's stakes; no model prior here can beat
        # beating the source verbatim).
        stk = f.get('stake') if f.get('stake') is not None else _tt_kelly_stake(f, tt_bank)
        s = None if is_parlay else tt_scored.get(key)
        if s:
            note = ('observer: model %.1f%% EV %+.1f%% — NBA-trained extrapolation, '
                    'NOT TT-calibrated | FanDuel: the button loads the exact selection - '
                    'check the odds on the slip match before betting.'
                    % (float(s.get('model_win') or 0), float(s.get('ev') or 0)))
        else:
            note = ('FanDuel: the button loads the exact selection(s) - check the odds '
                    'on the slip match the card before betting.')
        if not fd_stale and not fd_too_far:
            bets.append({
                'key': key,
                'kind': 'parlay' if is_parlay else 'tt', 'league': 'tt',
                'lgName': 'FanDuel: Table Tennis — TT Elite Series (Poland)',
                'match': (f.get('fdName')
                          or ('%s v %s' % (f.get('ga') or '?', f.get('gb') or '?'))),
                'ga': f.get('ga') or '', 'gb': f.get('gb') or '',
                'market': f.get('market'), 'side': f.get('side'),
                'price': f.get('price'), 'stake': stk,
                'start': f.get('start'), 'note': note,
                'armed': bool(f.get('armed', True)), 'book': 'fanduel',
                'line': (f.get('line') if f.get('line') is not None else ''),
                'legs': f.get('legs') or [],
                'web': f.get('web') or '', 'app': f.get('app') or f.get('web') or ''})
        # DraftKings twin (same TT Elite match — DK's TT menu is the deepest
        # of the US books). No deep-link resolver: DK's site/app is
        # bot-walled from datacenter IPs, so the button opens the DK lobby
        # and the note tells the user to find the same match. The shown
        # price/EV are FanDuel's (verify-flag note per the twin rule — never
        # clone a source price silently); grading settles off the SAME
        # friend-ledger result via the |draftkings twin key in graded_rows().
        # DK twin uses the same 10-min-after-start window as the FD row
        # (2026-11-27: rows were lingering too long).
        dk_note = ('DraftKings equivalent of the FanDuel pick: same TT Elite match — '
                   'open Table Tennis in the DK app/site and find this match. '
                   'VERIFY the odds on the DK slip: the price/EV shown are FanDuel\'s '
                   'and DK\'s line can differ.'
                   + (' DK parlays: build the same legs on one ticket (Parlay line).'
                      if is_parlay else ''))
        if fst >= now - dt.timedelta(minutes=10) and fst <= now + dt.timedelta(minutes=60):
            bets.append({
                'key': key + '|draftkings',
                'kind': 'parlay' if is_parlay else 'tt', 'league': 'tt',
                'lgName': 'DraftKings: Table Tennis — TT Elite Series (Poland)',
                'match': (f.get('fdName')
                          or ('%s v %s' % (f.get('ga') or '?', f.get('gb') or '?'))),
                'ga': f.get('ga') or '', 'gb': f.get('gb') or '',
                'market': f.get('market'), 'side': f.get('side'),
                'price': f.get('price'), 'stake': stk,
                'start': f.get('start'), 'note': dk_note,
                'armed': bool(f.get('armed', True)), 'book': 'draftkings',
                'line': (f.get('line') if f.get('line') is not None else ''),
                'legs': f.get('legs') or [],
                'web': 'https://sportsbook.draftkings.com/',
                'app': 'https://sportsbook.draftkings.com/'})
    # ---- DeuceLab TT (reverse-engineered model -> FanDuel exact slips) ------
    # 2026-12-10: our OWN TT Elite picker. DeuceLab's calibrated Elo + predicted
    # total points / set score, traded against FanDuel's Total Points + Exact
    # Number of Games markets. Independent of the friend mirror (FRIEND_PICKS).
    # Rows carry `web`/`app` = FanDuel addToBetslip links resolved at pick time.
    try:
        dtt = [json.loads(x) for x in (read(os.path.join(HIST, 'deucelab_tt_ledger.jsonl')) or '').splitlines() if x.strip()]
    except Exception:
        dtt = []
    for o in dtt:
        if o.get('status') != 'open':
            continue
        # drop stale: TT Elite matches run ~20 min; hide rows that tipped off
        try:
            _now = dt.datetime.now(dt.timezone.utc)
            _st = dt.datetime.fromisoformat((o.get('start') or '').replace('Z', '+00:00'))
            if _st < _now - dt.timedelta(minutes=30):
                continue
            # also hide rows that don't start within ~1h (user 2026-12-12)
            if _st > _now + dt.timedelta(minutes=60):
                continue
        except Exception:
            pass
        # price: required by the UI (no more bare "0"); fall back to a neutral -110
        price = o.get('price_am')
        if price is None:
            price = -110
        if o.get('market') == 'Total Points':
            note = ('DeuceLab: model %.0f pts vs line %.1f (gap %+.1f) -> %s'
                    % (float(o.get('model_total') or 0), float(o.get('book_line') or 0),
                       float(o.get('gap') or 0), o.get('side')))
        elif o.get('market') == 'Moneyline':
            note = ('DeuceLab Elo: %s (Elo %d) vs market (edge %+.1f%%)'
                    % (o.get('side'), o.get('elo') or 0, 100 * (o.get('edge') or 0)))
        else:
            note = ('DeuceLab: sweep prob %.1f%% vs price %s (EV %+.1f%%)'
                    % (100 * (o.get('sweep_prob') or 0), o.get('price_am'),
                       100 * (o.get('ev') or 0)))
        bk = o.get('book')
        if bk == 'draftkings':
            note += (" | DraftKings TT: find this match and match the line "
                     "(DK's own price may differ — verify the slip).")
        elif bk == 'bet365':
            note += (" | bet365 TT: find this match and match the line "
                     "(bet365's own price may differ — verify the slip).")
        else:
            note += (' | FanDuel: opens the exact selection — check the odds match.'
                     if o.get('web') else
                     ' | FanDuel: find the match and match the line.')
        book_label = {'draftkings': 'DraftKings', 'bet365': 'bet365'}.get(bk, 'FanDuel')
        bets.append({
            'key': o['key'], 'kind': 'tt', 'league': 'tt',
            'lgName': ('%s: Table Tennis — TT Elite Series (DeuceLab model)' % book_label),
            'match': o.get('match'), 'ga': o.get('ga'), 'gb': o.get('gb'),
            'market': o.get('market'), 'side': o.get('side'),
            'price': price, 'stake': float(o.get('stake') or 5.0),
            'start': (o.get('start') or '').replace('Z', '+00:00'),
            'note': note, 'armed': True, 'book': o.get('book') or 'fanduel',
            'line': '', 'legs': [],
            'web': (o.get('web')
                    or ('https://sportsbook.draftkings.com/table-tennis' if bk == 'draftkings'
                        else 'https://www.nj.bet365.com' if bk == 'bet365'
                        else 'https://nj.sportsbook.fanduel.com/table-tennis')),
            'app': (o.get('app') or o.get('web')
                    or ('https://sportsbook.draftkings.com/table-tennis' if bk == 'draftkings'
                        else 'https://www.nj.bet365.com' if bk == 'bet365'
                        else 'https://nj.sportsbook.fanduel.com/table-tennis'))})
    # ---- Hard Rock Bet twins -------------------------------------------------
    # HR carries the same GG slates (eBasketball/eSoccer) and TT Elite. Mirror
    # every armed single onto a hardrock row with a real event deeplink (slate
    # fallback when the fixture isn't listed yet). TT gets the WINNER twin only
    # (user: mirror the overall-winner picks, not totals/exact).
    seen_hr = set()
    for b in list(bets):
        lg = (b.get('league') or '').lower()
        # esb esoccer's FanDuel-carried league (BetsAPI 'h2hggl8' = "Esoccer H2H GG
        # League - 8 mins play") maps to Hard Rock's eSoccer GG League = fifa.
        # (battle8/volta6 are EsportsBattle's own formats; FanDuel doesn't carry
        # them, so neither does the HR mirror.)
        if lg == 'h2hggl8':
            lg = 'fifa'
        if lg not in ('nba', 'fifa', 'tt'):
            continue
        if not b.get('armed'):
            continue
        if lg == 'tt':
            # HR TT = overall winner (Moneyline) only; skip totals + exact games.
            mkt = (b.get('market') or '').lower()
            if 'moneyline' not in mkt:
                continue
        sig = (lg, b.get('match'), b.get('side'), b.get('start'))
        if sig in seen_hr:
            continue
        seen_hr.add(sig)
        link = _hr_event_link(lg, b.get('ga'), b.get('gb'))
        hr_web = link or HR_SLATE.get(lg, '')
        if not hr_web:
            continue
        hr_name = ('Hard Rock: Basketball > E-Basketball (eBasketball GG League)' if lg == 'nba'
                   else 'Hard Rock: Soccer > Esports (eSoccer GG League)' if lg == 'fifa'
                   else 'Hard Rock: Table Tennis — TT Elite Series (Poland)')
        hr_note = ('Hard Rock twin of the %s pick — VERIFY the odds on the slip match '
                   '(price/EV shown are the source book of this pick).'
                   % {'nba': '2K', 'fifa': 'esoccer', 'tt': 'TT'}.get(lg, lg))
        if lg == 'fifa' and 'spread' in (b.get('market') or '').lower():
            hr_note += (' This is the favorite on the -0.5 spread — same bet as '
                        'the moneyline, just better odds.')
        if not link:
            hr_note += ' Opens the Hard Rock slate — tap this game, then match the line.'
        bets.append({
            'key': _unbook(b.get('key')) + '|hardrock',
            'kind': b.get('kind') or 'single', 'league': lg,
            'lgName': hr_name,
            'match': b.get('match'), 'ga': b.get('ga') or '', 'gb': b.get('gb') or '',
            'market': b.get('market'), 'side': b.get('side'),
            'price': b.get('price'), 'stake': (b.get('hr_stake') if b.get('hr_stake') is not None else b.get('stake')),
            'start': b.get('start'), 'note': hr_note,
            'armed': True, 'book': 'hardrock',
            'line': (b.get('line') if b.get('line') is not None else ''),
            'legs': b.get('legs') or [],
            'web': hr_web, 'app': hr_web})
    # ---- Caesars twins (TT Elite) -------------------------------------------
    # User asked for a Caesars mirror slip in the TT tab. Caesars carries the
    # same TT Elite slate (competition 5db929b0…) with "Match Correct Score"
    # (directional exact score) + "Total" (O/U) — all LIVE-only. Mirror every
    # armed TT single (totals + exact games + moneyline) onto a caesars row
    # that opens the TT Elite listing; the user matches the line on the slip.
    CZR_TT = 'https://sportsbook.caesars.com/sport/tabletennis?competitionId=5db929b0-bb35-4258-ab28-e9aa11af0a99'
    seen_czr = set()
    for b in list(bets):
        if (b.get('league') or '').lower() != 'tt':
            continue
        if not b.get('armed'):
            continue
        sig = (b.get('match'), b.get('side'), b.get('start'))
        if sig in seen_czr:
            continue
        seen_czr.add(sig)
        bets.append({
            'key': _unbook(b.get('key')) + '|caesars',
            'kind': 'tt', 'league': 'tt',
            'lgName': 'Caesars: Table Tennis — TT Elite Series',
            'match': b.get('match'), 'ga': b.get('ga') or '', 'gb': b.get('gb') or '',
            'market': b.get('market'), 'side': b.get('side'),
            'price': b.get('price'), 'stake': b.get('stake'),
            'start': b.get('start'),
            'note': ('Caesars twin of the %s pick — find this match in the TT Elite '
                     'listing and match the line (Correct Score for exact games, '
                     'Total for O/U). Price/EV shown are the source book, not Caesars.'
                     % b.get('book') or 'TT'),
            'armed': True, 'book': 'caesars',
            'line': (b.get('line') if b.get('line') is not None else ''),
            'legs': [], 'web': CZR_TT, 'app': CZR_TT})
    # ---- DraftKings twins (TT Elite) ----------------------------------------
    # User's favorite TT bet is the Exact Number of Games market, which DK
    # carries (LIVE-only). DK's API is bot-walled to the cloud, so no automated
    # line — mirror every armed TT single (totals + exact games + moneyline)
    # onto a draftkings row that opens the DK TT Elite listing; the user matches
    # the line on the slip once it's live.
    DK_TT = 'https://sportsbook.draftkings.com/leagues/tabletennis/tt-elite-series'
    seen_dk = set()
    for b in list(bets):
        if (b.get('league') or '').lower() != 'tt':
            continue
        if not b.get('armed'):
            continue
        sig = (b.get('match'), b.get('side'), b.get('start'))
        if sig in seen_dk:
            continue
        seen_dk.add(sig)
        bets.append({
            'key': _unbook(b.get('key')) + '|draftkings',
            'kind': 'tt', 'league': 'tt',
            'lgName': 'DraftKings: Table Tennis — TT Elite Series',
            'match': b.get('match'), 'ga': b.get('ga') or '', 'gb': b.get('gb') or '',
            'market': b.get('market'), 'side': b.get('side'),
            'price': b.get('price'), 'stake': b.get('stake'),
            'start': b.get('start'),
            'note': ('DraftKings twin of the %s pick — once the match is LIVE, find it in '
                     'the TT Elite series and match the line (Exact Number of Games is '
                     'the exact-games market). Price/EV shown are the source book, not DK.'
                     % b.get('book') or 'TT'),
            'armed': True, 'book': 'draftkings',
            'line': (b.get('line') if b.get('line') is not None else ''),
            'legs': [], 'web': DK_TT, 'app': DK_TT})
    # 2026-12-01: Borgata twins of every BetMGM row (nba 2K + fifa) — same odds
    # and slip as BetMGM (shared Entain platform); user asked both skins.
    for b in [x for x in list(bets) if x.get('book') == 'betmgm']:
        bets.append({
            'key': _unbook(b.get('key')) + '|borgata',
            'kind': b.get('kind') or 'single', 'league': b.get('league'),
            'lgName': b.get('lgName'),
            'match': b.get('match'), 'ga': b.get('ga') or '', 'gb': b.get('gb') or '',
            'market': b.get('market'), 'side': b.get('side'),
            'price': b.get('price'), 'stake': b.get('stake'),
            'start': b.get('start'), 'note': 'Borgata twin of the BetMGM pick — same odds and slip.',
            'armed': True, 'book': 'borgata',
            'line': (b.get('line') if b.get('line') is not None else ''),
            'legs': b.get('legs') or [],
            'web': b.get('web') or '', 'app': b.get('app') or b.get('web') or ''})
    # best EV first so the top of the card is the brain's strongest conviction.
    # Notes without a parseable 'EV x%' (e.g. TT rows the observer never
    # scored) previously crashed this float(); park them at the bottom.
    def _evkey(b):
        try:
            return -float((b.get('note') or '').split('EV ')[-1].split('%')[0] or -99)
        except ValueError:
            return 99.0
    bets.sort(key=_evkey)
    # Dedupe visually-identical rows: same book + market + side + start + tag
    # pair = the SAME bet under two keys. The friend card posts one fixture
    # as separate book-mirror rows (plain + __BORGATA) whose scored 'match'
    # strings can differ (tag order), so the sig collapse above misses them
    # and the board showed the same bet365 twin twice under two keys
    # (2026-11-19). Keep the better price; tie keeps the higher-EV row.
    def _amdec(p):
        try:
            p = float(p)
            return 1 + (p / 100.0 if p > 0 else 100.0 / abs(p))
        except (TypeError, ValueError):
            return 0.0
    _seen = {}
    _out = []
    for b in bets:
        tags = tuple(sorted(filter(None, (_tag1(b.get('ga')), _tag1(b.get('gb'))))))
        if not tags or len(tags) < 2:
            tags = (str(b.get('ga') or '').upper(), str(b.get('gb') or '').upper())
        sig = (str(b.get('book') or '').lower(), str(b.get('market') or '').upper(),
               str(b.get('side') or '').upper(), str(b.get('start') or ''), tags)
        if sig in _seen:
            if _amdec(b.get('price')) > _amdec(_seen[sig].get('price')):
                _out[_out.index(_seen[sig])] = b
                _seen[sig] = b
            continue
        _seen[sig] = b
        _out.append(b)
    bets = _out
    # 2026-11-29: cap EVERY suggested stake at the flat $700 max (MAX_STAKE).
    # The ledgers carry uncapped quarter-Kelly sizes (the friend's raw stake,
    # "our ridge" bb stakes, ESB/FIFA model stakes) that can reach $3k+; the
    # board must never suggest more than $700 regardless of bankroll. The
    # frontend scaler then shrinks this to each viewer's own bankroll.
    for b in bets:
        try:
            # FIFA favorite_spread (kind fd_h2h) sizes at half-Kelly on the
            # Elo-gap win prob with its own $80 cap (_fifa_spread_stake), and the
            # other fd_h2h types are flat $5 — so don't crush that lane with the
            # global flat ceiling; let it keep the $80 confidence scale.
            if b.get('book') == 'hardrock':
                cap = HR_MAX_STAKE
            elif b.get('kind') == 'fd_h2h':
                cap = FIFA_SPREAD_CAP
            else:
                cap = MAX_STAKE
            if float(b.get('stake') or 0) > cap:
                b['stake'] = cap
        except (TypeError, ValueError):
            pass
    return bets, partner


# real book landing pages (verified 2026-11-16, all 200): the card rows carry the
# book each pick was posted at, and each book carries these leagues at a stable URL.
NBA_BOOK_LINKS = {
    'betmgm': 'https://www.nj.betmgm.com/en/sports/ebasketball-119/betting/world-6/ebasketball-h2h-gg-league-108782',
    'borgata': 'https://www.borgataonline.com/en/sports/ebasketball-119/betting/world-6/ebasketball-h2h-gg-league-108782',
    # FanDuel: no exact-event resolver yet, so link its eBasketball lobby.
    # FD row keys carry no __BOOK suffix and the model prices them at FD odds.
    'fanduel': 'https://sportsbook.fanduel.com/sports/basketball-5',
}

# mobile-web twins of the above (sports.* domains, verified 200 on 2026-11-16):
# the branded app button on the board opens these on phones.
NBA_BOOK_APPS = {
    'betmgm': 'https://sports.betmgm.com/en/sports/ebasketball-119/betting/world-6/ebasketball-h2h-gg-league-108782',
    'borgata': 'https://sports.borgataonline.com/en/sports/ebasketball-119/betting/world-6/ebasketball-h2h-gg-league-108782',
    'fanduel': 'https://sportsbook.fanduel.com/sports/basketball-5',
}


# --- exact-game deep links (2026-11-16) ---------------------------------------
# Both books run the same Entain NJ platform and SHARE event ids, so one
# resolution serves both. Feed: cds-api/bettingoffer/fixtures with the public
# page access id (no auth). Cloudflare blocks plain-python TLS fingerprints on
# the API path (urllib/requests/httpx all get 403; only curl TLS passes), so
# curl_cffi impersonates Safari — added to start.sh/Dockerfile pip installs.
# Fixture name "Paris (ZORO) - Atleti (Firminho)" + id "5:1382794" map to the
# web route /en/sports/events/paris-zoro-atleti-firminho-5:1382794 (verified
# rendering the exact event on both books). The board front-end appHref()
# then rewrites per platform with NO changes needed here:
#   Android: intent://sports.<book>/en/sports/events/...#Intent;package=...
#   iPhone: https://www.<book>/en/sportsapp/sports/events/... (AASA covers
#           /*/sportsapp/*; the sportsapp prefix 302s to the same web path)
try:
    from curl_cffi import requests as _cr
except Exception:
    _cr = None
_MGM_ACC = 'ZTllNjllODUtOWQwNS00YmU4LWE4NTEtZGZjOTkzMGM5OWU4'
_MGM_HOST = 'www.nj.betmgm.com'
_MGM_FIXAPI = ('https://%s/cds-api/bettingoffer/fixtures?x-bwin-accessid=%s'
               '&lang=en-us&country=US&userCountry=US&subdivision=US-California'
               '&fixtureTypes=Standard&state=Latest&offerMapping=Filtered'
               '&offerCategories=Gridable&fixtureCategories=Gridable,NonGridable,Other'
               '&isPriceBoost=false&statisticsModes=Rank,SeasonStandings'
               '&skip=0&take=100&sortBy=Tags&sportIds=%%d') % (_MGM_HOST, _MGM_ACC)
_MGM_CACHE = {'at': 0.0, 'fx': {}}       # sport id -> [ {id,name,start}, ... ]
_MGM_LOCK = threading.Lock()
# sport ids: esoccer sims = 108, eBasketball H2H GG = 119 (compId 108782)

def _mgm_fixtures(sport):
    """upcoming fixtures for a sport id, cached 90s; [] on any failure"""
    if _cr is None:
        return []
    now = time.time()
    if now - _MGM_CACHE['at'] > 90:
        if _MGM_LOCK.acquire(blocking=False):
            try:
                s = _cr.Session(impersonate='safari')
                s.get('https://%s/en/sports/esoccer-108' % _MGM_HOST, timeout=10)
                for sp in (108, 119):
                    r = s.get(_MGM_FIXAPI % sp,
                              headers={'Accept': 'application/json'}, timeout=10)
                    d = r.json()
                    _MGM_CACHE['fx'][sp] = [
                        {'id': x['id'],
                         'name': (x.get('name') or {}).get('value') or '',
                         'lg': ((x.get('competition') or {}).get('name') or {}).get('value') or '',
                         'start': x.get('startDate')}
                        for x in (d.get('fixtures') or [])]
                _MGM_CACHE['at'] = now
            except Exception:
                _MGM_CACHE['at'] = now    # back off this cycle; lobby links serve
            finally:
                _MGM_LOCK.release()
    return _MGM_CACHE['fx'].get(sport) or []

def _mgm_tags(s):
    """player/club tokens: parenthesized gamer tag if present, else the name"""
    t = re.findall(r'\(([^)]+)\)', s)
    return [re.sub(r'[^A-Z0-9]', '', x.upper()) for x in t] or \
           [re.sub(r'[^A-Z0-9]', '', s.upper())]

def _mgm_event(sport, home, away, start_ts, window=300):
    """the book fixture matching both gamer tags + start time, or None.

    The gamer tags are the only stable identity across providers: the same
    virtual match is labeled with different club names by BetsAPI/bet365
    ("PSG (RossFCDK) v Bayern (DangerDim77)") and by the Entain books
    ("Paris (RossFCDK) - Bayern Munchen (DangerDim77)") — match on tags,
    then use the book's own name for display."""
    want = _mgm_tags(home or '') + _mgm_tags(away or '')
    want = [w for w in want if w]
    if not want:
        return None
    best, bd = None, None
    for f in _mgm_fixtures(sport):
        try:
            ts = calendar.timegm(time.strptime((f['start'] or '')[:19],
                                               '%Y-%m-%dT%H:%M:%S'))
        except Exception:
            continue
        if abs(ts - start_ts) > window:
            continue
        have = set(_mgm_tags(f['name']))
        if not all(w in have for w in want):
            continue
        if best is None or abs(ts - start_ts) < bd:
            best, bd = f, abs(ts - start_ts)
    return best


def _mgm_event_path(sport, home, away, start_ts, window=300):
    """'events/<slug>-<id>' for the fixture matching both tags + start time"""
    best = _mgm_event(sport, home, away, start_ts, window)
    if not best:
        return ''
    slug = '-'.join(re.sub(r'[^a-z0-9]+', ' ', best['name'].lower()).split())
    return 'events/%s-%s' % (slug, best['id'])


def _mgm_side_book(side, book_name):
    """the pick's name as the BOOK writes it: the half of the book fixture
    name carrying the pick's gamer tag ("Paris (RossFCDK)" for a side
    logged as "PSG (RossFCDK)"). Empty when the side carries no tag."""
    t = re.findall(r'\(([^)]+)\)', str(side or ''))
    if not t:
        return ''
    want = re.sub(r'[^A-Z0-9]', '', t[0].upper())
    for half in re.split(r'\s+-\s+', str(book_name or '')):
        ht = re.findall(r'\(([^)]+)\)', half)
        if ht and re.sub(r'[^A-Z0-9]', '', ht[0].upper()) == want:
            return half.strip()
    return ''

def _mgm_links(path, book):
    """(web, app) links for a book given a shared event path, else None"""
    if not path or book not in ('betmgm', 'borgata'):
        return None
    www = 'https://www.nj.betmgm.com/en/sports/' if book == 'betmgm' \
        else 'https://www.borgataonline.com/en/sports/'
    app = 'https://sports.betmgm.com/en/sports/' if book == 'betmgm' \
        else 'https://sports.borgataonline.com/en/sports/'
    return (www + path, app + path)


def _iso_ts(iso):
    """unix ts from an ISO datetime string, 0 on any failure"""
    try:
        return dt.datetime.fromisoformat(iso).timestamp()
    except Exception:
        return 0.0


def _enrich_sims(text, sport, home_fn, away_fn, ts_fn):
    """Ledger JSONL text with BetMGM/Borgata slip links added to open rows.

    Sims are paper bets priced at the Entain books; the board's Sims tab
    shows the open ones. Attach the same exact-match deep links the
    To-place rows get (both books share ids, one resolution serves both).
    Rows that don't resolve (book doesn't carry the game, or bet365-only
    leagues which the Entain resolver can't see) serve without links and
    the front-end shows no buttons. Never rewrites the ledger on disk:
    this runs on the /board response only.
    """
    out, memo = [], {}
    for line in (text or '').splitlines():
        if not line.strip():
            continue
        try:
            o = json.loads(line)
        except Exception:
            out.append(line)
            continue
        if sport and (o.get('status') or '').lower() == 'open':
            sig = (home_fn(o), away_fn(o), ts_fn(o))
            if sig not in memo:
                memo[sig] = _mgm_event(sport, sig[0] or '', sig[1] or '',
                                       sig[2])
            fx = memo[sig]
            path = ('events/%s-%s' % (
                '-'.join(re.sub(r'[^a-z0-9]+', ' ', fx['name'].lower()).split()),
                fx['id'])) if fx else ''
            links = {}
            for book in ('betmgm', 'borgata'):
                L = _mgm_links(path, book)
                if L:
                    links[book] = {'web': L[0], 'app': L[1]}
            if links:
                o['links'] = links
                # the books label the SAME virtual match with their own club
                # names ("Paris (RossFCDK) - Bayern Munchen (DangerDim77)",
                # league "E-soccer - Battle Champions League 2x4 Minutes") —
                # show those on the linked row so what the user reads on the
                # board is exactly what the book shows after the tap.
                o['bookName'] = fx['name']
                o['bookLg'] = fx.get('lg') or ''
                sb = _mgm_side_book(o.get('side'), fx['name'])
                if sb:
                    o['sideBook'] = sb
        out.append(json.dumps(o))
    return '\n'.join(out)


def graded_rows():
    out = []
    def rows(path):
        try:
            return [json.loads(x) for x in (read(path) or '').splitlines() if x.strip()]
        except Exception:
            return []
    for o in rows(os.path.join(HIST, 'esb_paper_ledger.jsonl')):
        if o.get('status') in ('win', 'loss', 'push'):
            # the board posts each esb pick as TWO rows (betmgm + borgata) plus
            # a bet365 twin, so grade all suffixed keys; the un-placed twins
            # simply never show.
            base = 'esb:%s:%s' % (o.get('event_id'), (o.get('side') or '').strip())
            # h2hggl8 rows are posted bet365-only: grade just that suffixed key
            books = ('bet365',) if o.get('league') == 'h2hggl8' else ('bet365', 'betmgm', 'borgata')
            for book in books:
                out.append({'key': base + '|' + book,
                            'result': o['status'], 'pnl': o.get('pnl')})
            # 2026-11-28: the board's card keys are ESB_<event>_<side> (the
            # self-board ledger key format), NOT the legacy esb: format —
            # without this twin the hosted board's placements never matched
            # a grade and its Record tab stayed empty (the "grader not
            # running" bug). Emit both formats; unmatched ones never show.
            base2 = 'ESB_%s_%s' % (o.get('event_id'), (o.get('side') or '').strip().replace(' ', '_'))
            for book in books:
                out.append({'key': base2 + '|' + book,
                            'result': o['status'], 'pnl': o.get('pnl')})
            # the self-site pushes fanduel rows for the same picks too
            out.append({'key': base2 + '|fanduel',
                        'result': o['status'], 'pnl': o.get('pnl')})
    # our own eBasketball GG ridge picks (posted as betmgm/borgata twins plus a
    # bet365 twin)
    for o in rows(os.path.join(HIST, 'esb_bb_paper_ledger.jsonl')):
        if o.get('status') == 'settled' and o.get('result') in ('win', 'loss', 'push'):
            base = 'bb:%s' % o.get('bbid')
            for book in ('bet365', 'betmgm', 'borgata', 'hardrock'):
                out.append({'key': base + '|' + book,
                            'result': o['result'], 'pnl': o.get('pnl')})
    for name in ('model_sb_ledger.jsonl', 'model_ledger.jsonl'):
        for o in rows(os.path.join(HERE, name)):
            if o.get('result') in ('win', 'loss', 'push') and o.get('key'):
                out.append({'key': o['key'], 'result': o['result'], 'pnl': o.get('pnl')})
                # the board also posts a bet365 twin of every NBA single
                out.append({'key': o['key'] + '|bet365', 'result': o['result'],
                            'pnl': o.get('pnl')})
                # and a Hard Rock twin (same result, book-independent)
                out.append({'key': o['key'] + '|hardrock', 'result': o['result'],
                            'pnl': o.get('pnl')})
    # DeuceLab TT Elite picks (our own reverse-engineered model): settle from the
    # picker's own ledger (it grades against tipmanager in `settle`).
    for o in rows(os.path.join(HIST, 'deucelab_tt_ledger.jsonl')):
        if o.get('status') in ('win', 'loss', 'push'):
            out.append({'key': o['key'], 'result': o['status'], 'pnl': o.get('pnl')})
            # the board mirrors every TT pick onto Hard Rock (winner/moneyline
            # only), Caesars + DraftKings (totals + exact + moneyline) with
            # suffixed keys — emit each twin's grade too or a bet on that book
            # never settles.
            mkt = (o.get('market') or '').lower()
            if 'moneyline' in mkt:
                out.append({'key': _unbook(o['key']) + '|hardrock',
                            'result': o['status'], 'pnl': o.get('pnl')})
            # Caesars + DraftKings twins mirror ALL TT singles
            for bk in ('caesars', 'draftkings'):
                out.append({'key': _unbook(o['key']) + '|' + bk,
                            'result': o['status'], 'pnl': o.get('pnl')})

    # FIFA picks posted to the board: grade against the H2H feed results
    # ($HIST/history/real_games.json, written by the scorer's feed fetcher).
    try:
        games = json.load(open(os.path.join(HIST, 'history', 'real_games.json'))).get('by_date', {})
    except Exception:
        games = {}
    for o in rows(os.path.join(HIST, 'fifa_board_ledger.jsonl')):
        res = _grade_fifa(o, games)
        if res:
            # pnl is computed board-side from the placement's own price/stake
            out.append({'key': o.get('key'), 'result': res, 'pnl': None})
            # plus the bet365 twin of the same pick
            out.append({'key': o.get('key') + '|bet365', 'result': res, 'pnl': None})
            # and the Hard Rock twin
            out.append({'key': o.get('key') + '|hardrock', 'result': res, 'pnl': None})
    # FanDuel esoccer picks: emit grades for rows the settle step already
    # resolved (fd_h2h_settle stamps result/pnl + status='graded' in place).
    for o in rows(os.path.join(HIST, 'fd_h2h_picks_ledger.jsonl')):
        if o.get('status') == 'graded' and o.get('result') in ('win', 'loss', 'push'):
            out.append({'key': 'fdh2h:%s' % o.get('key'), 'result': o['result'],
                        'pnl': o.get('pnl')})
    # TABLE TENNIS: settles off the friend's own board — his `mine` rows
    # carry his settled results for the same TT_* keys (win/loss on his
    # ledger). pnl stays None so the board recomputes from the user's own
    # stake/price. Picks he never places carry no result (known gap).
    friend = (_friend_card() if FRIEND_PICKS else {}) or {}
    for k, v in (friend.get('mine') or {}).items():
        if str(v.get('league') or '').lower() != 'tt':
            continue
        res = str(v.get('result') or '').lower()
        if res in ('win', 'loss', 'push'):
            out.append({'key': k, 'result': res, 'pnl': None})
            # DraftKings TT twins share the friend-ledger result (the pick's
            # outcome is book-independent); pnl stays None so the board
            # recomputes it from the user's own DK stake/price.
            out.append({'key': k + '|draftkings', 'result': res, 'pnl': None})
            # Hard Rock TT totals twin (O/U only) shares the same result.
            out.append({'key': k + '|hardrock', 'result': res, 'pnl': None})
    # 2026-11-28: grade the PUSHED self-site card's bets (SELF_* / ESB_* keys)
    # against the real-games feed — these had no grader at all; the board's
    # Record tab only settled entries that came from the sims ledgers.
    def _alias_of(s):
        m = re.search(r'\(([A-Za-z0-9 ]+)\)\s*$', str(s or '').strip())
        return m.group(1).strip().upper() if m else str(s or '').strip().upper()

    def _side_norm(side):
        side = (side or '').strip()
        m = re.match(r'(?i)^O\s?([0-9.]+)$', side)
        if m:
            return 'Over %s' % m.group(1)
        m = re.match(r'(?i)^U\s?([0-9.]+)$', side)
        if m:
            return 'Under %s' % m.group(1)
        m = re.match(r'(?i)^(home|away)$', side)
        if side.lower() in ('home', 'away'):
            return None  # caller substitutes the alias below
        return side

    try:
        card_payload = json.load(open(_card_path(), encoding='utf-8'))
    except Exception:
        card_payload = {}
    games_for_card = games  # real-games by_date (loaded above if the file exists)
    seen_card = {r['key'] for r in out}
    for b in (card_payload.get('bets') or []):
        key = str(b.get('key') or '')
        if not key.startswith(('SELF_', 'ESB_')) or key in seen_card:
            continue
        st = str(b.get('start') or '')
        ga_raw, gb_raw = str(b.get('home') or b.get('ga') or ''), str(b.get('away') or b.get('gb') or '')
        side = (b.get('side') or '').strip()
        # resolve ALIAS tokens out of "Club (TAG)" fields
        al_ga, al_gb = _alias_of(ga_raw), _alias_of(gb_raw)
        if not al_ga or not al_gb:
            continue
        if side.lower() == 'home':
            side_n = '%s to win' % al_ga
        elif side.lower() == 'away':
            side_n = '%s to win' % al_gb
        else:
            side_n = _side_norm(side) or side
        # spreads/totals reference the bare tag; _grade_fifa matches sides
        # against (ga|gb), so grade with alias tokens
        pseudo = {'start': st, 'ga': al_ga, 'gb': al_gb, 'fdName': '%s v %s' % (ga_raw, gb_raw),
                  'side': side_n}
        try:
            res = _grade_fifa(pseudo, games_for_card)
        except Exception:
            res = None
        if res:
            out.append({'key': key, 'result': res, 'pnl': None})
    # manual/backfill grades (seeded from the repo; survives /var/data wipes).
    # Orphaned board placements whose pipeline ledger row was wiped by a
    # deploy settle from here — pnl stays None so the board recomputes it
    # from the user's own stake/price (see board settle_pass).
    seen = {r['key'] for r in out}
    for o in rows(os.path.join(HIST, 'manual_graded.jsonl')):
        if o.get('key') and o.get('result') in ('win', 'loss', 'push') \
                and o['key'] not in seen:
            out.append({'key': o['key'], 'result': o['result'], 'pnl': None})
    return out


# ---- self-site card (this host RELAYS the desktop's self_site_picks.json) ---
# The desktop model produces history/self_site_picks.json. It POSTs it here
# (POST /card?token=PIPE_CARD_TOKEN) and the board's CARD_SOURCE points at
# GET /card: same shape the board UI already renders (key/kind/league/book/
# eventId/start/ga/gb/market/side/price/stake). A stale card is better than an
# empty one, so the file is only rewritten when the push parses.
CARD_FILE = None  # resolved lazily against HIST

# 2026-12-01: lane persistence — multiple pushers share the card slot (the
# desktop self-picks pusher AND the BestBook +EV pusher). Whichever pushes
# and fall back to the last stored value when a payload omits it.
LANE_KEYS = ('kalshi_edges',)  # arb/bestbook lanes removed 2026-12-14 (unused)
BB_ACT_BASE = 'https://picks-pipeline-e1ac.onrender.com'  # embedded in /board for the UI buttons

def _placed_path():
    return os.path.join(HIST, 'bestbook_placed.json')

def _load_placed():
    try:
        return json.load(open(_placed_path(), encoding='utf-8'))
    except Exception:
        return {}

def _save_placed(pl):
    try:
        with open(_placed_path(), 'w', encoding='utf-8') as fh:
            json.dump(pl, fh)
        _backup_one('pipeline/ledgers/bestbook_placed.json', _placed_path())
    except Exception as e:
        print('placed save failed:', e)


def _lanes_path():
    return os.path.join(HIST, 'card_lanes.json')

def _load_lanes():
    try:
        return json.load(open(_lanes_path(), encoding='utf-8'))
    except Exception:
        return {}

def _save_lanes(payload):
    try:
        cur = _load_lanes()
        for k in LANE_KEYS:
            if k in payload:
                cur[k] = payload[k]
        with open(_lanes_path(), 'w', encoding='utf-8') as fh:
            json.dump(cur, fh)
    except Exception as e:
        print('lane persistence failed:', e)

def _lane_payload(payload):
    """Card payload with lane keys filled from the persisted side-file when
    the pusher omitted them (old pushers don't carry BestBook/Kalshi)."""
    out = dict(payload or {})
    lanes = _load_lanes()
    for k in LANE_KEYS:
        if k not in out:
            out[k] = lanes.get(k)
    return out



def _card_path():
    global CARD_FILE
    if CARD_FILE is None:
        CARD_FILE = os.path.join(HIST, 'self_site_picks.json')
    return CARD_FILE


def _tt_snapshot_path():
    return os.path.join(HIST, 'tt_picks.json')


def _tt_snapshot_load():
    """{key: row} of every TT row we've seen, newest wins on key conflict."""
    try:
        return json.load(open(_tt_snapshot_path(), encoding='utf-8'))
    except Exception:
        return {}


def _tt_snapshot_merge(live_rows):
    """Merge the friend card's CURRENT tt bets into the snapshot, write it, and
    return the merged {key: row}. Rows already in the snapshot are kept (so a
    match that dropped off Roy's live card survives); new rows are added. Only
    the friend's live rows are merged in — the snapshot is never shrunk here."""
    snap = _tt_snapshot_load()
    for f in live_rows:
        key = f.get('key')
        if not key:
            continue
        snap[key] = f
    try:
        with open(_tt_snapshot_path(), 'w', encoding='utf-8') as fh:
            json.dump(snap, fh)
    except Exception as e:
        print('tt_snapshot write failed:', e)
    return snap


def _friend_snapshot_path():
    return os.path.join(HIST, 'friend_picks.json')


def _friend_snapshot_load():
    """{key: row} of every friend NBA (2K) + FIFA row we've seen."""
    try:
        return json.load(open(_friend_snapshot_path(), encoding='utf-8'))
    except Exception:
        return {}


def _friend_snapshot_merge(live_rows):
    """Same contract as _tt_snapshot_merge, for the friend's NBA/FIFA picks.
    The friend's live card drops a match the instant it tips off, so mirroring
    it live made the pick vanish exactly when the user tries to live-bet it;
    the snapshot keeps every row seen until the grace window expires it."""
    snap = _friend_snapshot_load()
    for f in live_rows:
        key = f.get('key')
        if not key:
            continue
        snap[key] = f
    try:
        with open(_friend_snapshot_path(), 'w', encoding='utf-8') as fh:
            json.dump(snap, fh)
    except Exception as e:
        print('friend_snapshot write failed:', e)
    return snap


# How long a friend NBA/FIFA pick stays on the board after its game tips off.
# NBA 2K (GG 4x5) runs ~20 min; friend esoccer (2x4) runs ~8 min. A pick is
# dropped only once it has been LIVE past this window (the friend's own card
# drops it the instant it tips, so without this the pick vanishes on tip-off).
FRIEND_GRACE_MIN = {'nba': 25, 'fifa': 15}


def _friend_stale(f, grace_min):
    """True once a friend pick's game has been live past grace_min -> drop it.
    Unparseable start returns False (keep; never silently drop a pick)."""
    try:
        st = dt.datetime.fromisoformat((f.get('start') or '').replace('Z', '+00:00'))
    except Exception:
        return False
    return st < dt.datetime.now(dt.timezone.utc) - dt.timedelta(minutes=grace_min)


def _resolve_self_pick(lg, home, away, start_iso):
    """Resolve one self-site pick to its real book(s) + deep links.

    Returns a list of (book, web, app) tuples, mirroring board_bets(). The
    pick's ga/gb carry gamer tags ('Club (TAG)') and league maps to the sport id
    the Entain books use (nba->119 eBasketball, fifa/esb->108 esoccer). BetMGM
    and Borgata share event ids so one _mgm_event_path resolution serves both;
    bet365 gets the live slug (esoccer) / NBA2K listing (basketball). A book
    without a resolution still gets its LOBBY link (the pick stays placeable).
    """
    lg = str(lg or '').lower()
    start_ts = _iso_ts(start_iso or '')
    out = []
    # BetMGM + Borgata (Entain NJ, shared ids)
    if lg == 'nba':
        sport_id, lobbies = 119, {
            'betmgm': ('https://www.nj.betmgm.com/en/sports/ebasketball-119/betting/world-6/ebasketball-h2h-gg-league-108782',
                       'https://sports.betmgm.com/en/sports/ebasketball-119/betting/world-6/ebasketball-h2h-gg-league-108782'),
            'borgata': ('https://www.borgataonline.com/en/sports/ebasketball-119/betting/world-6/ebasketball-h2h-gg-league-108782',
                        'https://sports.borgataonline.com/en/sports/ebasketball-119/betting/world-6/ebasketball-h2h-gg-league-108782'),
        }
        epath = _mgm_event_path(sport_id, home or '', away or '', start_ts)
        for book, (wl, al) in lobbies.items():
            if epath:
                www = ('https://www.nj.betmgm.com/en/sports/' if book == 'betmgm'
                       else 'https://www.borgataonline.com/en/sports/') + epath
                app = ('https://sports.betmgm.com/en/sports/' if book == 'betmgm'
                       else 'https://sports.borgataonline.com/en/sports/') + epath
                out.append((book, www, app))
            else:
                out.append((book, wl, al))
        # bet365 NBA2K listing (FRESH-only window handled by caller's start check).
        # 2026-11-29: was passing the bare lobby (B365) as the web link while the
        # "our ridge" twin uses the NBA2K listing — self-site picks (spreads/totals/
        # ML) got a dead lobby URL. Use the listing for BOTH web and app.
        out.append(('bet365', B365 + B365_NBA2K, B365 + B365_NBA2K))
        return out
    # esoccer: ESB (battle8/volta6) lives on the Entain books (sport 108); the
    # FanDuel H2H GG ('fifa') league is NOT carried by BetMGM/Borgata — a
    # different player pool — so only map ESB there. bet365 carries BOTH.
    if lg == 'esb':
        epath = _mgm_event_path(108, home or '', away or '', start_ts)
        for book in ('betmgm', 'borgata'):
            links = _mgm_links(epath, book) if epath else None
            if links:
                out.append((book, links[0], links[1]))
            else:
                # unresolved -> lobby link (board keeps the row placeable)
                www = ('https://www.nj.betmgm.com/en/sports/' if book == 'betmgm'
                       else 'https://www.borgataonline.com/en/sports/') + 'esoccer-108'
                app = ('https://sports.betmgm.com/en/sports/' if book == 'betmgm'
                       else 'https://sports.borgataonline.com/en/sports/') + 'esoccer-108'
                out.append((book, www, app))
    # bet365 esoccer (both fifa + esb): live slug if resolved, else H2H GG lobby
    slug = _bet365_slug(home or '', away or '')
    if slug:
        out.append(('bet365', B365 + slug, B365 + slug))
    else:
        out.append(('bet365', B365, B365 + B365_H2HGGL_LEAGUE))

    # Hard Rock Bet (Playtech NJ carries the same GG slates; its slip deeplinks
    # are broken server-side, so this row carries the LEAGUE SLATE link — one
    # tap from there to the game). TT is NOT mapped: HR TT is O/U totals, live
    # only — no "Exactly N Games" market.
    if lg in ('nba', 'fifa'):
        hr_web = ('https://app.hardrock.bet/leagues/esports/ebasketballGgLeague' if lg == 'nba'
                  else 'https://app.hardrock.bet/leagues/esports/esoccerGgLeague')
        out.append(('hardrock', hr_web, ''))

    return out


def _split_side(market, side):
    """'Total'/'Under 105.9' -> (market_label, line, clean_side)."""
    m = re.match(r'^(Over|Under)\s+([0-9]+(?:\.[0-9]+)?)$', str(side or ''), re.I)
    if m:
        return 'Total', float(m.group(2)), m.group(1).capitalize() + ' ' + m.group(1)
    sp = re.match(r'^(\S+)\s+(?:[+-][0-9]+(?:\.[0-9]+)?)$', str(side or ''))
    if sp:
        return 'Spread', float(str(side).split()[-1]), str(side)
    return str(market or ''), None, str(side or '')


def _dec_to_am(d):
    try:
        d = float(d)
    except (TypeError, ValueError):
        return None
    if d <= 1.0:
        return None
    return int(round((d - 1) * 100)) if d >= 2 else int(round(-100.0 / (d - 1)))


def board_card():
    """Convert the pushed self_site payload into the board card shape."""
    at = dt.datetime.utcnow().isoformat() + 'Z'
    try:
        payload = json.load(open(_card_path(), encoding='utf-8'))
    except Exception as e:
        return {'at': at, 'live': False, 'why': 'no card pushed yet: %s' % e,
                'title': 'FanDuel board', 'checkedAt': at,
                'partner': {'id': 'pipeline', 'name': 'The Model',
                            'bankroll': 0, 'fifaBankroll': 0, 'cap': 700},
                'liveBankroll': {},
                'settings': {}, 'bets': []}
    # NEW shape: the LIVE :8808 self picks board payload (bets[] board-shaped).
    relays_8808 = isinstance(payload.get('bets'), list) and payload['bets']
    payload = _lane_payload(payload)
    if relays_8808:
        bets = []
        for b in payload['bets']:
            if not isinstance(b, dict):
                continue
            ga = str(b.get('home') or '')
            gb = str(b.get('away') or '')
            lg = str(b.get('league') or 'nba').lower()
            start = b.get('start') or ''
            # resolve the real book(s) + deep links (never hardcode fanduel/None)
            for book, web, app in _resolve_self_pick(lg, ga, gb, start):
                bets.append({
                    'key': '%s|%s' % (b.get('key'), book),
                    'kind': b.get('kind') or 'single',
                    'league': lg, 'book': book,
                    'eventId': str(b.get('event_id') or ''),
                    'start': start,
                    'ga': ga, 'gb': gb,
                    'match': b.get('match') or ('%s v %s' % (ga, gb)).strip(' v '),
                    'fdName': b.get('match') or ('%s @ %s' % (gb, ga)).strip(' @ '),
                    'lgName': {'nba': 'eBasketball H2H GG League',
                               'fifa': 'eSoccer H2H',
                               'esb': 'eSoccer H2H',
                               'nfl': 'eFootball H2H'}.get(lg, ''),
                    'market': b.get('market'), 'side': b.get('side'),
                    'line': None, 'price': b.get('price'),
                    'stake': float(b.get('stake') or 0),
                    'ir': float(b.get('ev') or 0), 'pi': b.get('ens_p'),
                    'legs': b.get('legs') or [],
                    'web': web, 'app': app,
                    'armed': True, 'why': 'self picks model', 'note': None,
                })
            # the desktop mints its own FanDuel flat addToBetslip slip
            # (_fd_slip_links); relay it as the fanduel book row so FD buttons
            # on the hosted board carry the real slip link, not a lobby stub.
            fd_web = b.get('web') or b.get('app')
            if fd_web:
                bets.append({
                    'key': '%s|fanduel' % (b.get('key'),),
                    'kind': b.get('kind') or 'single',
                    'league': lg, 'book': 'fanduel',
                    'eventId': str(b.get('event_id') or ''),
                    'start': start,
                    'ga': ga, 'gb': gb,
                    'match': b.get('match') or ('%s v %s' % (ga, gb)).strip(' v '),
                    'fdName': b.get('match') or ('%s @ %s' % (gb, ga)).strip(' @ '),
                    'lgName': {'nba': 'eBasketball H2H GG League',
                               'fifa': 'eSoccer H2H',
                               'esb': 'eSoccer H2H',
                               'nfl': 'eFootball H2H'}.get(lg, ''),
                    'market': b.get('market'), 'side': b.get('side'),
                    'line': None, 'price': b.get('price'),
                    'stake': float(b.get('stake') or 0),
                    'ir': float(b.get('ev') or 0), 'pi': b.get('ens_p'),
                    'legs': b.get('legs') or [],
                    'web': fd_web, 'app': b.get('app') or fd_web,
                    'armed': True, 'why': 'self picks model', 'note': None,
                })
        return {'at': payload.get('at') or at, 'live': True, 'why': '',
                'title': 'FanDuel board', 'checkedAt': at,
                'partner': {
                    'id': 'pipeline', 'name': 'The Model',
                    'bankroll': float((payload.get('bankrolls') or {}).get('fanduel') or 0),
                    'fifaBankroll': float((payload.get('bankrolls') or {}).get('betmgm') or 0),
                    'cap': 700,
                },
                'liveBankroll': {},
                'kalshi_edges': (payload.get('kalshi_edges') or []),
                'settings': {}, 'bets': bets}
    bets = []
    for row in payload.get('rows') or []:
        lg = str(row.get('league') or 'nba').lower()
        ts = int(row.get('time') or 0)
        start = dt.datetime.fromtimestamp(ts, dt.timezone.utc) \
            .isoformat(timespec='minutes').replace('+00:00', 'Z') if ts else ''
        ga = row.get('home_alias') or row.get('home') or ''
        gb = row.get('away_alias') or row.get('away') or ''
        fdn = '%s @ %s' % (row.get('away') or gb, row.get('home') or ga)
        match = '%s v %s' % (ga, gb)
        # league display label (front-end reads b.lgName before b.fdName)
        lgName = {'nba': 'eBasketball H2H · FanDuel',
                  'fifa': 'eSoccer H2H · FanDuel',
                  'nfl': 'eFootball H2H · FanDuel'}.get(lg, '')
        for p in row.get('picks') or []:
            if not p.get('bet'):
                continue  # only the +EV bets the model actually backs
            label, line, _ = _split_side(p.get('market'), p.get('side'))
            side = str(p.get('side') or '')
            bets.append({
                'key': '%s|%s|%s' % (row.get('event_id'), label, side.split()[-1])
                if line is not None else '%s|%s|%s' % (row.get('event_id'), p.get('market'), side),
                'kind': 'single', 'league': lg, 'book': 'fanduel',
                'eventId': str(row.get('event_id')), 'start': start,
                'ga': ga, 'gb': gb, 'match': match, 'fdName': fdn, 'lgName': lgName,
                'market': label, 'side': side, 'line': line,
                'price': _dec_to_am(p.get('price_dec')),
                'stake': float(p.get('stake') or 0),
                'ir': float(p.get('ev') or 0), 'pi': p.get('ens_p'),
                'web': None, 'app': None, 'legs': [],
                'armed': True, 'why': 'self model +EV', 'note': None,
            })
    payload = _lane_payload(payload)
    return {'at': payload.get('at') or at, 'live': True, 'why': '',
            'title': 'FanDuel board', 'checkedAt': at,
            'partner': {
                'id': 'pipeline', 'name': 'The Model',
                'bankroll': float((payload.get('bankrolls') or {}).get('fanduel') or 0),
                'fifaBankroll': float((payload.get('bankrolls') or {}).get('betmgm') or 0),
                'cap': 700,
            },
            'liveBankroll': {},
            'kalshi_edges': (payload.get('kalshi_edges') or []),
            'settings': {}, 'bets': bets}


def self_site_card_push(token, raw):
    """Store a pushed card payload (raw bytes). Returns (ok, message)."""
    want = (os.environ.get('PIPE_CARD_TOKEN') or '').strip()
    if not want:
        return False, 'PIPE_CARD_TOKEN not set on host'
    if (token or '').strip() != want:
        return False, 'bad token'
    try:
        payload = json.loads(raw.decode('utf-8'))
        rows = payload.get('rows') or []
        bets = payload.get('bets') or []
        # two push generations are valid: the standalone self_site_picks.json
        # (rows[].picks[]) and the LIVE :8808 self board /data payload (bets[],
        # already board-shaped). Either is accepted; the host converts.
        has_lanes = any(k in payload for k in LANE_KEYS)
        assert (isinstance(rows, list) and rows) or \
            (isinstance(bets, list) and bets) or has_lanes, \
            'payload has no rows[]/bets[] and no lane keys'
    except Exception as e:
        return False, 'bad payload: %s' % e
    try:
        with open(_card_path(), 'w', encoding='utf-8') as fh:
            fh.write(raw.decode('utf-8'))
    except Exception as e:
        return False, 'write failed: %s' % e
    _save_lanes(payload)
    # snapshot immediately so a restart before the 10-min loop tick doesn't
    # wipe the card (board-db branch is the only persistent store on free tier)
    _backup_one('pipeline/ledgers/self_site_picks.json', _card_path())
    _last_ok['card_push'] = dt.datetime.utcnow().isoformat() + 'Z'
    return True, 'card stored: %d picks' % (len(bets) if bets else len(rows))


class H(BaseHTTPRequestHandler):
    def do_POST(self):
        if self.path.split('?')[0] == '/placed':
            # BBook tab 'I placed it' — writes ONLY to the placed ledger.
            try:
                n = int(self.headers.get('Content-Length') or 0)
                body = json.loads(self.rfile.read(n).decode('utf-8') if n else '{}')
            except Exception:
                body = {}
            key = str(body.get('key') or '')[:120]
            try:
                stake = round(float(body.get('stake') or 0), 2)
            except (TypeError, ValueError):
                stake = 0.0
            if key and stake > 0:
                pl = _load_placed()
                pl[key] = {'stake': stake, 'at': dt.datetime.utcnow().isoformat() + 'Z',
                           'status': 'placed'}
                _save_placed(pl)
                out = {'ok': True, 'message': 'placed recorded: %s $%s' % (key[:30], stake)}
            else:
                out = {'ok': False, 'message': 'need key + stake'}
            body_ = json.dumps(out).encode()
            self.send_response(200 if out['ok'] else 400)
            self.send_header('Content-Type', 'application/json')
            self.send_header('Access-Control-Allow-Origin', '*')
            self.send_header('Cache-Control', 'no-store')
            self.send_header('Content-Length', str(len(body_)))
            self.end_headers(); self.wfile.write(body_)
        elif self.path.split('?')[0] == '/card':
            qs = {}
            if '?' in self.path:
                for part in self.path.split('?', 1)[1].split('&'):
                    if '=' in part:
                        k, v = part.split('=', 1)
                        qs[k] = urllib.parse.unquote(v)
            try:
                n = int(self.headers.get('Content-Length') or 0)
                raw = self.rfile.read(n) if n else b''
            except Exception:
                raw = b''
            ok, msg = self_site_card_push(qs.get('token', ''), raw)
            body = json.dumps({'ok': ok, 'message': msg}).encode()
            self.send_response(200 if ok else 403)
            self.send_header('Content-Type', 'application/json')
            self.send_header('Cache-Control', 'no-store')
            self.send_header('Content-Length', str(len(body)))
            self.end_headers()
            self.wfile.write(body)
        else:
            self.send_response(404); self.end_headers(); return

    def do_GET(self):
        if self.path == '/data':
            body = json.dumps({
                'at': dt.datetime.utcnow().isoformat() + 'Z',
                'esb_ledger': read(os.path.join(HIST, 'esb_paper_ledger.jsonl')),
                'esb_state': read(os.path.join(HIST, 'esb_paper_state.json')),
                'model_sb_ledger': read(os.path.join(HERE, 'model_sb_ledger.jsonl')),
                'paper_2k_v1': read(os.path.join(HIST, 'paper_2k_v1.jsonl')),
                'paper_2k_v2': read(os.path.join(HIST, 'paper_2k_v2.jsonl')),
                'tt_ledger': read(os.path.join(HIST, 'deucelab_tt_ledger.jsonl')),
                'kalshi_quotes_tail': read(os.path.join(HIST, 'kalshi_history', 'sweep_log.jsonl')),
            }).encode()
            self.send_response(200)
            self.send_header('Content-Type', 'application/json')
            self.send_header('Cache-Control', 'no-store')
        elif self.path == '/board':
            # 2026-11-29: the board's CARD_SOURCE is THIS endpoint. board_bets()
            # is the full native generator (NBA 2K ridge picks, esb soccer, FIFA,
            # TT mirror). The pushed self-site card (self_site_picks.json ->
            # SELF_*/ESB_* keys) is a SEPARATE stream that must be ADDED, never
            # substituted — the 11-28 code replaced the whole board with the
            # pushed card whenever it had bets, and a TT-only push collapsed the
            # board to just table tennis. Merge: board_bets() primary, then the
            # pushed card's bets deduped by key. (Arb tab hits ride on the card
            # payload via board_card()['arb_hits'] — passed through below.)
            bets_lr, partner = board_bets_cached()
            bets = list(bets_lr)
            try:
                card = board_card() or {}
            except Exception:
                card = {}
            kalshi_edges = card.get('kalshi_edges') or []
            try:
                seen = {b.get('key') for b in bets if b.get('key')}
                for cb in ((card.get('bets') or []) if SELF_PICKS else []):
                    if cb.get('key') and cb.get('key') not in seen:
                        # 2026-11-29: the self-site card can carry STALE picks the
                        # desktop model never cleared (e.g. a fifa total that
                        # tipped an hour ago) — drop anything started >30 min ago
                        # so the board doesn't linger dead rows (the "1pm bet" bug).
                        if _friend_stale(cb, 30):
                            continue
                        # cap the self-site suggested stake at the flat $700 max too.
                        try:
                            if float(cb.get('stake') or 0) > MAX_STAKE:
                                cb['stake'] = MAX_STAKE
                        except (TypeError, ValueError):
                            pass
                        bets.append(cb)
                        seen.add(cb.get('key'))
            except Exception:
                pass
            # 2026-12-01: friend-mirror-only mode — drop every row that did
            # not come from the friend board (friend 2K / friend esoccer / TT).
            if FRIEND_MIRROR_ONLY:
                # 2026-12-01 (pm): friend board is quiet on FIFA/esoccer, so the
                # brain's own esoccer lanes (battle8/volta6/esb) are back ON;
                # the NBA 2K native lane stays off — friend rows + twins only.
                bets = [b for b in bets
                        if (b.get('note') or '').startswith(('friend ', 'Hard Rock twin',
                                                             'DraftKings equivalent',
                                                             'Borgata twin'))
                        or (b.get('league') or '') in ('tt', 'battle8', 'volta6')
                        or (b.get('kind') or '') == 'esb']
            # 2026-12-14: safety net — never serve the same bet twice or both
            # sides of the same game total (user faded himself on a double-list).
            bets = _dedupe_board_bets(bets)
            body = json.dumps({'at': dt.datetime.utcnow().isoformat() + 'Z',
                               'live': True, 'why': '', 'title': 'Picks board — The Model',
                               'checkedAt': dt.datetime.utcnow().isoformat() + 'Z',
                               'partner': partner, 'model': partner,
                               'partners': [partner], 'liveBankroll': {},
                               'kalshi_edges': kalshi_edges,
                               'esb_ledger': _enrich_sims(
                                   read_tail(os.path.join(HIST, 'esb_paper_ledger.jsonl'), 400), 108,
                                   lambda o: o.get('home'), lambda o: o.get('away'),
                                   lambda o: int(o.get('time') or 0)),
                               'model_sb_ledger': _enrich_sims(
                                   read_tail(os.path.join(HERE, 'model_sb_ledger.jsonl'), 400), 119,
                                   lambda o: (o.get('match') or ' v ').split(' v ')[0],
                                   lambda o: (o.get('match') or ' v ').split(' v ')[-1],
                                   lambda o: _iso_ts(o.get('start'))),
                               'bets': bets}).encode()
            self.send_response(200)
            self.send_header('Content-Type', 'application/json')
            self.send_header('Access-Control-Allow-Origin', '*')
            self.send_header('Cache-Control', 'no-store')
        elif self.path == '/graded':
            body = json.dumps(graded_rows()).encode()
            self.send_response(200)
            self.send_header('Content-Type', 'application/json')
            self.send_header('Cache-Control', 'no-store')
        elif self.path == '/card':
            body = json.dumps(board_card()).encode()
            self.send_response(200)
            self.send_header('Content-Type', 'application/json')
            self.send_header('Cache-Control', 'no-store')
        elif self.path == '/':
            body = ('<h1>picks pipeline host</h1><pre>jobs: ' +
                    json.dumps({k: v for k, v in _last_ok.items()}) +
                    '</pre><a href="/data">/data</a>').encode()
            self.send_response(200)
            self.send_header('Content-Type', 'text/html')
        else:
            self.send_response(404); self.end_headers(); return
        self.send_header('Content-Length', str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *a):
        pass


if __name__ == '__main__':
    _last_ok['_boot'] = dt.datetime.utcnow().isoformat() + 'Z'
    ledgers_restore()
    threading.Thread(target=_ledger_backup_loop, daemon=True).start()
    threading.Thread(target=loop, daemon=True).start()
    port = int(os.environ.get('PORT', '10000'))
    ThreadingHTTPServer(('0.0.0.0', port), H).serve_forever()
