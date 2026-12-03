#!/usr/bin/env python
"""board_host.py — multi-user hosted picks board (for the user + a few friends).

Architecture: the BRAIN (cloud agent) serves the live card at CARD_SOURCE
(e.g. https://<cloud>/data). This app is the DISPLAY + ACCOUNTS layer:
  - scrypt-hashed passwords (unique salt per user), sessions stored as hashes,
    httpOnly SameSite=Lax cookies, expiry, logout, login rate-limit + lockout
  - no public registration: the admin creates accounts via /admin (first admin
    bootstrapped from FIRST_ADMIN_USERNAME/PASSWORD only while users table is
    empty — remove after first login)
  - roles: admin (user management, everything) / user (view card, place & track
    their OWN bets, their own record + bankroll inputs)
  - per-user placements + settings in SQLite (this app's own DB; it never
    writes the brain's data)

Env: DB_PATH, CARD_SOURCE, SETTLE_SOURCE (a URL returning the graded ledger
      as {key: {result: win|loss|push, pnl?: number}} or a list of such rows),
      SETTLE_EVERY (seconds, default 120), PORT, FIRST_ADMIN_USERNAME,
      FIRST_ADMIN_PASSWORD, SESSION_SECRET (optional extra hash pepper).
"""
import base64
import hashlib
import urllib.parse
import hmac
import json
import os
import secrets
import sqlite3
import threading
import time
import urllib.request
import urllib.error
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs

DB_PATH = os.environ.get('DB_PATH', os.path.join(os.path.dirname(os.path.abspath(__file__)), 'hosted_board.db'))
CARD_SOURCE = os.environ.get('CARD_SOURCE', '')
SETTLE_SOURCE = os.environ.get('SETTLE_SOURCE', '')
SETTLE_EVERY = int(os.environ.get('SETTLE_EVERY', '120'))
PORT = int(os.environ.get('PORT', '8793'))
INDEX = os.path.join(os.path.dirname(os.path.abspath(__file__)), 'index.html')
SESSION_TTL = 14 * 86400
LOCKOUT = {}          # username -> [fails, locked_until]
_failed = {}
_failed_mu = threading.Lock()

# Render free tier wipes /var/data on every deploy AND every spin-down/wake —
# the board's SQLite DB does not survive, which silently destroyed the users'
# placement/record history. Persistence shim: keep the DB as a file on a git
# branch (NOT the production branch, so pushes never trigger deploys). Restore
# on boot when the local DB is fresh; push a debounced snapshot after writes.
# Dormant (no-op) unless GH_BACKUP_TOKEN is set in the service env.
GH_TOKEN   = (os.environ.get('GH_BACKUP_TOKEN') or '').strip()
GH_REPO    = (os.environ.get('GH_BACKUP_REPO') or 'bino47/picks-stack').strip()
GH_BRANCH  = (os.environ.get('GH_BACKUP_BRANCH') or 'board-db').strip()
GH_FILE    = 'board.db.bak'

_dirty = threading.Event()


def _gh(path, method='GET', body=None, timeout=30):
    req = urllib.request.Request('https://api.github.com' + path,
        headers={'Authorization': 'token ' + GH_TOKEN,
                 'Accept': 'application/vnd.github+json',
                 'Content-Type': 'application/json'},
        method=method, data=json.dumps(body).encode() if body is not None else None)
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return r.status, json.loads(r.read().decode() or '{}')


def backup_restore():
    """Boot: if the local DB is fresh (no placements) and a backup exists on
    the backup branch, restore it. Returns True when a restore happened."""
    if not GH_TOKEN:
        return False
    try:
        st, d = _gh(f'/repos/{GH_REPO}/contents/{GH_FILE}?ref={GH_BRANCH}')
        raw = base64.b64decode(d.get('content') or '')
        if len(raw) < 512:
            return False
        c = db()
        n = c.execute("SELECT COUNT(*) AS n FROM placements").fetchone()['n']
        c.close()
        if n:
            return False
        tmp = DB_PATH + '.restore'
        with open(tmp, 'wb') as f:
            f.write(raw)
        t = sqlite3.connect(tmp)          # sanity: restored file must be a
        t.execute("SELECT COUNT(*) FROM users")   # valid sqlite DB
        t.close()
        os.replace(tmp, DB_PATH)
        print('board db: restored from', GH_REPO, GH_BRANCH)
        return True
    except Exception as e:
        print('board db: restore skipped:', e)
        return False


def mark_dirty():
    if GH_TOKEN:
        _dirty.set()


def _backup_loop():
    """Debounced pusher: one snapshot push per dirty window, at most every
    60s. Never raises into the request path."""
    while True:
        _dirty.wait()
        time.sleep(60)          # debounce bursts (settle pass touches many rows)
        _dirty.clear()
        try:
            tmp = DB_PATH + '.snapshot'
            s = sqlite3.connect(DB_PATH)
            t = sqlite3.connect(tmp)
            s.backup(t)         # consistent snapshot even mid-write
            t.close(); s.close()
            with open(tmp, 'rb') as f:
                content = base64.b64encode(f.read()).decode()
            sha = None
            try:
                st, d = _gh(f'/repos/{GH_REPO}/contents/{GH_FILE}?ref={GH_BRANCH}')
                sha = d.get('sha')
            except Exception:
                sha = None      # file or branch may not exist yet
            body = {'message': 'board db backup', 'content': content,
                    'branch': GH_BRANCH}
            if sha:
                body['sha'] = sha
            try:
                _gh(f'/repos/{GH_REPO}/contents/{GH_FILE}', 'PUT', body)
            except urllib.error.HTTPError as e:
                if e.code == 422 and not sha:      # branch missing: create it
                    st, m = _gh(f'/repos/{GH_REPO}/git/ref/heads/main')
                    _gh(f'/repos/{GH_REPO}/git/refs', 'POST',
                        {'ref': 'refs/heads/' + GH_BRANCH,
                         'sha': m.get('object', {}).get('sha')})
                    _gh(f'/repos/{GH_REPO}/contents/{GH_FILE}', 'PUT', body)
                else:
                    raise
            os.unlink(tmp)
        except Exception as e:
            print('board db: backup failed:', e)   # retried on next dirty


SCRYPT_N, SCRYPT_R, SCRYPT_P = 2 ** 14, 8, 1


# ---------------- db ----------------

def db():
    d = os.path.dirname(DB_PATH)
    if d and not os.path.exists(d):
        os.makedirs(d, exist_ok=True)
    c = sqlite3.connect(DB_PATH)
    c.row_factory = sqlite3.Row
    return c


