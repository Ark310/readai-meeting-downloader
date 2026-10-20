"""Core logic for the Read AI meeting downloader: OAuth, API client, naming, client sorting and export.

Only the Python standard library is used, so nothing needs to be pip-installed.
API reference: https://support.read.ai/hc/en-us/articles/49381161088659-API-Reference
Auth guide:    https://support.read.ai/hc/en-us/articles/49380809380371-API-Keys-Authentication
"""
import base64
import csv
import ctypes
import hashlib
import json
import logging
import os
import re
import secrets
import shutil
import struct
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import webbrowser
from collections import Counter
from dataclasses import dataclass
from datetime import datetime
from http.server import BaseHTTPRequestHandler, HTTPServer

API_BASE = os.environ.get("READAI_API_BASE", "https://api.read.ai")
TOKEN_URL = os.environ.get("READAI_TOKEN_URL", "https://authn.read.ai/oauth2/token")
AUTH_URL = os.environ.get("READAI_AUTH_URL", "https://authn.read.ai/oauth2/auth")
OAUTH_UI_URL = "https://api.read.ai/oauth/ui"
REDIRECT_URI = "https://api.read.ai/oauth/ui"
# Sign-in returns straight to the app on one of these local addresses (several in case a port is busy).
LOOPBACK_PORTS = (53682, 53683, 53684)
LOOPBACK_URIS = [f"http://127.0.0.1:{p}/callback" for p in LOOPBACK_PORTS]
SCOPE = "openid email offline_access profile meeting:read mcp:execute"
USER_AGENT = "ReadAI-Downloader/1.0"
APP_DIR = os.environ.get("READAI_APP_DIR") or os.path.join(
    os.environ.get("APPDATA") or os.path.expanduser("~"), "ReadAIDownloader")

REPORT_FIELDS = ["summary", "chapter_summaries", "action_items", "key_questions", "topics", "metrics"]
MEDIA_EXTS = (".mp4", ".m4a", ".mp3", ".webm", ".mov", ".wav", ".mkv")
CONTENT_TYPE_EXTS = {"video/mp4": ".mp4", "audio/mp4": ".m4a", "audio/x-m4a": ".m4a", "audio/mpeg": ".mp3",
                     "video/webm": ".webm", "audio/webm": ".webm", "video/quicktime": ".mov", "audio/wav": ".wav"}
INDEX_NAME = "Meeting Index.csv"
JSON_INDEX_NAME = "meetings_index.json"
MD_INDEX_NAME = "MEETINGS_INDEX.md"
INDEX_COLUMNS = ["meeting_id", "date", "time", "title", "client", "read_ai_folders", "duration_min", "platform",
                 "recording_file", "report_file", "transcript_file", "report_url", "exported_at"]

log = logging.getLogger("readai")


def setup_logging():
    """Write a diagnostic log to %APPDATA%\\ReadAIDownloader\\app.log (never contains tokens or secrets)."""
    os.makedirs(APP_DIR, exist_ok=True)
    handler = logging.FileHandler(os.path.join(APP_DIR, "app.log"), encoding="utf-8")
    handler.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(message)s"))
    log.addHandler(handler)
    log.setLevel(logging.INFO)
    return os.path.join(APP_DIR, "app.log")


class ApiError(Exception):
    def __init__(self, status, message, headers=None):
        super().__init__(f"HTTP {status}: {message}")
        self.status = status
        self.headers = headers


class AuthError(Exception):
    pass


class Cancelled(Exception):
    pass


def _http(method, url, *, headers=None, data=None, timeout=60):
    req = urllib.request.Request(url, data=data, method=method,
                                 headers={"User-Agent": USER_AGENT, **(headers or {})})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return resp.read()
    except urllib.error.HTTPError as e:
        body = e.read().decode("utf-8", "replace")
        raise ApiError(e.code, body[:500], e.headers) from None


# ---------------------------------------------------------------- secure storage

class _Blob(ctypes.Structure):
    _fields_ = [("cbData", ctypes.c_uint32), ("pbData", ctypes.POINTER(ctypes.c_char))]


def _dpapi(data, protect):
    """Encrypt/decrypt bytes with Windows DPAPI, tied to the current Windows user account."""
    buf = ctypes.create_string_buffer(data, len(data))
    blob_in = _Blob(len(data), ctypes.cast(buf, ctypes.POINTER(ctypes.c_char)))
    blob_out = _Blob()
    fn = ctypes.windll.crypt32.CryptProtectData if protect else ctypes.windll.crypt32.CryptUnprotectData
    if not fn(ctypes.byref(blob_in), None, None, None, None, 0x1, ctypes.byref(blob_out)):
        raise ctypes.WinError()
    try:
        return ctypes.string_at(blob_out.pbData, blob_out.cbData)
    finally:
        ctypes.windll.kernel32.LocalFree(ctypes.cast(blob_out.pbData, ctypes.c_void_p))


class SecureStore:
    """JSON dict persisted to disk, encrypted with DPAPI on Windows."""

    def __init__(self, path):
        self.path = path

    def load(self):
        try:
            with open(self.path, "rb") as f:
                raw = f.read()
        except FileNotFoundError:
            return {}
        if sys.platform == "win32":
            raw = _dpapi(raw, protect=False)
        return json.loads(raw.decode("utf-8"))

    def save(self, data):
        raw = json.dumps(data).encode("utf-8")
        if sys.platform == "win32":
            raw = _dpapi(raw, protect=True)
        os.makedirs(os.path.dirname(self.path), exist_ok=True)
        tmp = self.path + ".tmp"
        with open(tmp, "wb") as f:
            f.write(raw)
        os.replace(tmp, self.path)


# ---------------------------------------------------------------- OAuth

