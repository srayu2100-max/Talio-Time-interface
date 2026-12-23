"""Talio licence for Python apps: T-Play and Talio Time (owner, 23 Dec 2026: "make all the apps communicate with the
licence control"). The master copy is in Talio-Enterprise-Suite/apps-licence/; copy it into the app as it is.

    from . import talio_licence as lic
    s = lic.start("tplay", version=__version__)    # check now, check in now and every day, in a background thread
    s.status()   -> dict(state, ok, message, licence, file, install, checkin)   # for the app's Licence screen
    lic.save_licence("tplay", text)                # "Load licence file..."

It reads the .lic file from the machine folder or the user's folder, checks the owner's signature with the PUBLIC key
(pure Python, nothing to install, no internet needed), and when online tells the Licensing Portal this install exists.
It does not lock the app (owner: "Issue and track only").
"""
import base64, datetime as _dt, hashlib, json, os, platform, socket, sys, threading, urllib.request, uuid

TALIO_PUBLIC_KEY = {"kty": "EC", "crv": "P-256", "x": "AQ_xvbSy20gK6bzC0_Tgnn9fMgvwA_-Imw7Fb9qjUm4", "y": "YBYHjsg_kJj7_q83LvEL0SdL4qttWI5WROpKlSI8Wzw"}
# The older licence generator's public key: its files are accepted too (owner, 23 Dec 2026: "Both keys").
GENERATOR_PUBLIC_KEY = {"kty": "EC", "crv": "P-256", "x": "S9jonpg2HzCUUQ3AfIXYI1n3GZL-q1oD-twkfV11gjU", "y": "gPQf4Of8d2hGmc4I6Rf-Kfnalv1ZkYmxKxgYWh_JkHE"}
TALIO_PUBLIC_KEYS = [TALIO_PUBLIC_KEY, GENERATOR_PUBLIC_KEY]
CHECKIN_URL = "https://fanxtlynaooxywfgtird.supabase.co/functions/v1/talio-app-checkin"
PRODUCTS = {"time": "Talio Time", "secureoffice": "Talio Secure Office", "tplay": "T-Play", "tassist": "T-Assistance", "netconfig": "NetConfig"}
GRACE_DAYS, WARN_DAYS = 7, 30

# ---- ECDSA P-256 signature check, in plain Python (only checks; it cannot sign) ----
_P = 0xffffffff00000001000000000000000000000000ffffffffffffffffffffffff
_A = _P - 3
_N = 0xffffffff00000000ffffffffffffffffbce6faada7179e84f3b9cac2fc632551
_G = (0x6b17d1f2e12c4247f8bce6e563a440f277037d812deb33a0f4a13945d898c296, 0x4fe342e2fe1a7f9b8ee7eb4a7c0f9e162bce33576b315ececbb6406837bf51f5)
_B = 0x5ac635d8aa3a93e7b3ebbd55769886bc651d06b0cc53b0f63bce3c3e27d2604b

def _add(p, q):
    if p is None: return q
    if q is None: return p
    if p[0] == q[0] and (p[1] + q[1]) % _P == 0: return None
    if p == q: m = (3 * p[0] * p[0] + _A) * pow(2 * p[1], -1, _P) % _P
    else: m = (q[1] - p[1]) * pow(q[0] - p[0], -1, _P) % _P
    x = (m * m - p[0] - q[0]) % _P
    return (x, (m * (p[0] - x) - p[1]) % _P)

def _mul(k, p):
    r = None
    while k:
        if k & 1: r = _add(r, p)
        p = _add(p, p); k >>= 1
    return r

def _b64url(t):
    t = str(t).replace("-", "+").replace("_", "/")
    return base64.b64decode(t + "=" * (-len(t) % 4))