def init_db():
    c = db()
    c.executescript("""
    CREATE TABLE IF NOT EXISTS users(
      id INTEGER PRIMARY KEY, username TEXT UNIQUE NOT NULL,
      pwhash TEXT NOT NULL, salt TEXT NOT NULL, role TEXT NOT NULL DEFAULT 'user',
      created TEXT NOT NULL);
    CREATE TABLE IF NOT EXISTS sessions(
      token_hash TEXT PRIMARY KEY, user_id INTEGER NOT NULL,
      expires REAL NOT NULL, created TEXT NOT NULL);
    CREATE TABLE IF NOT EXISTS placements(
      user_id INTEGER NOT NULL, pkey TEXT NOT NULL,
      payload TEXT NOT NULL, created TEXT NOT NULL,
      UNIQUE(user_id, pkey));
    CREATE TABLE IF NOT EXISTS settings(
      user_id INTEGER PRIMARY KEY, payload TEXT NOT NULL);
    """)
    c.commit()
    # Placements PERSIST across boots now — the GitHub board-db backup/restore
    # (backup_restore) restores them on a fresh /var/data, so a placed/skipped bet
    # stays marked and doesn't re-surface as a fresh actionable bet when the
    # free-tier host idles and wakes.
    c.close()


def ensure_env_users():
    """Create FIRST_ADMIN + ADD_USERS users. Runs AFTER backup_restore(): on the
    free tier the boot restore overwrites the DB file, so any user created
    before it would be wiped. Idempotent: skips usernames that already exist."""
    c = db()
    if not c.execute("SELECT COUNT(*) FROM users").fetchone()[0]:
        u, p = os.environ.get('FIRST_ADMIN_USERNAME'), os.environ.get('FIRST_ADMIN_PASSWORD')
        if u and p:
            create_user(c, u, p, 'admin')
            print('bootstrapped first admin:', u, '- REMOVE the env vars after first login')
    # one-time account creation from env (ADD_USERS="user:pass[;u2:p2[:role]]"),
    # set via Render API — FREE PLAN HAS NO DISK: the sqlite DB is ephemeral and
    # wiped on every deploy/sleep-wake, so this var must STAY SET to recreate
    # accounts on each boot. passwords never live in the repo.
    for spec in (os.environ.get('ADD_USERS') or '').split(';'):
        spec = spec.strip()
        if not spec or ':' not in spec:
            continue
        parts = spec.split(':', 2)
        u, p = parts[0], parts[1]
        role = parts[2] if len(parts) > 2 and parts[2] else 'user'
        if u and p and not c.execute("SELECT 1 FROM users WHERE username=?", (u,)).fetchone():
            create_user(c, u, p, role)
            print('ADD_USERS: created', u, 'role', role)
        elif u and len(parts) > 2 and parts[2]:
            # Explicit role on an EXISTING user: enforce it (promote/demote) each boot.
            # Only fires when a role IS specified — a bare "u:p" seed never demotes.
            cur = c.execute("SELECT role FROM users WHERE username=?", (u,)).fetchone()
            if cur and cur[0] != role:
                c.execute("UPDATE users SET role=? WHERE username=?", (role, u))
                c.commit()
                print('ADD_USERS: set role', role, 'for', u)
    c.close()


def _repair_pnl():
    """One-shot boot repair: recompute pnl of already-graded placements from
    their OWN stake+price. Rows graded before the settle-pass fix inherited
    the pipeline feed's ledger pnl (~$25 paper stakes), not the user's actual
    stake. Idempotent — _pnl_for of the same inputs is deterministic."""
    c = db()
    rows = c.execute("""SELECT p.rowid, p.payload FROM placements p
                        WHERE json_extract(p.payload, '$.result') IN ('win','loss')""").fetchall()
    fixed = 0
    for r in rows:
        try:
            pl = json.loads(r['payload'])
        except Exception:
            continue
        try:
            own = _pnl_for(pl.get('result'), pl.get('stake', pl.get('amount')), pl.get('price'))
            if own is not None and pl.get('pnl') != own:
                pl['pnl'] = own
                c.execute("UPDATE placements SET payload=? WHERE rowid=?",
                          (json.dumps(pl), r['rowid']))
                fixed += 1
        except Exception:
            continue          # never let one bad row kill the boot
    if fixed:
        c.commit()
        print(f'pnl repair: recomputed {fixed} graded row(s) from own stake/price')
        try:
            mark_dirty()
        except Exception:
            pass
    c.close()


def hash_pw(pw, salt):
    dk = hashlib.scrypt(pw.encode(), salt=bytes.fromhex(salt),
                        n=SCRYPT_N, r=SCRYPT_R, p=SCRYPT_P, dklen=32)
    return base64.b64encode(dk).decode()


def create_user(c, username, password, role):
    salt = secrets.token_hex(16)
    c.execute("INSERT INTO users(username, pwhash, salt, role, created) VALUES(?,?,?,?,?)",
              (username, hash_pw(password, salt), salt, role,
               time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime())))
    c.commit()


# ---------------- auth ----------------

def check_login(username, password):
    now = time.time()
    with _failed_mu:
        st = _failed.get(username)
        if st and st[1] > now:
            return None, 'locked — try later'
    c = db()
    row = c.execute("SELECT * FROM users WHERE username=?", (username,)).fetchone()
    c.close()
    if not row or not hmac.compare_digest(row['pwhash'], hash_pw(password, row['salt'])):
        with _failed_mu:
            fails = (_failed.get(username, [0, 0]))[0] + 1
            _failed[username] = [fails, now + 600 if fails >= 5 else 0]
        return None, 'bad username or password'
    with _failed_mu:
        _failed.pop(username, None)
    return row, None


def make_session(user_id):
    token = secrets.token_urlsafe(32)
    c = db()
    c.execute("INSERT INTO sessions(token_hash, user_id, expires, created) VALUES(?,?,?,?)",
              (hashlib.sha256(token.encode()).hexdigest(), user_id, time.time() + SESSION_TTL,
               time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime())))
    c.commit()
    c.close()
    return token


def user_from_request(handler):
    cookie = handler.headers.get('Cookie') or ''
    token = None
    for part in cookie.split(';'):
        k, _, v = part.strip().partition('=')
        if k == 'pbsession':
            token = v
    if not token:
        return None
    c = db()
    row = c.execute("""SELECT u.* FROM sessions s JOIN users u ON u.id = s.user_id
                       WHERE s.token_hash=? AND s.expires > ?""",
                    (hashlib.sha256(token.encode()).hexdigest(), time.time())).fetchone()
    c.close()
    return row