def _jwt_claims(token):
    try:
        payload = token.split(".")[1]
        return json.loads(base64.urlsafe_b64decode(payload + "=" * (-len(payload) % 4)))
    except Exception:
        return {}


_DONE_PAGE = """<!doctype html><meta charset="utf-8"><title>Read AI Downloader</title>
<body style="font-family:Segoe UI,sans-serif;max-width:520px;margin:80px auto;text-align:center">
<h2>{title}</h2><p>{body}</p></body>"""


class _CallbackHandler(BaseHTTPRequestHandler):
    """Receives Read AI's redirect (…/callback?code=…&state=…) on 127.0.0.1."""

    def log_message(self, *args):
        pass

    def do_GET(self):
        parsed = urllib.parse.urlparse(self.path)
        if parsed.path != "/callback":
            self.send_response(404)
            self.end_headers()
            return
        params = dict(urllib.parse.parse_qsl(parsed.query))
        if params.get("state") != self.server.expected_state and not params.get("error"):
            title, body = "Sign-in link expired", "Go back to the app and click 'Sign in with Read AI' again."
        else:
            self.server.result = params
            if params.get("error"):
                title, body = "Sign-in failed", f"Read AI said: {params.get('error_description') or params['error']}"
            else:
                title, body = "✅ Connected", "You can close this tab and return to Read AI Downloader."
        page = _DONE_PAGE.format(title=title, body=body.replace("<", "&lt;")).encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(page)))
        self.end_headers()
        self.wfile.write(page)


class Auth:
    """OAuth 2.1 client: dynamic registration, PKCE sign-in via a local redirect, rotating refresh tokens."""

    def __init__(self, store):
        self.store = store
        self._lock = threading.Lock()
        self.data = store.load()
        self.pending = None

    @property
    def has_client(self):
        return bool(self.data.get("client_id") and self.data.get("client_secret"))

    @property
    def connected(self):
        return bool(self.data.get("refresh_token"))

    @property
    def email(self):
        return self.data.get("email", "")

    def _save(self):
        self.store.save(self.data)

    def register(self, client_name="Read AI Downloader"):
        uris = LOOPBACK_URIS + [REDIRECT_URI]
        body = json.dumps({
            "client_name": client_name,
            "redirect_uris": uris,
            "grant_types": ["authorization_code", "refresh_token"],
            "response_types": ["code"],
            "scope": SCOPE,
            "token_endpoint_auth_method": "client_secret_basic",
        }).encode()
        resp = json.loads(_http("POST", API_BASE + "/oauth/register", data=body,
                                headers={"Content-Type": "application/json", "Accept": "application/json"}))
        self.data = {"client_id": resp["client_id"], "client_secret": resp["client_secret"],
                     "redirect_uris": resp.get("redirect_uris") or uris}
        self._save()
        log.info("Registered OAuth client %s", resp["client_id"])

    def sign_in(self, open_browser=webbrowser.open, timeout=600, cancel=None, on_url=None):
        """Full sign-in: open Read AI's login in the browser and receive the result on 127.0.0.1.
        Clients registered by older versions (no local redirect) are re-registered automatically."""
        if not self.has_client or not set(LOOPBACK_URIS) & set(self.data.get("redirect_uris") or []):
            self.register()
        server = None
        for uri, port in zip(LOOPBACK_URIS, LOOPBACK_PORTS):
            try:
                server = HTTPServer(("127.0.0.1", port), _CallbackHandler)
                redirect = uri
                break
            except OSError:
                continue
        if server is None:
            raise AuthError(f"Ports {LOOPBACK_PORTS} are all in use; close other copies of this app and retry.")
        verifier = secrets.token_urlsafe(64)
        state = secrets.token_urlsafe(24)
        challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).rstrip(b"=").decode()
        self.pending = {"verifier": verifier, "state": state, "redirect_uri": redirect}
        url = AUTH_URL + "?" + urllib.parse.urlencode({
            "client_id": self.data["client_id"], "redirect_uri": redirect, "response_type": "code",
            "scope": SCOPE, "state": state, "code_challenge": challenge, "code_challenge_method": "S256"})
        server.result, server.expected_state, server.timeout = None, state, 0.5
        log.info("Sign-in started, waiting on %s", redirect)
        try:
            if on_url:
                on_url(url)
            open_browser(url)
            deadline = time.monotonic() + timeout
            while server.result is None and self.pending is not None:
                if cancel is not None and cancel.is_set():
                    raise AuthError("Sign-in cancelled.")
                if time.monotonic() > deadline:
                    raise AuthError("Timed out waiting for Read AI sign-in. Click 'Sign in' to try again.")
                server.handle_request()
        finally:
            server.server_close()
        if self.pending is None:
            return  # completed through the paste fallback meanwhile
        self._complete(server.result)

    def _complete(self, params):
        """Finish sign-in from the parameters Read AI sent back to the redirect address."""
        pending, self.pending = self.pending, None
        if params.get("error"):
            log.warning("Sign-in error from Read AI: %s %s", params.get("error"), params.get("error_description"))
            raise AuthError(f"Read AI refused the sign-in: {params['error']}"
                            f"{' — ' + params['error_description'] if params.get('error_description') else ''}")
        if not params.get("code"):
            raise AuthError("Read AI did not return an authorization code.")
        if params.get("state") and params["state"] != pending["state"]:
            raise AuthError("Sign-in response did not match this request (state mismatch). Please try again.")
        with self._lock:
            self._token_request({"grant_type": "authorization_code", "code": params["code"],
                                 "redirect_uri": pending["redirect_uri"], "code_verifier": pending["verifier"]})
        log.info("Signed in to Read AI")

    def finish_from_text(self, pasted):
        """Fallback: the address-bar URL from the browser after sign-in, or the 'Copy Command' text from
        Read AI's /oauth/ui page."""
        pasted = pasted.strip()
        query = dict(urllib.parse.parse_qsl(urllib.parse.urlparse(pasted).query)) if pasted.startswith("http") else {}
        if ("code" in query or "error" in query) and getattr(self, "pending", None):
            return self._complete(query)
        code = re.search(r"(?<![\w])code=([^\s\"'&]+)", pasted)
        verifier = re.search(r"code_verifier=([^\s\"'&]+)", pasted)
        redirect = re.search(r"redirect_uri=([^\s\"'&]+)", pasted)
        creds = re.search(r"echo -n '([^':]+):([^']+)'", pasted)
        if creds:
            self.data.update(client_id=creds.group(1), client_secret=creds.group(2))
        if not self.has_client:
            raise AuthError("Click 'Sign in with Read AI' first.")
        if not code or not verifier:
            raise AuthError("That doesn't contain a sign-in code. Click 'Sign in with Read AI', finish signing in, "
                            "then paste the full address from the browser's address bar.")
        self.pending = None
        with self._lock:
            self._token_request({"grant_type": "authorization_code", "code": urllib.parse.unquote(code.group(1)),
                                 "redirect_uri": urllib.parse.unquote(redirect.group(1)) if redirect else REDIRECT_URI,
                                 "code_verifier": urllib.parse.unquote(verifier.group(1))})

    def _token_request(self, form):
        basic = base64.b64encode(f"{self.data['client_id']}:{self.data['client_secret']}".encode()).decode()
        tok = json.loads(_http("POST", TOKEN_URL, data=urllib.parse.urlencode(form).encode(), headers={
            "Authorization": "Basic " + basic, "Accept": "application/json",
            "Content-Type": "application/x-www-form-urlencoded"}))
        self.data["access_token"] = tok["access_token"]
        # Refresh tokens rotate on every use: persist the new one immediately.
        self.data["refresh_token"] = tok.get("refresh_token") or self.data.get("refresh_token")
        self.data["expires_at"] = time.time() + int(tok.get("expires_in", 600))
        email = _jwt_claims(tok.get("id_token", "")).get("email")
        if email:
            self.data["email"] = email
        self._save()

    def access_token(self):
        with self._lock:
            if not self.connected:
                raise AuthError("Not connected to Read AI. Click 'Connect account'.")
            if time.time() < self.data.get("expires_at", 0) - 60:
                return self.data["access_token"]
            for attempt in range(3):
                try:
                    self._token_request({"grant_type": "refresh_token", "refresh_token": self.data["refresh_token"]})
                    return self.data["access_token"]
                except ApiError as e:
                    if e.status >= 500 and attempt < 2:
                        continue  # retry immediately with the same refresh token (grace period)
                    if e.status in (400, 401, 403):
                        self._clear_tokens()
                        raise AuthError("Read AI session expired. Click 'Connect account' to sign in again.") from None
                    raise
                except (urllib.error.URLError, TimeoutError, OSError):
                    if attempt < 2:
                        continue
                    raise

    def invalidate(self):
        with self._lock:
            self.data["expires_at"] = 0

    def _clear_tokens(self):
        for k in ("access_token", "refresh_token", "expires_at", "email"):
            self.data.pop(k, None)
        self._save()

    def disconnect(self):
        with self._lock:
            self._clear_tokens()


