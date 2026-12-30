#!/usr/bin/env python3
"""
santa_catch.py — Santa Catch auto-farmer, Render-ready.
"""
import argparse
import datetime as dt
import json
import logging
import os
import random
import re
import signal
import sys
import threading
import time
import urllib.error
import urllib.request
import uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from logging.handlers import RotatingFileHandler
from pathlib import Path

API = "https://api.famepilot.com/loyalty/public/"
API_HOST = "rewards.naturalicecreams.in"

UA_POOL = [
    "Mozilla/5.0 (Linux; Android 15; SM-S938B) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/148.0.0.0 Mobile Safari/537.36",
    "Mozilla/5.0 (Linux; Android 15; SM-S928B) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/147.0.0.0 Mobile Safari/537.36",
    "Mozilla/5.0 (Linux; Android 14; SM-S918B) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/146.0.0.0 Mobile Safari/537.36",
    "Mozilla/5.0 (Linux; Android 14; Pixel 8) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/148.0.0.0 Mobile Safari/537.36",
    "Mozilla/5.0 (Linux; Android 15; OnePlus 12) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/147.0.0.0 Mobile Safari/537.36",
]

BASE_DIR = Path(__file__).resolve().parent
DB_PATH = BASE_DIR / "santa_catch_db.json"
PROXY_PATH = BASE_DIR / "proxies.txt"
LOG_PATH = BASE_DIR / "santa_catch.log"

PHONE_RE = re.compile(r"^[6-9]\d{9}$")
OTP_RE = re.compile(r"^\d{4}$")

MIN_SCORE = 100
MAX_SCORE = 5000
DEFAULT_CEILING = 400
MAX_PLAYS_PER_HOUR = 12
MAX_PLAYS_PER_DAY = 260
# night sleep disabled (0 <= hour < 0 always false)
NIGHT_START_IST = 0
NIGHT_END_IST = 0
CONSECUTIVE_FAIL_PAUSE = 8
PAUSE_DURATION_SEC = 1800
OTP_MIN_INTERVAL_SEC = 60
SCORE_HISTORY_LEN = 80
HTTP_TIMEOUT = 25

SCORE_REJECT_CODES = {"invalid_score", "score_out_of_range", "invalid_stats", "score_too_high", "score_implausible"}

UPSTASH_URL = os.environ.get("UPSTASH_REDIS_REST_URL", "").strip().rstrip("/")
UPSTASH_TOKEN = os.environ.get("UPSTASH_REDIS_REST_TOKEN", "").strip()
DB_REDIS_KEY = "santa_catch:db"

log = logging.getLogger("santa")
_DB_LOCK = threading.RLock()
_STOP = threading.Event()
_ACCT_MUTEX = {}


def setup_logging(verbose=False):
    log.setLevel(logging.DEBUG if verbose else logging.INFO)
    fmt = logging.Formatter("%(asctime)s %(levelname)s %(message)s", "%H:%M:%S")
    fh = RotatingFileHandler(LOG_PATH, maxBytes=2_000_000, backupCount=3, encoding="utf-8")
    fh.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(message)s"))
    log.addHandler(fh)
    sh = logging.StreamHandler(sys.stdout)
    sh.setFormatter(fmt)
    log.addHandler(sh)


def now_utc():
    return dt.datetime.now(dt.timezone.utc)


def now_ist():
    return dt.datetime.now(dt.timezone(dt.timedelta(hours=5, minutes=30)))


def now_iso():
    return now_utc().isoformat()


def fmt_hms(secs):
    h, rem = divmod(max(0, int(secs)), 3600)
    m, s = divmod(rem, 60)
    return f"{h:02d}:{m:02d}:{s:02d}"


def in_night_window():
    return NIGHT_START_IST <= now_ist().hour < NIGHT_END_IST


def seconds_until_morning():
    n = now_ist()
    target = n.replace(hour=max(1, NIGHT_END_IST), minute=random.randint(0, 25),
                       second=random.randint(0, 59), microsecond=0)
    if target <= n:
        target += dt.timedelta(days=1)
    return (target - n).total_seconds()


def get_acct_lock(phone):
    with _DB_LOCK:
        if phone not in _ACCT_MUTEX:
            _ACCT_MUTEX[phone] = threading.Lock()
        return _ACCT_MUTEX[phone]


def _redis_post(cmd_list):
    if not (UPSTASH_URL and UPSTASH_TOKEN):
        return None
    req = urllib.request.Request(
        UPSTASH_URL + "/",
        data=json.dumps(cmd_list).encode(),
        headers={"Authorization": f"Bearer {UPSTASH_TOKEN}",
                 "Content-Type": "application/json"},
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=15) as r:
            return json.loads(r.read()).get("result")
    except Exception as e:
        log.warning("upstash %s failed: %s", cmd_list[0], e)
        return None


def _default_db():
    return {"bot_token": "", "owner_chat_id": 0, "accounts": {}, "proxy_health": {}}


def _merge_defaults(data):
    for k, v in _default_db().items():
        data.setdefault(k, v)
    return data


def load_db():
    with _DB_LOCK:
        if DB_PATH.exists():
            try:
                return _merge_defaults(json.loads(DB_PATH.read_text(encoding="utf-8")))
            except Exception:
                log.exception("local db load failed")
        if UPSTASH_URL and UPSTASH_TOKEN:
            raw = _redis_post(["GET", DB_REDIS_KEY])
            if raw:
                try:
                    log.info("db loaded from upstash")
                    return _merge_defaults(json.loads(raw))
                except Exception:
                    log.exception("upstash db parse failed")
        return _default_db()


def save_db(db):
    payload = json.dumps(db, indent=2, ensure_ascii=False)
    with _DB_LOCK:
        tmp = DB_PATH.with_suffix(".json.tmp")
        tmp.write_text(payload, encoding="utf-8")
        os.replace(tmp, DB_PATH)
        if UPSTASH_URL and UPSTASH_TOKEN:
            _redis_post(["SET", DB_REDIS_KEY, payload])