def destroy_session(handler):
    cookie = handler.headers.get('Cookie') or ''
    for part in cookie.split(';'):
        k, _, v = part.strip().partition('=')
        if k == 'pbsession' and v:
            c = db()
            c.execute("DELETE FROM sessions WHERE token_hash=?",
                      (hashlib.sha256(v.encode()).hexdigest(),))
            c.commit()
            c.close()


# ---------------- card source ----------------

def _card_bet(key):
    """Look up one card row by key, for enriching a placement with the
    display fields the page renders (pick/stake/book/market/start...)."""
    try:
        for b in fetch_card().get('bets') or []:
            if b.get('key') == key:
                return b
    except Exception:
        pass
    return None


_card_cache = {"at": 0.0, "data": None}


def fetch_card():
    if not CARD_SOURCE:
        return {"bets": [], "title": "CARD_SOURCE not set", "record": {}}
    now = time.time()
    if _card_cache["data"] is not None and now - _card_cache["at"] < 60:
        return _card_cache["data"]
    try:
        req = urllib.request.Request(CARD_SOURCE, headers={"User-Agent": "board-host/1.0"})
        data = json.loads(urllib.request.urlopen(req, timeout=25).read().decode())
        _card_cache.update({"at": now, "data": data})
        return data
    except Exception as e:
        if _card_cache["data"] is not None:
            return _card_cache["data"]
        return {"bets": [], "title": "card source unreachable", "error": str(e), "record": {}}


# ---------------- settlement ----------------

def _norm_settle(raw):
    """Accept {key: {result,...}} or [{key, result,...}] and return
    {key: (result, pnl_or_None)} for results in win/loss/push."""
    out = {}
    if isinstance(raw, dict):
        items = raw.items()
    elif isinstance(raw, list):
        items = ((r.get('key'), r) for r in raw if isinstance(r, dict))
    else:
        return out
    for k, v in items:
        if not k or not isinstance(v, dict):
            continue
        res = (v.get('result') or v.get('status') or '').lower()
        if res not in ('win', 'loss', 'push'):
            continue
        out[str(k)] = (res, v.get('pnl') if isinstance(v.get('pnl'), (int, float)) else None)
    return out


def _pnl_for(result, amount, price):
    if result == 'push':
        return 0.0
    # stakes/prices arrive as strings from the page ('46.62', '-110', '+100')
    # and older rows store them that way — coerce, and return None (never
    # raise) on non-numeric data so one bad row can't kill a boot or a settle
    # pass.
    try:
        amt = float(amount)
    except (TypeError, ValueError):
        return None
    if not amt > 0:
        return None
    try:
        p = float(price) if price is not None else -110.0
    except (TypeError, ValueError):
        return None
    dec = 1 + (p / 100 if p > 0 else 100 / abs(p))
    return round(amt * (dec - 1), 2) if result == 'win' else round(-amt, 2)


def settle_pass():
    if not SETTLE_SOURCE:
        return
    try:
        req = urllib.request.Request(SETTLE_SOURCE, headers={"User-Agent": "board-host/1.0"})
        raw = json.loads(urllib.request.urlopen(req, timeout=25).read().decode())
    except Exception:
        return
    verd = _norm_settle(raw)
    if not verd:
        return
    now = time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime())
    c = db()
    rows = c.execute("""SELECT p.rowid, p.payload FROM placements p
                        WHERE json_extract(p.payload, '$.status') = 'placed'""").fetchall()
    updated = 0
    for r in rows:
        try:
            pl = json.loads(r['payload'])
        except Exception:
            continue
        key = str(pl.get('srcKey') or pl.get('key') or '')
        if key not in verd:
            continue
        res, pnl = verd[key]
        # P&L must reflect THIS user's stake/price, not the feed's own ledger
        # (the pipeline grades its paper rows at ~$25 qKelly stakes; copying
        # that pnl onto a user's $46.62 row reported a -25.00 loss on a 46.62
        # risk — bets looked wrong). Recompute whenever the placement carries
        # its own stake and price; trust the feed pnl only as a fallback.
        own = _pnl_for(res, pl.get('stake', pl.get('amount')), pl.get('price'))
        if own is not None:
            pnl = own
        elif pnl is None:
            pnl = _pnl_for(res, pl.get('amount'), pl.get('price'))
        pl['result'] = res
        if pnl is not None:
            pl['pnl'] = pnl
        c.execute("UPDATE placements SET payload=? WHERE rowid=?",
                  (json.dumps(pl), r['rowid']))
        updated += 1
    c.commit()
    c.close()
    if updated:
        mark_dirty()


def _settle_loop():
    while True:
        try:
            settle_pass()
        except Exception:
            pass
        time.sleep(max(15, SETTLE_EVERY))


def user_record(uid):
    """Per-user graded record from their own placements."""
    c = db()
    rows = c.execute("SELECT payload FROM placements WHERE user_id=?", (uid,)).fetchall()
    c.close()
    rec = {'w': 0, 'l': 0, 'p': 0, 'pnl': 0.0, 'pending': 0}
    for r in rows:
        try:
            pl = json.loads(r['payload'])
        except Exception:
            continue
        if pl.get('status') == 'skipped':
            continue
        res = pl.get('result')
        if res == 'win':
            rec['w'] += 1
            rec['pnl'] += pl.get('pnl', 0)
        elif res == 'loss':
            rec['l'] += 1
            rec['pnl'] += pl.get('pnl', 0)
        elif res == 'push':
            rec['p'] += 1
        else:
            rec['pending'] += 1
    rec['pnl'] = round(rec['pnl'], 2)
    return rec