# ---------------------------------------------------------------- API client

class ReadAI:
    MIN_INTERVAL = 0.65  # API limit is 100 requests/minute per user

    def __init__(self, auth):
        self.auth = auth
        self._rl_lock = threading.Lock()
        self._last = 0.0

    def _throttle(self):
        with self._rl_lock:
            wait = self._last + self.MIN_INTERVAL - time.monotonic()
            if wait > 0:
                time.sleep(wait)
            self._last = time.monotonic()

    def _get(self, path, params=None):
        url = API_BASE + path + ("?" + urllib.parse.urlencode(params) if params else "")
        for attempt in range(6):
            self._throttle()
            try:
                return json.loads(_http("GET", url, timeout=180, headers={
                    "Authorization": "Bearer " + self.auth.access_token(), "Accept": "application/json"}))
            except ApiError as e:
                if e.status == 429:
                    retry_after = e.headers.get("Retry-After") if e.headers else None
                    time.sleep(float(retry_after) if retry_after else 20)
                    continue
                if e.status == 401 and attempt == 0:
                    self.auth.invalidate()
                    continue
                if e.status >= 500 and attempt < 3:
                    time.sleep(2 * (attempt + 1))
                    continue
                raise
        raise ApiError(429, "Rate limit retries exhausted")

    def iter_meeting_pages(self):
        cursor = None
        while True:
            params = [("limit", 10)] + ([("cursor", cursor)] if cursor else [])
            page = self._get("/v1/meetings", params)
            data = page.get("data") or []
            yield data
            if not page.get("has_more") or not data:
                return
            cursor = data[-1]["id"]

    def get_meeting(self, meeting_id, expand):
        return self._get("/v1/meetings/" + urllib.parse.quote(meeting_id), [("expand[]", f) for f in expand])


# ---------------------------------------------------------------- naming

_INVALID = re.compile(r'[<>:"/\\|?*\x00-\x1f]')


def safe_name(text, maxlen=120):
    text = re.sub(r"\s+", " ", _INVALID.sub(" ", text or "")).strip().rstrip(". ")
    return text[:maxlen].rstrip(". ") or "Untitled"


def meeting_dt(m):
    return datetime.fromtimestamp((m.get("start_time_ms") or 0) / 1000)


def duration_min(m):
    if m.get("start_time_ms") and m.get("end_time_ms"):
        return round((m["end_time_ms"] - m["start_time_ms"]) / 60000)
    return None