def update_account(db, phone, mutator):
    with _DB_LOCK:
        acct = db["accounts"].get(phone)
        if acct is None:
            acct = {"phone": phone}
            db["accounts"][phone] = acct
        mutator(acct)
        save_db(db)
        return acct


def day_key():
    return now_ist().strftime("%Y-%m-%d")


def hour_key():
    return now_ist().strftime("%Y-%m-%d-%H")


def load_proxies():
    if not PROXY_PATH.exists():
        return []
    out = []
    for line in PROXY_PATH.read_text(encoding="utf-8", errors="replace").splitlines():
        line = line.strip()
        if not line:
            continue
        px = line.split("|")[0].strip()
        if px.startswith("http"):
            out.append(px)
    return out


def pick_proxy_for_account(db, phone):
    pool = load_proxies()
    if not pool:
        return ""
    acct = db["accounts"].get(phone) or {}
    bound = acct.get("proxy", "")
    if bound and bound in pool:
        return bound
    health = db.get("proxy_health") or {}
    pool.sort(key=lambda p: health.get(p, 0))
    chosen = pool[0]
    update_account(db, phone, lambda a: a.update({"proxy": chosen}))
    return chosen


def mark_proxy_fail(db, proxy):
    if not proxy:
        return
    with _DB_LOCK:
        h = db.setdefault("proxy_health", {})
        h[proxy] = h.get(proxy, 0) + 1
        save_db(db)


def mark_proxy_ok(db, proxy):
    if not proxy:
        return
    with _DB_LOCK:
        h = db.setdefault("proxy_health", {})
        if proxy in h and h[proxy] > 0:
            h[proxy] = max(0, h[proxy] - 1)
            save_db(db)


class ApiClient:
    def __init__(self, device_id, ua, token="", proxy="", db=None):
        self.device_id = device_id
        self.ua = ua
        self.token = token
        self.proxy = proxy
        self.db = db

    def _headers(self):
        h = {
            "X-Device-Id": self.device_id,
            "X-Loyalty-Domain": API_HOST,
            "Content-Type": "application/json",
            "User-Agent": self.ua,
            "Origin": f"https://{API_HOST}",
            "Referer": f"https://{API_HOST}/",
            "Accept": "application/json, text/plain, */*",
            "Accept-Language": "en-IN,en;q=0.9",
        }
        if self.token:
            h["Authorization"] = f"Bearer {self.token}"
        return h

    def _opener(self):
        if self.proxy:
            return urllib.request.build_opener(
                urllib.request.ProxyHandler({"http": self.proxy, "https": self.proxy})
            )
        return urllib.request.build_opener()

    def call(self, path, method="GET", body=None, retries=2):
        data = json.dumps(body).encode() if body is not None else None
        last = None
        for attempt in range(retries + 1):
            opener = self._opener()
            req = urllib.request.Request(
                API + path, data=data, headers=self._headers(), method=method
            )
            try:
                with opener.open(req, timeout=HTTP_TIMEOUT) as r:
                    if self.proxy and self.db is not None:
                        mark_proxy_ok(self.db, self.proxy)
                    return json.loads(r.read())
            except urllib.error.HTTPError as e:
                raw = e.read().decode(errors="replace")
                try:
                    j = json.loads(raw)
                except Exception:
                    j = {"success": False, "code": f"http_{e.code}", "message": raw[:200]}
                if 400 <= e.code < 500 and e.code != 429:
                    return j
                last = j
            except Exception as e:
                last = {"success": False, "code": "network", "message": repr(e)}
                if self.proxy and self.db is not None:
                    mark_proxy_fail(self.db, self.proxy)
            if attempt < retries:
                time.sleep(min(30, (2 ** attempt)) + random.uniform(0, 1.5))
        return last or {"success": False, "code": "unknown", "message": "max retries"}


class _HealthHandler(BaseHTTPRequestHandler):
    def do_GET(self):
        try:
            if self.path in ("/", "/health", "/healthz", "/ping"):
                body = b'{"ok":true,"service":"santa_catch"}'
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
            else:
                self.send_response(404)
                self.end_headers()
        except Exception:
            pass

    def do_HEAD(self):
        self.do_GET()

    def log_message(self, fmt, *args):
        pass


def start_health_server(port):
    srv = ThreadingHTTPServer(("0.0.0.0", port), _HealthHandler)
    t = threading.Thread(target=srv.serve_forever, daemon=True, name="health")
    t.start()
    return srv


def compute_wait_seconds(sc):
    now = now_utc()
    hl = sc.get("hourly_limit") or {}
    if hl.get("enabled"):
        left = hl.get("plays_left")
        ra = int(hl.get("retry_after_seconds") or 0)
        if left is not None and int(left) <= 0:
            if ra > 0:
                return ra + 3 + random.uniform(1, 5), f"hourly_limit ({hl.get('plays_this_hour')}/{hl.get('max')})"
            resets_at = hl.get("resets_at")
            if resets_at:
                try:
                    d = dt.datetime.fromisoformat(resets_at.replace("Z", "+00:00"))
                    diff = int((d - now).total_seconds())
                    if diff > 0:
                        return diff + 3 + random.uniform(1, 5), f"hourly resets at {resets_at}"
                except Exception:
                    pass
            return 300 + random.uniform(5, 30), "hourly_limit"
    pg = sc.get("play_gap") or {}
    if pg.get("enabled"):
        ra = int(pg.get("retry_after_seconds") or 0)
        if ra > 0:
            return ra + 2 + random.uniform(0.5, 3), f"play_gap ({pg.get('minutes')}m)"
    return 0, ""