def compute_record(uid):
    """Feed for the page's Record tab (GET /record): summary buckets
    (today / 7 days / all time, all-time split byLeague), by-day table
    and the raw rows, all from this user's own placements."""
    c = db()
    rows = c.execute("""SELECT payload, created FROM placements
                        WHERE user_id=? ORDER BY created DESC""", (uid,)).fetchall()
    c.close()
    pls = []
    for r in rows:
        try:
            pl = json.loads(r['payload'])
            pl['_created'] = r['created']
            pls.append(pl)
        except Exception:
            continue

    def bucket(items):
        b = {'n': 0, 'w': 0, 'l': 0, 'p': 0, 'pnl': 0.0, 'staked': 0.0, 'open': 0}
        for pl in items:
            b['n'] += 1
            res = pl.get('result')
            pnl = pl.get('pnl')
            if not isinstance(pnl, (int, float)):
                pnl = _pnl_for(res, pl.get('stake', pl.get('amount')), pl.get('price'))
            if res == 'win':
                b['w'] += 1
                b['pnl'] += pnl or 0
            elif res == 'loss':
                b['l'] += 1
                b['pnl'] += pnl or 0
            elif res == 'push':
                b['p'] += 1
            else:
                b['open'] += 1
            if res in ('win', 'loss', 'push'):
                try:
                    b['staked'] += float(pl.get('stake', pl.get('amount')) or 0)
                except (TypeError, ValueError):
                    pass
        graded = b['w'] + b['l'] + b['p']
        b['roi'] = round(b['pnl'] / b['staked'] * 100, 1) if b['staked'] and graded else None
        b['pnl'] = round(b['pnl'], 2)
        b['staked'] = round(b['staked'], 2)
        return b

    def placed_of(items):
        return [p for p in items if p.get('status') == 'placed']

    now = time.time()
    today = time.strftime('%Y-%m-%d', time.gmtime())
    week_ago = now - 7 * 86400

    def created_ts(pl):
        try:
            return time.mktime(time.strptime(pl['_created'], '%Y-%m-%dT%H:%M:%SZ')) - time.timezone
        except Exception:
            return 0

    all_placed = placed_of(pls)
    today_placed = [p for p in all_placed if time.strftime('%Y-%m-%d', time.gmtime(created_ts(p))) == today]
    week_placed = [p for p in all_placed if created_ts(p) >= week_ago]
    by_league = {}
    # dynamic: bucket every league present in this user's placements (hardcoded
    # nba/nfl/fifa silently dropped esoccer leagues -> sums didn't add up)
    for lg in sorted({p.get('league') for p in all_placed if p.get('league')}):
        sub = [p for p in all_placed if p.get('league') == lg]
        by_league[lg] = {'placed': bucket(sub)}
    days = []
    seen = {}
    for p in all_placed:
        d = time.strftime('%Y-%m-%d', time.gmtime(created_ts(p)))
        seen.setdefault(d, []).append(p)
    for d in sorted(seen, reverse=True)[:30]:
        days.append({'day': d, 'placed': bucket(seen[d])})
    rec_rows = []
    for p in pls:
        st = p.get('status')
        if st not in ('placed', 'skipped'):
            continue
        rec_rows.append({
            'key': p.get('key'), 'status': st, 'kind': p.get('kind'),
            'placed': {'pick': p.get('pick'), 'price': p.get('price'),
                       'stake': p.get('stake', p.get('amount')), 'limited': p.get('limited')},
            'book': p.get('book'), 'league': p.get('league'), 'match': p.get('match'),
            'market': p.get('market'), 'start': p.get('start'),
            'result': p.get('result'), 'score': p.get('score'), 'pnl': p.get('pnl'),
            'at': p.get('_created'),
        })
    return {'summary': {'today': {'placed': bucket(today_placed)},
                        'week': {'placed': bucket(week_placed)},
                        'all': {'placed': bucket(all_placed), 'byLeague': by_league}},
            'days': days, 'rows': rec_rows}


# ---------------- admin: Polymarket calendar-locked scan ----------------
# "Free-money" scan: open markets ending within 45 days whose YES ask is >90c —
# the Gaethje class (outcome already effectively determined; the residual is
# compensation for resolution-wording tail risk). Admin-only, cached for 30
# days ("search once a month"); ?refresh=1 forces a re-scan in a background
# thread so no request ever blocks on the 24-page crawl.

PM_TTL = 30 * 86400           # re-scan cadence: once a month
PM_MONTHS_BACK = 0
# Kelly-on-favorites: you buy at the ask; the tail (1-ask) is what the crowd
# prices as "this does NOT resolve YES". The thesis is that the crowd OVER-
# discounts calendar risk, so assumed fair = ask + BELIEF*(1-ask), where BELIEF
# is the share of the tail you think is mispricing. Under that prior, full-Kelly
# fraction = edge/(1-ask) = BELIEF exactly — so the sizing rule is simply
# "quarter-Kelly = BELIEF/4 of bankroll", scaled down by risk class.
PM_BELIEF = (
    ('market-move risk', 0.25),
    ('policy decision', 0.40),
    ('event still to happen', 0.35),
    ('holder-at-date', 0.50),
    ('calendar-locked', 0.70),
)
PM_KELLY_CAP = 700.0          # same $700 absolute cap as every other stake


def _pm_belief(wo):
    for frag, k in PM_BELIEF:
        if frag in (wo or ''):
            return k
    return 0.35


def _pm_kelly_row(r):
    """Attach the sizing fields to a row dict (mutates + returns it)."""
    ask = float(r.get('ask') or 0)
    k = float(r.get('belief') or 0.35)
    r['ev_c'] = round(k * (1 - ask) * 100, 1)        # edge cents per $1 contract
    r['qk_frac'] = round(k / 4, 4)                   # quarter-Kelly fraction
    return r


def _kalshi_scan_rows():
    """Same 'dollar-below-par' filter on Kalshi's public feed (no key):
    YES bid >= 90c, ask < 99.5c, closes within 45d. The naked /markets listing
    is flooded with KXMVE cross-category parlays (bids ~3c) and newest-first
    long-tenor longshots, so sweep by the close-time window and drop KXMVE.
    Strike ladders one market per rung (CPI 2.2c, 2.3c, 2.4c...) — cap 4 rows
    per event so one ladder can't flood the board. Stdlib only."""
    import datetime
    now_ts = int(time.time())
    hi_ts = now_ts + 45 * 86400
    out, scanned = [], 0
    for off in (0, 1000, 2000):
        try:
            req = urllib.request.Request(
                'https://api.elections.kalshi.com/trade-api/v2/markets?status=open'
                '&min_close_ts=%d&max_close_ts=%d&limit=1000&offset=%d' % (now_ts, hi_ts, off),
                headers={'User-Agent': 'board-host-pmscan/1.0'})
            ms = json.loads(urllib.request.urlopen(req, timeout=40).read().decode()).get('markets') or []
        except Exception:
            continue
        scanned += len(ms)
        for m in ms:
            try:
                if (m.get('ticker') or '').startswith('KXMVE'):
                    continue
                bid = float(m.get('yes_bid_dollars') or 0)
                ask = float(m.get('yes_ask_dollars') or 0)
                if not (bid >= 0.90 and 0 < ask < 0.995):
                    continue
                ct = (m.get('close_time') or '').replace('Z', '+00:00')
                if not ct:
                    continue
                days = max(0, (datetime.datetime.fromisoformat(ct) - datetime.datetime.now(datetime.timezone.utc)).days)
            except Exception:
                continue
            q = (m.get('title') or m.get('yes_sub_title') or '')[:160]
            sub = (m.get('yes_sub_title') or '').strip()
            out.append({
                'q': ((q + ' — ' + sub) if sub and sub.lower() not in q.lower() else q)[:160],
                'bid': round(bid, 4), 'ask': round(ask, 4),
                'yld': round((1 - ask) / ask * 100, 2),
                'ann': round((1 - ask) / ask * 100 / days * 365, 1) if days else 0,
                'end': (m.get('close_time') or '')[:10], 'days': days,
                'vol': int(float(m.get('volume_24h_fp') or m.get('volume_fp') or 0)),
                'liq': int(float(m.get('open_interest_fp') or 0)),
                'wo': _pm_watchout(q), 'belief': _pm_belief(_pm_watchout(q)),
                'url': 'https://kalshi.com/markets/' + (m.get('ticker') or ''),
                'venue': 'kalshi', 'evt': m.get('event_ticker') or '',
            })
        if len(out) >= 120:
            break
    out.sort(key=lambda r: -r['yld'])
    seen_ev, pruned = {}, []
    for r in out:
        if seen_ev.get(r['evt'], 0) >= 4:
            continue
        seen_ev[r['evt']] = seen_ev.get(r['evt'], 0) + 1
        pruned.append(r)
    return pruned[:40], scanned