def assign_names(meetings):
    """Map meeting id -> 'DD-MMMM-YYYY - Title' ('/' is not allowed in Windows filenames).
    Same-day meetings with the same title get the start time appended."""
    base = {m["id"]: f"{meeting_dt(m):%d-%B-%Y} - {safe_name(m.get('title'))}" for m in meetings}
    counts = Counter(base.values())
    names = {}
    for m in meetings:
        name = base[m["id"]]
        if counts[name] > 1:
            name += f" ({meeting_dt(m):%H%M})"
        if name in names.values():
            name += f" ({m['id'][-6:]})"
        names[m["id"]] = name
    return names


# ---------------------------------------------------------------- client classification

FREE_MAIL = {"gmail.com", "googlemail.com", "outlook.com", "hotmail.com", "live.com", "msn.com", "yahoo.com",
             "yahoo.ca", "icloud.com", "me.com", "aol.com", "proton.me", "protonmail.com", "gmx.com",
             "shaw.ca", "rogers.com", "sympatico.ca", "telus.net", "bell.net", "resource.calendar.google.com"}
_SLD = {"co", "com", "org", "net", "gov", "ac", "edu"}


def domain_label(domain):
    labels = domain.lower().split(".")
    core = labels[-3] if len(labels) >= 3 and labels[-2] in _SLD else labels[-2] if len(labels) >= 2 else labels[0]
    return " ".join(w.capitalize() for w in re.split(r"[-_]", core) if w) or domain


def parse_rules(text):
    """'keyword = Client Name' per line; '#' starts a comment. Matched against titles and attendee emails."""
    rules = []
    for line in (text or "").splitlines():
        line = line.split("#", 1)[0].strip()
        if "=" in line:
            kw, client = (s.strip() for s in line.split("=", 1))
            if kw and client:
                rules.append((kw.lower(), client))
    return rules


class Classifier:
    def __init__(self, internal_domains, rules):
        self.internal = {d.strip().lower().lstrip("@") for d in internal_domains if d.strip()}
        self.rules = rules

    def _is_internal(self, domain):
        return any(domain == d or domain.endswith("." + d) for d in self.internal)

    def classify(self, m):
        title = (m.get("title") or "").lower()
        emails = [p["email"].lower() for p in m.get("participants") or [] if p.get("email")]
        for kw, client in self.rules:
            if kw in title or any(kw in e for e in emails):
                return client
        if not emails:
            return "Unsorted"
        domains = [e.rsplit("@", 1)[-1] for e in emails]
        external = Counter(d for d in domains if not self._is_internal(d) and d not in FREE_MAIL)
        if external:
            return domain_label(external.most_common(1)[0][0])
        return "Internal" if all(self._is_internal(d) for d in domains) else "Unsorted"


# ---------------------------------------------------------------- rendering

_TEXT_KEYS = ("title", "name", "heading", "text", "summary", "description", "action", "question", "topic", "content")


def _dict_line(d):
    parts = [str(d[k]) for k in _TEXT_KEYS if isinstance(d.get(k), (str, int, float)) and str(d[k]).strip()]
    for k in ("assignee", "owner", "speaker"):
        v = d.get(k)
        if isinstance(v, dict):
            v = v.get("name")
        if v:
            parts.append(f"({v})")
    return " — ".join(parts) if parts else json.dumps(d, ensure_ascii=False)


def _render(value):
    if value in (None, "", [], {}):
        return []
    if isinstance(value, (str, int, float, bool)):
        return [str(value)]
    if isinstance(value, list):
        return [f"- {item}" if not isinstance(item, (dict, list)) else f"- {_dict_line(item) if isinstance(item, dict) else json.dumps(item, ensure_ascii=False)}"
                for item in value]
    if isinstance(value, dict):
        lines = []
        for k, v in value.items():
            if isinstance(v, (dict, list)):
                lines.append(f"**{k.replace('_', ' ').title()}**")
                lines.extend(_render(v))
            else:
                lines.append(f"- **{k.replace('_', ' ').title()}**: {v}")
        return lines
    return [str(value)]


def render_report(m, client):
    dt = meeting_dt(m)
    out = [f"# {m.get('title') or 'Untitled'}", "",
           f"- **Date**: {dt:%d %B %Y, %H:%M}",
           f"- **Duration**: {duration_min(m) or '?'} min",
           f"- **Client**: {client}"]
    if m.get("platform"):
        out.append(f"- **Platform**: {m['platform']}")
    if (m.get("owner") or {}).get("name"):
        out.append(f"- **Owner**: {m['owner']['name']}")
    attendees = [p.get("name") or p.get("email") for p in m.get("participants") or [] if p.get("attended", True)]
    if attendees:
        out.append(f"- **Attendees**: {', '.join(a for a in attendees if a)}")
    if m.get("folders"):
        out.append(f"- **Read AI folders**: {', '.join(m['folders'])}")
    if m.get("report_url"):
        out.append(f"- **Read AI report**: {m['report_url']}")
    for field in REPORT_FIELDS:
        value = m.get(field)
        if value in (None, "", [], {}):
            continue
        out += ["", f"## {field.replace('_', ' ').title()}", ""]
        if field == "chapter_summaries" and isinstance(value, list):
            for ch in value:
                if isinstance(ch, dict):
                    out += [f"### {ch.get('title') or ch.get('heading') or 'Chapter'}",
                            str(ch.get("summary") or ch.get("description") or ch.get("text") or ""), ""]
                else:
                    out.append(f"- {ch}")
        else:
            out += _render(value)
    return "\n".join(out).rstrip() + "\n"