def client_side_play_cap(acct):
    hkey = hour_key()
    dkey = day_key()
    plays_h = acct.get("plays_this_hour") or 0
    plays_d = acct.get("plays_today") or 0
    if acct.get("hour_key") != hkey:
        plays_h = 0
    if acct.get("day_key") != dkey:
        plays_d = 0
    if plays_h >= MAX_PLAYS_PER_HOUR:
        return 3600, f"client hourly cap {plays_h}/{MAX_PLAYS_PER_HOUR}"
    if plays_d >= MAX_PLAYS_PER_DAY:
        n = now_ist()
        tomorrow = (n + dt.timedelta(days=1)).replace(hour=0, minute=random.randint(0, 30), second=0)
        return max(60, (tomorrow - n).total_seconds()), f"client daily cap {plays_d}/{MAX_PLAYS_PER_DAY}"
    return 0, ""


def learn_pattern(acct):
    hist = [h for h in (acct.get("score_history") or []) if h.get("accepted")]
    if not hist:
        return {"k": 1.0, "sample_count": 0, "targets": []}
    ratios = []
    for h in hist[-20:]:
        if "scoops" not in h:
            continue
        base = h["scoops"] + 2 * h.get("golds", 0) + 10 * h.get("serves", 0) - 1.5 * h.get("coal_hits", 0)
        if base > 0:
            ratios.append(h["score"] / base)
    k = sorted(ratios)[len(ratios) // 2] if ratios else 1.0
    k = max(0.3, min(3.0, k))
    return {
        "k": k,
        "sample_count": len(ratios),
        "targets": [(h["scoops"], h.get("golds", 0), h.get("serves", 0),
                     h.get("coal_hits", 0), h["score"]) for h in hist[-20:] if "scoops" in h],
    }


def _calc_score(scoops, golds, serves, coal):
    return round(scoops + 2.0 * golds + 10.0 * serves - 1.5 * coal, 2)


def make_consistent_stats(rng, ceiling, learned):
    k = learned.get("k", 1.0) or 1.0
    if k <= 0.1:
        k = 1.0
    ceiling = max(float(MIN_SCORE) + 20.0, min(float(MAX_SCORE), float(ceiling)))
    target_lo = ceiling * 0.88
    target_hi = ceiling * 0.98
    target = rng.uniform(target_lo, target_hi)

    est_total = max(30, int(target / (3.5 * k)))

    for _ in range(250):
        total = est_total + rng.randint(-25, 25)
        if total < 20:
            total = 20
        serves = max(1, int(total * rng.uniform(0.15, 0.35)))
        non = total - serves
        golds = int(non * rng.uniform(0.15, 0.30))
        scoops = non - golds
        if scoops < 5:
            continue
        misses = rng.randint(2, 10)
        coal = rng.randint(0, min(3, misses))
        base = _calc_score(scoops, golds, serves, coal)
        derived = round(k * base, 2)
        if target_lo <= derived <= target_hi:
            avg = max(1, total // (misses + 1))
            top_lo = max(1, avg)
            top_hi = max(top_lo + 1, avg * 3)
            top_hi = min(total - misses, top_hi) if total > misses else top_lo
            if top_hi < top_lo:
                top_hi = top_lo
            top_streak = rng.randint(top_lo, top_hi)
            return {
                "score": derived,
                "scoops": scoops,
                "golds": golds,
                "coal_hits": coal,
                "serves": serves,
                "top_streak": top_streak,
                "misses": misses,
            }

    serves = max(1, int(round(target / (10.0 * k))))
    non = max(20, serves)
    golds = int(non * 0.20)
    scoops = non - golds
    misses = 3
    coal = 1
    base = _calc_score(scoops, golds, serves, coal)
    total = serves + scoops + golds
    top_streak = max(1, total // (misses + 1))
    return {
        "score": round(k * base, 2),
        "scoops": scoops,
        "golds": golds,
        "coal_hits": coal,
        "serves": serves,
        "top_streak": top_streak,
        "misses": misses,
    }


LB_PATHS = ["leaderboard/", "leaderboard", "winners/", "winners",
            "games/santa-catch/leaderboard/", "games/santa-catch/winners/",
            "santa-catch/leaderboard/"]


def probe_leaderboard(client):
    for path in LB_PATHS:
        try:
            r = client.call(path, method="GET", retries=0)
            if r.get("success") and r.get("data"):
                log.info("leaderboard endpoint found at '%s'", path)
                return path, r["data"]
        except Exception:
            pass
    return None, None
    

def run_account_loop(phone, db, stop_ev, on_status=None):
    rng = random.Random()

    def _status(msg):
        if on_status:
            on_status(phone, msg)
        log.info("[%s] %s", phone, msg)

    home_backoff = 10
    start_backoff = 10
    consecutive_fails = 0
    consecutive_score_rejects = 0
    learned = {"k": 1.0, "sample_count": 0, "targets": []}

    acct_init = db["accounts"].get(phone) or {}
    if float(acct_init.get("score_ceiling", DEFAULT_CEILING)) < DEFAULT_CEILING:
        update_account(db, phone, lambda a: a.update({"score_ceiling": float(DEFAULT_CEILING)}))

    while not stop_ev.is_set() and not _STOP.is_set():
        acct = db["accounts"].get(phone)
        if not acct or not acct.get("token") or acct.get("needs_relogin"):
            _status("stopped (needs relogin)")
            break
        if not acct.get("enabled", True):
            _status("🔴 stopped")
            break

        learned = learn_pattern(acct)

        if in_night_window():
            sleep_s = seconds_until_morning()
            _status(f"night sleep {fmt_hms(sleep_s)}")
            if stop_ev.wait(sleep_s):
                break
            continue

        wait_cap, cap_reason = client_side_play_cap(acct)
        if wait_cap > 0:
            _status(f"cap: {cap_reason}")
            if stop_ev.wait(wait_cap):
                break
            continue

        proxy = pick_proxy_for_account(db, phone)
        ua = acct.get("ua") or rng.choice(UA_POOL)
        if not acct.get("ua"):
            update_account(db, phone, lambda a: a.update({"ua": ua}))

        client = ApiClient(acct["device_id"], ua, token=acct["token"], proxy=proxy, db=db)

        _status("home…")
        home = client.call("home/")
        if not home.get("success"):
            code = home.get("code")
            if code == "token_invalid":
                _status("token_invalid — relogin needed")
                update_account(db, phone, lambda a: a.update({"token": "", "needs_relogin": True, "enabled": False}))
                break
            consecutive_fails += 1
            if consecutive_fails >= CONSECUTIVE_FAIL_PAUSE:
                _status(f"home failed {consecutive_fails}x ({code}) — pausing {PAUSE_DURATION_SEC//60}m")
                update_account(db, phone, lambda a: a.update({"last_error": code}))
                if stop_ev.wait(PAUSE_DURATION_SEC):
                    break
                consecutive_fails = 0
                continue
            _status(f"home err ({code}), retry {home_backoff}s")
            if stop_ev.wait(home_backoff + random.uniform(0, 3)):
                break
            home_backoff = min(300, home_backoff * 2)
            continue
        home_backoff = 10
        consecutive_fails = 0

        d = home["data"]
        sc = d.get("santa_catch") or {}
        hl = sc.get("hourly_limit") or {}
        bal = float(d["points"]["balance"] or 0)
        rs = float(d["points"]["value_rupees"] or 0)
        hkey_now = hour_key()
        dkey_now = day_key()

        def _upd_home(a):
            a["balance"] = bal
            a["rs"] = rs
            a["hourly"] = (
                f"{hl.get('plays_this_hour', 0)}/{hl.get('max', 10)} "
                f"(left {hl.get('plays_left', '-')})"
            )
            a["last_seen"] = now_iso()
            if a.get("hour_key") != hkey_now:
                a["hour_key"] = hkey_now
                a["plays_this_hour"] = 0
            if a.get("day_key") != dkey_now:
                a["day_key"] = dkey_now
                a["plays_today"] = 0
        update_account(db, phone, _upd_home)

        wait_sec, reason = compute_wait_seconds(sc)
        if wait_sec > 0:
            _status(f"cooldown {fmt_hms(wait_sec)} ({reason}) | bal {bal:,.0f}")
            if stop_ev.wait(wait_sec):
                break
            continue

        acct_lock = get_acct_lock(phone)
        with acct_lock:
            _status("start…")
            st = client.call("games/santa-catch/start/", method="POST", body={})
            if not st.get("success"):
                code = st.get("code")
                if code == "token_invalid":
                    update_account(db, phone, lambda a: a.update({"token": "", "needs_relogin": True, "enabled": False}))
                    _status("token_invalid on start")
                    break
                consecutive_fails += 1
                if consecutive_fails >= CONSECUTIVE_FAIL_PAUSE:
                    _status(f"start failed {consecutive_fails}x ({code}) — pausing")
                    if stop_ev.wait(PAUSE_DURATION_SEC):
                        break
                    consecutive_fails = 0
                    continue
                _status(f"start err ({code}), retry {start_backoff}s")
                if stop_ev.wait(start_backoff + random.uniform(0, 3)):
                    break
                start_backoff = min(300, start_backoff * 2)
                continue
            start_backoff = 10
            consecutive_fails = 0

            session = st["data"]["session"]
            seconds = int(st["data"].get("seconds", 30))
            _status(f"playing ({seconds}s) | {acct.get('hourly', '-')}")

            play_wait = seconds + random.uniform(0.5, 2.5)
            if stop_ev.wait(play_wait):
                break

            ceiling = float(acct.get("score_ceiling", DEFAULT_CEILING))
            if acct.get("force_safe"):
                body = {
                    "score": 285.0, "scoops": 30, "golds": 4,
                    "coal_hits": 2, "serves": 25, "top_streak": 10, "misses": 5,
                }
                update_account(db, phone, lambda a: a.update({"force_safe": False}))
            else:
                body = make_consistent_stats(rng, ceiling, learned)
            body["session"] = session
            body["device_id"] = acct["device_id"]

            log.debug("sending stats: %s", body)
            resp = client.call("games/santa-catch/play/", method="POST", body=body)
            ts = now_iso()

        if resp.get("success"):
            pd = resp["data"]
            pts_add = float(pd.get("points") or 0.0)
            server_score = pd.get("score", body["score"])
            consecutive_score_rejects = 0

            def _upd_ok(a):
                a["plays_done"] = a.get("plays_done", 0) + 1
                a["plays_this_hour"] = (a.get("plays_this_hour") or 0) + 1
                a["plays_today"] = (a.get("plays_today") or 0) + 1
                a["balance"] = bal + pts_add
                a["rs"] = round(a["balance"] / 100.0, 2)
                a["last_play_at"] = ts
                a["last_error"] = None
                a["needs_relogin"] = False
                hist = a.get("score_history") or []
                hist.append({
                    "score": body["score"], "server_score": server_score,
                    "points": pts_add, "accepted": True, "ts": ts,
                    "scoops": body["scoops"], "golds": body["golds"],
                    "serves": body["serves"], "coal_hits": body["coal_hits"],
                    "top_streak": body["top_streak"], "misses": body["misses"],
                    "hour": hkey_now, "day": dkey_now,
                })
                a["score_history"] = hist[-SCORE_HISTORY_LEN:]
                a["max_accepted_score"] = max(a.get("max_accepted_score", 0.0), body["score"])
                cur_ceil = float(a.get("score_ceiling", DEFAULT_CEILING))
                a["score_ceiling"] = min(float(MAX_SCORE), max(cur_ceil * 1.15, body["score"] * 1.10))
            update_account(db, phone, _upd_ok)

            _status(
                f"play #{db['accounts'][phone].get('plays_done', 0)} | "
                f"score {body['score']:.0f} -> +{pts_add:.0f} pts | bal {bal + pts_add:,.0f} | "
                f"ceil→{db['accounts'][phone].get('score_ceiling', 0):.0f}"
            )
        else:
            code = resp.get("code")

            def _upd_fail(a):
                a["last_error"] = code
                hist = a.get("score_history") or []
                hist.append({
                    "score": body["score"], "accepted": False,
                    "code": code, "ts": ts,
                    "scoops": body["scoops"], "golds": body["golds"],
                    "serves": body["serves"], "coal_hits": body["coal_hits"],
                })
                a["score_history"] = hist[-SCORE_HISTORY_LEN:]
                if code == "score_implausible":
                    a["force_safe"] = True
                    a["score_ceiling"] = max(float(DEFAULT_CEILING), float(a.get("score_ceiling", DEFAULT_CEILING)))
                elif code in SCORE_REJECT_CODES:
                    cur = float(a.get("score_ceiling", DEFAULT_CEILING))
                    a["score_ceiling"] = max(float(DEFAULT_CEILING), cur * 0.88)
            update_account(db, phone, _upd_fail)

            if code in SCORE_REJECT_CODES:
                consecutive_score_rejects += 1
                _status(f"REJECTED ({code}) x{consecutive_score_rejects} | score={body['score']:.0f} | ceil→{db['accounts'][phone].get('score_ceiling', 0):.0f}")
                if code == "score_implausible":
                    _status("implausible — next play uses safe stats")
                if consecutive_score_rejects >= 3:
                    _status("3 rejects — pausing 20m, will settle lower")
                    if stop_ev.wait(1200):
                        break
                    consecutive_score_rejects = 0
            else:
                _status(f"play failed ({code})")

            if code == "token_invalid":
                update_account(db, phone, lambda a: a.update({"token": "", "needs_relogin": True, "enabled": False}))
                _status("token_invalid on play")
                break

        if stop_ev.wait(random.uniform(2.0, 5.0)):
            break

    _status("stopped")


def _pick_ua(rng=None):
    return (rng or random).choice(UA_POOL)


def login_new_account(phone, db):
    dev = str(uuid.uuid4())
    ua = _pick_ua()
    proxy = pick_proxy_for_account(db, phone)
    client = ApiClient(dev, ua, proxy=proxy, db=db)

    last_otp = (db["accounts"].get(phone) or {}).get("last_otp_at", 0)
    now_ts = time.time()
    if now_ts - last_otp < OTP_MIN_INTERVAL_SEC:
        log.warning("OTP throttled for %s: wait %ds", phone, int(OTP_MIN_INTERVAL_SEC - (now_ts - last_otp)))
        return None, None, None

    r = client.call("otp/", method="POST", body={"phone": phone})
    update_account(db, phone, lambda a: a.update({"last_otp_at": time.time()}))
    if not r.get("success"):
        log.warning("OTP send failed for %s: %s", phone, r)
        return None, None, None
    log.info("OTP sent to %s", phone)
    otp = input("Enter 4-digit OTP: ").strip()
    if not OTP_RE.match(otp):
        log.warning("invalid OTP format")
        return None, None, None
    v = client.call("verify/", method="POST",
                    body={"phone": phone, "otp": otp, "consent": True})
    if not v.get("success"):
        log.warning("verify failed: %s", v)
        return None, None, None
    return v["data"]["token"], dev, ua


def add_account_interactive(db):
    phone = input("10-digit WhatsApp number: ").strip()
    if not PHONE_RE.match(phone):
        print("invalid number")
        return None
    tok, dev, ua = login_new_account(phone, db)
    if not tok:
        return None

    proxy = pick_proxy_for_account(db, phone)
    client = ApiClient(dev, ua, token=tok, proxy=proxy, db=db)
    home = client.call("home/")
    bal = rs = 0.0
    if home.get("success"):
        bal = float(home["data"]["points"]["balance"] or 0)
        rs = float(home["data"]["points"]["value_rupees"] or 0)

    def _upd(a):
        a.update({
            "phone": phone, "token": tok, "device_id": dev, "ua": ua,
            "balance": bal, "rs": rs, "plays_done": 0,
            "score_ceiling": float(DEFAULT_CEILING), "needs_relogin": False,
            "created_at": now_iso(), "plays_this_hour": 0, "plays_today": 0,
            "hour_key": hour_key(), "day_key": day_key(),
            "force_safe": False,
            "enabled": True,
        })
    update_account(db, phone, _upd)
    print(f"login ok | bal {bal:,.0f} pts | Rs {rs:,.2f} | proxy: {proxy or 'direct'}")
    return phone


def run_cli_mode(db, args):
    threads = {}
    evs = {}

    def start(ph):
        if ph in threads and threads[ph].is_alive():
            return
        ev = threading.Event()
        evs[ph] = ev
        t = threading.Thread(
            target=run_account_loop,
            args=(ph, db, ev, lambda p, m: log.info("[%s] %s", p, m)),
            daemon=True,
        )
        threads[ph] = t
        t.start()

    for ph, acct in db["accounts"].items():
        if acct.get("token") and not acct.get("needs_relogin") and acct.get("enabled", True):
            start(ph)

    if not threads:
        ph = add_account_interactive(db)
        if ph:
            start(ph)

    if not threads:
        print("no accounts running; exiting")
        return

    try:
        while not _STOP.is_set():
            time.sleep(1)
    finally:
        for ev in evs.values():
            ev.set()
        for t in threads.values():
            t.join(timeout=5)


def _finalize_login(phone, token, device_id, ua, db):
    proxy = pick_proxy_for_account(db, phone)
    client = ApiClient(device_id, ua, token=token, proxy=proxy, db=db)
    home = client.call("home/")
    bal = rs = 0.0
    if home.get("success"):
        bal = float(home["data"]["points"]["balance"] or 0)
        rs = float(home["data"]["points"]["value_rupees"] or 0)

    def _upd(a):
        a.update({
            "phone": phone, "token": token, "device_id": device_id, "ua": ua,
            "balance": bal, "rs": rs, "needs_relogin": False,
            "plays_this_hour": a.get("plays_this_hour", 0),
            "plays_today": a.get("plays_today", 0),
            "hour_key": a.get("hour_key", hour_key()),
            "day_key": a.get("day_key", day_key()),
            "enabled": a.get("enabled", True),
        })
        a.setdefault("score_ceiling", float(DEFAULT_CEILING))
        a.setdefault("plays_done", 0)
        a.setdefault("created_at", now_iso())
        a.setdefault("force_safe", False)
    update_account(db, phone, _upd)
    

def run_bot_mode(db, args):
    if not args.no_http:
        port = args.port if args.port else int(os.environ.get("PORT", "10000"))
        try:
            start_health_server(port)
            log.info("health server on 0.0.0.0:%d/health", port)
        except OSError as e:
            log.error("could not bind health server on port %d: %s", port, e)

    if os.environ.get("PORT") and not (UPSTASH_URL and UPSTASH_TOKEN):
        log.warning("PORT set (likely Render) but UPSTASH_* not set — DB won't survive restarts")

    from telegram import InlineKeyboardButton, InlineKeyboardMarkup
    from telegram.constants import ParseMode
    from telegram.request import HTTPXRequest
    from telegram.ext import (
        Application, CallbackQueryHandler, CommandHandler, MessageHandler, filters,
    )

    token = (os.environ.get("BOT_TOKEN") or db.get("bot_token") or "").strip()
    if not token:
        token = input("Telegram bot token: ").strip()
        if not token:
            print("no bot token; exiting")
            return
        db["bot_token"] = token
        save_db(db)

    runners = {}
    live_status = {}
    user_state = {}
    bot_running = {"on": True}

    def is_owner(uid):
        owner = db.get("owner_chat_id", 0)
        if owner == 0:
            db["owner_chat_id"] = uid
            save_db(db)
            log.info("claimed owner_chat_id=%s", uid)
            return True
        return uid == owner

    def ensure_runner(phone):
        if not bot_running["on"]:
            return
        acct = db["accounts"].get(phone)
        if not acct or not acct.get("token") or acct.get("needs_relogin"):
            return
        if not acct.get("enabled", True):
            return
        existing = runners.get(phone)
        if existing and existing[1].is_alive():
            return
        ev = threading.Event()

        def _wrapper():
            try:
                run_account_loop(phone, db, ev, lambda p, m: live_status.__setitem__(p, m))
            except Exception:
                log.exception("runner crash for %s", phone)
                live_status[phone] = "crash — see logs"
            finally:
                acct2 = db["accounts"].get(phone)
                if acct2 and acct2.get("needs_relogin"):
                    live_status[phone] = "NEEDS RELOGIN"
                elif acct2 and not acct2.get("enabled", True):
                    live_status[phone] = "🔴 stopped"
                else:
                    live_status[phone] = "stopped"

        t = threading.Thread(target=_wrapper, daemon=True)
        runners[phone] = (ev, t)
        t.start()

    def stop_runner(phone):
        update_account(db, phone, lambda a: a.update({"enabled": False}))
        r = runners.pop(phone, None)
        if r:
            ev, t = r
            ev.set()
            t.join(timeout=5)
        live_status[phone] = "🔴 stopped"

    def start_runner(phone):
        acct = db["accounts"].get(phone)
        if not acct or not acct.get("token") or acct.get("needs_relogin"):
            return False
        update_account(db, phone, lambda a: a.update({"enabled": True, "force_safe": False}))
        live_status[phone] = "starting…"
        ensure_runner(phone)
        return True

    def remove_account(phone):
        r = runners.pop(phone, None)
        if r:
            ev, t = r
            ev.set()
            t.join(timeout=5)
        with _DB_LOCK:
            db["accounts"].pop(phone, None)
            save_db(db)
        live_status.pop(phone, None)

    def stop_all_runners():
        bot_running["on"] = False
        for ph in list(db["accounts"].keys()):
            update_account(db, ph, lambda a: a.update({"enabled": False}))
        for ph, (ev, t) in list(runners.items()):
            ev.set()
        for ph, (ev, t) in list(runners.items()):
            t.join(timeout=5)
            live_status[ph] = "🔴 stopped"
        runners.clear()

    def start_all_runners():
        bot_running["on"] = True
        for ph, acct in list(db["accounts"].items()):
            if acct.get("token") and not acct.get("needs_relogin"):
                update_account(db, ph, lambda a: a.update({"enabled": True, "force_safe": False}))
                live_status[ph] = "starting…"
                ensure_runner(ph)

    def repair_runners():
        for ph, acct in list(db["accounts"].items()):
            if acct.get("token") and not acct.get("needs_relogin") and acct.get("enabled", True):
                if ph not in runners or not runners[ph][1].is_alive():
                    ensure_runner(ph)

    repair_runners()

    def panel_text():
        if not db["accounts"]:
            return "<b>Santa Catch Auto</b>\n\nNo accounts. Tap Add Account."
        status_head = "🟢 RUNNING" if bot_running["on"] else "🔴 STOPPED"
        lines = [f"<b>Santa Catch Auto</b> — {status_head}\n"]
        for ph, a in db["accounts"].items():
            st = live_status.get(ph, "starting…")
            if a.get("needs_relogin"):
                st = "<b>NEEDS RELOGIN</b>"
            elif not a.get("enabled", True):
                st = "🔴 stopped"
            plays = a.get("plays_done", 0)
            ceil = float(a.get("score_ceiling", DEFAULT_CEILING))
            proxy = a.get("proxy") or "direct"
            pxy_short = proxy.split("://")[-1].split("@")[-1][:28] if proxy != "direct" else "direct"
            lines.append(
                f"• <code>{ph}</code>\n"
                f"  bal: <b>{a.get('balance', 0):,.0f} pts</b> (Rs {a.get('rs', 0):,.2f})\n"
                f"  hourly: {a.get('hourly', '-')} | plays: {plays} | ceil: {ceil:.0f}\n"
                f"  px: {pxy_short}\n"
                f"  <i>{st}</i>"
            )
        return "\n".join(lines)

    def panel_kb():
        rows = [[
            InlineKeyboardButton("Add Account", callback_data="add_acc"),
            InlineKeyboardButton("Refresh", callback_data="refresh"),
            InlineKeyboardButton("Leaderboard", callback_data="lb"),
        ]]
        if bot_running["on"]:
            rows.append([InlineKeyboardButton("🔴 Stop All", callback_data="stop_all")])
        else:
            rows.append([InlineKeyboardButton("🟢 Start All", callback_data="start_all")])
        for ph, a in db["accounts"].items():
            btns = []
            if a.get("needs_relogin"):
                btns.append(InlineKeyboardButton(f"🔑 Relogin {ph}", callback_data=f"relogin:{ph}"))
            else:
                if a.get("enabled", True):
                    btns.append(InlineKeyboardButton(f"🔴 Stop {ph}", callback_data=f"stop:{ph}"))
                else:
                    btns.append(InlineKeyboardButton(f"🟢 Start {ph}", callback_data=f"start:{ph}"))
            btns.append(InlineKeyboardButton(f"🗑 Remove {ph}", callback_data=f"rm:{ph}"))
            rows.append(btns)
        return InlineKeyboardMarkup(rows)

    async def send_panel(message):
        await message.reply_text(panel_text(), parse_mode=ParseMode.HTML, reply_markup=panel_kb())

    async def cmd_start(update, context):
        if not is_owner(update.effective_user.id):
            await update.message.reply_text("not authorized")
            return
        repair_runners()
        await send_panel(update.message)

    async def cmd_accounts(update, context):
        if not is_owner(update.effective_user.id):
            await update.message.reply_text("not authorized")
            return
        repair_runners()
        await send_panel(update.message)

    async def cmd_stop(update, context):
        if not is_owner(update.effective_user.id):
            await update.message.reply_text("not authorized")
            return
        stop_all_runners()
        await update.message.reply_text("🔴 All runners stopped.", reply_markup=panel_kb())

    async def cmd_resume(update, context):
        if not is_owner(update.effective_user.id):
            await update.message.reply_text("not authorized")
            return
        start_all_runners()
        await update.message.reply_text("🟢 All runners started.", reply_markup=panel_kb())

    async def on_cb(update, context):
        q = update.callback_query
        if not is_owner(q.from_user.id):
            await q.answer("not authorized", show_alert=True)
            return
        uid = q.from_user.id
        data = q.data

        if data == "refresh":
            repair_runners()
            await q.answer("refreshed")
            try:
                await q.message.edit_text(panel_text(), parse_mode=ParseMode.HTML, reply_markup=panel_kb())
            except Exception:
                pass
        elif data == "stop_all":
            stop_all_runners()
            await q.answer("stopped all")
            try:
                await q.message.edit_text(panel_text(), parse_mode=ParseMode.HTML, reply_markup=panel_kb())
            except Exception:
                pass
        elif data == "start_all":
            start_all_runners()
            await q.answer("started all")
            try:
                await q.message.edit_text(panel_text(), parse_mode=ParseMode.HTML, reply_markup=panel_kb())
            except Exception:
                pass
        elif data.startswith("stop:"):
            ph = data.split(":", 1)[1]
            stop_runner(ph)
            await q.answer(f"stopped {ph}")
            try:
                await q.message.edit_text(panel_text(), parse_mode=ParseMode.HTML, reply_markup=panel_kb())
            except Exception:
                pass
        elif data.startswith("start:"):
            ph = data.split(":", 1)[1]
            ok = start_runner(ph)
            await q.answer(f"started {ph}" if ok else "needs relogin")
            try:
                await q.message.edit_text(panel_text(), parse_mode=ParseMode.HTML, reply_markup=panel_kb())
            except Exception:
                pass
        elif data.startswith("rm:"):
            ph = data.split(":", 1)[1]
            if not PHONE_RE.match(ph):
                await q.answer("bad phone", show_alert=True)
                return
            remove_account(ph)
            await q.answer(f"removed {ph}", show_alert=True)
            try:
                await q.message.edit_text(panel_text(), parse_mode=ParseMode.HTML, reply_markup=panel_kb())
            except Exception:
                pass
        elif data == "add_acc":
            user_state[uid] = {"step": "phone", "dev": str(uuid.uuid4()), "ua": _pick_ua()}
            await q.answer()
            await q.message.reply_text("Send 10-digit WhatsApp number:")
        elif data == "lb":
            await q.answer()
            accounts = [(ph, a) for ph, a in db["accounts"].items() if a.get("token")]
            if not accounts:
                await q.message.reply_text("no accounts to probe")
                return
            ph, a = accounts[0]
            client = ApiClient(a["device_id"], a.get("ua") or UA_POOL[0],
                               token=a["token"], proxy=a.get("proxy", ""), db=db)
            path, payload = probe_leaderboard(client)
            if path:
                txt = f"<b>Leaderboard ({path})</b>\n<code>{json.dumps(payload)[:3500]}</code>"
            else:
                txt = "No leaderboard endpoint found on common paths."
            await q.message.reply_text(txt, parse_mode=ParseMode.HTML)
        elif data.startswith("relogin:"):
            ph = data.split(":", 1)[1]
            if not PHONE_RE.match(ph):
                await q.answer("bad phone", show_alert=True)
                return
            last_otp = (db["accounts"].get(ph) or {}).get("last_otp_at", 0)
            if time.time() - last_otp < OTP_MIN_INTERVAL_SEC:
                await q.answer(f"OTP throttled — wait {int(OTP_MIN_INTERVAL_SEC - (time.time()-last_otp))}s",
                               show_alert=True)
                return
            dev = str(uuid.uuid4())
            ua = _pick_ua()
            proxy = pick_proxy_for_account(db, ph)
            user_state[uid] = {"step": "relogin_otp", "phone": ph, "dev": dev, "ua": ua}
            await q.answer()
            await q.message.reply_text(f"Relogin {ph}: sending OTP…")
            r = ApiClient(dev, ua, proxy=proxy, db=db).call(
                "otp/", method="POST", body={"phone": ph})
            update_account(db, ph, lambda a: a.update({"last_otp_at": time.time()}))
            if not r.get("success"):
                await q.message.reply_text(f"OTP send failed: {r}")
                user_state.pop(uid, None)
                return
            await q.message.reply_text(f"OTP sent to {ph}. Send 4-digit OTP:")

    async def on_text(update, context):
        uid = update.effective_user.id
        if not is_owner(uid):
            await update.message.reply_text("not authorized")
            return
        txt = (update.message.text or "").strip()
        st = user_state.get(uid)
        if not st:
            await send_panel(update.message)
            return

        if st["step"] == "phone":
            if not PHONE_RE.match(txt):
                await update.message.reply_text("Send valid 10-digit mobile number:")
                return
            last_otp = (db["accounts"].get(txt) or {}).get("last_otp_at", 0)
            if time.time() - last_otp < OTP_MIN_INTERVAL_SEC:
                await update.message.reply_text(
                    f"OTP throttled for {txt} — wait {int(OTP_MIN_INTERVAL_SEC - (time.time()-last_otp))}s")
                return
            proxy = pick_proxy_for_account(db, txt)
            r = ApiClient(st["dev"], st["ua"], proxy=proxy, db=db).call(
                "otp/", method="POST", body={"phone": txt})
            update_account(db, txt, lambda a: a.update({"last_otp_at": time.time()}))
            if not r.get("success"):
                await update.message.reply_text(f"OTP failed: {r}")
                return
            st["step"] = "otp"
            st["phone"] = txt
            await update.message.reply_text(f"OTP sent to {txt}. Send 4-digit OTP:")

        elif st["step"] == "otp":
            if not OTP_RE.match(txt):
                await update.message.reply_text("Send valid 4-digit OTP:")
                return
            proxy = pick_proxy_for_account(db, st["phone"])
            v = ApiClient(st["dev"], st["ua"], proxy=proxy, db=db).call(
                "verify/", method="POST",
                body={"phone": st["phone"], "otp": txt, "consent": True})
            if not v.get("success"):
                await update.message.reply_text(f"Verify failed: {v}")
                return
            tok = v["data"]["token"]
            _finalize_login(st["phone"], tok, st["dev"], st["ua"], db)
            update_account(db, st["phone"], lambda a: a.update({"enabled": True, "force_safe": False}))
            user_state.pop(uid, None)
            live_status[st["phone"]] = "starting…"
            ensure_runner(st["phone"])
            await send_panel(update.message)

        elif st["step"] == "relogin_otp":
            if not OTP_RE.match(txt):
                await update.message.reply_text("Send valid 4-digit OTP:")
                return
            proxy = pick_proxy_for_account(db, st["phone"])
            v = ApiClient(st["dev"], st["ua"], proxy=proxy, db=db).call(
                "verify/", method="POST",
                body={"phone": st["phone"], "otp": txt, "consent": True})
            if not v.get("success"):
                await update.message.reply_text(f"Verify failed: {v}")
                return
            tok = v["data"]["token"]

            def _upd(a):
                a["token"] = tok
                a["device_id"] = st["dev"]
                a["ua"] = st["ua"]
                a["needs_relogin"] = False
                a["enabled"] = True
                a["force_safe"] = False
            update_account(db, st["phone"], _upd)
            user_state.pop(uid, None)
            live_status[st["phone"]] = "starting…"
            ensure_runner(st["phone"])
            await update.message.reply_text(
                f"Relogin ok for {st['phone']}", reply_markup=panel_kb())

    async def on_error(update, context):
        log.warning("bot handler error: %s", context.error)

    log.info("Telegram bot starting…")
    while not _STOP.is_set():
        try:
            req = HTTPXRequest(
                read_timeout=30,
                write_timeout=30,
                connect_timeout=30,
                pool_timeout=30,
            )
            app = Application.builder().token(token).request(req).get_updates_request(req).build()
            app.add_handler(CommandHandler("start", cmd_start))
            app.add_handler(CommandHandler("accounts", cmd_accounts))
            app.add_handler(CommandHandler("stop", cmd_stop))
            app.add_handler(CommandHandler("resume", cmd_resume))
            app.add_handler(CallbackQueryHandler(on_cb))
            app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, on_text))
            app.add_error_handler(on_error)
            log.info("Telegram bot polling…")
            app.run_polling(drop_pending_updates=True)
            if _STOP.is_set():
                break
            log.warning("polling returned without stop — retrying in 5s")
            time.sleep(5)
        except KeyboardInterrupt:
            log.info("KeyboardInterrupt — bot exiting")
            break
        except Exception as e:
            log.exception("bot polling crashed: %s — retrying in 5s", e)
            time.sleep(5)
    log.info("Telegram bot stopped")


def _install_signals():
    def _h(sig, frame):
        log.info("signal %s, stopping", sig)
        _STOP.set()
    signal.signal(signal.SIGINT, _h)
    signal.signal(signal.SIGTERM, _h)


def main():
    parser = argparse.ArgumentParser(description="Santa Catch auto-farmer")
    parser.add_argument("--mode", choices=["cli", "bot"], default=None)
    parser.add_argument("--max-score", type=float, default=None)
    parser.add_argument("--port", type=int, default=0)
    parser.add_argument("--no-http", action="store_true")
    parser.add_argument("--verbose", "-v", action="store_true")
    args = parser.parse_args()

    global MAX_SCORE
    if args.max_score is not None:
        MAX_SCORE = float(args.max_score)

    setup_logging(args.verbose)
    _install_signals()
    db = load_db()

    mode = args.mode
    if mode is None:
        if os.environ.get("PORT"):
            mode = "bot"
        else:
            print("1. Terminal Mode\n2. Telegram Bot Mode")
            mode = "bot" if input("Choose (1/2): ").strip() == "2" else "cli"

    if mode == "bot":
        run_bot_mode(db, args)
    else:
        run_cli_mode(db, args)


if __name__ == "__main__":
    main()