def _novig_scan_rows():
    """Novig has no political/calendar markets (sports-only exchange), so the
    same filter applied to its pregame moneylines: a MONEY market whose book
    shows one outcome bid at 90c+. Book orders are keyed by OUTPUT id (two
    outcomes per money market); the favorite's ask = 1 - best bid on the other
    outcome. Tag = 'event still to happen' class."""
    import time as _t
    base = 'https://api.novig.com/v3/public/catalog'
    UA = {'User-Agent': 'board-host-pmscan/1.0'}

    def _get(url):
        for i in range(3):
            try:
                return json.loads(urllib.request.urlopen(urllib.request.Request(url, headers=UA), timeout=20).read().decode())
            except Exception:
                _t.sleep(2 + i)          # Novig 429s hard — pace, don't hammer
        return {}

    def _levels(d):
        o = (d or {}).get('orders') or {}
        out = {}
        for k, levels in o.items():
            try:
                out[k] = max(float(str(l.get('price') or 0)) for l in (levels or []))
            except Exception:
                out[k] = 0.0
        return out

    out = []
    for lg in ('NBA', 'NFL'):
        evs = (_get(base + '/events?league=%s&status=OPEN_PREGAME&limit=15' % lg) or {}).get('items') or []
        _t.sleep(0.5)
        for ev in evs[:15]:
            evd = ev.get('description') or ''
            sid = int((ev.get('startsTs') or 0) / 1000)
            end = time.strftime('%Y-%m-%d', time.gmtime(sid)) if sid else ''
            mks = (_get(base + '/markets?event=%s&limit=50' % (ev.get('eventId') or '')) or {}).get('items') or []
            _t.sleep(0.45)
            for m in mks:
                if m.get('marketType') != 'MONEY':
                    continue
                lv = _levels(_get(base + '/markets/%s/book?depth=5' % (m.get('marketId') or '')))
                _t.sleep(0.45)
                bids = sorted(lv.values(), reverse=True)
                if len(bids) < 2:
                    continue
                bid = round(max(0.0, min(1.0, bids[0])), 4)
                other = round(max(0.0, min(1.0, bids[1])), 4)
                ask = round(1 - other, 4)
                if not (bid >= 0.90 and 0.02 < ask < 0.995):
                    continue
                out.append({
                    'q': ('%s — favorite %s' % (evd, m.get('description') or 'side'))[:160],
                    'bid': bid, 'ask': ask,
                    'yld': round((1 - ask) / ask * 100, 2), 'ann': 0,
                    'end': end, 'days': 0,
                    'vol': 0, 'liq': 0,
                    'wo': 'event still to happen — live risk', 'belief': 0.35,
                    'url': 'https://novig.com', 'venue': 'novig',
                })
                _t.sleep(0.1)
                if len(out) >= 25:
                    return out, len(out)
    return out, len(out)


_pm = {"at": 0.0, "data": None, "running": False}
_pm_mu = threading.Lock()


def _gamma(path):
    req = urllib.request.Request('https://gamma-api.polymarket.com' + path,
        headers={'User-Agent': 'board-host-pmscan/1.0'})
    with urllib.request.urlopen(req, timeout=30) as r:
        return json.loads(r.read().decode())


def _pm_watchout(q):
    """Crude honesty tag: most 90c+ markets are NOT risk-free. The wording of
    the resolution rules — not the headline — decides these (a 91c 'Maduro is
    leader' market was CORRECT: the government never formally deposed him)."""
    s = ' ' + (q or '').lower() + ' '
    if any(k in s for k in (' price', 'bitcoin', ' btc ', 'eth ', 'solana', 'market cap',
                            'richest', 'largest company', 'best performance', 'ipo')):
        return 'market-move risk — NOT calendar-locked'
    if any(k in s for k in ('fed ', 'rate', 'bank of', 'ecb', 'selic', 'rba', 'interest',
                            'hike', 'cut', 'bps')):
        return 'policy decision still live'
    if any(k in s for k in (' win', ' vs ', 'match', 'election', 'seats', 'vote', 'mvp',
                            'song', 'artist', 'album', 'box office', 'gross', 'awards',
                            'premiere', 'opening', 'meet ', ' summit', 'strike', 'ceasefire',
                            'testify', 'announce')):
        return 'event still to happen — live risk'
    if any(k in s for k in ('champion', 'leader', 'president', 'head of state',
                            'prime minister', ' be the ', 'of the year', 'end of 2026')):
        return 'holder-at-date — read the resolution rules (title vs. de facto)'
    return 'calendar-locked — main tail is strip/vacate/withdraw'