def render_transcript(t, meeting_start_ms):
    if isinstance(t, str):
        return t
    if not isinstance(t, dict):
        return json.dumps(t, ensure_ascii=False, indent=2)
    turns = t.get("turns") or []
    if not turns:
        return t.get("text") or ""
    # The API returns turns newest-first; write them in speaking order.
    turns = sorted(turns, key=lambda turn: turn.get("start_time_ms") or 0)
    lines = []
    for turn in turns:
        speaker = (turn.get("speaker") or {}).get("name") or "Unknown"
        start = turn.get("start_time_ms")
        if isinstance(start, (int, float)):
            offset = (start - meeting_start_ms if start > 1e12 and meeting_start_ms else start) / 1000
            h, rem = divmod(int(max(offset, 0)), 3600)
            stamp = f"[{h:02d}:{rem // 60:02d}:{rem % 60:02d}] "
        else:
            stamp = ""
        lines.append(f"{stamp}{speaker}: {turn.get('text', '')}")
    return "\n".join(lines) + "\n"


def find_url(value):
    """recording_download's exact shape isn't documented: accept a URL string or the first URL inside it."""
    if isinstance(value, str):
        return value if value.startswith(("http://", "https://")) else None
    if isinstance(value, dict):
        for k in ("url", "download_url", "href", "signed_url", "link"):
            if isinstance(value.get(k), str) and value[k].startswith("http"):
                return value[k]
        value = list(value.values())
    if isinstance(value, list):
        for v in value:
            u = find_url(v)
            if u:
                return u
    return None


# ---------------------------------------------------------------- export

@dataclass
class ExportOptions:
    out_dir: str
    recording: bool = True
    report: bool = True
    transcript: bool = True
    raw_json: bool = False
    client_folders: bool = True


def _write_text(path, text):
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8", newline="\n") as f:
        f.write(text)
    os.replace(tmp, path)


def _existing_media(folder, name):
    for ext in MEDIA_EXTS:
        p = os.path.join(folder, name + ext)
        if os.path.exists(p):
            return p
    return None


def download_file(url, dest_noext, auth=None, progress=None, cancel=None):
    headers = {}
    host = urllib.parse.urlparse(url).hostname or ""
    if auth and (host == "read.ai" or host.endswith(".read.ai")):
        headers["Authorization"] = "Bearer " + auth.access_token()  # never send the token to third-party hosts
    req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT, **headers})
    with urllib.request.urlopen(req, timeout=60) as resp:
        ext = os.path.splitext(urllib.parse.urlparse(resp.geturl()).path)[1].lower()
        if ext not in MEDIA_EXTS:
            ext = CONTENT_TYPE_EXTS.get(resp.headers.get_content_type(), ".mp4")
        total = int(resp.headers.get("Content-Length") or 0)
        final, part = dest_noext + ext, dest_noext + ext + ".part"
        done = 0
        try:
            with open(part, "wb") as f:
                while True:
                    if cancel is not None and cancel.is_set():
                        raise Cancelled()
                    chunk = resp.read(1024 * 1024)
                    if not chunk:
                        break
                    f.write(chunk)
                    done += len(chunk)
                    if progress:
                        progress(done, total)
        except BaseException:
            try:
                os.remove(part)
            except OSError:
                pass
            raise
    os.replace(part, final)
    return final


def find_ffmpeg():
    here = os.path.dirname(os.path.abspath(__file__))
    for p in (shutil.which("ffmpeg"), os.path.join(here, "ffmpeg.exe"), r"C:\ProgramData\chocolatey\bin\ffmpeg.exe"):
        if p and os.path.exists(p):
            return p
    return None


def is_fragmented_mp4(path):
    """Read AI serves fragmented MP4 (moof/mdat segments, duration 0 in the header). Desktop players can't seek
    in those, so they get remuxed. Only the top-level box headers are read."""
    if os.path.splitext(path)[1].lower() not in (".mp4", ".m4a", ".mov"):
        return False
    size = os.path.getsize(path)
    with open(path, "rb") as f:
        pos = 0
        while pos + 8 <= size:
            f.seek(pos)
            n, kind = struct.unpack(">I4s", f.read(8))
            if n == 1:
                n = struct.unpack(">Q", f.read(8))[0]
            elif n == 0:
                n = size - pos
            if kind == b"moof":
                return True
            if kind == b"mdat" or n < 8:
                return False
            pos += n
    return False