def verify(jwk, message: bytes, sig: bytes) -> bool:
    try:
        q = (int.from_bytes(_b64url(jwk["x"]), "big"), int.from_bytes(_b64url(jwk["y"]), "big"))
        if (q[1] * q[1] - (q[0] ** 3 + _A * q[0] + _B)) % _P: return False
        if len(sig) != 64: return False
        r, s = int.from_bytes(sig[:32], "big"), int.from_bytes(sig[32:], "big")
        if not (0 < r < _N and 0 < s < _N): return False
        e = int.from_bytes(hashlib.sha256(message).digest(), "big")
        w = pow(s, -1, _N)
        x = _add(_mul(e * w % _N, _G), _mul(r * w % _N, q))
        return x is not None and x[0] % _N == r
    except Exception:
        return False

# ---- the licence file ----
def read_licence(text, product, now=None, public_keys=TALIO_PUBLIC_KEYS):
    """The state of a licence file for this app: dict(ok, state, message, licence, days_left)."""
    name = PRODUCTS.get(product, product)
    def say(state, message, licence=None, days=None):
        return {"ok": state in ("licensed", "expiring", "grace"), "state": state, "message": message, "licence": licence, "days_left": days}
    if not text or not str(text).strip():
        return say("none", f"No licence file. Ask your supplier for the {name} licence file (.lic) and load it.")
    try:
        f = json.loads(str(text)); lic = json.loads(_b64url(f["payload"]).decode("utf-8"))
    except Exception:
        return say("invalid", "This is not a Talio licence file.")
    if not isinstance(f, dict) or f.get("talio_licence") != 1 or not isinstance(f.get("sig"), str):
        return say("invalid", "This is not a Talio licence file.")
    if not any(verify(k, f["payload"].encode("ascii"), _b64url(f["sig"])) for k in public_keys):
        return say("invalid", "This licence file was changed, or was not issued by Talio.")
    now = now or _dt.datetime.now(_dt.timezone.utc)
    if lic.get("starts") and _dt.datetime.fromisoformat(lic["starts"] + "T00:00:00+00:00") > now + _dt.timedelta(days=1):
        return say("invalid", f"This licence starts on {lic['starts']}.", lic)
    # An app licence names its app; a suite or generator licence lists the apps it opens by their keys.
    for_this = lic.get("product") == product if lic.get("app") == 1 else product in (lic.get("apps") or [])
    if not for_this:
        return say("other_app", f"This licence ({lic.get('id')}) is not for {name}.", lic)
    if not lic.get("expires"):
        return say("licensed", f"Licensed to {lic.get('customer')} ({lic.get('id')}), no end date.", lic)
    end = _dt.datetime.fromisoformat(lic["expires"] + "T23:59:59+00:00")
    days = -int((now - end).total_seconds() // 86400) if now > end else int(-(-(end - now).total_seconds() // 86400))
    if days > WARN_DAYS: return say("licensed", f"Licensed to {lic.get('customer')} ({lic.get('id')}) until {lic['expires']}.", lic, days)
    if days > 0: return say("expiring", f"The licence ends in {days} day{'' if days == 1 else 's'} ({lic['expires']}). Ask your supplier to renew it.", lic, days)
    if days > -GRACE_DAYS: return say("grace", f"The licence ended on {lic['expires']}. Renew it within {GRACE_DAYS + days} day{'' if GRACE_DAYS + days == 1 else 's'}.", lic, days)
    return say("ended", f"The licence ended on {lic['expires']}. Ask your supplier for a new licence file.", lic, days)

def folders():
    """The machine's folder (an installer or IT puts the file there), then the user's own folder."""
    if os.environ.get("TALIO_LICENCE_TEST_DIR"):   # tests only
        t = os.environ["TALIO_LICENCE_TEST_DIR"]; return [os.path.join(t, "machine"), os.path.join(t, "user")]
    home = os.path.expanduser("~")
    if sys.platform.startswith("win"):
        return [os.path.join(os.environ.get("ProgramData", r"C:\ProgramData"), "Talio", "licence"), os.path.join(os.environ.get("APPDATA", os.path.join(home, "AppData", "Roaming")), "Talio", "licence")]
    if sys.platform == "darwin":
        return ["/Library/Application Support/Talio/licence", os.path.join(home, "Library", "Application Support", "Talio", "licence")]
    return ["/etc/talio/licence", os.path.join(os.environ.get("XDG_CONFIG_HOME", os.path.join(home, ".config")), "talio", "licence")]

def _read_first(name):
    for d in folders():
        f = os.path.join(d, name)
        try:
            if os.path.isfile(f):
                with open(f, encoding="utf-8") as h: return h.read(), f
        except OSError: pass
    return "", ""

def _user_folder():
    d = folders()[1]; os.makedirs(d, exist_ok=True); return d

def install_id(product):
    have = _read_first(f"{product}.install")[0].strip()
    if 8 <= len(have) <= 64 and all(c.isalnum() or c == "-" for c in have): return have
    i = str(uuid.uuid4())
    try:
        with open(os.path.join(_user_folder(), f"{product}.install"), "w", encoding="utf-8") as h: h.write(i + "\n")
    except OSError: pass
    return i

def current(product):
    """The licence installed on this computer for this app, checked now: read_licence's answer plus the file it came from."""
    text, f = _read_first(f"{product}.lic")
    return {**read_licence(text, product), "file": f}

def save_licence(product, text):
    """'Load licence file...': keeps a copy in the user's folder after checking it is the owner's file for this app."""
    r = read_licence(text, product)
    if r["state"] in ("invalid", "other_app"): return {**r, "saved": False}
    f = os.path.join(_user_folder(), f"{product}.lic")
    with open(f, "w", encoding="utf-8") as h: h.write(str(text).strip() + "\n")
    return {**r, "saved": True, "file": f}

def check_in(body, url=CHECKIN_URL, timeout=8):
    try:
        req = urllib.request.Request(url, data=json.dumps(body).encode("utf-8"), headers={"Content-Type": "application/json"}, method="POST")
        ctx = None
        try:
            import ssl, certifi; ctx = ssl.create_default_context(cafile=certifi.where())
        except Exception: pass
        with urllib.request.urlopen(req, timeout=timeout, context=ctx) as r:
            return {"ok": True, **json.loads(r.read().decode("utf-8") or "{}")}
    except Exception as e:
        return {"ok": False, "detail": str(e)[:200]}

class _Runner:
    def __init__(self, product, version, site, on_change, url):
        self.product, self.version, self.site, self.on_change, self.url = product, version, site, on_change, url
        self._cur = {"state": "none", "ok": False, "message": "Checking the licence...", "licence": None, "file": "", "install": "", "checkin": None}
        self._stop = threading.Event(); self._lock = threading.Lock()
    def status(self):
        with self._lock: return dict(self._cur)
    def _set(self, **kw):
        with self._lock: self._cur.update(kw)
        if self.on_change:
            try: self.on_change(self.status())
            except Exception: pass
    def recheck(self):
        text, f = _read_first(f"{self.product}.lic")
        self._set(**read_licence(text, self.product), file=f, install=self._cur["install"] or install_id(self.product)); return text
    def _loop(self):
        wait = 60
        while not self._stop.is_set():
            text = self.recheck()
            res = check_in({"product": self.product, "install": self._cur["install"], "device": socket.gethostname()[:80], "os": f"{platform.system()} {platform.release()}"[:40],
                            "version": str(self.version)[:30], "site": str(self.site() if callable(self.site) else self.site or "")[:40], "licence": text}, self.url)
            extra = {"checkin": {"at": _dt.datetime.now(_dt.timezone.utc).isoformat(), **res}}
            if res.get("ok") and res.get("state") in ("suspended", "revoked"):
                extra.update(ok=False, state=res["state"], message=f"The licence {res.get('licence')} was {res['state']} by your supplier.")
            self._set(**extra)
            wait = 86400 if res.get("ok") else min(wait * 2, 3600)
            self._stop.wait(wait)
    def stop(self): self._stop.set()

def start(product, version="", site="", on_change=None, url=CHECKIN_URL):
    """Check now, check in now and once a day, in a background thread. site: text or a function giving it (e.g. a hotel code)."""
    r = _Runner(product, version, site, on_change, url)
    threading.Thread(target=r._loop, name="talio-licence", daemon=True).start()
    return r