def pm_scan_rows():
    """Crawl gamma (top PM_PAGES*100 markets by lifetime volume, ending within
    45d). Returns (rows, scanned_count). Stdlib only."""
    import concurrent.futures
    import datetime
    today = datetime.datetime.now(datetime.timezone.utc).date()
    hi = today + datetime.timedelta(days=45)
    PM_PAGES = 24

    def page(off):
        try:
            return _gamma('/markets?closed=false&active=true'
                          '&end_date_min=%s&end_date_max=%s&order=volumeNum'
                          '&ascending=false&limit=100&offset=%d' % (today.isoformat(), hi.isoformat(), off))
        except Exception:
            return []                      # one bad page never kills the scan

    rows, scanned = [], 0
    with concurrent.futures.ThreadPoolExecutor(max_workers=8) as ex:
        for ms in ex.map(page, range(0, PM_PAGES * 100, 100)):
            scanned += len(ms)
            for m in ms:
                try:
                    bb = float(m.get('bestBid') or 0)
                    ba = float(m.get('bestAsk') or 0)
                except (TypeError, ValueError):
                    continue
                if not (bb >= 0.90 and 0 < ba < 0.995):
                    continue               # no book / already at par / not a favorite
                try:
                    end = (m.get('endDate') or '')[:10]
                    days = max(0, (datetime.date.fromisoformat(end) - today).days)
                    vol = float(m.get('volumeNum') or 0)
                    liq = float(m.get('liquidityNum') or 0)
                except ValueError:
                    continue
                q = m.get('question') or ''
                evs = m.get('events')
                ev_slug = (evs[0].get('slug') if evs and isinstance(evs, list) and evs and
                           isinstance(evs[0], dict) else None) or m.get('slug') or ''
                wo = _pm_watchout(q)
                rows.append({
                    'q': q[:160], 'bid': round(bb, 4), 'ask': round(ba, 4),
                    'yld': round((1 - ba) / ba * 100, 2),          # net % to the ask
                    'ann': round((1 - ba) / ba * 100 / days * 365, 1) if days else 0,
                    'end': end, 'days': days,
                    'vol': int(vol), 'liq': int(liq),
                    'wo': wo, 'belief': _pm_belief(wo),
                    'url': ('https://polymarket.com/event/' + ev_slug) if ev_slug else '',
                    'venue': 'polymarket',
                })
    rows.sort(key=lambda r: -r['yld'])
    return rows, scanned, today.isoformat()


PM_PAPER_PATH = os.path.join(os.path.dirname(os.path.abspath(DB_PATH)), 'paper_pm.json')
PAPER_PMBANK = 1000.0            # paper bankroll for quarter-Kelly sizing


def _pm_tier(wo):
    w = (wo or '').lower()
    if 'live risk' in w or 'still live' in w or 'not calendar' in w or 'market-move' in w:
        return 'market-move'
    if 'policy' in w:
        return 'policy'
    if 'holder-at-date' in w:
        return 'holder-at-date'
    if 'calendar' in w:
        return 'calendar-locked'
    return 'other'


def _pm_paper_load():
    try:
        with open(PM_PAPER_PATH, encoding='utf-8') as fh:
            return json.load(fh)
    except Exception:
        return {}


def _pm_paper_save(d):
    try:
        with open(PM_PAPER_PATH, 'w', encoding='utf-8') as fh:
            json.dump(d, fh)
    except Exception as e:
        print('pm_paper save failed:', e)


def pm_paper_record(venues):
    """Record every scanned row once at entry. Key = venue + market url/q."""
    d = _pm_paper_load()
    recs = d.setdefault('records', {})
    added = 0
    for venue, rows in (venues or {}).items():
        for r in (rows or []):
            url = str(r.get('url') or '')
            key = venue + '|' + hashlib.sha1((url + '|' + str(r.get('q') or '')).encode()).hexdigest()[:12]
            if key in recs:
                recs[key]['last_seen'] = time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime())
                continue
            added += 1
            recs[key] = {
                'key': key, 'venue': venue, 'q': str(r.get('q') or '')[:120],
                'url': url, 'ticker': str(r.get('ticker') or ''),
                'belief': float(r.get('belief') or 0),
                'tier': _pm_tier(r.get('wo')),
                'wo': str(r.get('wo') or '')[:80],
                'ask': float(r.get('ask') or 0),
                'qk_frac': float(r.get('qk_frac') or 0),
                'stake': round(float(r.get('qk_frac') or 0) * PAPER_PMBANK, 2),
                'end': str(r.get('end') or ''),
                'status': 'open', 'result': None, 'pnl': None, 'settled_at': None,
                'first_seen': time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime()),
                'last_seen': time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime()),
            }
    d['updated'] = time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime())
    _pm_paper_save(d)
    return added


def _pm_resolve_kalshi(ticker):
    """Kalshi public market endpoint -> 'yes'/'no' settlement (or None if not yet)."""
    try:
        req = urllib.request.Request(
            'https://api.elections.kalshi.com/trade-api/v2/markets/' + urllib.parse.quote(ticker),
            headers={'User-Agent': 'board-pmpaper/1.0'})
        m = json.loads(urllib.request.urlopen(req, timeout=20).read().decode())
        m = m.get('market') or m          # single-market endpoint nests under 'market'
    except Exception:
        return None
    status = (m.get('status') or '').lower()
    result = (m.get('result') or '').lower()
    if status == 'finalized' or (m.get('settled_time') or result):
        return 'win' if result == 'yes' else 'loss' if result == 'no' else None
    return None


def _pm_resolve_polymarket(url):
    """Polymarket gamma API by market slug. Returns 'win'/'loss'/'pending'."""
    slug = url.rstrip('/').split('/')[-1]
    if not slug:
        return None
    try:
        req = urllib.request.Request(
            'https://gamma-api.polymarket.com/markets?slug=' + urllib.parse.quote(slug),
            headers={'User-Agent': 'board-pmpaper/1.0'})
        ms = json.loads(urllib.request.urlopen(req, timeout=20).read())
    except Exception:
        return None
    m = (ms or [None])[0]
    if not m or not m.get('closed'):
        return None
    try:
        prices = json.loads(m.get('outcomePrices') or '[]')
        # order matches outcomes ("Yes"/"No")
        yes_px = float(prices[0]) if prices else None
    except Exception:
        return None
    if yes_px is None:
        return None
    return 'win' if yes_px >= 0.999 else 'loss' if yes_px <= 0.001 else None


def pm_paper_settle(limit=10):
    """Resolve 'open' paper rows whose end date has passed (plus 48h for the
    venue to finalize). Novig has no public resolution API -> stays manual."""
    d = _pm_paper_load()
    recs = d.get('records', {})
    now = time.time()
    done = 0
    for key, r in recs.items():
        if r.get('status') != 'open' or done >= limit:
            continue
        try:
            end_ts = time.mktime(time.strptime(r['end'][:10], '%Y-%m-%d')) + 48 * 3600 \
                if r.get('end') else 0
        except ValueError:
            end_ts = 0
        if not end_ts or now < end_ts:
            continue
        venue, res = r.get('venue'), None
        if venue == 'kalshi' and r.get('ticker'):
            res = _pm_resolve_kalshi(r['ticker'])
        elif venue == 'polymarket' and r.get('url'):
            res = _pm_resolve_polymarket(r['url'])
        else:
            r['result'] = 'manual'; r['status'] = 'manual-settle'
            done += 1
            continue
        if res in ('win', 'loss'):
            ask = float(r.get('ask') or 0.99)
            stake = float(r.get('stake') or 0)
            r['status'] = 'settled'
            r['result'] = res
            r['pnl'] = round(stake * ((1 / ask) - 1), 2) if res == 'win' else -stake
            r['settled_at'] = time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime())
            done += 1
    _pm_paper_save(d)
    return done