def make_seekable(path):
    """Losslessly remux a fragmented MP4 into a regular one with the index up front (no re-encoding).
    Returns True if remuxed; leaves the original untouched on failure."""
    ffmpeg = find_ffmpeg()
    if not ffmpeg:
        raise RuntimeError("ffmpeg not found (install it with: choco install ffmpeg)")
    tmp = path + ".remux" + os.path.splitext(path)[1]
    proc = subprocess.run([ffmpeg, "-hide_banner", "-loglevel", "error", "-y", "-i", path, "-map", "0", "-c", "copy",
                           "-movflags", "+faststart", tmp], capture_output=True, text=True,
                          creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    if proc.returncode != 0 or not os.path.exists(tmp) or os.path.getsize(tmp) < 0.9 * os.path.getsize(path):
        if os.path.exists(tmp):
            os.remove(tmp)
        raise RuntimeError(f"ffmpeg remux failed: {proc.stderr.strip()[:300]}")
    os.replace(tmp, path)
    return True


def _fix_recording(path, notes, label):
    if not is_fragmented_mp4(path):
        notes.append(label) if label else None
        return
    try:
        make_seekable(path)
        notes.append(label or "recording made seekable")
    except Exception as e:
        log.warning("Could not make %s seekable: %s", path, e)
        notes.append(f"{label or 'recording'} (not seekable: {e})")


def describe_shape(value):
    """Shape of a value without its contents, e.g. {url:str, expires_at:int} - safe to log."""
    if isinstance(value, dict):
        return "{" + ", ".join(f"{k}:{describe_shape(v)}" for k, v in value.items()) + "}"
    if isinstance(value, list):
        return f"[{describe_shape(value[0]) if value else ''}]×{len(value)}"
    return type(value).__name__


def _download_recording(api, m, field, stem, progress, cancel, notes):
    """Download links are short-lived signed URLs: if one is refused or drops, fetch a fresh link and retry."""
    for attempt in range(3):
        url = find_url(field)
        if not url:
            log.info("No recording URL for %s; recording_download shape: %s", m["id"], describe_shape(field))
            notes.append("no recording available" if field in (None, "", [], {})
                         else f"no recording link found in {describe_shape(field)}")
            return None
        try:
            path = download_file(url, stem, auth=api.auth, progress=progress, cancel=cancel)
            _fix_recording(path, notes, "recording")
            return path
        except urllib.error.HTTPError as e:
            log.warning("Recording download for %s failed: HTTP %s (attempt %d)", m["id"], e.code, attempt + 1)
            if e.code not in (401, 403, 404, 410) or attempt == 2:
                raise ApiError(e.code, f"recording download refused ({e.reason})") from None
        except (urllib.error.URLError, TimeoutError, ConnectionError) as e:
            log.warning("Recording download for %s interrupted: %s (attempt %d)", m["id"], e, attempt + 1)
            if attempt == 2:
                raise
        field = api.get_meeting(m["id"], ["recording_download"]).get("recording_download")


def export_meeting(api, m, name, client, opts, progress=None, cancel=None):
    """Export one meeting. Existing files are kept, so re-running only fills in what's missing.
    Returns (index_row, notes)."""
    if not m.get("end_time_ms"):
        raise ValueError("Meeting is still in progress")
    folder = os.path.join(opts.out_dir, safe_name(client)) if opts.client_folders else opts.out_dir
    os.makedirs(folder, exist_ok=True)
    stem = os.path.join(folder, name)
    report_path, transcript_path, json_path = stem + ".md", stem + " - Transcript.txt", stem + ".json"
    rec_path = _existing_media(folder, name)

    expand = []
    if opts.report and not os.path.exists(report_path):
        expand += REPORT_FIELDS
    if opts.transcript and not os.path.exists(transcript_path):
        expand.append("transcript")
    if opts.recording and not rec_path:
        expand.append("recording_download")
    if opts.raw_json and not os.path.exists(json_path):
        expand = list(dict.fromkeys(expand + REPORT_FIELDS + ["transcript", "recording_download"]))

    notes = []
    if opts.recording and rec_path:
        _fix_recording(rec_path, notes, None)  # recordings downloaded before seek-fixing existed
    if expand:
        full = api.get_meeting(m["id"], expand)
        if opts.report and not os.path.exists(report_path):
            _write_text(report_path, render_report(full, client))
            notes.append("report")
        if opts.transcript and not os.path.exists(transcript_path):
            if full.get("transcript"):
                _write_text(transcript_path, render_transcript(full["transcript"], full.get("start_time_ms") or 0))
                notes.append("transcript")
            else:
                notes.append("no transcript available")
        if opts.raw_json and not os.path.exists(json_path):
            _write_text(json_path, json.dumps(full, ensure_ascii=False, indent=2))
        if opts.recording and not rec_path:
            rec_path = _download_recording(api, m, full.get("recording_download"), stem, progress, cancel, notes)
    elif not notes:
        notes.append("already exported")

    dt = meeting_dt(m)
    rel = lambda p: os.path.relpath(p, opts.out_dir) if p and os.path.exists(p) else ""
    row = {"meeting_id": m["id"], "date": f"{dt:%Y-%m-%d}", "time": f"{dt:%H:%M}", "title": m.get("title") or "",
           "client": client, "read_ai_folders": "; ".join(m.get("folders") or []),
           "duration_min": duration_min(m) or "", "platform": m.get("platform") or "",
           "recording_file": rel(rec_path), "report_file": rel(report_path),
           "transcript_file": rel(transcript_path), "report_url": m.get("report_url") or "",
           "exported_at": datetime.now().strftime("%Y-%m-%d %H:%M")}
    return row, notes


def read_index(out_dir):
    try:
        with open(os.path.join(out_dir, INDEX_NAME), encoding="utf-8-sig", newline="") as f:
            return {r["meeting_id"]: r for r in csv.DictReader(f) if r.get("meeting_id")}
    except FileNotFoundError:
        return {}


def update_index(out_dir, rows):
    """Merge rows into the CSV index (opens cleanly in Excel)."""
    index = read_index(out_dir)
    for r in rows:
        index[r["meeting_id"]] = r
    path = os.path.join(out_dir, INDEX_NAME)
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8-sig", newline="") as f:
        w = csv.DictWriter(f, fieldnames=INDEX_COLUMNS, extrasaction="ignore")
        w.writeheader()
        w.writerows(sorted(index.values(), key=lambda r: (r.get("date", ""), r.get("time", "")), reverse=True))
    os.replace(tmp, path)


# ---------------------------------------------------------------- folder re-index

_FIELD = re.compile(r"^- \*\*(.+?)\*\*: (.*)$")
_STAMP = re.compile(r"^\[(\d\d):(\d\d):(\d\d)\] ")
_ULID = re.compile(r"[0-9A-HJKMNP-TV-Z]{26}")


def parse_report(path):
    """Read back a report .md written by render_report: (title, header fields, {section: text})."""
    title, fields, sections, cur = None, {}, {}, None
    with open(path, encoding="utf-8") as f:
        for line in f:
            line = line.rstrip("\n")
            if line.startswith("# ") and title is None:
                title = line[2:].strip()
            elif line.startswith("## "):
                cur = line[3:].strip()
                sections[cur] = []
            elif cur is None:
                m = _FIELD.match(line)
                if m:
                    fields[m.group(1)] = m.group(2).strip()
            else:
                sections[cur].append(line)
    return title, fields, {k: "\n".join(v).strip() for k, v in sections.items()}


_EMAIL = re.compile(r"[\w.+-]+@([\w-]+(?:\.[\w-]+)+)")


def _redact(text):
    """Mask email addresses mentioned in meeting content (keeps the domain) so the index is safe to hand to an AI."""
    return _EMAIL.sub(lambda m: f"[email@{m.group(1)}]", text) if isinstance(text, str) else text


def _bullets(text):
    return [_redact(line[2:].strip()) for line in (text or "").splitlines() if line.startswith("- ")]


def fix_transcript_order(path):
    """Transcripts exported before the ordering fix are newest-first. Reverse a file only if every timestamped
    line goes backwards and there are no other lines, so running this twice is harmless. Returns True if fixed."""
    with open(path, encoding="utf-8") as f:
        lines = [line for line in f.read().splitlines() if line.strip()]
    stamps = []
    for line in lines:
        m = _STAMP.match(line)
        if not m:
            return False
        stamps.append(int(m.group(1)) * 3600 + int(m.group(2)) * 60 + int(m.group(3)))
    if len(stamps) < 2 or stamps[0] <= stamps[-1] or any(b > a for a, b in zip(stamps, stamps[1:])):
        return False
    _write_text(path, "\n".join(reversed(lines)) + "\n")
    return True


def _scan_folder(out_dir):
    """Group files on disk into meetings: {(folder, stem): {kind: absolute path}}."""
    groups = {}
    for root, dirs, files in os.walk(out_dir):
        dirs[:] = [d for d in dirs if not d.startswith(".")]
        for f in files:
            if f.endswith((".part", ".tmp")) or f in (INDEX_NAME, JSON_INDEX_NAME, MD_INDEX_NAME):
                continue
            if f.endswith(" - Transcript.txt"):
                stem, kind = f[:-len(" - Transcript.txt")], "transcript"
            else:
                stem, ext = os.path.splitext(f)
                kind = {".md": "report", ".json": "raw_json"}.get(ext.lower(),
                                                                  "recording" if ext.lower() in MEDIA_EXTS else None)
            if kind:
                groups.setdefault((os.path.relpath(root, out_dir), stem), {})[kind] = os.path.join(root, f)
    return groups


def rebuild_index(out_dir, cached_meetings, progress=None):
    """Re-index the export folder as it is now: the folder a meeting sits in is its client, deleted meetings drop
    out, and moved/renamed ones are picked up. Writes meetings_index.json, MEETINGS_INDEX.md and the CSV index.
    Attendee names and emails are left out; only their organisations' domains are listed."""
    cache = {m["id"]: m for m in cached_meetings if m.get("id")}
    by_name = {}
    for mid, n in assign_names(list(cache.values())).items():
        by_name.setdefault(n, []).append(mid)
    old_index = read_index(out_dir)
    groups = _scan_folder(out_dir)
    rel = lambda p: os.path.relpath(p, out_dir).replace("\\", "/") if p else None
    entries, reordered = [], 0
    for i, ((folder, stem), files) in enumerate(sorted(groups.items())):
        if progress:
            progress(i, len(groups))
        title, fields, sections = parse_report(files["report"]) if "report" in files else (None, {}, {})
        found = _ULID.search(fields.get("Read AI report", ""))
        mid = found.group(0) if found else (by_name.get(stem) or [None])[0]
        m = cache.get(mid, {})
        if "transcript" in files and fix_transcript_order(files["transcript"]):
            reordered += 1
        words = 0
        if "transcript" in files:
            with open(files["transcript"], encoding="utf-8") as f:
                words = sum(len(_STAMP.sub("", line).split(":", 1)[-1].split()) for line in f)
        if m.get("start_time_ms"):
            dt = meeting_dt(m)
        else:
            date_match = re.match(r"(\d{2}-[A-Za-z]+-\d{4})", stem)
            dt = datetime.strptime(date_match.group(1), "%d-%B-%Y") if date_match else None
        domains = sorted({p["email"].rsplit("@", 1)[-1].lower() for p in m.get("participants") or [] if p.get("email")})
        metrics = {}
        for line in _bullets(sections.get("Metrics")):
            mm = re.match(r"\*\*(.+?)\*\*: (.*)", line)
            if mm:
                metrics[mm.group(1).lower().replace(" ", "_")] = mm.group(2)
        duration = duration_min(m) if m else None
        if duration is None and re.match(r"\d+", fields.get("Duration", "")):
            duration = int(re.match(r"\d+", fields["Duration"]).group(0))
        entries.append({
            "id": mid,
            "title": _redact(title) or m.get("title") or re.sub(r"^\d{2}-[A-Za-z]+-\d{4} - ", "", stem),
            "date": f"{dt:%Y-%m-%d}" if dt else None,
            "time": f"{dt:%H:%M}" if dt and m.get("start_time_ms") else None,
            "duration_min": duration,
            "client": folder if folder != "." else "(root)",
            "read_ai_folders": m.get("folders") or [s.strip() for s in fields.get("Read AI folders", "").split(",") if s.strip()],
            "platform": m.get("platform") or fields.get("Platform"),
            "attendee_count": len(m.get("participants") or []) or None,
            "attendee_organizations": domains,
            "summary": _redact(sections.get("Summary")) or None,
            "chapters": [_redact(c) for c in re.findall(r"^### (.+)$", sections.get("Chapter Summaries", ""), re.M)],
            "action_items": _bullets(sections.get("Action Items")),
            "key_questions": _bullets(sections.get("Key Questions")),
            "topics": _bullets(sections.get("Topics")),
            "metrics": metrics,
            "transcript_words": words,
            "recording_mb": round(os.path.getsize(files["recording"]) / 1048576, 1) if "recording" in files else None,
            "files": {"recording": rel(files.get("recording")), "report": rel(files.get("report")),
                      "transcript": rel(files.get("transcript"))},
            "read_ai_url": fields.get("Read AI report") or m.get("report_url"),
        })
    entries.sort(key=lambda e: (e["date"] or "", e["time"] or ""), reverse=True)

    clients = {}
    for e in entries:
        c = clients.setdefault(e["client"], {"meetings": 0, "hours": 0.0, "first": e["date"], "last": e["date"]})
        c["meetings"] += 1
        c["hours"] = round(c["hours"] + (e["duration_min"] or 0) / 60, 1)
        c["first"] = min(filter(None, (c["first"], e["date"])), default=None)
        c["last"] = max(filter(None, (c["last"], e["date"])), default=None)
    clients = dict(sorted(clients.items(), key=lambda kv: (-kv[1]["meetings"], kv[0].lower())))
    data = {"generated_at": datetime.now().isoformat(timespec="seconds"), "root": os.path.abspath(out_dir),
            "paths_relative_to_root": True, "meeting_count": len(entries), "clients": clients, "meetings": entries}
    _write_text(os.path.join(out_dir, JSON_INDEX_NAME), json.dumps(data, ensure_ascii=False, indent=2))
    _write_text(os.path.join(out_dir, MD_INDEX_NAME), _render_md_index(data))

    now = datetime.now().strftime("%Y-%m-%d %H:%M")
    rows = [{"meeting_id": e["id"] or f"unknown:{e['files']['report'] or e['title']}", "date": e["date"] or "",
             "time": e["time"] or "", "title": e["title"], "client": e["client"],
             "read_ai_folders": "; ".join(e["read_ai_folders"]), "duration_min": e["duration_min"] or "",
             "platform": e["platform"] or "", "recording_file": (e["files"]["recording"] or "").replace("/", "\\"),
             "report_file": (e["files"]["report"] or "").replace("/", "\\"),
             "transcript_file": (e["files"]["transcript"] or "").replace("/", "\\"), "report_url": e["read_ai_url"] or "",
             "exported_at": old_index.get(e["id"] or "", {}).get("exported_at") or now} for e in entries]
    path = os.path.join(out_dir, INDEX_NAME)
    with open(path + ".tmp", "w", encoding="utf-8-sig", newline="") as f:
        w = csv.DictWriter(f, fieldnames=INDEX_COLUMNS)
        w.writeheader()
        w.writerows(rows)
    os.replace(path + ".tmp", path)

    kept = {e["id"] for e in entries}
    stats = {"meetings": len(entries), "clients": len(clients), "transcripts_reordered": reordered,
             "removed": len([k for k in old_index if k not in kept]),
             "unmatched": sum(1 for e in entries if not e["id"]),
             "missing_recording": sum(1 for e in entries if not e["files"]["recording"]),
             "missing_transcript": sum(1 for e in entries if not e["files"]["transcript"])}
    log.info("Rebuilt index: %s", stats)
    return stats


def _md_escape(text):
    return (text or "").replace("|", "\\|").replace("\n", " ")


def _render_md_index(data):
    total_hours = sum(c["hours"] for c in data["clients"].values())
    out = ["# Meeting Index", "",
           f"Generated {data['generated_at'].replace('T', ' ')} · {data['meeting_count']} meetings · "
           f"{len(data['clients'])} clients · {total_hours:,.0f} hours of recordings.", "",
           "Each meeting lists its date, length, a short summary, topics and links to the report (.md), "
           "transcript (.txt) and recording. File links are relative to this file. "
           "Machine-readable version: `meetings_index.json`.", "",
           "## Clients", "", "| Client | Meetings | Hours | First | Last |", "|---|---:|---:|---|---|"]
    for name, c in data["clients"].items():
        out.append(f"| [{_md_escape(name)}](#{re.sub(r'[^a-z0-9 -]', '', name.lower()).replace(' ', '-')}) | "
                   f"{c['meetings']} | {c['hours']:g} | {c['first'] or ''} | {c['last'] or ''} |")
    by_client = {}
    for e in data["meetings"]:
        by_client.setdefault(e["client"], []).append(e)
    for name in data["clients"]:
        out += ["", f"## {name}", ""]
        for e in by_client[name]:
            head = f"### {e['date'] or 'Undated'}"
            if e["time"]:
                head += f" {e['time']}"
            head += f" — {e['title']}"
            if e["duration_min"]:
                head += f" ({e['duration_min']} min)"
            out.append(head)
            if e["summary"]:
                summary = re.sub(r"\s+", " ", e["summary"])
                cut = summary[:400]
                if len(summary) > 400:
                    cut = cut[:cut.rfind(" ")] + "…"
                out.append(cut)
            if e["topics"]:
                out.append(f"- **Topics**: {', '.join(e['topics'][:8])}")
            if e["action_items"]:
                out.append(f"- **Action items**: {len(e['action_items'])}")
            links = [f"[{label}](<{e['files'][key]}>)" for key, label in
                     (("report", "report"), ("transcript", "transcript"), ("recording", "recording"))
                     if e["files"][key]]
            if links:
                out.append(f"- **Files**: {' · '.join(links)}")
            out.append("")
    return "\n".join(out).rstrip() + "\n"


# ---------------------------------------------------------------- settings & cache

def _json_load(name, default):
    try:
        with open(os.path.join(APP_DIR, name), encoding="utf-8") as f:
            return json.load(f)
    except (FileNotFoundError, json.JSONDecodeError):
        return default


def _json_save(name, data):
    os.makedirs(APP_DIR, exist_ok=True)
    path = os.path.join(APP_DIR, name)
    with open(path + ".tmp", "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False)
    os.replace(path + ".tmp", path)


def load_settings():
    return _json_load("settings.json", {})


def save_settings(s):
    _json_save("settings.json", s)


def load_cache():
    return _json_load("meetings_cache.json", [])


def save_cache(meetings):
    _json_save("meetings_cache.json", meetings)