def pm_paper_summary():
    d = _pm_paper_load()
    recs = d.get('records', {})
    tiers = {}
    open_n = settled_n = wins = 0
    pnl = 0.0
    for r in recs.values():
        st = r.get('status')
        tier = r.get('tier') or 'other'
        t = tiers.setdefault(tier, {'open': 0, 'settled': 0, 'wins': 0, 'pnl': 0.0})
        if st == 'open':
            open_n += 1; t['open'] += 1
        else:
            settled_n += 1; t['settled'] += 1
            res = r.get('result')
            if res == 'win':
                wins += 1; t['wins'] += 1
            pnl += float(r.get('pnl') or 0); t['pnl'] += float(r.get('pnl') or 0)
    return {'open': open_n, 'settled': settled_n, 'wins': wins, 'pnl': round(pnl, 2),
            'tiers': tiers, 'bank': PAPER_PMBANK}




def pm_scan_serve(kick=False):
    """Return the cached scan; if it's empty or older than PM_TTL (or kick=True),
    start a fresh scan in a daemon thread and return whatever we have now."""
    now = time.time()
    with _pm_mu:
        fresh = _pm['data'] is not None and now - _pm['at'] < PM_TTL and not kick
        if not fresh and not _pm['running']:
            _pm['running'] = True

            def _run():
                try:
                    rows, scanned, day = pm_scan_rows()
                    rows = [_pm_kelly_row(r) for r in rows]
                    venues = {'polymarket': rows}
                    try:
                        ks, _n1 = _kalshi_scan_rows()
                        venues['kalshi'] = [_pm_kelly_row(r) for r in ks]
                    except Exception as e:
                        print('kalshi_scan failed:', e)
                        venues['kalshi'] = []
                    try:
                        nv, _n2 = _novig_scan_rows()
                        venues['novig'] = [_pm_kelly_row(r) for r in nv]
                    except Exception as e:
                        print('novig_scan failed:', e)
                        venues['novig'] = []
                    _pm['data'] = {'ok': True, 'scanned': scanned, 'as_of': day,
                                   'at': time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime()),
                                   'rows': rows, 'venues': venues}
                    _pm['at'] = time.time()
                    try:
                        pm_paper_record(venues)
                        pm_paper_settle()
                        _pm['paper'] = pm_paper_summary()
                    except Exception as pe:
                        print('pm_paper failed:', pe)
                    print('pm_scan: %d pm rows, %d kalshi, %d novig from %d markets'
                          % (len(rows), len(venues['kalshi']), len(venues['novig']), scanned))
                except Exception as e:
                    print('pm_scan failed:', e)
                    if _pm['data'] is None:
                        _pm['data'] = {'ok': False, 'error': str(e), 'rows': []}
                finally:
                    with _pm_mu:
                        _pm['running'] = False

            threading.Thread(target=_run, daemon=True).start()
        d = _pm['data']
        if d is None:
            return {'ok': True, 'status': 'scanning', 'as_of': None, 'scanned': 0, 'rows': [],
                    'venues': {'polymarket': [], 'kalshi': [], 'novig': []}}
        out = dict(d)
        try:
            out['paper'] = pm_paper_summary()
        except Exception:
            pass
        out['cached_age_h'] = round((now - _pm['at']) / 3600, 1) if _pm['at'] else None
        if _pm['running']:
            out['status'] = 'scanning'
        return out


# ---------------- http ----------------

LOGIN_PAGE = """<!DOCTYPE html><html><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1"><title>Picks board</title>
<style>body{font-family:system-ui;background:#f3f1ea;color:#16201a;display:flex;min-height:100vh;
align-items:center;justify-content:center;margin:0}
form{background:#fff;padding:28px;border-radius:12px;box-shadow:0 2px 8px rgba(0,0,0,.1);width:280px}
h1{font-size:18px;margin:0 0 14px}input{width:100%;padding:9px;margin:5px 0 12px;border:1px solid #ccc;
border-radius:7px;box-sizing:border-box}button{width:100%;padding:10px;border:0;border-radius:8px;
background:#16201a;color:#fff;font-weight:700;cursor:pointer}
.err{color:#b42318;font-size:13px;margin-bottom:10px}</style></head><body>
<form method="post" action="/login">
<h1>Picks board</h1>
__ERR__
<input name="u" placeholder="username" autocomplete="username" required>
<input name="p" type="password" placeholder="password" autocomplete="current-password" required>
<button>Sign in</button></form></body></html>"""


class H(BaseHTTPRequestHandler):
    def _send(self, code, body, ctype='text/html; charset=utf-8', cookies=()):
        self.send_response(code)
        for c in cookies:
            self.send_header('Set-Cookie', c)
        self.send_header('Content-Type', ctype)
        self.send_header('Cache-Control', 'no-store')
        self.send_header('Content-Length', str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _redirect(self, to, cookies=()):
        self.send_response(303)
        for c in cookies:
            self.send_header('Set-Cookie', c)
        self.send_header('Location', to)
        self.send_header('Content-Length', '0')
        self.end_headers()

    # --- pages ---
    def do_GET(self):
        user = user_from_request(self)
        path = self.path.split('?')[0]
        if path == '/login':
            err_html = ('<div class="err">%s</div>' % self._err) if hasattr(self, '_err') else ''
            self._send(200, LOGIN_PAGE.replace('__ERR__', err_html).encode())
            return
        if path == '/logout':
            destroy_session(self)
            self._redirect('/login', cookies=['pbsession=; Max-Age=0; Path=/; HttpOnly; SameSite=Lax'])
            return
        if not user:
            if path == '/health':
                # public liveness probe: what the board's card feed is serving
                card = fetch_card()
                bets = card.get('bets') or []
                tots = [b for b in bets if 'total' in str(b.get('market') or '').lower()
                        and str(b.get('league') or '').lower() in ('nba', '2k')]
                self._send(200, json.dumps({
                    'card_at': card.get('at') or card.get('checkedAt'),
                    'live': card.get('live'), 'why': card.get('why'),
                    'bets': len(bets), 'nba_totals': len(tots),
                    'fd_slips': sum(1 for b in bets if 'marketId=' in str(b.get('web') or '')),
                    'sample_totals': [((b.get('side') or '') + '|' + str(b.get('book'))) for b in tots[:8]],
                }).encode(), 'application/json')
                return
            self._redirect('/login')
            return
        if path == '/' or path == '/index.html':
            try:
                body = open(INDEX, encoding='utf-8').read().encode()
            except Exception:
                body = b'<h1>board index.html missing</h1>'
            self._send(200, body)
            return
        if path == '/record':
            self._send(200, json.dumps({'ok': True, **compute_record(user['id'])}).encode(),
                       'application/json')
            return
        if path == '/data':
            card = fetch_card()
            c = db()
            rows = c.execute("SELECT pkey, payload FROM placements WHERE user_id=?", (user['id'],)).fetchall()
            st = c.execute("SELECT payload FROM settings WHERE user_id=?", (user['id'],)).fetchone()
            c.close()
            mine = {}
            for r in rows:
                try:
                    mine[r['pkey']] = json.loads(r['payload'])
                except Exception:
                    pass
            card = dict(card)
            card['mine'] = mine
            card['settings'] = json.loads(st['payload']) if st else {}
            card['myrecord'] = user_record(user['id'])
            card['role'] = user['role']
            self._send(200, json.dumps(card).encode(), 'application/json')
            return
        if path == '/admin' and user['role'] == 'admin':
            c = db()
            users = [{'username': r['username'], 'role': r['role'], 'created': r['created']}
                     for r in c.execute("SELECT * FROM users").fetchall()]
            c.close()
            self._send(200, (json.dumps(users, indent=1)).encode(), 'application/json')
            return
        if path == '/admin/pm_scan' and user['role'] in ('admin', 'developer'):
            qs = parse_qs(self.path.split('?', 1)[1]) if '?' in self.path else {}
            data = pm_scan_serve(kick=bool(int((qs.get('refresh') or ['0'])[0])))
            self._send(200, json.dumps(data).encode(), 'application/json')
            return
        self._send(404, b'not found')

    # --- posts ---
    def do_POST(self):
        user = user_from_request(self)
        path = self.path.split('?')[0]
        if path == '/login':
            n = int(self.headers.get('Content-Length') or 0)
            q = parse_qs(self.rfile.read(n).decode() if n else '')
            row, err = check_login((q.get('u') or [''])[0], (q.get('p') or [''])[0])
            if err:
                self._send(200, LOGIN_PAGE.replace('__ERR__', '<div class="err">%s</div>' % err).encode())
                return
            tok = make_session(row['id'])
            self._redirect('/', cookies=['pbsession=%s; Path=/; HttpOnly; SameSite=Lax; Max-Age=%d'
                                         % (tok, SESSION_TTL)])
            return
        if not user:
            self._send(403, b'login required')
            return
        n = int(self.headers.get('Content-Length') or 0)
        try:
            body = json.loads(self.rfile.read(n).decode() if n else '{}')
        except Exception:
            body = {}
        if path == '/act':                       # place / skip / undo / bankroll — own rows only
            c = db()
            act, key = body.get('action') or body.get('act'), body.get('key')
            amt = None
            if act in ('place', 'skip') and key:
                # a place with no/zero amount can never settle to a real P&L
                # (one such row existed: stake=None forever) — reject it.
                if act == 'place':
                    try:
                        amt = float(body.get('amount') or 0)
                    except (TypeError, ValueError):
                        amt = 0
                    if not (amt > 0):
                        c.close()
                        self._send(400, b'{"ok":false,"error":"stake required"}',
                                   'application/json')
                        return
                # Enrich with the card row so Placed/Record render pick, book,
                # market, match, tip time — the page's placedItem() needs them.
                b = _card_bet(key) or {}
                stake = amt if act == 'place' else body.get('amount')   # numeric — strings broke _pnl_for
                try:
                    px = float(body.get('price') or b.get('price'))
                except (TypeError, ValueError):
                    px = body.get('price') or b.get('price')
                payload = json.dumps({'status': 'placed' if act == 'place' else 'skipped',
                                      'key': key,
                                      'pick': body.get('side') or b.get('side'),
                                      'stake': stake if act == 'place' else body.get('amount'),
                                      'price': px,
                                      'limited': bool(body.get('limited')),
                                      'kind': b.get('kind'), 'book': b.get('book'),
                                      'league': b.get('league'), 'match': b.get('match'),
                                      'market': b.get('market'), 'start': b.get('start'),
                                      **{k: body.get(k) for k in ('match', 'league', 'start') if body.get(k)}})
                c.execute("INSERT INTO placements(user_id, pkey, payload, created) VALUES(?,?,?,?) "
                          "ON CONFLICT(user_id, pkey) DO UPDATE SET payload=excluded.payload",
                          (user['id'], key, payload, time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime())))
            elif act == 'undo' and key:
                c.execute("DELETE FROM placements WHERE user_id=? AND pkey=?", (user['id'], key))
            elif act == 'settings':
                c.execute("INSERT INTO settings(user_id, payload) VALUES(?,?) "
                          "ON CONFLICT(user_id) DO UPDATE SET payload=excluded.payload",
                          (user['id'], json.dumps(body.get('settings') or {})))
            elif act == 'set_password' and body.get('current') and body.get('new'):
                row = c.execute("SELECT * FROM users WHERE id=?", (user['id'],)).fetchone()
                ok = row and hmac.compare_digest(row['pwhash'], hash_pw(body['current'], row['salt']))
                if not ok or len(body['new']) < 8:
                    c.close()
                    self._send(400, b'{"ok":false,"error":"bad current password or new password too short"}',
                               'application/json')
                    return
                salt = secrets.token_hex(16)
                c.execute("UPDATE users SET pwhash=?, salt=? WHERE id=?",
                          (hash_pw(body['new'], salt), salt, user['id']))
            elif act == 'admin_create_user' and user['role'] == 'admin':
                try:
                    create_user(c, body.get('username'), body.get('password'), 'user')
                except Exception:
                    c.close()
                    self._send(400, b'user exists / bad input')
                    return
            c.commit()
            c.close()
            mark_dirty()
            self._send(200, b'{"ok":true}', 'application/json')
            return
        self._send(404, b'not found')

    def log_message(self, *a):
        pass


if __name__ == '__main__':
    init_db()
    backup_restore()          # free tier: /var/data starts empty on every boot
    ensure_env_users()        # AFTER restore: env users would be wiped by it
    _repair_pnl()             # after restore: fix graded rows whose pnl came from the feed's ledger
    threading.Thread(target=_settle_loop, daemon=True).start()
    if GH_TOKEN:
        threading.Thread(target=_backup_loop, daemon=True).start()
    print('board host on', PORT, '| card:', CARD_SOURCE or 'NOT SET',
          '| settle:', SETTLE_SOURCE or 'NOT SET',
          '| db backup:', 'on' if GH_TOKEN else 'OFF (set GH_BACKUP_TOKEN)')
    ThreadingHTTPServer(('0.0.0.0', PORT), H).serve_forever()
