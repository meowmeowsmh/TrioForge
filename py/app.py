# app.py – chat + notes + cork board + integrated weather toast (performance-optimized)
# PEP 810 lazy imports, in the forward-compatible form.
#
# On Python 3.15+ these modules load on FIRST USE instead of at import time. On
# 3.12-3.14 the assignment is an ordinary module-level name that nothing reads, so
# the imports stay eager exactly as they were - no behaviour change, no syntax
# error. The 3.15-only `lazy import x` statement would be a SyntaxError on every
# older interpreter and would stop the app from starting at all.
#
# `-X importtime` says `requests` costs ~22 ms and `psutil` is not free either, and
# neither is needed to BUILD the app object. Flask and the blueprints below ARE
# used at import time (`app = Flask(...)`, `register_blueprint(...)`), so they stay
# deliberately eager: a lazy import that is used immediately buys nothing.
__lazy_modules__ = ["requests", "psutil"]

from flask import Flask, request, jsonify, Response, redirect, session, send_file
import secrets
from flask_compress import Compress
import requests
import hashlib
import base64
import os
import json as std_json
import sys
import shutil
from datetime import datetime
import uuid
import psutil
import subprocess
import re
import urllib.request
import platform
import random
import time
from functools import lru_cache, wraps
from concurrent.futures import ThreadPoolExecutor
import threading
import sqlite3
import csv
import logging
from logging.handlers import RotatingFileHandler
from io import StringIO
from typing import Dict, List, Optional

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s %(levelname)-8s %(name)s: %(message)s",
    datefmt="%Y-%m-%d %H:%M:%S",
)
logger = logging.getLogger(__name__)


from port_util import choose_port
from proc_util import hidden_flags as _no_window, install_hidden_consoles, kill_children

install_hidden_consoles()


# ── Try orjson ──
try:
    import orjson
    def json_dumps(obj):
        return orjson.dumps(obj).decode('utf-8')
    def json_dumps_pretty(obj):
        return orjson.dumps(obj, option=orjson.OPT_INDENT_2).decode('utf-8')
    def json_loads(s):
        return orjson.loads(s)
    logger.info("Using orjson for faster JSON")
except ImportError:
    json_dumps = std_json.dumps
    def json_dumps_pretty(obj):
        return std_json.dumps(obj, ensure_ascii=False, indent=2)
    json_loads = std_json.loads
    logger.info("Using standard json (install orjson for better performance)")

import common
from paths import root_path
import backup_store
import llamacpp_service
import voice_service

# ── Server log file (tailable from the in-app Logs viewer) ──
# Written in addition to stderr so the UI can show the server log live,
# without needing a terminal / VS Code open.
_SERVER_LOG_PATH = root_path("logs", "server.log")
os.makedirs(os.path.dirname(_SERVER_LOG_PATH), exist_ok=True)


class _RedactSecretsFilter(logging.Filter):
    """Mask API keys before anything is written to a log.

    The UI sends some keys as query parameters (e.g. `/deepseek/status?api_key=sk-…`),
    and werkzeug logs the full request line — so keys used to land in
    `logs/server.log` in plaintext. Logs get shared for debugging, so redact them.
    """

    _PAT = re.compile(
        r'((?:api[_-]?key|apikey|token|access[_-]?token|auth|password|secret)["\']?\s*[=:]\s*["\']?)'
        r'([A-Za-z0-9_\-\.]{8,})',
        re.IGNORECASE,
    )
    _BEARER = re.compile(r'(Bearer\s+)([A-Za-z0-9_\-\.]{8,})', re.IGNORECASE)

    @classmethod
    def _clean(cls, text):
        text = cls._PAT.sub(r'\1***REDACTED***', text)
        return cls._BEARER.sub(r'\1***REDACTED***', text)

    def filter(self, record):
        try:
            if isinstance(record.msg, str) and ('=' in record.msg or ':' in record.msg):
                record.msg = self._clean(record.msg)
            if record.args:
                if isinstance(record.args, dict):
                    record.args = {k: (self._clean(v) if isinstance(v, str) else v)
                                   for k, v in record.args.items()}
                elif isinstance(record.args, tuple):
                    record.args = tuple(
                        self._clean(a) if isinstance(a, str) else a for a in record.args
                    )
        except Exception:
            pass  # never let redaction break logging
        return True


_redactor = _RedactSecretsFilter()
_server_log_handler = RotatingFileHandler(
    _SERVER_LOG_PATH, maxBytes=5 * 1024 * 1024, backupCount=2, encoding="utf-8"
)
_server_log_handler.addFilter(_redactor)
_server_log_handler.setFormatter(logging.Formatter(
    "%(asctime)s %(levelname)-8s %(name)s: %(message)s", datefmt="%Y-%m-%d %H:%M:%S"
))
logging.getLogger().addHandler(_server_log_handler)
# Also redact what werkzeug prints straight to stderr (the terminal), and any
# message logged through the werkzeug logger.
logging.getLogger("werkzeug").addFilter(_redactor)
logging.getLogger().addFilter(_redactor)

# ── Imports ──
from providers.llm_providers import (
    OllamaProvider,
    LlamaCppProvider,
    HuggingFaceProvider,
    GroqProvider,
    DeepSeekProvider,
    ClaudeProvider,
    OpenRouterProvider,
    GeminiProvider,
    CerebrasProvider,
    NvidiaNimProvider,
    RequestyProvider,
    TokenHubProvider,
    AlibabaModelStudioProvider,
    OpenAICompatProvider,
    FREE_PROVIDER_CATALOG,
    model_supports_vision,
    VISION_MODELS,
    describe_or_extract_file,
    sanitize_api_key,
    ProviderError,
    deepseek_reasoning_effort,
)
from features.notes import notes_bp, upsert_note
from features.cork_board import corkboard_bp, upsert_pin, add_link
from features.viewer import setup_viewer
from features.obsidian_ai import obsidian_bp
from features.screen_ask import screen_bp
from features.openai_api import openai_bp
from features.model_browser import models_bp
from features.browser_choice import browser_bp, open_url as open_in_browser
from features.design import design_bp
from features.extensions_api import extensions_bp
import personas
import comfyui_service
import rag
import plugin_loader
import skills_loader
import mcp_client
import extensions
import setup_check
import edits_store
import video_to_text
import neural_voice

# NVML is imported AND initialised lazily - both steps are expensive and neither is
# needed on most starts. Importing pynvml costs ~75 ms (it is a deprecation shim that
# pulls in _pynvml), and nvmlInit() costs another ~0.75 s on Windows while it loads
# the driver library. Together that was ~10% of startup, paid by every user - including
# everyone with no NVIDIA card at all. `pynvml` stays a module global so the VRAM call
# sites below work normally once nvml_available() has returned True.
pynvml = None
_nvml_state = None


def nvml_available() -> bool:
    """True when NVML answers. Imports and initialises it on first call, then caches."""
    global pynvml, _nvml_state
    if _nvml_state is None:
        try:
            import pynvml as _pynvml
            _pynvml.nvmlInit()
            pynvml = _pynvml
            _nvml_state = True
        except Exception:
            _nvml_state = False
    return _nvml_state

app = Flask(__name__, static_folder=root_path("static"))
app.config['MAX_CONTENT_LENGTH'] = 25 * 1024 * 1024  # 25 MB request body cap (uploads + chat JSON)


@app.before_request
def _allow_streamed_attachment_upload():
    """Lift the 25 MB body cap for the streaming upload route only.

    That route writes the body straight to disk in 1 MB chunks, so it needs no cap;
    everything else keeps it, because a JSON body is held in memory.
    """
    if request.path == '/api/attach/upload':
        try:
            # NOTE: setting this to None does NOT remove the limit - Flask then falls
            # back to the MAX_CONTENT_LENGTH config, i.e. the 25 MB cap being lifted.
            # A real ceiling has to be set instead.
            request.max_content_length = 16 * 1024 * 1024 * 1024
        except Exception:
            pass

Compress(app)
app.register_blueprint(notes_bp)
app.register_blueprint(corkboard_bp)
app.register_blueprint(obsidian_bp)
app.register_blueprint(screen_bp)
app.register_blueprint(openai_bp)
app.register_blueprint(models_bp)
app.register_blueprint(browser_bp)
app.register_blueprint(design_bp)
app.register_blueprint(extensions_bp)

# ── Plugins (loaded best-effort at startup) ──
try:
    plugin_loader.load_all(app)
except Exception as _plugin_exc:
    logger.warning("Plugin loading failed: %s", _plugin_exc)

# ── Skills: Markdown instruction packs (no register hook, nothing to inject) ──
try:
    skills_loader.load_all()
except Exception as _skill_exc:
    logger.warning("Skill loading failed: %s", _skill_exc)

# ── MCP servers (connect in the background; a first npx run can be slow) ──
try:
    mcp_client.load_all()
except Exception as _mcp_exc:
    logger.warning("MCP loading failed: %s", _mcp_exc)

# ── Live-coding edits: load persisted edits so the panel survives restarts ──
try:
    edits_store.init()
except Exception as _edits_exc:
    logger.warning("edits_store init failed: %s", _edits_exc)

# ── Lightweight per-IP rate limiting ──
_rate_limit_lock = threading.Lock()
_rate_limit_buckets = {}

def rate_limited(max_per_minute=20):
    def decorator(fn):
        @wraps(fn)
        def wrapped(*args, **kwargs):
            ip = request.headers.get('X-Forwarded-For', request.remote_addr) or 'unknown'
            now = time.time()
            with _rate_limit_lock:
                bucket = _rate_limit_buckets.setdefault(ip, [])
                bucket[:] = [t for t in bucket if now - t < 60]
                if len(bucket) >= max_per_minute:
                    return jsonify({
                        "error": f"Rate limit exceeded ({max_per_minute}/min). Please slow down."
                    }), 429
                bucket.append(now)
                # Bound memory: drop IPs whose 60s window is now empty.
                if len(_rate_limit_buckets) > 10_000:
                    for stale_ip in [k for k, v in _rate_limit_buckets.items() if not v]:
                        del _rate_limit_buckets[stale_ip]
            return fn(*args, **kwargs)
        return wrapped
    return decorator

@app.after_request
def _add_security_headers(response):
    response.headers['X-Content-Type-Options'] = 'nosniff'
    # SAMEORIGIN, not DENY: the chat shell embeds /notes and /corkboard in a frame
    # so that switching tabs does not reload the document (which is what used to
    # drop fullscreen). Other sites still cannot frame the app, so the
    # clickjacking protection is intact.
    response.headers['X-Frame-Options'] = 'SAMEORIGIN'
    response.headers['Referrer-Policy'] = 'no-referrer'
    return response


# ── Host mode: a password gate for instances other people can reach ──────────
# TrioForge has no accounts by design, which is fine while it is only listening on
# your own machine. The moment it is on the LAN, behind a tunnel, or in a
# container that others can open, it needs a door. Set TRIOFORGE_PASSWORD (or run
# the launcher with --host, which generates one for you and prints the link) and
# every page and API call asks for it first.
HOST_PASSWORD = os.environ.get("TRIOFORGE_PASSWORD", "").strip()
HOST_SESSION_KEY = "trio_host_ok"

# Reachable without the password: the gate itself, the launcher's health check,
# the PWA plumbing, and static assets (needed to draw the login page).
_HOST_OPEN_PATHS = ("/login", "/logout", "/api/ping", "/manifest.webmanifest",
                    "/sw.js", "/favicon.ico")

# Routes that return data rather than a page: answer them with 401 + JSON instead
# of handing back the login HTML, so a client never tries to parse it as data.
_HOST_JSON_PREFIXES = ("/api/", "/conversations", "/messages", "/providers",
                       "/resources", "/deepseek", "/check_vision",
                       # Media: without this a password-gated instance answered a
                       # video request with the login PAGE, so the player got HTML.
                       "/json_configuration/attachments/",
                       # Uploads are user content and now require the password (see the
                       # gate). An <img>/<audio> tag cannot show a login page, so these
                       # get 401 rather than HTML, exactly like the attachments above.
                       "/static/uploads/")


def _host_gate_on() -> bool:
    return bool(HOST_PASSWORD)


def _host_secret() -> str:
    """A stable signing key, kept beside the other local data."""
    path = root_path("json_configuration", ".host_secret")
    try:
        if os.path.isfile(path):
            with open(path, "r", encoding="utf-8") as fh:
                value = fh.read().strip()
            if len(value) >= 32:
                return value
        value = secrets.token_hex(32)
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "w", encoding="utf-8") as fh:
            fh.write(value)
        return value
    except Exception:
        return secrets.token_hex(32)


app.secret_key = _host_secret()


def _host_login_page(error: str = "", next_url: str = "/") -> str:
    """On-brand, dependency-free login page."""
    # `next` comes from the query string and is written into an HTML attribute, so
    # it must be escaped: /login?next=/"><script>… is served WITHOUT the password
    # (login is a host-open path), and unescaped it breaks out of value="…".
    from html import escape
    next_url = escape(next_url)
    err = ('<p style="color:#f85149;margin:0 0 14px">{}</p>'.format(error)) if error else ""
    return """<!DOCTYPE html>
<html lang="en"><head><meta charset="UTF-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>TrioForge — sign in</title>
<link rel="icon" href="/static/logo/favicon.png">
<style>
  body{margin:0;min-height:100vh;display:flex;align-items:center;justify-content:center;
       background:#0b0d12;color:#e6edf3;font-family:-apple-system,BlinkMacSystemFont,"Segoe UI",Roboto,sans-serif}
  .card{background:#12151d;border:1px solid rgba(255,255,255,.09);border-radius:14px;
        padding:30px 32px;width:min(380px,92vw)}
  img{height:30px;display:block;margin:0 auto 18px}
  h1{font-size:16px;font-weight:600;margin:0 0 6px;text-align:center}
  p.sub{color:#9aa4b2;font-size:13.5px;margin:0 0 18px;text-align:center}
  input{width:100%%;box-sizing:border-box;padding:12px 14px;border-radius:9px;border:1px solid #2b3240;
        background:#0a0c11;color:#e6edf3;font-size:15px;margin-bottom:12px}
  button{width:100%%;padding:12px;border:0;border-radius:9px;font-weight:650;font-size:15px;cursor:pointer;
         background:linear-gradient(135deg,#ff7a2f,#ff9a4d);color:#1a0e05}
  .hint{color:#6e7784;font-size:12px;margin-top:14px;text-align:center}
</style></head>
<body>
  <form class="card" method="post" action="/login">
    <img src="/static/logo/wordmark.png" alt="TrioForge">
    <h1>This TrioForge is hosted</h1>
    <p class="sub">Enter the password the host gave you.</p>
    %s
    <input type="password" name="password" placeholder="Password" autofocus autocomplete="current-password">
    <input type="hidden" name="next" value="%s">
    <button type="submit">Sign in</button>
    <p class="hint">TrioForge stays on this machine — signing in only unlocks the workspace.</p>
  </form>
</body></html>""" % (err, next_url)


@app.before_request
def _host_password_gate():
    """Ask for the password on every page and API call while host mode is on."""
    if not _host_gate_on():
        return None
    path = request.path or "/"
    # Static assets have to load before anyone has signed in, or the login page cannot be
    # drawn. Uploads are a different thing: /static/uploads/ holds USER CONTENT - note and
    # corkboard images, generated media - so exempting the whole of /static/ served every
    # uploaded file to an unauthenticated request on a shared instance. Confirmed with a
    # test client before this change: an uploaded .wav answered 200 with 121 KB of audio
    # and no session cookie.
    if path.startswith("/viewer/static/"):
        return None
    if path.startswith("/static/") and not path.startswith("/static/uploads/"):
        return None
    if path in _HOST_OPEN_PATHS:
        return None
    if session.get(HOST_SESSION_KEY) is True:
        return None
    if request.path.startswith("/api/") or request.method != "GET":
        return jsonify({"error": "password required", "login": "/login"}), 401
    if path.startswith(_HOST_JSON_PREFIXES):
        return jsonify({"error": "password required", "login": "/login"}), 401
    return Response(_host_login_page(next_url=path), mimetype="text/html"), 200


# ── CSRF: a state-changing request must carry this session's token ───────────
# Without this, any page on another origin could POST to a password-gated
# instance using the browser's cookie — deleting chats, editing notes, moving
# pins — and the host gate would never see it, because the cookie is what it
# checks. (Local-only installs are near-harmless; host mode is not, which is why
# this exists.)
#
# Deliberately exempt, and why:
#   * /v1/   — the OpenAI-compatible API. Its callers are scripts holding an API
#              key, not a browser, so they have no session and no token to send.
#   * the rest of _CSRF_EXEMPT_PATHS — /login and /logout run BEFORE a session
#              exists, so there is nothing to compare against yet; /api/ping is
#              the launcher's unauthenticated health check; /api/csrf hands out
#              the token itself.
# A token may arrive as the X-CSRF-Token header, a form field, or a JSON field —
# the last two because navigator.sendBeacon cannot set a header at all.
CSRF_SESSION_KEY = "_csrf"
CSRF_HEADER = "X-CSRF-Token"
_CSRF_EXEMPT_PATHS = frozenset(("/login", "/logout", "/api/ping", "/api/csrf"))
_CSRF_EXEMPT_PREFIXES = ("/v1/",)
_CSRF_SAFE_METHODS = frozenset(("GET", "HEAD", "OPTIONS", "TRACE"))


def csrf_token() -> str:
    """This session's CSRF token, created once and then reused."""
    token = session.get(CSRF_SESSION_KEY)
    if not token:
        token = secrets.token_urlsafe(32)
        session[CSRF_SESSION_KEY] = token
    return token


@app.route("/api/csrf")
def _csrf_route():
    """Hand the browser its token.

    Safe to expose: the same-origin policy stops another site reading this
    response, and the token alone is useless without the session cookie.
    """
    return jsonify({"token": csrf_token()})


@app.before_request
def _csrf_protect():
    """Reject a state-changing request that does not carry the session token.

    Registered AFTER the password gate on purpose: an unsigned-in browser should
    be told to sign in (401), not handed a CSRF error it can do nothing about.
    """
    if request.method in _CSRF_SAFE_METHODS:
        return None
    path = request.path or "/"
    if path in _CSRF_EXEMPT_PATHS or path.startswith(_CSRF_EXEMPT_PREFIXES):
        return None
    sent = request.headers.get(CSRF_HEADER) or request.form.get("_csrf") or ""
    if not sent:
        sent = (request.get_json(silent=True) or {}).get("_csrf") or ""
    expected = session.get(CSRF_SESSION_KEY) or ""
    if expected and sent and secrets.compare_digest(str(sent), str(expected)):
        return None
    return jsonify({
        "error": "invalid or missing CSRF token",
        "hint": "GET /api/csrf and send the token back as X-CSRF-Token",
    }), 403


def _request_hostname():
    """The host this request was really addressed to, or None if it is not parseable.

    Parsed as an authority, never by splitting on the first colon: a lexical split
    returns a bogus prefix for "user:pass@host:port" or a non-numeric port, so a
    crafted Host could satisfy the allowlist. (A Strix scan found this; confirmed
    here - Host: evil.com:127.0.0.1 was served with 200.)

    Werkzeug hands back an EMPTY request.host for a malformed authority, and the first
    version of this check treated that as "nothing to compare, allow it" - i.e. it
    trusted precisely the input it could not understand. Anything unparseable, or
    carrying userinfo or a non-numeric port, is now treated as hostile.
    """
    from urllib.parse import urlparse
    raw = (request.host or "").strip()
    if not raw or "@" in raw:
        return None
    try:
        parsed = urlparse("//" + raw)
        host = (parsed.hostname or "").lower()
        port = parsed.port                      # ValueError if the port is not numeric
    except Exception:
        return None
    if not host:
        return None
    if port is not None and not 0 < port < 65536:
        return None
    return host


@app.before_request
def _canonicalise_loopback_host():
    """Send localhost to 127.0.0.1, so there is only ever ONE origin.

    A browser treats https://localhost:5003 and https://127.0.0.1:5003 as different
    origins: separate localStorage, separate service worker registration, separate HTTP
    cache. A stylesheet or theme loader cached under one of them keeps being served under
    the other, which is exactly how one URL behaved correctly while the other kept showing
    an old, half-switched theme - "this link is doing it correct but this one is not".

    Only navigation is redirected - never /api/, /static/ or media - so nothing a script
    fetches is silently re-routed.
    """
    try:
        if request.method != "GET":
            return None
        if "text/html" not in (request.headers.get("Accept") or ""):
            return None
        for skip in ("/api/", "/static/", "/json_configuration/", "/conversations/",
                     "/messages/", "/providers/"):
            if request.path.startswith(skip):
                return None
        if _host_gate_on():
            return None                     # exposed instance: whichever name works, works
        if (os.environ.get("TRIOFORGE_HOST") or "").strip() not in ("", "127.0.0.1", "localhost", "::1"):
            return None                     # deliberately bound to the network
        if (request.host or "").strip().lower().split(":")[0] != "localhost":
            return None
        target = request.host_url.replace("localhost", "127.0.0.1", 1) + request.path.lstrip("/")
        if request.query_string:
            target += "?" + request.query_string.decode("utf-8", "replace")
        return redirect(target, code=302)
    except Exception:
        return None


@app.before_request
def _validate_request_host():
    """Only answer to the host names this instance is legitimately reached by.

    Every other check can be defeated by DNS rebinding, because the browser is then
    talking to what it believes is the attacker's own origin: evil.com resolves to
    127.0.0.1, so the request arrives from the loopback, carries Host: evil.com and
    Origin: http://evil.com (which passes a same-origin test), and its responses are
    readable. Requiring a host name the app can really be reached by closes that.

    Only enforced for a local-only instance - a host-gated or deliberately exposed one
    is reached under whatever name the user chose (LAN IP, tunnel domain), and the
    password is the control there. Extra names can be allowed with
    TRIOFORGE_ALLOWED_HOSTS=myhost,otherhost.
    """
    if _host_gate_on():
        return None
    if (os.environ.get("TRIOFORGE_HOST") or "").strip() not in ("", "127.0.0.1", "localhost", "::1"):
        return None                     # deliberately bound to the network
    host = _request_hostname()
    if host is None:
        logger.warning("Refused a request with an unparseable Host header: %r", request.host)
        return jsonify({"error": "unexpected Host header"}), 403
    allowed = {"localhost", "127.0.0.1", "::1"}
    allowed |= {h.strip().lower()
                for h in (os.environ.get("TRIOFORGE_ALLOWED_HOSTS") or "").split(",")
                if h.strip()}
    if host in allowed:
        return None
    logger.warning("Refused a request with an unexpected Host header: %s", request.host)
    return jsonify({"error": "unexpected Host header"}), 403


@app.before_request
def _refuse_cross_site_requests():
    """Refuse state-changing requests that came from ANOTHER site.

    With no password the app listens on localhost - which every page you visit can
    reach. A cross-origin POST with Content-Type: text/plain is a "simple request",
    so the browser sends it without a CORS preflight, and these endpoints parse JSON
    whatever the content type says (get_json(force=True)) - so a random website could
    drive the app: send messages to your local model, or use the workspace tools.

    Browsers always send Origin on such a request, so anything that is not this same
    origin is refused. A request with no Origin at all is left alone so curl, scripts
    and the app's own fetch keep working - but when the browser tells us where it came
    from (Sec-Fetch-Site, sent by every modern browser) a cross-site value is refused
    even without Origin.

    Skipped in host mode (TRIOFORGE_PASSWORD): there the app is deliberately reached
    under whatever name the user chose (a LAN IP, a tunnel domain), and a reverse
    proxy (cloudflared, nginx) rewrites the Host header to its own upstream - so
    comparing Origin to Host refuses every same-origin browser request through the
    tunnel. The password gate + CSRF token are the real defenses in host mode.
    """
    if _host_gate_on():
        return None
    if request.method not in ("POST", "PUT", "PATCH", "DELETE"):
        return None
    origin = (request.headers.get("Origin") or "").strip()
    request_host = _request_hostname() or ""
    if not origin:
        site = (request.headers.get("Sec-Fetch-Site") or "").strip().lower()
        if site and site not in ("same-origin", "none"):
            logger.warning("Refused a cross-site %s to %s (Sec-Fetch-Site: %s)",
                           request.method, request.path, site)
            return jsonify({"error": "cross-site request refused"}), 403
        return None
    try:
        from urllib.parse import urlparse
        origin_host = (urlparse(origin).hostname or "").lower()
    except Exception:
        origin_host = ""
    if origin_host and request_host and origin_host == request_host:
        return None
    logger.warning("Refused a cross-site %s to %s (origin %s)",
                   request.method, request.path, origin)
    return jsonify({"error": "cross-site request refused"}), 403


@app.route('/login', methods=['GET', 'POST'])
def host_login():
    """Password gate for hosted instances (only active with TRIOFORGE_PASSWORD)."""
    if not _host_gate_on():
        return redirect("/")
    nxt = (request.form.get("next") or request.args.get("next") or "/").strip()
    if not nxt.startswith("/") or nxt.startswith("//"):
        nxt = "/"
    if request.method == "POST":
        supplied = (request.form.get("password") or "").strip()
        if supplied and secrets.compare_digest(supplied, HOST_PASSWORD):
            session[HOST_SESSION_KEY] = True
            session.permanent = True
            return redirect(nxt)
        return Response(_host_login_page("Wrong password.", nxt), mimetype="text/html"), 401
    return Response(_host_login_page(next_url=nxt), mimetype="text/html")


@app.route('/logout')
def host_logout():
    session.pop(HOST_SESSION_KEY, None)
    return redirect("/login")


DEFAULT_MODEL = "vaultbox/qwen3.5-uncensored:9b"
OLLAMA_BASE_URL = os.environ.get('OLLAMA_BASE_URL', 'http://127.0.0.1:11434')
CONVERSATIONS_FILE = root_path("json_configuration", "conversations.json")
MODEL_CONFIG_FILE = root_path("json_configuration", "model_config.json")
ATTACHMENTS_DIR = root_path("json_configuration", "attachments")
SQLITE_DIR = root_path("sqlite_data")
SQLITE_DB_PATH = os.path.join(SQLITE_DIR, "conversations.db")
WORKSPACES_DIR = root_path("json_configuration", "workspaces")
CURRENT_WORKSPACE_FILE = os.path.join(WORKSPACES_DIR, "current.txt")
if not os.path.exists(WORKSPACES_DIR):
    os.makedirs(WORKSPACES_DIR, exist_ok=True)

# duckduckgo_search is imported LAZILY. It drags in primp (a Rust HTTP client) and
# lxml, which together cost ~65 ms to import at startup - for optional web search,
# which most sessions never switch on. _ddgs() performs the import on first use and
# caches the class, so the cost is paid once, by the people who actually search.
_ddgs_cls = None
_ddgs_tried = False


def _ddgs():
    """The DDGS class, or None when duckduckgo-search is not installed."""
    global _ddgs_cls, _ddgs_tried
    if not _ddgs_tried:
        _ddgs_tried = True
        try:
            from duckduckgo_search import DDGS
            _ddgs_cls = DDGS
        except ImportError:
            _ddgs_cls = None
    return _ddgs_cls


def _search_available() -> bool:
    """True when web search can run (the old SEARCH_AVAILABLE flag, resolved lazily)."""
    return _ddgs() is not None


def _ddgs_search(query: str, max_results: int = 3) -> list:
    """One web search via DuckDuckGo's stable Lite/HTML scrapers.

    ddgs 8.1.x's public ``text()`` unconditionally forces the Bing backend (the
    source hard-codes ``backends = ["bing"]``), and its Bing scraper mis-parses the
    page into UNRELATED snippets — a query for a software release came back as
    TikTok coins / a German truck shop. The private ``_text_lite`` / ``_text_html``
    methods are the working scrapers, so they are called directly. An empty result
    beats a wrong answer.
    """
    cls = _ddgs()
    if cls is None:
        raise RuntimeError("web search unavailable (pip install duckduckgo-search)")
    client = cls()
    last_err = None
    for method_name in ("_text_lite", "_text_html"):
        method = getattr(client, method_name, None)
        if method is None:
            continue
        try:
            raw = method(query, None, None, max_results)
        except Exception as exc:  # noqa: BLE001 - signature drift / rate limit
            last_err = exc
            continue
        if raw:
            return list(raw)
    logger.warning("web search failed on lite + html scrapers: %s", last_err)
    return []

os.makedirs(os.path.dirname(CONVERSATIONS_FILE), exist_ok=True)
os.makedirs(os.path.dirname(MODEL_CONFIG_FILE), exist_ok=True)
os.makedirs(ATTACHMENTS_DIR, exist_ok=True)
os.makedirs(SQLITE_DIR, exist_ok=True)

# ── Model folders ──
# Always exist so a fresh `git clone` + run gives users a place to drop (or the
# ⬇ button to download) GGUFs — no manual mkdir.
for _capability_dir in ("models", "video_model", "universal_models_to_text"):
    os.makedirs(root_path(_capability_dir), exist_ok=True)

# ── SQLite ──
_sqlite_conn = sqlite3.connect(SQLITE_DB_PATH, check_same_thread=False)
_sqlite_lock = threading.Lock()
# Set True when the FTS5 full-text index is available (falls back to LIKE otherwise).
_FTS_OK = False

def _init_sqlite():
    global _FTS_OK
    with _sqlite_lock:
        # WAL / synchronous are unreliable on WSL /mnt/<drive> mounts (they throw
        # "disk I/O error"); apply each defensively and fall back to defaults.
        try:
            _sqlite_conn.execute("PRAGMA journal_mode=WAL;")
        except sqlite3.OperationalError:
            logger.warning("WAL journal mode unavailable; using default journal mode.")
        try:
            _sqlite_conn.execute("PRAGMA synchronous=NORMAL;")
        except sqlite3.OperationalError:
            logger.warning("synchronous=NORMAL unavailable; using default.")
        _sqlite_conn.execute("""
            CREATE TABLE IF NOT EXISTS messages (
                id              INTEGER PRIMARY KEY AUTOINCREMENT,
                conversation_id TEXT NOT NULL,
                role            TEXT NOT NULL,
                content         TEXT,
                attachments     TEXT,          -- JSON array: {"images":[...], "files":[...]}
                created_at      TEXT NOT NULL
            );
        """)
        _sqlite_conn.execute("""
            CREATE TABLE IF NOT EXISTS usage_stats (
                id                 INTEGER PRIMARY KEY AUTOINCREMENT,
                provider           TEXT NOT NULL,
                model              TEXT,
                session_id         TEXT,
                prompt_tokens      INTEGER DEFAULT 0,
                completion_tokens  INTEGER DEFAULT 0,
                cost               REAL DEFAULT 0,
                created_at         TEXT NOT NULL
            );
        """)
        cur = _sqlite_conn.cursor()
        cur.execute("PRAGMA table_info(messages)")
        columns = [col[1] for col in cur.fetchall()]
        if 'attachments' not in columns:
            _sqlite_conn.execute("ALTER TABLE messages ADD COLUMN attachments TEXT")

        # Every agent tool call, so "what did it actually do" is answerable from
        # the database and not only from the prose. Connectors, plugins, MCP
        # servers, skills and workspace tools all land here with their source
        # tagged, which is what makes a connector's use visible at all.
        _sqlite_conn.execute("""
            CREATE TABLE IF NOT EXISTS tool_calls (
                id              INTEGER PRIMARY KEY AUTOINCREMENT,
                conversation_id TEXT,
                tool            TEXT NOT NULL,
                source_kind     TEXT NOT NULL,   -- connector | plugin | mcp | skill | workspace
                source_id       TEXT,            -- gmail | obsidian | memory | ...
                arguments       TEXT,            -- JSON, secrets redacted
                ok              INTEGER NOT NULL DEFAULT 1,
                error           TEXT,
                result_preview  TEXT,
                duration_ms     INTEGER DEFAULT 0,
                created_at      TEXT NOT NULL
            );
        """)
        _sqlite_conn.execute("CREATE INDEX IF NOT EXISTS idx_tool_calls_conv ON tool_calls(conversation_id);")
        _sqlite_conn.execute("CREATE INDEX IF NOT EXISTS idx_tool_calls_tool ON tool_calls(tool);")
        _sqlite_conn.execute("CREATE INDEX IF NOT EXISTS idx_tool_calls_created ON tool_calls(created_at);")
        _sqlite_conn.execute("CREATE INDEX IF NOT EXISTS idx_messages_conv ON messages(conversation_id);")
        _sqlite_conn.execute("CREATE INDEX IF NOT EXISTS idx_messages_created ON messages(created_at);")

        # ── Full-text search (FTS5) over message content ──
        # External-content FTS table: space-efficient, and kept in sync by the
        # triggers below. If this SQLite build lacks FTS5 we degrade to LIKE.
        try:
            _sqlite_conn.execute(
                "CREATE VIRTUAL TABLE IF NOT EXISTS messages_fts USING fts5("
                "content, conversation_id UNINDEXED, role UNINDEXED, "
                "content='messages', content_rowid='id');"
            )
            _sqlite_conn.execute(
                "CREATE TRIGGER IF NOT EXISTS messages_fts_ai AFTER INSERT ON messages BEGIN "
                "INSERT INTO messages_fts(rowid, content, conversation_id, role) "
                "VALUES (new.id, new.content, new.conversation_id, new.role); END;"
            )
            _sqlite_conn.execute(
                "CREATE TRIGGER IF NOT EXISTS messages_fts_ad AFTER DELETE ON messages BEGIN "
                "INSERT INTO messages_fts(messages_fts, rowid, content, conversation_id, role) "
                "VALUES ('delete', old.id, old.content, old.conversation_id, old.role); END;"
            )
            _sqlite_conn.execute(
                "CREATE TRIGGER IF NOT EXISTS messages_fts_au AFTER UPDATE ON messages BEGIN "
                "INSERT INTO messages_fts(messages_fts, rowid, content, conversation_id, role) "
                "VALUES ('delete', old.id, old.content, old.conversation_id, old.role); "
                "INSERT INTO messages_fts(rowid, content, conversation_id, role) "
                "VALUES (new.id, new.content, new.conversation_id, new.role); END;"
            )
            # Is the INDEX actually populated? For an external-content FTS table
            # `SELECT count(*) FROM messages_fts` reads through to `messages`, so
            # it can't tell us. The shadow table `messages_fts_docsize` holds one
            # row per INDEXED document, so it's the honest signal. If the index is
            # empty while messages exist (fresh install, or an interrupted
            # rebuild), backfill it once.
            try:
                cur.execute("SELECT count(*) FROM messages_fts_docsize")
                indexed = cur.fetchone()[0]
            except sqlite3.OperationalError:
                indexed = 0
            cur.execute("SELECT count(*) FROM messages")
            n_msg = cur.fetchone()[0]
            if indexed == 0 and n_msg > 0:
                _sqlite_conn.execute("INSERT INTO messages_fts(messages_fts) VALUES('rebuild');")
                logger.info("Built full-text search index over %d existing message(s).", n_msg)
            _FTS_OK = True
        except sqlite3.OperationalError as e:
            _FTS_OK = False
            logger.warning("FTS5 unavailable (%s) — message search falls back to LIKE.", e)

        _sqlite_conn.commit()
_init_sqlite()

# ── Migration: move existing JSON messages to SQLite ──
def _migrate_json_to_sqlite():
    """One‑time copy of messages from conversations.json into SQLite,
       then strips the 'messages' key from the JSON file."""
    if not os.path.exists(CONVERSATIONS_FILE):
        return
    try:
        with open(CONVERSATIONS_FILE, "r", encoding="utf-8") as f:
            full_data = json_loads(f.read())
    except Exception:
        return
    migrated_any = False
    for cid, conv in full_data.items():
        with _sqlite_lock:
            cur = _sqlite_conn.cursor()
            cur.execute("SELECT COUNT(*) FROM messages WHERE conversation_id = ?", (cid,))
            if cur.fetchone()[0] > 0:
                continue
        msgs = conv.get("messages", [])
        if not msgs:
            continue
        for msg in msgs:
            role = msg.get("role")
            text = msg.get("text", "")
            images = msg.get("images", [])
            files = msg.get("files", [])
            stored_images = [{"name": im.get("name"), "file": im.get("file"), "mime": im.get("mime")} for im in images if im.get("file")]
            stored_files = [{"name": f.get("name"), "file": f.get("file"), "mime": f.get("mime")} for f in files if f.get("file")]
            attachments_json = std_json.dumps({"images": stored_images, "files": stored_files}) if (stored_images or stored_files) else None
            created_at = msg.get("ts", datetime.now().isoformat())
            with _sqlite_lock:
                _sqlite_conn.execute(
                    "INSERT INTO messages (conversation_id, role, content, attachments, created_at) VALUES (?, ?, ?, ?, ?)",
                    (cid, role, text, attachments_json, created_at)
                )
                _sqlite_conn.commit()
        migrated_any = True
    if migrated_any:
        for cid in full_data:
            if "messages" in full_data[cid]:
                del full_data[cid]["messages"]
        with open(CONVERSATIONS_FILE, "w", encoding="utf-8") as f:
            f.write(json_dumps_pretty(full_data))
        logger.info("Migration: messages moved to SQLite and stripped from JSON.")
    else:
        logger.info("Migration: no new messages to move.")

_migrate_json_to_sqlite()

# ── Create JSON files if missing ──
if not os.path.exists(CONVERSATIONS_FILE):
    with open(CONVERSATIONS_FILE, "w", encoding="utf-8") as f:
        std_json.dump({}, f, ensure_ascii=False, indent=2)
if not os.path.exists(MODEL_CONFIG_FILE):
    with open(MODEL_CONFIG_FILE, "w", encoding="utf-8") as f:
        std_json.dump({"model": DEFAULT_MODEL}, f, ensure_ascii=False, indent=2)

# ── SSL ──
def _mkcert_asset_name():
    """Return the mkcert release asset name for this OS/architecture."""
    system = platform.system()
    machine = (platform.machine() or "").lower()
    arch = "arm64" if machine in ("arm64", "aarch64") else "amd64"
    if system == "Windows":
        return "mkcert-v1.4.4-windows-amd64.exe"
    if system == "Darwin":
        return "mkcert-v1.4.4-darwin-" + arch
    return "mkcert-v1.4.4-linux-" + arch


def ensure_certificates():
    cert_dir = root_path('cert_store')
    cert_file = os.path.join(cert_dir, 'localhost+1.pem')
    key_file = os.path.join(cert_dir, 'localhost+1-key.pem')
    if os.path.exists(cert_file) and os.path.exists(key_file):
        return True
    logger.info("Certificates not found. Auto-generating...")
    os.makedirs(cert_dir, exist_ok=True)

    # 1) Reuse an existing mkcert on PATH (macOS brew / Linux apt / user-installed).
    mkcert = shutil.which("mkcert")
    if mkcert:
        logger.info("Using mkcert found on PATH: %s", mkcert)
    else:
        # 2) Download the platform-specific release binary (Windows/macOS/Linux).
        asset = _mkcert_asset_name()
        mkcert = os.path.join(cert_dir, "mkcert" + (".exe" if platform.system() == "Windows" else ""))
        if not os.path.exists(mkcert):
            url = "https://github.com/FiloSottile/mkcert/releases/latest/download/" + asset
            logger.info("Downloading mkcert (%s)...", asset)
            try:
                urllib.request.urlretrieve(url, mkcert)
                if platform.system() != "Windows":
                    os.chmod(mkcert, 0o755)
            except Exception as e:
                logger.error("Failed to download mkcert: %s", e)
                return False
    # Install the local CA (best-effort: on Linux it may need sudo; the cert is
    # still generated and just shows a browser warning if install fails).
    try:
        # CREATE_NO_WINDOW: mkcert is a console program, and the app itself runs
        # without a console now, so this would otherwise flash a terminal window.
        subprocess.run([mkcert, "-install"], check=True, capture_output=True,
                       creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    except Exception as e:
        logger.warning("mkcert -install failed (browser may warn): %s", e)
    try:
        subprocess.run(
            [mkcert, "-cert-file", cert_file, "-key-file", key_file,
             "localhost", "127.0.0.1"],
            check=True, capture_output=True,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
        return os.path.exists(cert_file) and os.path.exists(key_file)
    except Exception as e:
        logger.error("Certificate generation failed: %s", e)
        return False


def _mkcert_ca_trusted():
    """True if the mkcert local CA was installed (so browsers accept the cert).

    mkcert -install writes its root CA to ~/.local/share/mkcert (Linux/macOS) or
    %LOCALAPPDATA%\\mkcert (Windows) and registers it with the system/NSS trust
    store. If the CA is NOT present, the generated cert is untrusted and browsers
    show a scary "not secure" page — so we serve plain HTTP on localhost instead.
    """
    home_ca = os.path.join(os.path.expanduser("~"), ".local", "share", "mkcert", "rootCA.pem")
    if os.path.isfile(home_ca):
        return True
    local_ca = os.path.join(os.environ.get("LOCALAPPDATA", ""), "mkcert", "rootCA.pem")
    if local_ca and os.path.isfile(local_ca):
        return True
    return False

# ── Model persistence ──
def load_model_config():
    if os.path.exists(MODEL_CONFIG_FILE):
        try:
            with open(MODEL_CONFIG_FILE, "r", encoding="utf-8") as f:
                data = std_json.load(f)
                return data.get("model", DEFAULT_MODEL)
        except Exception:
            pass
    return DEFAULT_MODEL
def save_model_config(model):
    with open(MODEL_CONFIG_FILE, "w", encoding="utf-8") as f:
        std_json.dump({"model": model}, f, ensure_ascii=False, indent=2)
current_model = load_model_config()

# ── Conversation storage (JSON metadata only) ──
_conversations_cache = {}
_cache_loaded = False
_cache_lock = threading.Lock()
_conversations_sorted = None
_conversations_dirty = True

MAX_ATTACHMENT_BYTES = 25 * 1024 * 1024  # 25 MB per attachment (defense in depth)

# Uploaded large attachments (see /api/attach/upload) live in the same store the
# app already uses for message attachments, so a message just records the file name.
UPLOADS_DIR = ATTACHMENTS_DIR
# Above this size an attachment is NOT re-read into base64 for the UI: a 563 MB
# meeting recording would become a ~750 MB string in the browser for no reason.
MAX_INLINE_RELOAD_BYTES = 24 * 1024 * 1024


_GENERATED_MEDIA_EXTS = {".png", ".jpg", ".jpeg", ".webp", ".gif", ".bmp",
                         ".mp4", ".webm", ".mov", ".mkv",
                         ".mp3", ".wav", ".flac", ".ogg", ".oga", ".m4a", ".opus", ".aac"}


def _safe_media_ext(ext, fallback):
    """A generated file's extension, restricted to known media types.

    The extension comes from the provider's own reply (a MIME type or a data: URL),
    and it is appended to the output path before os.replace - so a value such as
    "image/x\\..\\..\\py\\app.py", or a scriptable .html/.svg, would pick the write
    target. Anything unrecognised falls back to the caller's default.
    """
    ext = (ext or "").strip().lower()
    if ext and not ext.startswith("."):
        ext = "." + ext
    return ext if ext in _GENERATED_MEDIA_EXTS else fallback


def _attachment_path(entry):
    """Local path of an attachment uploaded by id, or None for inline base64.

    The chat JSON carries small attachments as base64, but its body is capped at
    25 MB - a meeting recording cannot fit through it. Those are uploaded first and
    referenced by the stored file name, which is what this resolves.

    Any extension is accepted, deliberately: the uploader takes whatever the user
    picked, and enumerating formats here only meant that an uploaded .wma/.aiff
    (or a large image) silently resolved to nothing. What matters for safety is that
    the name is one this app generated - a bare 32-hex-char uuid, never a path.
    """
    import re
    raw = str((entry or {}).get("id") or "")
    if not raw or raw != os.path.basename(raw):
        return None                      # rejects any path/traversal outright
    if not re.fullmatch(r"[0-9a-fA-F]{32}(\.[A-Za-z0-9]{1,12})?", raw):
        return None                      # only names this app generated
    path = os.path.join(UPLOADS_DIR, raw)
    return path if os.path.isfile(path) else None


def _with_source_path(entry):
    """A copy of an attachment entry carrying `path` when it was uploaded by id.

    Any `path` that arrived IN THE REQUEST is discarded first. Only an attachment
    this app itself stored (a 32-hex id under UPLOADS_DIR) may contribute one -
    otherwise a request could name any file on the machine and have ffmpeg decode
    it, with the transcript handed straight back in the reply.
    """
    merged = dict(entry or {})
    merged.pop("path", None)
    path = _attachment_path(entry)
    if path:
        merged["path"] = path
    return merged


def _rehydrate_uploads(entries, max_bytes=None):
    """Fill in base64 for attachments that were uploaded by id.

    Images (and non-audio files) need their bytes inline: the vision and file-text
    paths read `b64`. A video/audio attachment is read from disk instead, so this
    only fills what is missing, and refuses to inline anything oversized.
    """
    limit = MAX_INLINE_RELOAD_BYTES if max_bytes is None else max_bytes
    out = []
    for entry in entries or []:
        item = dict(entry or {})
        if not item.get("b64"):
            path = _attachment_path(item)
            if path:
                try:
                    if os.path.getsize(path) <= limit:
                        with open(path, "rb") as fh:
                            item["b64"] = base64.b64encode(fh.read()).decode("ascii")
                    else:
                        logger.info("Attachment %s is too large to inline (%d bytes)",
                                    item.get("name"), os.path.getsize(path))
                except Exception as e:
                    logger.warning("Could not read uploaded attachment %s: %s",
                                   item.get("name"), e)
        out.append(item)
    return out


def _write_attachment(path, b64_data):
    try:
        raw = base64.b64decode(b64_data)
    except Exception:
        logger.warning("Failed to decode attachment data")
        return
    if len(raw) > MAX_ATTACHMENT_BYTES:
        logger.warning("Rejecting oversized attachment (%d bytes)", len(raw))
        return
    try:
        with open(path, "wb") as f:
            f.write(raw)
    except OSError as e:
        logger.warning("Failed to write attachment: %s", e)

def _save_attachment_to_disk_async(b64_data, hint_name=""):
    if not b64_data:
        return ""
    # Cheap pre-check before decoding (base64 expands ~4/3 over raw bytes).
    if len(b64_data) > MAX_ATTACHMENT_BYTES * 4 // 3 + 4:
        logger.warning("Rejecting oversized attachment (%d base64 chars)", len(b64_data))
        return ""
    ext = os.path.splitext(hint_name)[1] or ".bin"
    fname = f"{uuid.uuid4().hex}{ext}"
    path = os.path.join(ATTACHMENTS_DIR, fname)
    _executor.submit(_write_attachment, path, b64_data)
    return fname

def _pip(packages: str) -> str:
    """The pip line that works HERE (PEP 668: "pip install X" is refused on
    Debian/Ubuntu/Mint, and a bare `python` may not exist)."""
    return common.pip_hint(packages)


def _load_attachment_from_disk(fname):
    if not fname:
        return ""
    # The name round-trips through the page, so it is caller-controlled: a
    # crafted "../../etc/passwd" must not become a read of an arbitrary path
    # (the bytes would come back base64'd in get_messages). Real names are a
    # uuid4 hex plus an extension - see _save_attachment.
    safe = os.path.basename(str(fname))
    if safe != fname or not re.fullmatch(r"[0-9a-fA-F]{32}(\.[A-Za-z0-9]{1,12})?", safe):
        logger.warning("Refusing to load a suspicious attachment name: %r", fname)
        return ""
    path = os.path.join(ATTACHMENTS_DIR, safe)
    try:
        if os.path.getsize(path) > MAX_INLINE_RELOAD_BYTES:
            # Too big to inline back into the page (it would be a huge base64 string
            # in the browser). The file is still on disk and the name is still shown.
            logger.info("Not inlining %s (%d bytes) - keeping it as a file reference",
                        fname, os.path.getsize(path))
            return ""
        with open(path, "rb") as f:
            return base64.b64encode(f.read()).decode("utf-8")
    except Exception as e:
        logger.warning("Failed to read attachment %s: %s", fname, e)
        return ""

def _strip_blobs_for_disk(convs):
    lean = {}
    for cid, conv in convs.items():
        lean_conv = {k: v for k, v in conv.items() if k != "messages"}
        lean[cid] = lean_conv
    return lean

def _ensure_cache():
    global _conversations_cache, _cache_loaded, _conversations_sorted, _conversations_dirty
    if _cache_loaded:
        return
    with _cache_lock:
        if _cache_loaded:
            return
        if os.path.exists(CONVERSATIONS_FILE):
            try:
                with open(CONVERSATIONS_FILE, "r", encoding="utf-8") as f:
                    _conversations_cache = json_loads(f.read())
                for cid, conv in _conversations_cache.items():
                    if "order" not in conv:
                        conv["order"] = 0
                    if "created" not in conv:
                        conv["created"] = datetime.now().isoformat()
                _conversations_sorted = None
                _conversations_dirty = True
            except Exception as e:
                logger.warning("Error loading conversations: %s", e)
                _conversations_cache = {}
        _cache_loaded = True

def load_conversations() -> Dict[str, dict]:
    _ensure_cache()
    return _conversations_cache

def _message_counts() -> Dict[str, int]:
    """conversation_id -> message count, so chats never actually used sort last."""
    try:
        with _sqlite_lock:
            cur = _sqlite_conn.cursor()
            cur.execute("SELECT conversation_id, COUNT(*) FROM messages GROUP BY conversation_id")
            return {row[0]: row[1] for row in cur.fetchall()}
    except Exception as e:  # noqa: BLE001 - DB may not be ready yet; degrade cheaply
        logger.warning("message counts unavailable: %s", e)
        return {}


def get_sorted_conversations() -> List[dict]:
    global _conversations_sorted, _conversations_dirty
    _ensure_cache()
    if _conversations_dirty or _conversations_sorted is None:
        convs = load_conversations()
        counts = _message_counts()
        # Chats you actually talked in come first, most recently active on top;
        # an empty "New Chat" you never used sinks to the bottom no matter how
        # recently it was created. `last_activity` is stamped on every message;
        # conversations saved before that field existed fall back to `created`.
        _conversations_sorted = sorted(
            convs.values(),
            key=lambda c: (
                1 if counts.get(c.get('id'), 0) > 0 else 0,   # has messages
                c.get('last_activity') or c.get('created') or '',
                c.get('order', 0),
            ),
            reverse=True,
        )
        _conversations_dirty = False
    return _conversations_sorted

_executor = ThreadPoolExecutor(max_workers=4)
_save_executor = ThreadPoolExecutor(max_workers=1)
_save_timer = None
_save_timer_lock = threading.Lock()
_SAVE_DEBOUNCE_SECONDS = 1.0

def save_conversations_async(convs: Dict[str, dict]) -> None:
    global _save_timer
    def _save():
        try:
            lean = _strip_blobs_for_disk(convs)
            temp_file = CONVERSATIONS_FILE + ".tmp"
            with open(temp_file, "w", encoding="utf-8") as f:
                f.write(json_dumps_pretty(lean))
            os.replace(temp_file, CONVERSATIONS_FILE)
        except Exception as e:
            logger.error("Failed to save conversations: %s", e)
    with _save_timer_lock:
        if _save_timer is not None:
            _save_timer.cancel()
        _save_timer = threading.Timer(_SAVE_DEBOUNCE_SECONDS, lambda: _save_executor.submit(_save))
        _save_timer.daemon = True
        _save_timer.start()

def create_conversation(title: Optional[str] = None) -> str:
    global _conversations_dirty
    _ensure_cache()
    cid = str(uuid.uuid4())
    orders = [c.get('order', 0) for c in _conversations_cache.values()]
    max_order = max(orders) if orders else 0
    new_order = max_order + 1
    with _cache_lock:
        _conversations_cache[cid] = {
            "id": cid,
            "title": title or "New Chat",
            "created": datetime.now().isoformat(),
            "order": new_order,
            "last_activity": datetime.now().isoformat()
        }
        _conversations_dirty = True
    save_conversations_async(_conversations_cache)
    return cid

def get_conversation(cid: str) -> Optional[dict]:
    _ensure_cache()
    return _conversations_cache.get(cid)

def get_messages(cid: str) -> List[dict]:
    with _sqlite_lock:
        cur = _sqlite_conn.cursor()
        cur.execute(
            "SELECT id, role, content, attachments, created_at FROM messages WHERE conversation_id = ? ORDER BY created_at",
            (cid,)
        )
        rows = cur.fetchall()
    msgs = []
    for mid, role, content, attachments_json, created_at in rows:
        # `id` lets the UI jump to a specific message from a search hit.
        msg = {"id": mid, "role": role, "text": content or "", "ts": created_at}
        if attachments_json:
            try:
                att = std_json.loads(attachments_json)
                for im in att.get("images", []):
                    if im.get("file"):
                        im["b64"] = _load_attachment_from_disk(im["file"])
                for f in att.get("files", []):
                    if f.get("file"):
                        f["b64"] = _load_attachment_from_disk(f["file"])
                msg["images"] = att.get("images", [])
                msg["files"] = att.get("files", [])
                if att.get("meta"):
                    msg["meta"] = att["meta"]
            except Exception:
                pass
        msgs.append(msg)
    return msgs

def add_message(cid: str, role: str, text: str, images: Optional[List[dict]] = None, files: Optional[List[dict]] = None, meta: Optional[dict] = None) -> bool:
    global _conversations_dirty
    if images is None:
        images = []
    if files is None:
        files = []

    stored_images = []
    for img in images:
        b64 = img.get("b64", "")
        fname = _save_attachment_to_disk_async(b64, img.get("name", "image.png"))
        stored_images.append({
            "name": img.get("name", "image"),
            "file": fname,
            "mime": img.get("mime", "image/png")
        })
    stored_files = []
    for f in files:
        # An attachment uploaded by id is ALREADY on disk and carries no base64, so
        # re-saving it from b64 wrote an empty name and left the message pointing at
        # nothing - which is why a big video rendered as a dead player even once the
        # serving route existed. Keep the stored name when there is nothing to save.
        b64 = f.get("b64", "")
        fname = f.get("file") or _save_attachment_to_disk_async(b64, f.get("name", "file.bin"))
        stored_files.append({
            "name": f.get("name", "file"),
            "file": fname,
            "mime": f.get("mime", "application/octet-stream")
        })

    att_data = {}
    if stored_images or stored_files:
        att_data["images"] = stored_images
        att_data["files"] = stored_files
    if meta:
        att_data["meta"] = meta
    attachments_json = std_json.dumps(att_data) if att_data else None

    with _sqlite_lock:
        _sqlite_conn.execute(
            "INSERT INTO messages (conversation_id, role, content, attachments, created_at) VALUES (?, ?, ?, ?, ?)",
            (cid, role, text, attachments_json, datetime.now().isoformat())
        )
        _sqlite_conn.commit()

    _ensure_cache()
    with _cache_lock:
        if cid in _conversations_cache:
            conv = _conversations_cache[cid]
            if role == "user" and len(get_messages(cid)) == 1:
                # A readable first title (filler stripped) instead of a raw
                # character truncation. May be refined by _auto_title().
                conv["title"] = (_heuristic_title(text)
                                 or (text[:40] + ("..." if len(text) > 40 else "")))
            conv["last_activity"] = datetime.now().isoformat()
            _conversations_dirty = True
    save_conversations_async(_conversations_cache)
    return True

def delete_conversation(cid: str) -> bool:
    global _conversations_dirty
    _ensure_cache()
    if cid in _conversations_cache:
        meta = _conversations_cache[cid]
        # Archive the conversation + its messages before removing them, so the
        # user can restore it later from the backup database.
        try:
            with _sqlite_lock:
                cur = _sqlite_conn.cursor()
                cur.execute(
                    "SELECT role, content, attachments, created_at FROM messages WHERE conversation_id = ? ORDER BY created_at",
                    (cid,),
                )
                rows = cur.fetchall()
            backup_store.archive_conversation(
                {
                    "id": cid,
                    "title": meta.get("title", ""),
                    "created": meta.get("created"),
                    "order": meta.get("order", 0),
                    "last_activity": meta.get("last_activity"),
                },
                [{"role": r[0], "content": r[1], "attachments": r[2], "created_at": r[3]} for r in rows],
            )
        except Exception as e:
            logger.warning("Backup archive failed for conversation %s: %s", cid, e)
        with _cache_lock:
            del _conversations_cache[cid]
            _conversations_dirty = True
        # Remove the conversation's messages from SQLite too, so no orphans remain.
        with _sqlite_lock:
            _sqlite_conn.execute("DELETE FROM messages WHERE conversation_id = ?", (cid,))
            _sqlite_conn.commit()
        save_conversations_async(_conversations_cache)
        return True
    return False

def clear_conversation_messages(cid: str) -> bool:
    with _sqlite_lock:
        cur = _sqlite_conn.cursor()
        cur.execute(
            "SELECT role, content, attachments, created_at FROM messages WHERE conversation_id = ? ORDER BY created_at",
            (cid,),
        )
        for r in cur.fetchall():
            try:
                backup_store.archive_message(cid, {
                    "role": r[0], "content": r[1], "attachments": r[2], "created_at": r[3],
                })
            except Exception as e:
                logger.warning("Backup archive failed for message in %s: %s", cid, e)
        _sqlite_conn.execute("DELETE FROM messages WHERE conversation_id = ?", (cid,))
        _sqlite_conn.commit()
    return True

def describe_image_with_llava(image_b64):
    vision_model = "llava:7b"
    vision_prompt = "Describe this image in detail. Include objects, colors, layout, text, and any notable features."
    payload = {
        "model": vision_model,
        "prompt": vision_prompt,
        "images": [image_b64],
        "stream": False,
        "options": {"temperature": 0.3}
    }
    try:
        resp = requests.post(f"{OLLAMA_BASE_URL}/api/generate", json=payload, timeout=60)
        resp.raise_for_status()
        return resp.json().get("response", "")
    except Exception as e:
        logger.warning("llava fallback failed: %s", e)
        return ""

def _conversation_digest(dropped, cap_chars=1400):
    """Compress trimmed-out turns into a compact map of the earlier conversation.

    A local model with a small context window used to silently forget everything
    past the last few turns, so "recap" (or any back-reference) could not see the
    earlier discussion. Those turns are no longer thrown away: they become one
    short "earlier in this conversation" note — a few tokens per turn, newest
    first — so the model keeps a cheap map of the whole chat.
    """
    lines = []
    total = 0
    for m in reversed(dropped):  # newest dropped first: closest to the kept tail
        role = "assistant" if m.get("role") in ("assistant", "bot") else "user"
        text = " ".join((m.get("content") or "").split())
        if not text:
            continue
        line = f"- {role}: {text[:80]}" + ("…" if len(text) > 80 else "")
        if total + len(line) + 1 > cap_chars:
            break
        lines.append(line)
        total += len(line) + 1
    if not lines:
        return ""
    lines.reverse()  # read oldest -> newest
    return "Earlier in this conversation (older turns compressed):\n" + "\n".join(lines)


def trim_conversation_history(messages, max_messages=10, max_tokens=3000, ctx_size=None):
    """Trim a message list so the request fits the model's context window.

    Counts the SYSTEM message and the final user turn in the budget. The old code
    lifted the system prompt out of the count and appended the new prompt AFTER,
    so a long system prompt pushed the request past n_ctx and llama.cpp rejected
    it outright (8241 > 8192, HTTP 400). Oldest non-system turns are dropped
    first; the system message and the newest turn are never removed.

    Dropped turns are no longer discarded: they are compressed into a compact
    "earlier in this conversation" note, so a small-context local model still
    remembers the whole chat (cheaply) instead of forgetting everything before
    the last few messages.
    """
    if not messages:
        return messages
    # Budget in characters (~4 chars per token). With a known context, reserve a
    # quarter of it for the reply; otherwise fall back to the caller's max_tokens.
    ctx = 0
    if ctx_size:
        try:
            ctx = int(ctx_size)
        except (TypeError, ValueError):
            ctx = 0
    dropped = []
    if ctx > 0:
        budget_chars = max(1024, ctx - max(256, ctx // 4)) * 4
    else:
        budget_chars = max_tokens * 4
        if len(messages) > max_messages:
            # Keep the system message when slicing. `messages[-max_messages:]` looks
            # harmless but drops index 0 in any conversation longer than the cap — and
            # index 0 is the system prompt. That is why a long chat would suddenly
            # start ignoring the persona, the skills index and the ask-first rule:
            # the instructions had been trimmed away, silently.
            head = [messages[0]] if messages[0].get("role") == "system" else []
            keep_n = max_messages - len(head)
            dropped = list(messages[len(head):len(messages) - keep_n])
            messages = head + messages[-keep_n:]

    total = sum(len(str(m.get("content", ""))) for m in messages)
    while total > budget_chars and len(messages) > 2:
        idx = 1 if messages[0].get("role") == "system" else 0
        if idx >= len(messages) - 1:
            break
        popped = messages.pop(idx)
        dropped.append(popped)
        total -= len(str(popped.get("content", "")))

    if dropped:
        digest = _conversation_digest(dropped, cap_chars=max(512, budget_chars // 3))
        if digest:
            insert_at = 1 if messages and messages[0].get("role") == "system" else 0
            messages.insert(insert_at, {"role": "user", "content": digest})
            # The digest is context too; if it overflows the budget, drop the oldest
            # KEPT turns (right after the digest) — never the digest, system, or the
            # final turn — rather than blowing n_ctx again.
            total = sum(len(str(m.get("content", ""))) for m in messages)
            drop_idx = insert_at + 1
            while total > budget_chars and drop_idx < len(messages) - 1:
                total -= len(str(messages.pop(drop_idx).get("content", "")))
    return messages

def get_ollama_memory_settings():
    try:
        mem = psutil.virtual_memory()
        ram_free_gb = mem.available / (1024**3)
        low_ram = ram_free_gb < 2.0
        vram_available = False
        vram_free_gb = 0
        if nvml_available():
            try:
                handle = pynvml.nvmlDeviceGetHandleByIndex(0)
                info = pynvml.nvmlDeviceGetMemoryInfo(handle)
                vram_free_gb = info.free / (1024**3)
                vram_available = True
            except Exception:
                pass
        if low_ram and vram_available and vram_free_gb > 2.0:
            return {"num_gpu": 99, "low_vram": True}
        elif low_ram and not vram_available:
            return {"num_gpu": 0, "low_vram": True}
        else:
            return {"num_gpu": 99 if vram_available else 0, "low_vram": False}
    except Exception:
        return {"num_gpu": 99, "low_vram": False}

def is_ollama_command(text):
    return text.strip().lower().startswith("ollama ")

def execute_ollama_command_sync(text):
    parts = text.strip().split()
    if len(parts) < 2:
        return "❌ Usage: ollama <pull|list|ps|rm|push|stop|show> ..."
    cmd = parts[1].lower()
    args = parts[2:]
    try:
        if cmd == 'list':
            r = requests.get(f"{OLLAMA_BASE_URL}/api/tags", timeout=5)
            r.raise_for_status()
            models = r.json().get('models', [])
            return "📦 Installed models:\n" + "\n".join(m['name'] for m in models)
        elif cmd == 'ps':
            result = subprocess.run(['ollama', 'ps'], capture_output=True, text=True, timeout=5,
                                    creationflags=_no_window())
            return result.stdout or result.stderr
        elif cmd == 'show':
            if not args:
                return "❌ Usage: ollama show <model>"
            model = args[0]
            r = requests.post(f"{OLLAMA_BASE_URL}/api/show", json={"name": model}, timeout=10)
            r.raise_for_status()
            return json_dumps(r.json())
        elif cmd in ('rm', 'delete'):
            if not args:
                return "❌ Usage: ollama rm <model>"
            model = args[0]
            r = requests.delete(f"{OLLAMA_BASE_URL}/api/delete", json={"name": model}, timeout=10)
            r.raise_for_status()
            _models_cache_clear()
            return f"✅ Model '{model}' deleted."
        elif cmd == 'stop':
            if not args:
                return "❌ Usage: ollama stop <model>"
            model = args[0]
            subprocess.run(['ollama', 'stop', model], capture_output=True, text=True, timeout=10,
                           creationflags=_no_window())
            return f"✅ Model '{model}' stopped (unloaded from memory)."
        elif cmd == 'pull':
            if not args:
                return "❌ Usage: ollama pull <model>"
            model = args[0]
            r = requests.post(f"{OLLAMA_BASE_URL}/api/pull", json={"name": model}, stream=True, timeout=600)
            r.raise_for_status()
            last_status = ""
            for line in r.iter_lines():
                if line:
                    chunk = json_loads(line)
                    if 'status' in chunk:
                        last_status = chunk['status']
                    if 'error' in chunk:
                        return f"❌ Error pulling '{model}': {chunk['error']}"
            _models_cache_clear()
            return f"✅ Model '{model}' pulled successfully.\nLast status: {last_status}"
        elif cmd == 'push':
            if not args:
                return "❌ Usage: ollama push <model> [--insecure]"
            model = args[0]
            insecure = "--insecure" in args
            payload = {"name": model, "insecure": insecure}
            headers = {}
            token = os.environ.get("OLLAMA_REGISTRY_TOKEN")
            if token:
                headers["Authorization"] = f"Bearer {token}"
            r = requests.post(f"{OLLAMA_BASE_URL}/api/push", json=payload, headers=headers, stream=True, timeout=600)
            r.raise_for_status()
            last_status = ""
            for line in r.iter_lines():
                if line:
                    chunk = json_loads(line)
                    if 'status' in chunk:
                        last_status = chunk['status']
                    if 'error' in chunk:
                        return f"❌ Error pushing '{model}': {chunk['error']}"
            return f"✅ Model '{model}' pushed successfully.\nLast status: {last_status}"
        else:
            return f"❌ Unknown command: {cmd}"
    except Exception as e:
        return f"❌ Command failed: {str(e)}"

def handle_ollama_command_stream(conv_id, user_message, images, files):
    parts = user_message.strip().split()
    if len(parts) < 2:
        yield f"data: {json_dumps({'token': '❌ Usage: ollama <pull|list|ps|rm|push|stop|show> ...'})}\n\n"
        yield f"data: {json_dumps({'done': True, 'full_response': 'Invalid command.'})}\n\n"
        return
    cmd = parts[1].lower()
    args = parts[2:]
    full_response = ""
    try:
        if cmd == 'pull':
            if not args:
                full_response = "❌ Usage: ollama pull <model>"
                yield f"data: {json_dumps({'token': full_response})}\n\n"
            else:
                model = args[0]
                r = requests.post(f"{OLLAMA_BASE_URL}/api/pull", json={"name": model}, stream=True, timeout=600)
                r.raise_for_status()
                for line in r.iter_lines():
                    if line:
                        chunk = json_loads(line)
                        status = chunk.get('status', '')
                        if status:
                            full_response += status + "\n"
                            yield f"data: {json_dumps({'token': status + chr(10)})}\n\n"
                        if 'error' in chunk:
                            err = '❌ ' + chunk['error']
                            full_response += err
                            yield f"data: {json_dumps({'token': err})}\n\n"
                final = f"\n✅ Model '{model}' pulled successfully."
                full_response += final
                yield f"data: {json_dumps({'token': final})}\n\n"
        elif cmd == 'push':
            if not args:
                full_response = "❌ Usage: ollama push <model> [--insecure]"
                yield f"data: {json_dumps({'token': full_response})}\n\n"
            else:
                model = args[0]
                insecure = "--insecure" in args
                payload = {"name": model, "insecure": insecure}
                headers = {}
                token = os.environ.get("OLLAMA_REGISTRY_TOKEN")
                if token:
                    headers["Authorization"] = f"Bearer {token}"
                r = requests.post(f"{OLLAMA_BASE_URL}/api/push", json=payload, headers=headers, stream=True, timeout=600)
                r.raise_for_status()
                for line in r.iter_lines():
                    if line:
                        chunk = json_loads(line)
                        status = chunk.get('status', '')
                        if status:
                            full_response += status + "\n"
                            yield f"data: {json_dumps({'token': status + chr(10)})}\n\n"
                        if 'error' in chunk:
                            err = '❌ ' + chunk['error']
                            full_response += err
                            yield f"data: {json_dumps({'token': err})}\n\n"
                final = f"\n✅ Model '{model}' pushed successfully."
                full_response += final
                yield f"data: {json_dumps({'token': final})}\n\n"
        else:
            output = execute_ollama_command_sync(user_message)
            full_response = output
            for line in output.splitlines():
                yield f"data: {json_dumps({'token': line + chr(10)})}\n\n"
        yield f"data: {json_dumps({'done': True, 'full_response': full_response})}\n\n"
    except Exception as e:
        err = f"❌ Command failed: {e}"
        yield f"data: {json_dumps({'error': err})}\n\n"
    if conv_id:
        add_message(conv_id, "user", user_message, images, files)
        add_message(conv_id, "bot", full_response, [], [])

# ── HTML caching ──
_cached_html = None
_cached_html_key = None

def get_cached_html():
    """Return the index.html contents, re-reading when the FILE changes.

    The cache key is (mtime, size, model) — NOT just the model. Previously the
    model was the only key, so the server kept serving a stale HTML page forever:
    editing templates/index.html or `git pull`-ing an update appeared to "do
    nothing" until a full server restart. Now a changed file is picked up on the
    next page load.
    """
    global _cached_html, _cached_html_key
    try:
        st = os.stat(CHAT_HTML_PATH)
        key = (st.st_mtime_ns, st.st_size, current_model, _ui_settings_stamp())
    except Exception:
        key = (None, None, current_model, _ui_settings_stamp())
    if _cached_html is None or _cached_html_key != key:
        _cached_html = build_html(current_model)
        _cached_html_key = key
    return _cached_html

# ── Build HTML (served from templates/index.html) ──
CHAT_HTML_PATH = root_path("templates", "index.html")

UI_SETTINGS_PATH = root_path("json_configuration", "ui_settings.json")


def _load_ui_settings():
    """The user's UI settings as a dict (empty when none have been saved yet)."""
    try:
        with open(UI_SETTINGS_PATH, "r", encoding="utf-8") as f:
            data = json_loads(f.read())
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def _save_ui_settings(data):
    """Merge the posted settings into the saved ones.

    This used to overwrite the whole file with whatever arrived. The page mirrors
    localStorage to this endpoint as a partial snapshot, so every save DELETED the keys
    the snapshot did not carry - which is how a chosen theme disappeared and the app fell
    back to dark on the next load. Posting {} must never erase anything.
    """
    try:
        os.makedirs(os.path.dirname(UI_SETTINGS_PATH), exist_ok=True)
        merged = _load_ui_settings()
        if isinstance(data, dict):
            merged.update(data)
        with open(UI_SETTINGS_PATH, "w", encoding="utf-8") as f:
            f.write(json_dumps(merged))
    except Exception:
        pass


def _ui_settings_stamp():
    """mtime of the settings file (0 when absent) - part of the HTML cache key."""
    try:
        return os.stat(UI_SETTINGS_PATH).st_mtime_ns
    except Exception:
        return 0


def _stamp_assets(html):
    """Add ?v=<file mtime> to the stylesheet and theme-loader URLs.

    A browser - or a service worker - that cached /static/themes.css under that exact URL
    keeps serving its copy, so a fix can stay invisible in the one browser that matters
    even though the server is correct. Changing the URL whenever the FILE changes sidesteps
    every cache there is, including a stale service worker, because the new URL has never
    been cached. This is what finally makes an edit reach a browser that has been open all
    day.
    """
    for rel in ("static/themes.css", "static/theme-loader.js"):
        try:
            stamp = int(os.stat(root_path(*rel.split("/"))).st_mtime)
        except Exception:
            continue
        html = html.replace("/{}".format(rel), "/{}?v={}".format(rel, stamp))
    return html


def build_html(model_name=None):
    with open(CHAT_HTML_PATH, "r", encoding="utf-8") as f:
        html = f.read()
    # Inject the user's UI settings (theme, provider, model, persona, last view…)
    # so a WebView2 profile reset - which wipes localStorage - cannot lose them. The
    # frontend overlays this onto localStorage before it reads anything, and mirrors
    # changes back here. "</" is escaped so a value can never break out of the tag.
    settings = _load_ui_settings()
    blob = json_dumps(settings).replace("</", "<\\/")
    inject = "<script>window.__ui_settings = {};</script>".format(blob)
    return _stamp_assets(html.replace("<head>", "<head>\n" + inject, 1))

# ── Routes ──
@app.route('/unload_model', methods=['POST'])
def unload_model():
    try:
        requests.post(
            f"{OLLAMA_BASE_URL}/api/generate",
            json={"model": current_model, "prompt": "", "keep_alive": 0},
            timeout=3
        )
    except Exception:
        pass
    return '', 204

providers = {
    "ollama": OllamaProvider(model=current_model, base_url=OLLAMA_BASE_URL),
    "llamacpp": LlamaCppProvider(),
    "huggingface": HuggingFaceProvider(),
    "groq": GroqProvider(),
    "deepseek": DeepSeekProvider(),
    "claude": ClaudeProvider(),
    "openrouter": OpenRouterProvider(),
    "gemini": GeminiProvider(),
    "cerebras": CerebrasProvider(),
    "nvidia": NvidiaNimProvider(),
    "requesty": RequestyProvider(),
    "tokenhub": TokenHubProvider(),
    "alibaba": AlibabaModelStudioProvider(),
}

API_PROVIDERS = {"groq", "huggingface", "deepseek", "claude", "openrouter", "gemini",
                 "cerebras", "nvidia", "requesty", "tokenhub", "alibaba"}


def _bot_meta(provider_name, model, reasoning=None, tools=None):
    """Tag a bot message so the UI can show whether it came from a local model
    (free) or an API-key model (paid), and optionally its chain-of-thought."""
    meta = {
        "kind": "api" if provider_name in API_PROVIDERS else "local",
        "provider": provider_name,
        "model": model or None,
    }
    if reasoning:
        meta["reasoning"] = reasoning
    if tools:
        # Which tools produced this answer. Without it, a reply that read the
        # user's Obsidian vault looks identical to one that made it up.
        meta["tools"] = tools
    return meta


# ── Agent tool calls, recorded per conversation ──────────────────────────────
# Thread-local: the chat handlers say which conversation is running and collect
# the calls made during it. The tool loop runs in the request thread, so
# concurrent requests do not see each other's calls.
_tool_ctx = threading.local()

#: Argument keys whose values are never written to the database.
_SECRET_HINT = re.compile(r"(pass|secret|token|key|auth|credential)", re.I)


def start_tool_tracking(conv_id):
    """Begin collecting tool calls for one request."""
    _tool_ctx.conv_id = conv_id
    _tool_ctx.calls = []


def tracked_tool_calls():
    """The calls recorded so far, for attaching to the message they belong to."""
    return list(getattr(_tool_ctx, "calls", None) or [])


def _summarise_args(args):
    """Arguments as stored: secrets replaced, long values cut short."""
    out = {}
    for key, value in (args or {}).items():
        if _SECRET_HINT.search(str(key)):
            out[key] = "***"
        elif isinstance(value, (int, float, bool)) or value is None:
            out[key] = value
        else:
            text = str(value)
            out[key] = text[:400] + ("..." if len(text) > 400 else "")
    return out


def record_tool_call(name, kind, source_id, args, result, duration_ms):
    """Persist one tool call, and remember it for this turn's message."""
    error = result.get("error") if isinstance(result, dict) else None
    ok = not error

    entry = {"tool": name, "kind": kind, "source": source_id,
             "ok": bool(ok), "ms": int(duration_ms)}
    if error:
        entry["error"] = str(error)[:200]
    calls = getattr(_tool_ctx, "calls", None)
    if calls is not None:
        calls.append(entry)

    try:
        preview = std_json.dumps(result, ensure_ascii=False)
    except Exception:
        preview = str(result)
    if len(preview) > 300:
        preview = preview[:300] + "..."

    try:
        with _sqlite_lock:
            _sqlite_conn.execute(
                "INSERT INTO tool_calls (conversation_id, tool, source_kind, source_id, "
                "arguments, ok, error, result_preview, duration_ms, created_at) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (getattr(_tool_ctx, "conv_id", None), name, kind, source_id,
                 std_json.dumps(_summarise_args(args), ensure_ascii=False),
                 1 if ok else 0, (str(error)[:500] if error else None),
                 preview, int(duration_ms), datetime.now().isoformat()))
            _sqlite_conn.commit()
    except sqlite3.Error as e:
        # Losing a log line must never fail the call the user is waiting on.
        logger.warning("Could not record the %s tool call: %s", name, e)


def tool_calls_for(conv_id, limit=200):
    """The recorded tool calls for one conversation, oldest first.

    Columns are zipped by name rather than using dict(row): this connection sets
    no row_factory, so a row is a plain tuple and dict(row) raises.
    """
    cols = ("id", "tool", "source_kind", "source_id", "arguments", "ok",
            "error", "result_preview", "duration_ms", "created_at")
    with _sqlite_lock:
        rows = _sqlite_conn.execute(
            "SELECT " + ", ".join(cols) + " FROM tool_calls "
            "WHERE conversation_id = ? ORDER BY id ASC LIMIT ?",
            (conv_id, int(limit))).fetchall()
    out = []
    for row in rows:
        item = dict(zip(cols, row))
        item["ok"] = bool(item.get("ok"))
        try:
            item["arguments"] = std_json.loads(item.get("arguments") or "{}")
        except Exception:
            pass
        out.append(item)
    return out

# Estimated cost per 1,000,000 tokens (input, output) for paid providers.
# These are rough averages and are editable here if your plan differs.
PROVIDER_PRICING = {
    "ollama":      {"input": 0.0, "output": 0.0},
    "llamacpp":    {"input": 0.0, "output": 0.0},
    "huggingface": {"input": 0.0, "output": 0.0},
    "groq":        {"input": 0.05, "output": 0.08},
    "deepseek":    {"input": 0.27, "output": 1.10},
    "claude":      {"input": 3.00, "output": 15.00},
    "openrouter":  {"input": 0.25, "output": 1.00},
    "gemini":      {"input": 0.30, "output": 2.50},
    # Free-tier providers — tracked at $0; paid usage above the free quota is
    # charged against the account balance, not estimated here.
    "cerebras":    {"input": 0.0, "output": 0.0},
    "nvidia":      {"input": 0.0, "output": 0.0},
    "requesty":    {"input": 0.0, "output": 0.0},
    "tokenhub":    {"input": 0.0, "output": 0.0},
    "alibaba":     {"input": 0.0, "output": 0.0},
}


def _estimate_tokens(text):
    """Very rough token estimate (~4 chars/token) for usage tracking."""
    if not text:
        return 0
    return max(1, int(len(text) / 4))


def record_usage(provider, model, session_id, prompt_tokens, completion_tokens):
    """Persist one generation's token/cost estimate to the usage table."""
    rates = PROVIDER_PRICING.get(provider, {"input": 0.0, "output": 0.0})
    cost = (prompt_tokens / 1_000_000) * rates["input"] + (completion_tokens / 1_000_000) * rates["output"]
    try:
        with _sqlite_lock:
            _sqlite_conn.execute(
                "INSERT INTO usage_stats (provider, model, session_id, prompt_tokens, completion_tokens, cost, created_at) "
                "VALUES (?, ?, ?, ?, ?, ?, ?)",
                (provider, model, session_id, int(prompt_tokens), int(completion_tokens), round(cost, 8), datetime.now().isoformat())
            )
            _sqlite_conn.commit()
    except Exception as e:
        logger.warning("Failed to record usage: %s", e)

@app.route('/api/ping', methods=['GET'])
def api_ping():
    """Lightweight identity marker.

    The launcher calls this to tell TrioForge apart from some OTHER app that
    happens to be holding the port — so it only says "already running" when it
    really is TrioForge, and otherwise picks a free port instead.
    """
    return jsonify({"app": "trioforge", "ok": True})


_PWA_MANIFEST = {
    "name": "TrioForge — AI Workspace",
    "short_name": "TrioForge",
    "description": "Your own private AI workspace — chat, notes and corkboard with local + cloud models.",
    "start_url": "/",
    "scope": "/",
    "display": "standalone",
    # Installed, this runs the whole app WITHOUT browser chrome — so Chat → Notes
    # → Corkboard stay full-screen with no taps. One tap of ⛶ can't do that in a
    # normal tab: the Fullscreen API belongs to the current document, and switching
    # tabs is a real page load, which exits fullscreen. Chrome/Edge honour
    # display_override; iOS/Safari ignore it and fall back to `display`.
    "display_override": ["fullscreen", "standalone"],
    "orientation": "any",
    "background_color": "#0d1117",
    "theme_color": "#0d1117",
    "icons": [
        {"src": "/static/pwa/icon-192.png", "sizes": "192x192", "type": "image/png", "purpose": "any"},
        {"src": "/static/pwa/icon-512.png", "sizes": "512x512", "type": "image/png", "purpose": "any"},
        {"src": "/static/pwa/icon-maskable-512.png", "sizes": "512x512", "type": "image/png", "purpose": "maskable"},
    ],
}

# Minimal service worker. Its job is to make the app INSTALLABLE ("Add to Home
# Screen"); it deliberately does NOT cache "/" or the API — this app is local and
# dynamic, and caching the shell is exactly what caused the stale-UI bug.
_SERVICE_WORKER = """\
// v2: static assets are NETWORK-FIRST. v1 cached them cache-first, so any change to a
// stylesheet or script - a theme fix, a bug fix - was invisible in a browser that had
// already cached the file: it never revalidated. That is why edits appeared everywhere
// except the browser being used. The cache is now only an offline fallback. The name is
// bumped so the old cache is discarded on activate.
const CACHE = 'trioforge-static-v2';
self.addEventListener('install', (e) => self.skipWaiting());
self.addEventListener('activate', (e) => e.waitUntil((async () => {
  const keys = await caches.keys();
  await Promise.all(keys.filter((k) => k !== CACHE).map((k) => caches.delete(k)));
  await self.clients.claim();
})()));
self.addEventListener('fetch', (event) => {
  const req = event.request;
  if (req.method !== 'GET') return;
  let url;
  try { url = new URL(req.url); } catch (e) { return; }
  if (url.origin !== self.location.origin) return;      // never touch CDNs / APIs
  // App shell + API: always network (no stale UI, no stale data).
  if (url.pathname === '/' || url.pathname.startsWith('/api/') ||
      url.pathname.startsWith('/conversations') || url.pathname.startsWith('/notes') ||
      url.pathname.startsWith('/corkboard') || url.pathname.startsWith('/messages')) return;
  // Static assets: network first, cache only as an offline fallback, so the browser can
  // never run a stale stylesheet or script.
  if (url.pathname.startsWith('/static/')) {
    event.respondWith((async () => {
      const cache = await caches.open(CACHE);
      try {
        const res = await fetch(req);
        try { if (res && res.status === 200 && res.type === 'basic') cache.put(req, res.clone()); } catch (e) {}
        return res;
      } catch (e) {
        const hit = await cache.match(req);
        if (hit) return hit;
        throw e;
      }
    })());
  }
});
"""


@app.route('/manifest.webmanifest', methods=['GET'])
def pwa_manifest():
    resp = Response(json_dumps_pretty(_PWA_MANIFEST), content_type='application/manifest+json')
    resp.headers['Cache-Control'] = 'no-cache'
    return resp


@app.route('/sw.js', methods=['GET'])
def pwa_service_worker():
    """Served from the ROOT (not /static/) so its scope covers the whole app."""
    resp = Response(_SERVICE_WORKER, content_type='application/javascript')
    resp.headers['Service-Worker-Allowed'] = '/'
    resp.headers['Cache-Control'] = 'no-cache'
    return resp


@app.route('/')
def index():
    html = get_cached_html()
    etag = hashlib.md5(html.encode('utf-8')).hexdigest()
    if request.headers.get('If-None-Match') == etag:
        return '', 304
    resp = Response(html)
    resp.headers['ETag'] = etag
    resp.headers['Cache-Control'] = 'no-cache'
    return resp

@app.route('/resources', methods=['GET'])
def get_resources():
    try:
        ram = psutil.virtual_memory()
        ram_used_gb = (ram.total - ram.available) / (1024**3)
        vram_used_gb = None
        if nvml_available():
            try:
                handle = pynvml.nvmlDeviceGetHandleByIndex(0)
                info = pynvml.nvmlDeviceGetMemoryInfo(handle)
                vram_used_gb = info.used / (1024**3)
            except Exception:
                pass
        if vram_used_gb is None:
            try:
                output = subprocess.check_output(
                    ['rocm-smi', '--showmeminfo', 'vram'],
                    text=True, timeout=5, stderr=subprocess.DEVNULL,
                    creationflags=_no_window(),
                )
                match = re.search(r'Used\s+(\d+)\s+MB', output)
                if match:
                    vram_used_gb = float(match.group(1)) / 1024
            except Exception:
                pass
        if vram_used_gb is None and platform.system() == "Darwin":
            vram_used_gb = ram_used_gb
        resp = jsonify({
            'ram_used': ram_used_gb,
            'vram_used': vram_used_gb,
            'ram_total': ram.total / (1024**3)
        })
        # A live gauge must never be served from a browser cache.
        resp.headers['Cache-Control'] = 'no-store'
        return resp
    except Exception as e:
        return jsonify({'error': str(e)}), 500

# ── Cached vision check ──
@lru_cache(maxsize=128)
def cached_vision_check(provider_name, model):
    if provider_name == 'ollama' and model:
        try:
            resp = requests.post(f"{OLLAMA_BASE_URL}/api/show", json={"name": model}, timeout=5)
            if resp.status_code == 200:
                data = resp.json()
                details = data.get("details", {})
                caps = details.get("capabilities", [])
                if "vision" in caps:
                    return True
                family = details.get("family", "").lower()
                vision_families = VISION_MODELS["ollama"]
                return any(kw in family for kw in vision_families)
        except Exception:
            pass
    return model_supports_vision(provider_name, model)

# Pre‑warm vision cache in background
def prewarm_vision_cache():
    cached_vision_check("ollama", current_model)
    try:
        resp = requests.get(f"{OLLAMA_BASE_URL}/api/tags", timeout=3)
        if resp.status_code == 200:
            models = [m['name'] for m in resp.json().get('models', [])]
            for m in models:
                cached_vision_check("ollama", m)
    except Exception:
        pass
threading.Thread(target=prewarm_vision_cache, daemon=True).start()

@app.route('/check_vision', methods=['POST'])
def check_vision():
    data = request.get_json() or {}
    provider_name = data.get('provider', 'ollama')
    model = data.get('model', '')
    has_vision = cached_vision_check(provider_name, model)
    return jsonify({"vision": has_vision})

@app.route('/providers/models', methods=['POST'])
def get_provider_models():
    data = request.get_json() or {}
    provider_name = data.get('provider', 'ollama')
    api_key = sanitize_api_key(data.get('api_key', None))
    models = _cached_models(provider_name, api_key or 'None')
    return jsonify({'models': models})


@app.route('/providers/model_catalog', methods=['POST'])
def get_provider_model_catalog():
    """Metadata-rich model list for the DeepSeek picker (name, description, context
    window, input modalities, reasoning/effort). Falls back to the plain list for
    providers without a catalogue, so the frontend always has something to render."""
    data = request.get_json() or {}
    provider_name = data.get('provider', 'ollama')
    api_key = sanitize_api_key(data.get('api_key', None))
    provider = providers.get(provider_name)
    if provider is not None and hasattr(provider, 'model_catalog'):
        try:
            return jsonify({'models': provider.model_catalog(api_key=api_key)})
        except Exception:
            pass
    return jsonify({'models': _cached_models(provider_name, api_key or 'None')})


@app.route('/api/free_providers', methods=['GET'])
def get_free_providers():
    """Free AI provider guide: quota, signup link, env var and whether a key
    is already configured on this machine (so the UI can badge ready providers)."""
    items = []
    for p in FREE_PROVIDER_CATALOG:
        entry = dict(p)
        entry["configured"] = bool(os.environ.get(p.get("env", "")))
        items.append(entry)
    items.extend([
        {"id": "llamacpp", "name": "llama.cpp (local)", "kind": "local",
         "limit": "Unlimited — runs on your hardware, offline",
         "models": "Any GGUF in models/", "env": "", "signup": "",
         "note": "Zero rate limits; no API key.", "configured": True},
        {"id": "ollama", "name": "Ollama (local)", "kind": "local",
         "limit": "Unlimited — runs on your hardware",
         "models": "Any pulled Ollama model", "env": "", "signup": "",
         "note": "Zero rate limits; no API key.", "configured": True},
    ])
    return jsonify(items)



# Model lists CHANGE while the app runs: you pull a model in Ollama, download a
# GGUF into models/, or install llama.cpp. An @lru_cache here cached the answer
# for the life of the process, so the dropdown stayed empty until a restart -
# exactly what happens when Ollama is installed after TrioForge was started.
# A short TTL keeps it fast without ever going permanently stale.
_MODELS_TTL_SECONDS = 10
_models_cache: dict = {}
_models_cache_lock = threading.Lock()


def _models_cache_clear() -> None:
    """Forget cached model lists (call after pulling/downloading/removing a model)."""
    with _models_cache_lock:
        _models_cache.clear()


def _cached_models(provider_name, api_key):
    now = time.time()
    key = (provider_name, api_key)
    with _models_cache_lock:
        hit = _models_cache.get(key)
        if hit and (now - hit[0]) < _MODELS_TTL_SECONDS:
            return hit[1]

    models = []
    provider = providers.get(provider_name)
    if provider:
        try:
            models = provider.list_models(api_key=api_key if api_key != 'None' else None)
        except Exception:
            models = []

    with _models_cache_lock:
        _models_cache[key] = (now, models)
    return models

@app.route('/api/models/download', methods=['POST'])
def download_hf_model():
    """Download a GGUF model (and optional mmproj projector) from Hugging Face
    into the local models/ folder so llama.cpp can run it locally."""
    data = request.get_json(silent=True) or {}
    repo_id = (data.get('repo_id') or '').strip()
    filename = (data.get('filename') or '').strip()
    mmproj_filename = (data.get('mmproj_filename') or '').strip()

    if not repo_id:
        return jsonify({'error': 'HuggingFace repo id is required (e.g. bartowski/Qwen2.5-7B-Instruct-GGUF).'}), 400
    if not filename and not mmproj_filename:
        return jsonify({'error': 'Specify a GGUF filename, an mmproj filename, or both.'}), 400

    try:
        from huggingface_hub import hf_hub_download
    except ImportError:
        return jsonify({'error': f'huggingface_hub is not installed. Run: {_pip("huggingface_hub")}'}), 500

    models_dir = root_path("models")
    os.makedirs(models_dir, exist_ok=True)
    downloaded = []

    for fname in (filename, mmproj_filename):
        if not fname:
            continue
        try:
            local_path = hf_hub_download(
                repo_id=repo_id,
                filename=fname,
                local_dir=models_dir,
            )
            downloaded.append(os.path.basename(local_path))
        except Exception as e:
            return jsonify({'error': f'Failed to download {fname}: {e}'}), 500

    # Invalidate cached model lists so the new file shows up immediately.
    _models_cache_clear()
    llcpp = providers.get("llamacpp")
    if llcpp:
        llcpp.available_models = llcpp._discover_models()
    return jsonify({'ok': True, 'downloaded': downloaded})


@app.route('/set_model', methods=['POST'])
def set_model():
    global current_model, _cached_html
    data = request.get_json() or {}
    model = data.get('model')
    if not model:
        return jsonify({'error': 'No model provided'}), 400
    try:
        resp = requests.get(f"{OLLAMA_BASE_URL}/api/tags", timeout=3)
        if resp.status_code == 200:
            models = [m['name'] for m in resp.json().get('models', [])]
            if model not in models:
                return jsonify({'error': f'Model "{model}" not found in Ollama. Please pull it first.'}), 400
    except Exception:
        pass
    # Unload the PREVIOUS Ollama model before switching, so RAM/VRAM doesn't
    # stack up when the user jumps between several models in one session.
    old_model = current_model
    if old_model and old_model != model:
        try:
            requests.post(
                f"{OLLAMA_BASE_URL}/api/generate",
                json={"model": old_model, "prompt": "", "keep_alive": 0},
                timeout=5,
            )
        except Exception:
            pass
    current_model = model
    save_model_config(model)
    providers["ollama"].model = model
    cached_vision_check.cache_clear()
    _models_cache_clear()
    _cached_html = None
    return jsonify({'ok': True, 'model': model})


# ── llama.cpp server lifecycle (auto-run when provider selected) ──
@app.route('/api/llamacpp/status', methods=['GET'])
def llamacpp_status():
    return jsonify(llamacpp_service.status())


@app.route('/api/llamacpp/start', methods=['POST'])
def llamacpp_start():
    data = request.get_json(silent=True) or {}
    model = data.get('model')
    ctx_size = data.get('ctx_size')
    return jsonify(llamacpp_service.start(model=model, ctx_size=ctx_size))


@app.route('/api/llamacpp/stop', methods=['POST'])
def llamacpp_stop():
    return jsonify(llamacpp_service.stop())


@app.route('/api/llamacpp/capabilities', methods=['GET'])
def llamacpp_capabilities():
    """Return each llama.cpp model with its input capabilities (folder-based)."""
    try:
        llcpp = providers.get("llamacpp")
        return jsonify(llcpp.list_models_with_caps())
    except Exception as e:
        return jsonify({'error': str(e)}), 500


# ── Services control panel (turn a specific service on/off) ──
@app.route('/api/services', methods=['GET'])
def services_status():
    return jsonify({
        "llamacpp": llamacpp_service.status(),
        "voice": voice_service.status(),
        "comfyui": _comfyui_status(),
    })


def _comfyui_status():
    """ComfyUI status for the Services panel: running + install location."""
    info = comfyui_service.detect_comfyui()
    # The raw connection error is diagnostic noise in a status panel - "running:
    # false" already says it. Drop it rather than leak a URL/stack into the UI.
    info.pop("error", None)
    install = comfyui_service.find_comfyui_install()
    info["installed"] = bool(install)
    info["install_path"] = install or ""
    return info


@app.route('/api/voice/install', methods=['POST'])
def voice_install():
    """Install the speech-to-speech package for voice-to-voice (required, bundled
    with llama.cpp). Explicitly user-triggered; may pull torch + TTS models (~GB)."""
    import subprocess as _sp
    import shutil as _sh
    if _sh.which("speech-to-speech"):
        return jsonify({"ok": True, "path": _sh.which("speech-to-speech"), "message": "already installed"})
    try:
        r = _sp.run([sys.executable, "-m", "pip", "install", "speech-to-speech"],
                    capture_output=True, text=True, timeout=1800)
        if r.returncode == 0:
            return jsonify({"ok": True, "message": "speech-to-speech installed",
                            "path": _sh.which("speech-to-speech") or ""})
        return jsonify({"ok": False, "error": (r.stderr or r.stdout or "")[-500:]}), 400
    except Exception as e:
        return jsonify({"ok": False, "error": str(e)}), 500


@app.route('/api/llamacpp/install', methods=['POST'])
def llamacpp_install():
    """Auto-download + install llama.cpp for the detected GPU backend.

    Lets macOS/Linux/Windows users avoid a manual llama.cpp install: the app
    detects the backend, downloads the right prebuilt build, and returns the
    llama-server path. This is explicitly user-triggered (never runs on startup).
    """
    import llama_installer
    try:
        result = llama_installer.install_llamacpp()
    except Exception as e:
        return jsonify({'ok': False, 'path': '', 'error': str(e)}), 500
    status_code = 200 if result.get("ok") else 400
    return jsonify(result), status_code


@app.route('/api/llamacpp/install_status', methods=['GET'])
def llamacpp_install_status():
    """Report whether a llama-server is already available (path or '') for the UI."""
    import llama_installer
    installed = llama_installer.find_installed()
    return jsonify({"installed": bool(installed), "path": installed or ""})


@app.route('/api/ui_settings', methods=['GET'])
def ui_settings_get():
    return jsonify(_load_ui_settings())


@app.route('/api/ui_settings', methods=['POST'])
def ui_settings_save():
    data = request.get_json(silent=True)
    if not isinstance(data, dict):
        return jsonify({"ok": False, "error": "expected an object"}), 400
    _save_ui_settings(data)
    return jsonify({"ok": True})


# Extensions served INLINE, with their real type. Anything else - .html, .svg, .js,
# .py, .exe, an unknown extension - is sent as an opaque download instead, because an
# attachment is user content and serving it as markup on the app's own origin would
# run it with the app's privileges.
_ATTACHMENT_INLINE_TYPES = {
    ".mp4": "video/mp4", ".webm": "video/webm", ".mov": "video/quicktime",
    ".mkv": "video/x-matroska", ".avi": "video/x-msvideo",
    ".mp3": "audio/mpeg", ".wav": "audio/wav", ".flac": "audio/flac",
    ".ogg": "audio/ogg", ".oga": "audio/ogg", ".m4a": "audio/mp4",
    ".opus": "audio/ogg", ".aac": "audio/aac", ".wma": "audio/x-ms-wma",
    ".png": "image/png", ".jpg": "image/jpeg", ".jpeg": "image/jpeg",
    ".gif": "image/gif", ".webp": "image/webp", ".bmp": "image/bmp",
    ".pdf": "application/pdf", ".txt": "text/plain",
}


@app.route('/json_configuration/attachments/<name>')
def serve_attachment(name):
    """Serve a stored attachment - the video/audio a message points at.

    Large media cannot travel inline (base64 in the message body was capped at
    25 MB), so an uploaded video or recording is referenced by name and fetched from
    here. This route did not exist, so every large attachment rendered as a dead
    player showing 0:00 - the message pointed at a 404.

    The name must be one this app generated (a 32-hex id with an optional extension
    and nothing that looks like a path), so a request can never reach outside the
    store. conditional=True is what gives Range support, so a long video can be
    scrubbed and resumed instead of only played from the beginning.
    """
    path = _attachment_path({"id": name})
    if not path:
        return jsonify({"error": "not found"}), 404
    mime = _ATTACHMENT_INLINE_TYPES.get(os.path.splitext(path)[1].lower())
    if mime is None:
        return send_file(path, conditional=True, as_attachment=True,
                         download_name=os.path.basename(path),
                         mimetype="application/octet-stream")
    return send_file(path, conditional=True, mimetype=mime)


def _integrity_module():
    """Import the integrity checker regardless of how sys.path is arranged.

    app.py lives in py/ and imports its siblings as top-level modules, while
    py/tools/ is normally reached by putting that directory itself on the path. Try
    both, then fall back to loading the file directly, so the check is never simply
    "unavailable" because of an import path.
    """
    try:
        from tools import integrity as mod
        return mod
    except Exception:
        pass
    try:
        import integrity as mod            # when py/tools is already on sys.path
        return mod
    except Exception:
        pass
    import importlib.util
    path = root_path("py", "tools", "integrity.py")
    spec = importlib.util.spec_from_file_location("tf_integrity", path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


@app.route('/api/integrity/check', methods=['GET'])
def integrity_check():
    """Check this app against its own baseline, and scan for injected code.

    Read-only: it hashes the app's files, compares them with the committed
    integrity-manifest.json, and scans for the fingerprints of injected code (plus
    markup stashed inside the executables it ships). It is a check you can run, not an
    antivirus - the report says so, so a clean result is not mistaken for a guarantee.
    """
    try:
        mod = _integrity_module()
        report = mod.check(root_path())
    except Exception as exc:
        logger.warning("Integrity check failed: %s", exc)
        return jsonify({"error": "integrity check failed: {}".format(exc)}), 500
    return jsonify(report)


@app.route('/api/integrity/baseline', methods=['POST'])
def integrity_baseline():
    """Record the CURRENT files as the trusted baseline.

    Needed after a deliberate edit (yours, or an update), otherwise every future check
    reports those files as modified. Deliberately a separate, explicit action: silently
    re-baselining is exactly what would hide real tampering.
    """
    try:
        mod = _integrity_module()
        manifest = mod.write_baseline(root_path(), note="baseline set from the app")
    except Exception as exc:
        return jsonify({"ok": False, "error": str(exc)}), 500
    count = len(manifest.get("files") or {})
    logger.warning("Integrity baseline rewritten on request: %d file(s)", count)
    return jsonify({"ok": True, "files": count,
                    "generated": manifest.get("generated", "")})


@app.route('/api/attach/upload', methods=['POST'])
def attach_upload():
    """Stream a large attachment to disk and return the stored file name.

    The chat endpoint carries attachments as base64 inside its JSON and its body is
    capped at 25 MB, so a 563 MB meeting recording (~750 MB as base64) can never get
    through - Flask answered 413 and the audio path saw an empty payload. Big media
    is uploaded here instead: streamed straight to disk (no base64 inflation), and
    the chat message then references it by name.
    """
    hint = os.path.basename(request.args.get('name') or 'attachment')
    ext = os.path.splitext(hint)[1][:12]
    fname = "{}{}".format(uuid.uuid4().hex, ext)
    dest = os.path.join(UPLOADS_DIR, fname)
    total = 0
    try:
        os.makedirs(UPLOADS_DIR, exist_ok=True)
        with open(dest, 'wb') as fh:
            stream = request.stream
            while True:
                chunk = stream.read(1 << 20)      # 1 MB at a time
                if not chunk:
                    break
                fh.write(chunk)
                total += len(chunk)
    except Exception as e:
        try:
            os.remove(dest)
        except Exception:
            pass
        logger.warning("Attachment upload failed: %s", e)
        return jsonify({'ok': False, 'error': str(e)}), 500
    if total == 0:
        try:
            os.remove(dest)
        except Exception:
            pass
        return jsonify({'ok': False, 'error': 'the upload was empty'}), 400
    logger.info("Attachment uploaded: %s (%d bytes) as %s", hint, total, fname)
    return jsonify({'ok': True, 'id': fname, 'name': hint, 'size': total,
                    'mime': request.headers.get('Content-Type') or ''})


@app.route('/api/ffmpeg/status', methods=['GET'])
def ffmpeg_status():
    """Report which ffmpeg audio/video conversion will use, and how old it is.

    Age matters: an ancient build (a real user had a 2013 one shipped inside a
    Python package) silently fails on modern containers, and every audio/video
    feature then reported a misleading "is ffmpeg installed?" error.
    """
    import video_to_text
    path = video_to_text.find_ffmpeg()
    return jsonify({
        "installed": bool(path),
        "path": path or "",
        "version": video_to_text.ffmpeg_version(path) if path else "",
        "managed": bool(path and "tools" + os.sep + "ffmpeg" in path),
    })


@app.route('/api/ffmpeg/install', methods=['POST'])
def ffmpeg_install():
    """Download a current ffmpeg into tools/ffmpeg (explicit user action only)."""
    import ffmpeg_installer
    import video_to_text
    try:
        result = ffmpeg_installer.install_ffmpeg()
    except Exception as e:
        return jsonify({'ok': False, 'path': '', 'error': str(e)}), 500
    if result.get("ok"):
        # Drop the cached lookup so the very next conversion uses the new build.
        video_to_text._FFMPEG_CACHE.clear()
        result["version"] = video_to_text.ffmpeg_version(result.get("path", ""))
    return jsonify(result), (200 if result.get("ok") else 400)


@app.route('/api/services/voice/start', methods=['POST'])
def voice_start():
    return jsonify(voice_service.start())


@app.route('/api/services/voice/stop', methods=['POST'])
def voice_stop():
    return jsonify(voice_service.stop())


@app.route('/api/services/comfyui/start', methods=['POST'])
def comfyui_start():
    """Start (or auto-start) the ComfyUI server in the background."""
    try:
        comfyui_service.ensure_comfyui_running()
        return jsonify({"running": True, "message": "ComfyUI is running."})
    except Exception as e:  # noqa: BLE001 - surface the actionable message
        return jsonify({"running": False, "error": str(e)}), 400


@app.route('/api/services/comfyui/stop', methods=['POST'])
def comfyui_stop():
    return jsonify(comfyui_service.stop_comfyui())


@app.route('/api/comfyui/open_desktop', methods=['POST'])
def comfyui_open_desktop():
    """Launch Comfy Desktop directly - no server, no install, just the app."""
    try:
        return jsonify(comfyui_service.open_comfyui_desktop())
    except Exception as e:  # noqa: BLE001 - surface the "not installed" message
        return jsonify({"ok": False, "error": str(e)}), 400


@app.route('/api/shutdown', methods=['POST'])
def shutdown_all():
    """Stop every TrioForge service and exit the server.

    The desktop window calls this when it is closed, so closing the app also frees
    everything it started - the llama.cpp server, the voice agent, and Ollama's
    loaded model - instead of leaving a Python process and gigabytes of model
    resident after the window is gone. Local-only on purpose: in host mode a remote
    visitor must not be able to kill the server.
    """
    if request.remote_addr not in ("127.0.0.1", "::1", "localhost"):
        return jsonify({"error": "shutdown is local-only"}), 403

    def _teardown():
        time.sleep(0.5)                     # let the HTTP reply flush first
        try:
            llamacpp_service.stop()
        except Exception:
            pass
        try:
            voice_service.stop()
        except Exception:
            pass
        try:
            requests.post(
                f"{OLLAMA_BASE_URL}/api/generate",
                json={"model": current_model, "prompt": "", "keep_alive": 0},
                timeout=3)
        except Exception:
            pass
        # os._exit skips atexit, so MCP servers (node/npx trees) and any other
        # children would be orphaned and pile up memory. Stop them explicitly.
        try:
            import mcp_client
            mcp_client.shutdown()
        except Exception:
            pass
        kill_children()
        os._exit(0)

    threading.Thread(target=_teardown, daemon=True).start()
    return jsonify({"ok": True, "shutting_down": True})


@app.route('/deepseek/model_info', methods=['GET'])
def deepseek_model_info():
    model = request.args.get('model')
    if not model:
        return jsonify({"error": "No model specified"}), 400
    provider = providers.get('deepseek')
    if provider and hasattr(provider, 'get_model_info'):
        return jsonify(provider.get_model_info(model))
    return jsonify({"error": "DeepSeek provider not available"}), 404

@app.route('/deepseek/status', methods=['GET'])
def deepseek_status():
    provider = providers.get('deepseek')
    if not provider:
        return jsonify({"ok": False, "error": "Provider not initialized"}), 503
    key = sanitize_api_key(request.args.get('api_key', None))
    if key:
        provider._default_key = key
    return jsonify(provider.get_status())

@app.route('/api/personas', methods=['GET'])
def personas_endpoint():
    return jsonify(personas.list_personas())

@app.route('/api/stats', methods=['GET'])
def stats_endpoint():
    """Aggregate token + estimated-cost usage, grouped by provider and by session."""
    with _sqlite_lock:
        cur = _sqlite_conn.cursor()
        cur.execute("""
            SELECT provider,
                   COUNT(*) AS requests,
                   COALESCE(SUM(prompt_tokens), 0),
                   COALESCE(SUM(completion_tokens), 0),
                   COALESCE(SUM(cost), 0)
            FROM usage_stats
            GROUP BY provider
            ORDER BY SUM(cost) DESC
        """)
        by_provider = [
            {
                "provider": r[0],
                "requests": r[1],
                "prompt_tokens": r[2],
                "completion_tokens": r[3],
                "total_tokens": r[2] + r[3],
                "cost": round(r[4], 8),
            }
            for r in cur.fetchall()
        ]
        cur.execute("""
            SELECT session_id, provider, model,
                   COALESCE(SUM(prompt_tokens), 0),
                   COALESCE(SUM(completion_tokens), 0),
                   COALESCE(SUM(cost), 0),
                   MAX(created_at)
            FROM usage_stats
            GROUP BY session_id, provider, model
            ORDER BY MAX(created_at) DESC
            LIMIT 200
        """)
        by_session = [
            {
                "session_id": r[0],
                "provider": r[1],
                "model": r[2],
                "prompt_tokens": r[3],
                "completion_tokens": r[4],
                "total_tokens": r[3] + r[4],
                "cost": round(r[5], 8),
                "last_used": r[6],
            }
            for r in cur.fetchall()
        ]
    total_cost = round(sum(p["cost"] for p in by_provider), 8)
    total_tokens = sum(p["total_tokens"] for p in by_provider)
    return jsonify({
        "by_provider": by_provider,
        "by_session": by_session,
        "total_cost": total_cost,
        "total_tokens": total_tokens,
        "pricing": PROVIDER_PRICING,
    })

@app.route('/api/generate_image', methods=['POST'])
def generate_image():
    """Generate an image via the Gemini/OpenRouter provider APIs, or ComfyUI for local models."""
    data = request.get_json(silent=True) or {}
    prompt = (data.get('prompt') or '').strip()
    if not prompt:
        return jsonify({'error': 'Prompt is required'}), 400
    model = (data.get('model') or 'Tongyi-MAI/Z-Image-Turbo').strip()
    width = int(data.get('width') or 1024)
    height = int(data.get('height') or 1024)
    # 0 means "not specified": the workflow's OWN step count is used. Forcing a
    # generic value here is what made images blurry - FHDR-Setup is tuned for 20
    # steps and the UI's 4 turned a sharp portrait into an undefined mush (same
    # prompt, same seed, same size: 4 steps soft, 20 steps crisp). Z-Image-Turbo
    # wants 8. The workflow author's value is the sane default; the box overrides.
    steps = int(data.get('steps') or 0)

    # The seed is chosen HERE, not buried in the graph builder, so the caption can
    # report it: without it a picture you liked could never be asked for again.
    # (Reproducing it needs TRIOFORGE_COMFYUI_CACHE=ram - see unload_models.)
    seed = int(data.get('seed') or 0) or random.randint(0, 2**32 - 1)

    # Free VRAM first: unload the current Ollama model so the image model fits.
    try:
        requests.post(
            f"{OLLAMA_BASE_URL}/api/generate",
            json={"model": current_model, "prompt": "", "keep_alive": 0},
            timeout=3,
        )
    except Exception:
        pass

    out_dir = root_path("static", "uploads", "generated")
    os.makedirs(out_dir, exist_ok=True)
    base = os.path.join(out_dir, uuid.uuid4().hex)
    tmp = base + ".bin"
    backend = (data.get('backend') or 'gemini').strip().lower()
    api_key = sanitize_api_key(data.get('api_key', None))
    used_wf = None                      # the ComfyUI workflow that actually ran

    try:
        if backend == 'gemini':
            gp = providers.get('gemini')
            ext = gp.generate_image(
                prompt, tmp, model=data.get('image_model') or None, api_key=api_key,
                aspect_ratio=data.get('aspect_ratio') or "1:1",
            )
        elif backend == 'openrouter':
            gp = providers.get('openrouter')
            ext = gp.generate_image(
                prompt, tmp, model=data.get('image_model') or None, api_key=api_key,
                aspect_ratio=data.get('aspect_ratio') or "1:1",
                image_size=data.get('image_size') or "1K",
            )
        else:
            comfy_workflow = (data.get('workflow') or '').strip()
            if not comfy_workflow:
                if model.startswith("comfyui::"):
                    comfy_workflow = model[len("comfyui::"):]
                elif model:
                    comfy_workflow = model
            used_wf = comfyui_service.generate_image(
                prompt, tmp, workflow=comfy_workflow or None, width=width,
                height=height, steps=steps, seed=seed, timeout=900,
            )
            ext = ".png"
        final = base + ext
        os.replace(tmp, final)
        out_name = os.path.basename(final)
    except Exception as e:
        return jsonify({'error': f'Image generation failed: {str(e)}'}), 500

    url = f'/static/uploads/generated/{out_name}'
    meta_kind = "api" if backend in ('gemini', 'openrouter') else "local"
    if backend == 'gemini':
        bot_label = "🖼️ Image generated via Gemini"
    elif backend == 'openrouter':
        bot_label = "🖼️ Image generated via OpenRouter"
    else:
        # Name the workflow that actually ran. Without it the caption said only
        # "via ComfyUI", which hides WHICH model made the picture - so a censored
        # default model looked like the app refusing, when the uncensored workflow
        # was simply never selected.
        bot_label = "🖼️ Image generated via ComfyUI"
        try:
            if used_wf and used_wf.get("name"):
                bot_label += f" · {used_wf['name']}"
            bot_label += f" · seed {seed}"
        except Exception:  # noqa: BLE001 - a label is never worth failing a run
            pass

    cid = (data.get('conversation_id') or '').strip()
    if cid:
        try:
            # Persist the prompt + image into the conversation so the history
            # survives a reload and the delete buttons can remove it.
            add_message(cid, "user", prompt)
            img_b64 = ""
            try:
                with open(final, "rb") as f:
                    img_b64 = base64.b64encode(f.read()).decode("utf-8")
            except Exception:
                pass
            add_message(
                cid, "bot", bot_label,
                images=[{"name": out_name, "b64": img_b64, "mime": "image/png"}],
                meta={"kind": meta_kind},
            )
            return jsonify({'ok': True, 'url': url, 'label': bot_label, 'seed': seed,
                            'conversation_id': cid})
        except Exception as e:
            return jsonify({'ok': True, 'url': url, 'label': bot_label, 'seed': seed,
                            'conversation_id': cid,
                            'warning': f'Image generated, but history was not saved: {e}'})
    return jsonify({'ok': True, 'url': url, 'label': bot_label, 'seed': seed})

@app.route('/api/image_models', methods=['GET'])
def image_models():
    """Text-to-image workflows ComfyUI can actually run.

    This used to offer exactly two entries (Z-Image-Turbo and FHDR), which made
    the app look like it had fewer models than the ComfyUI install it drives -
    the same install has Z-Image-Base, Qwen-Image, Flux.2, Krea and more. Every
    ready "Text to Image ..." workflow is listed now, with the fast default
    first, and anything whose model files are missing is left out so picking one
    cannot end in "missing model file: ...".
    """
    options = []
    try:
        candidates = [wf for wf in comfyui_service.discover_workflows()
                      if wf.get("is_fhdr") or "text to image" in (wf.get("name") or "").lower()]
        try:
            ready = [wf for wf in candidates if comfyui_service.workflow_ready(wf)]
        except Exception:
            ready = []          # ComfyUI not up: fall back rather than show nothing
        pool = ready or candidates

        def _rank(wf):
            name = (wf.get("name") or "").lower()
            if wf.get("is_z_image") and "turbo" in name:
                return 0        # the fast default stays first
            if wf.get("is_fhdr"):
                return 1
            return 2

        for wf in sorted(pool, key=lambda w: (_rank(w), (w.get("name") or "").lower())):
            options.append({"label": wf["name"], "value": "comfyui::" + wf["id"]})
    except Exception:
        pass
    return jsonify(options)

@app.route('/api/comfyui/status', methods=['GET'])
def comfyui_status():
    """Live ComfyUI detection: running state, install path, workflows."""
    try:
        info = comfyui_service.detect_comfyui()
        if info.get("running"):
            info["install"] = comfyui_service.find_comfyui_install()
            info["workflows"] = comfyui_service.discover_workflows()
        return jsonify(info)
    except Exception as e:
        return jsonify({"running": False, "error": str(e)})

@app.route('/api/memory', methods=['GET'])
def memory_status():
    """Live RAM/VRAM and what is holding it, for the top-bar indicator."""
    vm = psutil.virtual_memory()
    out = {
        "ram_used_gb": round(vm.used / 1024 ** 3, 1),
        "ram_total_gb": round(vm.total / 1024 ** 3, 1),
        "ram_percent": int(vm.percent),
    }
    try:
        from hardware import gpu_live
        g = gpu_live() or {}
        if g.get("total"):
            out["vram_used_gb"] = round((g.get("used") or 0) / 1024 ** 3, 1)
            out["vram_total_gb"] = round(g.get("total") / 1024 ** 3, 1)
    except Exception:  # noqa: BLE001 - no GPU probe must break the indicator
        pass
    out["comfyui_running"] = bool(comfyui_service.is_comfyui_running())
    try:
        out["llama_running"] = bool(llamacpp_service._process is not None
                                    and llamacpp_service._process.poll() is None)
    except Exception:  # noqa: BLE001
        out["llama_running"] = False
    return jsonify(out)


@app.route('/api/memory/free', methods=['POST'])
def memory_free():
    """Unload everything that is merely resident, and say what was freed.

    Everything here is recoverable: the next request simply reloads the model or
    restarts ComfyUI. That is the whole point - nothing is lost, only memory.
    """
    freed = []
    try:
        requests.post(f"{OLLAMA_BASE_URL}/api/generate",
                      json={"model": current_model, "prompt": "", "keep_alive": 0},
                      timeout=3)
        freed.append("Ollama model")
    except Exception:  # noqa: BLE001 - ollama may simply not be running
        pass
    try:
        res = llamacpp_service.stop()
        if res.get("killed"):          # only say so when something really died
            freed.append("llama.cpp")
    except Exception:  # noqa: BLE001
        pass
    try:
        res = comfyui_service.stop_comfyui()
        if res.get("message") == "ComfyUI stopped.":
            freed.append("ComfyUI")
    except Exception:  # noqa: BLE001
        pass
    return jsonify({"ok": True, "freed": freed})


@app.route('/api/tts/voices', methods=['GET'])
def tts_voices():
    """Voices for the read-aloud picker.

    The browser can only speak with voices the OS has installed - on a stock
    Windows that is three (David, Mark, Zira) - so the picker also offers the
    neural voices here. The response always carries ``available`` and ``reason``
    so the UI can explain a missing list instead of showing an empty box.
    """
    try:
        info = neural_voice.status()
        listing = neural_voice.voices() if info["available"] else []
        info["voices"] = listing
        info["count"] = len(listing)
        info["ok"] = True
        return jsonify(info)
    except Exception as e:  # noqa: BLE001 - the picker must never 500
        return jsonify({"ok": False, "available": False, "voices": [],
                        "reason": f"Neural voices unavailable: {e}"})


@app.route('/api/tts/speak', methods=['POST'])
def tts_speak():
    """Render text with a neural voice and return MP3 bytes.

    Used by the read-aloud button when the picked voice starts with "neural:".
    Every failure comes back as JSON with a readable ``error`` and status 503 so
    the UI can fall back to the offline Windows voice.
    """
    data = request.get_json(silent=True) or {}
    text = (data.get('text') or '')
    voice = (data.get('voice') or neural_voice.DEFAULT_VOICE)
    try:
        rate = int(data.get('rate') or 0)
    except (TypeError, ValueError):
        rate = 0
    try:
        pitch = int(data.get('pitch') or 0)
    except (TypeError, ValueError):
        pitch = 0
    try:
        audio = neural_voice.synthesize(text, voice, rate, pitch)
    except neural_voice.NeuralVoiceError as e:
        return jsonify({"ok": False, "error": str(e)}), 503
    except Exception as e:  # noqa: BLE001
        return jsonify({"ok": False, "error": f"Speech failed: {e}"}), 503
    resp = Response(audio, mimetype="audio/mpeg")
    resp.headers["Cache-Control"] = "no-store"
    resp.headers["Content-Length"] = str(len(audio))
    return resp


@app.route('/api/video_models', methods=['GET'])
def video_models():
    """ComfyUI video workflows for the video dropdown (live discovery)."""
    try:
        return jsonify([
            {"label": wf["name"], "value": "comfyui::video::" + wf["id"]}
            for wf in comfyui_service.discover_video_workflows()
        ])
    except Exception:
        return jsonify([])

@app.route('/api/openrouter/video_models', methods=['GET'])
def openrouter_video_models():
    """Live list of OpenRouter video-generation models."""
    try:
        key = sanitize_api_key(request.args.get('api_key', None))
        return jsonify(providers.get('openrouter').list_video_models(key or None))
    except Exception:
        return jsonify([])

@app.route('/api/openrouter/image_models', methods=['GET'])
def openrouter_image_models():
    """Live list of OpenRouter image-generation models."""
    try:
        key = sanitize_api_key(request.args.get('api_key', None))
        return jsonify(providers.get('openrouter').list_image_models(key or None))
    except Exception:
        return jsonify([])

@app.route('/api/generate_video', methods=['POST'])
def generate_video():
    """Generate a video via OpenRouter (cloud) or ComfyUI (local)."""
    data = request.get_json(silent=True) or {}
    prompt = (data.get('prompt') or '').strip()
    if not prompt:
        return jsonify({'error': 'Prompt is required'}), 400
    backend = (data.get('backend') or 'openrouter').strip().lower()
    api_key = sanitize_api_key(data.get('api_key', None))

    out_dir = root_path("static", "uploads", "generated_video")
    os.makedirs(out_dir, exist_ok=True)
    base = os.path.join(out_dir, uuid.uuid4().hex)
    tmp = base + ".bin"

    try:
        if backend == 'openrouter':
            gp = providers.get('openrouter')
            gp.generate_video(
                prompt, tmp, model=data.get('video_model') or None, api_key=api_key,
                duration=data.get('duration') or None,
                resolution=data.get('resolution') or None,
                aspect_ratio=data.get('aspect_ratio') or None,
                generate_audio=bool(data.get('generate_audio')),
            )
            ext = ".mp4"
        else:
            workflow = (data.get('workflow') or '').strip()
            if workflow.startswith("comfyui::video::"):
                workflow = workflow[len("comfyui::video::"):]
            elif workflow.startswith("comfyui::"):
                workflow = workflow[len("comfyui::"):]
            _, media_name = comfyui_service.generate_video(
                prompt, tmp, workflow=workflow or None,
                width=int(data.get('width') or 1280), height=int(data.get('height') or 720),
                length=int(data.get('length') or 81), steps=int(data.get('steps') or 0),
                timeout=1800,
            )
            ext = _safe_media_ext(os.path.splitext(media_name)[1], ".mp4")
        final = base + ext
        os.replace(tmp, final)
        url = f'/static/uploads/generated_video/{os.path.basename(final)}'

        # Persist the prompt + video into the conversation so it survives reload.
        cid = (data.get('conversation_id') or '').strip()
        if cid:
            try:
                add_message(cid, "user", prompt)
                meta_kind = "api" if backend == 'openrouter' else "local"
                bot_label = ("🎬 Video generated via OpenRouter" if backend == 'openrouter'
                             else "🎬 Video generated via ComfyUI")
                add_message(cid, "bot", bot_label, meta={"kind": meta_kind, "video": url})
                return jsonify({'ok': True, 'url': url, 'conversation_id': cid})
            except Exception as e:
                return jsonify({'ok': True, 'url': url, 'conversation_id': cid,
                                'warning': f'Video generated, but history not saved: {e}'})
        return jsonify({'ok': True, 'url': url})
    except Exception as e:
        return jsonify({'error': f'Video generation failed: {str(e)}'}), 500


@app.route('/api/audio_workflows', methods=['GET'])
def audio_workflows():
    """List auto-discovered ComfyUI text-to-audio workflows (Stable Audio, ACE-Step, etc.)."""
    options = []
    try:
        for wf in comfyui_service.discover_audio_workflows():
            options.append({
                "label": wf["name"],
                "value": "comfyui::audio::" + wf["id"],
                "kind": wf["kind"],
            })
    except Exception:
        pass
    return jsonify(options)


@app.route('/api/generate_audio', methods=['POST'])
def generate_audio():
    """Generate audio (text-to-audio / music / TTS) via ComfyUI."""
    data = request.get_json(silent=True) or {}
    prompt = (data.get('prompt') or '').strip()
    if not prompt:
        return jsonify({'error': 'Prompt is required'}), 400

    # Free VRAM first: unload the current Ollama model so the audio model fits.
    try:
        requests.post(
            f"{OLLAMA_BASE_URL}/api/generate",
            json={"model": current_model, "prompt": "", "keep_alive": 0},
            timeout=3,
        )
    except Exception:
        pass

    out_dir = root_path("static", "uploads", "generated_audio")
    os.makedirs(out_dir, exist_ok=True)
    base = os.path.join(out_dir, uuid.uuid4().hex)
    tmp = base + ".bin"

    try:
        workflow = (data.get('workflow') or '').strip()
        if workflow.startswith("comfyui::audio::"):
            workflow = workflow[len("comfyui::audio::"):]
        elif workflow.startswith("comfyui::"):
            workflow = workflow[len("comfyui::"):]
        _, media_name = comfyui_service.generate_audio(
            prompt, tmp, workflow=workflow or None,
            seed=data.get('seed') or None,
            duration=data.get('duration') or None,
            timeout=1800,
        )
        ext = _safe_media_ext(os.path.splitext(media_name)[1], ".mp3")
        final = base + ext
        os.replace(tmp, final)
        url = f'/static/uploads/generated_audio/{os.path.basename(final)}'

        cid = (data.get('conversation_id') or '').strip()
        if cid:
            try:
                add_message(cid, "user", prompt)
                add_message(cid, "bot", "🎵 Audio generated via ComfyUI",
                            meta={"kind": "local", "audio": url})
                return jsonify({'ok': True, 'url': url, 'conversation_id': cid})
            except Exception as e:
                return jsonify({'ok': True, 'url': url, 'conversation_id': cid,
                                'warning': f'Audio generated, but history not saved: {e}'})
        return jsonify({'ok': True, 'url': url})
    except Exception as e:
        return jsonify({'error': f'Audio generation failed: {str(e)}'}), 500

@app.route('/api/complete', methods=['POST'])
def complete():
    """Ghost-text: return a short continuation for the current message."""
    data = request.get_json(silent=True) or {}
    text = (data.get('text') or '').strip()
    if len(text) < 4:
        return jsonify({'suggestion': ''})
    provider_name = (data.get('provider') or 'ollama').lower()
    if provider_name in ('diffusers', 'voice'):
        return jsonify({'suggestion': ''})
    provider = providers.get(provider_name)
    if not provider:
        return jsonify({'suggestion': ''})
    model = data.get('model', None)
    api_key = sanitize_api_key(data.get('api_key', None))
    messages = [
        {"role": "system", "content": (
            "You are an inline autocomplete. Continue the user's unfinished message "
            "with a short, natural continuation. Output ONLY the continuation text "
            "(no quotes, no explanation), under 25 words."
        )},
        {"role": "user", "content": text},
    ]
    try:
        out = provider.generate(messages, model=model, api_key=api_key,
                                max_tokens=48, temperature=0.4)
        suggestion = (out or '').strip().split("\n")[0].strip()
        if suggestion.lower().startswith(text.lower()):
            suggestion = suggestion[len(text):].strip()
        return jsonify({'suggestion': suggestion[:200]})
    except Exception:
        return jsonify({'suggestion': ''})

@app.route('/conversations', methods=['GET'])
def list_conversations():
    sorted_list = get_sorted_conversations()
    counts = _message_counts()
    result = [{
        "id": c["id"],
        "title": c.get("title", "Untitled"),
        "created": c.get("created", ""),
        "last_activity": c.get("last_activity") or c.get("created", ""),
        "message_count": counts.get(c["id"], 0),
        "order": c.get("order", 0)
    } for c in sorted_list]
    return jsonify(result)

@app.route('/conversations', methods=['POST'])
def create_new_conversation():
    cid = create_conversation()
    return jsonify({"id": cid})

@app.route('/conversations/<cid>', methods=['DELETE'])
def delete_conversation_route(cid):
    ok = delete_conversation(cid)
    return jsonify({"ok": ok})

@app.route('/conversations/<cid>/messages', methods=['GET'])
def get_messages_route(cid):
    if cid not in load_conversations():
        return jsonify([])
    return jsonify(get_messages(cid))

@app.route('/clear_all', methods=['POST'])
def clear_all():
    data = request.get_json(silent=True) or {}
    cid = data.get('cid') or request.args.get('cid')
    if not cid:
        return jsonify({"ok": False, "message": "No conversation id (cid) provided"}), 400
    ok = clear_conversation_messages(cid)
    return jsonify({"ok": ok})

@app.route('/conversations/<cid>/messages/<int:idx>', methods=['PUT'])
def edit_message(cid, idx):
    data = request.get_json() or {}
    new_text = data.get('text', '').strip()
    if not new_text:
        return jsonify({'error': 'Text cannot be empty'}), 400
    with _sqlite_lock:
        cur = _sqlite_conn.cursor()
        cur.execute("SELECT id FROM messages WHERE conversation_id = ? ORDER BY created_at", (cid,))
        rowids = [row[0] for row in cur.fetchall()]
        if idx >= len(rowids):
            return jsonify({'error': 'Index out of range'}), 400
        rowid = rowids[idx]
        cur.execute("UPDATE messages SET content = ? WHERE id = ?", (new_text, rowid))
        _sqlite_conn.commit()
    return jsonify({'ok': True})

@app.route('/conversations/<cid>/messages/<int:idx>', methods=['DELETE'])
def delete_message(cid, idx):
    with _sqlite_lock:
        cur = _sqlite_conn.cursor()
        cur.execute("SELECT id, role, content, attachments, created_at FROM messages WHERE conversation_id = ? ORDER BY created_at", (cid,))
        rows = cur.fetchall()
        if idx < 0 or idx >= len(rows):
            return jsonify({'error': 'Index out of range'}), 400
        rowid = rows[idx][0]
        # Archive the single message before deleting it.
        try:
            backup_store.archive_message(cid, {
                "role": rows[idx][1],
                "content": rows[idx][2],
                "attachments": rows[idx][3],
                "created_at": rows[idx][4],
            })
        except Exception as e:
            logger.warning("Backup archive failed for message %s: %s", rowid, e)
        cur.execute("DELETE FROM messages WHERE id = ?", (rowid,))
        _sqlite_conn.commit()
    return jsonify({'ok': True})

@app.route('/conversations/<cid>/rename', methods=['PUT'])
def rename_conversation(cid):
    global _conversations_dirty
    data = request.get_json() or {}
    new_title = data.get('title', '').strip()
    if not new_title:
        return jsonify({'error': 'Title cannot be empty'}), 400
    _ensure_cache()
    if cid not in _conversations_cache:
        return jsonify({'error': 'Conversation not found'}), 404
    with _cache_lock:
        _conversations_cache[cid]['title'] = new_title
        _conversations_dirty = True
    save_conversations_async(_conversations_cache)
    return jsonify({'ok': True})

@app.route('/conversations/reorder', methods=['POST'])
def reorder_conversations():
    global _conversations_dirty
    data = request.get_json() or {}
    order_map = data.get('order')
    if not order_map or not isinstance(order_map, dict):
        return jsonify({'error': 'Invalid order data'}), 400
    _ensure_cache()
    with _cache_lock:
        for cid, new_order in order_map.items():
            if cid in _conversations_cache:
                _conversations_cache[cid]['order'] = int(new_order)
        _conversations_dirty = True
    save_conversations_async(_conversations_cache)
    return jsonify({'ok': True})

_SNIP_OPEN = "\ue000"   # private-use markers: never occur in real text, survive HTML escaping
_SNIP_CLOSE = "\ue001"


def _fts_query(raw: str) -> str:
    """Turn free user text into a SAFE FTS5 MATCH expression.

    Every token is quoted (so FTS operators in the input can't raise a syntax
    error) and gets a trailing ``*`` for prefix matching — so "hel wor" already
    finds "hello world" as you type. Tokens are ANDed.
    """
    toks = re.findall(r"[0-9A-Za-z_\u00c0-\uffff]{1,}", raw or "")[:12]
    if not toks:
        return ""
    return " ".join('"%s"*' % t.replace('"', '""') for t in toks)


@app.route('/messages/search', methods=['GET'])
def search_messages():
    """Ranked full-text search across ALL messages, with highlighted snippets.

    Returns the matching message (+ its conversation) so the UI can jump straight
    to the hit. Uses FTS5 when available and falls back to a LIKE scan otherwise.
    """
    q = (request.args.get('q') or '').strip()
    if not q:
        return jsonify({"results": [], "fts": _FTS_OK, "query": q})
    try:
        limit = max(1, min(int(request.args.get('limit', 40)), 200))
    except (TypeError, ValueError):
        limit = 40

    convs = load_conversations()
    results = []

    if _FTS_OK:
        match = _fts_query(q)
        if match:
            try:
                with _sqlite_lock:
                    cur = _sqlite_conn.cursor()
                    cur.execute(
                        "SELECT m.id, m.conversation_id, m.role, m.created_at, "
                        "snippet(messages_fts, 0, ?, ?, '…', 14) AS snip, "
                        "bm25(messages_fts) AS rank "
                        "FROM messages_fts JOIN messages m ON m.id = messages_fts.rowid "
                        "WHERE messages_fts MATCH ? ORDER BY rank LIMIT ?",
                        (_SNIP_OPEN, _SNIP_CLOSE, match, limit),
                    )
                    rows = cur.fetchall()
                for mid, cid, role, created, snip, rank in rows:
                    c = convs.get(cid) or {}
                    results.append({
                        "id": mid,
                        "conversation_id": cid,
                        "conversation_title": c.get("title", "Untitled"),
                        "role": role,
                        "created_at": created,
                        "snippet": snip,
                        "rank": rank,
                    })
                return jsonify({"results": results, "fts": True, "query": q})
            except sqlite3.OperationalError as e:
                logger.warning("FTS query failed (%s) — falling back to LIKE.", e)

    # ── Fallback: plain LIKE scan (no ranking, simple snippet) ──
    with _sqlite_lock:
        cur = _sqlite_conn.cursor()
        cur.execute(
            "SELECT id, conversation_id, role, created_at, content FROM messages "
            "WHERE LOWER(content) LIKE ? ORDER BY created_at DESC LIMIT ?",
            ('%' + q.lower() + '%', limit),
        )
        rows = cur.fetchall()
    for mid, cid, role, created, content in rows:
        c = convs.get(cid) or {}
        text = content or ""
        i = text.lower().find(q.lower())
        start = max(0, i - 60) if i >= 0 else 0
        snip = ("…" if start else "") + text[start:start + 180]
        if i >= 0:
            rel = i - start
            snip = (snip[:rel] + _SNIP_OPEN + snip[rel:rel + len(q)] + _SNIP_CLOSE + snip[rel + len(q):])
        results.append({
            "id": mid,
            "conversation_id": cid,
            "conversation_title": c.get("title", "Untitled"),
            "role": role,
            "created_at": created,
            "snippet": snip,
            "rank": 0,
        })
    return jsonify({"results": results, "fts": False, "query": q})


# ── Titles ───────────────────────────────────────────────────────────────────
# Filler words stripped when turning a first message into a readable title.
_TITLE_FILLER = re.compile(
    r'^(?:hi|hey|hello|please|pls|can you|could you|would you|can u|help me|i need|i want|'
    r'i would like|write me|write a|make a|create a|give me|show me|tell me|explain|'
    r'what is|whats|what are|how do i|how to|how can i|why is|why does|is it|are there)\b[\s,:]*',
    re.IGNORECASE,
)


def _heuristic_title(text: str, max_words: int = 7) -> str:
    """Turn a first message into a short, readable title (no model call).

    Beats the old raw ``text[:40]`` truncation, which produced titles like
    "can you help me with my python code th...".
    """
    t = re.sub(r'\s+', ' ', (text or '').strip())
    if not t:
        return ""
    # drop a leading filler phrase (may be chained: "hey, can you ...")
    for _ in range(3):
        new = _TITLE_FILLER.sub('', t).strip()
        if new == t or not new:
            break
        t = new
    # strip code fences / urls / markdown noise for a cleaner title
    t = re.sub(r'```.*?```', ' ', t, flags=re.DOTALL)
    t = re.sub(r'https?://\S+', ' ', t)
    t = re.sub(r'[*_`#>\[\]()]', ' ', t)
    t = re.sub(r'\s+', ' ', t).strip(' .,:;!?-')
    if not t:
        return ""
    words = t.split(' ')
    title = ' '.join(words[:max_words])
    if len(words) > max_words:
        title += '…'
    return title[0].upper() + title[1:] if title else ""


def _set_conversation_title(cid: str, title: str) -> bool:
    """Set a conversation title (only if it still looks auto/default)."""
    global _conversations_dirty
    if not cid or not title:
        return False
    _ensure_cache()
    with _cache_lock:
        conv = _conversations_cache.get(cid)
        if not conv:
            return False
        conv["title"] = title[:80]
        _conversations_dirty = True
    save_conversations_async(_conversations_cache)
    return True


def _llm_title(provider, model, api_key, user_text, bot_text) -> Optional[str]:
    """Ask the current model for a 3–6 word title. Best-effort; returns None on any issue."""
    prompt = (
        "Write a short title (3-6 words, no quotes, no trailing period) for a "
        "conversation that starts like this.\n\n"
        "USER: " + (user_text or "")[:600] + "\n"
        "ASSISTANT: " + (bot_text or "")[:600] + "\n\n"
        "Title:"
    )
    kwargs = {"model": model}
    if api_key:
        kwargs["api_key"] = api_key
    kwargs["max_tokens"] = 24
    out = provider.generate([{"role": "user", "content": prompt}], **kwargs)
    title = re.sub(r'^[\s"\'`*#-]+|[\s"\'`*.]+$', '', (out or '').strip().splitlines()[0] if out else '')
    title = re.sub(r'^(title|conversation)\s*[:\-]\s*', '', title, flags=re.IGNORECASE)
    if 2 <= len(title) <= 90 and len(title.split()) <= 10:
        return title
    return None


def _auto_title(cid, user_text, bot_text, provider_name=None, model=None, api_key=None):
    """Name the conversation on its first exchange.

    Always applies a fast heuristic title. With TRIOFORGE_AUTO_TITLE=llm it ALSO
    asks the model to refine it in a background thread (so the reply is never
    delayed, and a local single-slot server is never blocked).
    """
    base = _heuristic_title(user_text)
    if base:
        _set_conversation_title(cid, base)

    # Only name on the FIRST exchange (2 messages: the user's + the reply).
    try:
        if len(get_messages(cid)) > 2:
            return
    except Exception:
        pass

    mode = (os.environ.get("TRIOFORGE_AUTO_TITLE", "heuristic") or "heuristic").strip().lower()
    if mode != "llm" or not provider_name:
        return
    try:
        provider = providers.get(provider_name)
    except Exception:
        return
    if provider is None:
        return

    def run():
        try:
            better = _llm_title(provider, model or current_model, api_key, user_text, bot_text)
            if better:
                _set_conversation_title(cid, better)
        except Exception as e:
            logger.debug("Auto-title (llm) failed: %s", e)

    threading.Thread(target=run, daemon=True).start()


# ── Export / import ──────────────────────────────────────────────────────────
def _conversation_payload(cid: str) -> dict:
    """Full exportable conversation (metadata + all messages)."""
    conv = load_conversations().get(cid) or {}
    msgs = []
    for m in get_messages(cid):
        entry = {"role": m.get("role"), "text": m.get("text", ""), "ts": m.get("ts", "")}
        if m.get("images"):
            # Carry the actual bytes (when reasonably sized) so an export/import
            # round-trip keeps the pictures instead of only their file names.
            entry["images"] = [
                {"name": i.get("name"), "mime": i.get("mime"), "b64": i.get("b64")}
                for i in m["images"] if i.get("b64")
            ]
        if m.get("files"):
            entry["files"] = [
                {"name": f.get("name"), "mime": f.get("mime"), "b64": f.get("b64")}
                for f in m["files"] if f.get("b64")
            ]
        if m.get("meta"):
            entry["meta"] = m["meta"]
        msgs.append(entry)
    return {
        "trioforge_export": 1,
        "id": cid,
        "title": conv.get("title", "Untitled"),
        "created": conv.get("created", ""),
        "exported_at": datetime.now().isoformat(),
        "message_count": len(msgs),
        "messages": msgs,
    }


def _conversation_markdown(cid: str) -> str:
    """Human-readable Markdown transcript of one conversation."""
    p = _conversation_payload(cid)
    out = ["# " + (p.get("title") or "Untitled"), ""]
    out.append("_Exported from TrioForge Â· %s Â· %d messages_" % (p.get("created", ""), p["message_count"]))
    out.append("")
    for m in p["messages"]:
        role = (m.get("role") or "").lower()
        who = "🧑 **You**" if role == "user" else "🤖 **Assistant**"
        out.append("## " + who + (("  Â·  " + m["ts"]) if m.get("ts") else ""))
        out.append("")
        out.append(m.get("text") or "")
        out.append("")
        if m.get("images") or m.get("files"):
            names = [x.get("name", "?") for x in (m.get("images") or []) + (m.get("files") or [])]
            out.append("_Attachments: " + ", ".join(names) + "_")
            out.append("")
    return "\n".join(out)


def _download(text: str, filename: str, mimetype: str):
    # content_type= (not mimetype=) so Flask doesn't append a SECOND charset.
    resp = Response(text, content_type=mimetype)
    resp.headers["Content-Disposition"] = 'attachment; filename="%s"' % filename
    return resp


@app.route('/conversations/<cid>/export', methods=['GET'])
def export_conversation(cid):
    """Download ONE conversation as Markdown (default) or JSON."""
    if cid not in load_conversations():
        return jsonify({"error": "Conversation not found"}), 404
    fmt = (request.args.get('format') or 'md').lower()
    safe = re.sub(r'[^A-Za-z0-9._-]+', '-', (load_conversations()[cid].get('title') or 'chat'))[:60].strip('-') or 'chat'
    if fmt == 'json':
        return _download(json_dumps_pretty(_conversation_payload(cid)),
                         safe + '.json', 'application/json')
    return _download(_conversation_markdown(cid), safe + '.md', 'text/markdown; charset=utf-8')


@app.route('/conversations/export', methods=['GET'])
def export_all_conversations():
    """Download EVERY conversation as one Markdown or JSON file."""
    convs = get_sorted_conversations()
    fmt = (request.args.get('format') or 'md').lower()
    stamp = datetime.now().strftime('%Y%m%d-%H%M')
    if fmt == 'json':
        payload = {
            "trioforge_export": 1,
            "exported_at": datetime.now().isoformat(),
            "conversation_count": len(convs),
            "conversations": [_conversation_payload(c["id"]) for c in convs],
        }
        return _download(json_dumps_pretty(payload),
                         'trioforge-chats-%s.json' % stamp, 'application/json')
    parts = ["# TrioForge — all conversations", "",
             "_Exported %s Â· %d conversation(s)_" % (datetime.now().isoformat(timespec='seconds'), len(convs)), "", "---", ""]
    for c in convs:
        parts.append(_conversation_markdown(c["id"]))
        parts.append("\n---\n")
    return _download("\n".join(parts), 'trioforge-chats-%s.md' % stamp, 'text/markdown; charset=utf-8')


@app.route('/conversations/import', methods=['POST'])
def import_conversations():
    """Import conversations from an export (JSON body or an uploaded .json file).

    Accepts either a single conversation object or a bundle with "conversations".
    Always creates NEW ids, so importing can never overwrite existing chats.
    """
    data = request.get_json(silent=True)
    if data is None:
        f = request.files.get('file')
        if f is None:
            return jsonify({"ok": False, "error": "Send JSON (body) or a .json file"}), 400
        try:
            data = json_loads(f.read().decode('utf-8', 'replace'))
        except Exception as e:
            return jsonify({"ok": False, "error": "Invalid JSON: %s" % e}), 400

    items = data.get("conversations") if isinstance(data, dict) and "conversations" in data else [data]
    if not isinstance(items, list):
        return jsonify({"ok": False, "error": "Expected a conversation object or list"}), 400

    imported = []
    for item in items[:500]:
        if not isinstance(item, dict):
            continue
        msgs = item.get("messages") or []
        if not msgs:
            continue
        title = (item.get("title") or "Imported chat")[:80]
        new_id = create_conversation(title=title + (" (imported)" if "imported" not in title.lower() else ""))
        for m in msgs:
            role = m.get("role") or "user"
            text = m.get("text")
            if text is None:
                text = m.get("content", "")
            # Only entries that actually carry bytes become attachments; older
            # exports recorded just the name, and those must not create empty files.
            imgs = [i for i in (m.get("images") or []) if i.get("b64")]
            fls = [f for f in (m.get("files") or []) if f.get("b64")]
            add_message(new_id, role, text or "", images=imgs, files=fls)
        imported.append({"id": new_id, "title": title, "messages": len(msgs)})

    if not imported:
        return jsonify({"ok": False, "error": "No messages found in the import"}), 400
    logger.info("Imported %d conversation(s).", len(imported))
    return jsonify({"ok": True, "imported": len(imported), "conversations": imported})


@app.route('/conversations/search', methods=['GET'])
def search_conversations():
    query = request.args.get('q', '').strip().lower()
    if not query:
        return jsonify([])
    convs = load_conversations()
    counts = _message_counts()
    results = []
    for cid, conv in convs.items():
        title_match = query in conv.get('title', '').lower()
        if title_match:
            results.append({
                "id": conv["id"],
                "title": conv.get("title", "Untitled"),
                "created": conv.get("created", ""),
                "last_activity": conv.get("last_activity") or conv.get("created", ""),
                "message_count": counts.get(conv["id"], 0),
                "order": conv.get("order", 0)
            })
    with _sqlite_lock:
        cur = _sqlite_conn.cursor()
        cur.execute(
            "SELECT DISTINCT conversation_id FROM messages WHERE LOWER(content) LIKE ?",
            ('%' + query + '%',)
        )
        cids_with_match = [row[0] for row in cur.fetchall()]
    for cid in cids_with_match:
        if cid not in [r["id"] for r in results]:
            conv = convs.get(cid)
            if conv:
                results.append({
                    "id": conv["id"],
                    "title": conv.get("title", "Untitled"),
                    "created": conv.get("created", ""),
                    "last_activity": conv.get("last_activity") or conv.get("created", ""),
                    "message_count": counts.get(conv["id"], 0),
                    "order": conv.get("order", 0)
                })
    results.sort(key=lambda c: (c.get('last_activity') or c.get('created') or '', c.get('order', 0)), reverse=True)
    return jsonify(results)

# ── NEW ROUTE: Get conversation tree for import ──
@app.route('/api/conversations/<cid>/tools', methods=['GET'])
def conversation_tools(cid):
    """Every tool the agent ran in this conversation, with where it came from.

    Connectors get their own summary at the end so "did it actually read my
    vault, or did it guess?" is one request away.
    """
    if cid not in load_conversations():
        return jsonify({"error": "Conversation not found"}), 404
    calls = tool_calls_for(cid)
    by_source = {}
    for c in calls:
        key = c.get("source_id") or c.get("source_kind") or "unknown"
        entry = by_source.setdefault(key, {"kind": c.get("source_kind"), "calls": 0,
                                           "failed": 0})
        entry["calls"] += 1
        if not c.get("ok"):
            entry["failed"] += 1
    return jsonify({"conversation_id": cid, "count": len(calls),
                    "by_source": by_source, "calls": calls})


@app.route('/api/conversations/<cid>/tree', methods=['GET'])
def conversation_tree(cid):
    if cid not in load_conversations():
        return jsonify({"error": "Conversation not found"}), 404
    with _sqlite_lock:
        cur = _sqlite_conn.cursor()
        cur.execute(
            "SELECT id, role, content, created_at FROM messages WHERE conversation_id = ? ORDER BY created_at",
            (cid,)
        )
        rows = cur.fetchall()
    if not rows:
        return jsonify({"error": "No messages found for this conversation"}), 404
    nodes = []
    prev_id = None
    for row in rows:
        content = row[2] or ""
        title = content[:40] + ("…" if len(content) > 40 else "") or f"{row[1]} message"
        node = {
            "id": str(row[0]),
            "parent_id": prev_id,
            "role": row[1],
            "content": content,
            "title": title,
            "created_at": row[3]
        }
        nodes.append(node)
        prev_id = str(row[0])
    return jsonify({"nodes": nodes})

# ── Workspaces (folder + thinking + dependencies) ──
def _ensure_workspace_default():
    os.makedirs(WORKSPACES_DIR, exist_ok=True)
    default = os.path.join(WORKSPACES_DIR, "default")
    os.makedirs(default, exist_ok=True)
    cfg_path = os.path.join(default, "config.json")
    if not os.path.exists(cfg_path):
        with open(cfg_path, "w", encoding="utf-8") as f:
            std_json.dump({"id": "default", "name": "Default",
                           "folder": "", "folder_mode": "read",
                           "thinking": "high", "dependencies": [],
                           "full_access": False}, f, indent=2)
    if not os.path.exists(CURRENT_WORKSPACE_FILE):
        with open(CURRENT_WORKSPACE_FILE, "w", encoding="utf-8") as f:
            f.write("default")


def _list_workspaces():
    _ensure_workspace_default()
    workspaces = []
    for name in sorted(os.listdir(WORKSPACES_DIR)):
        wdir = os.path.join(WORKSPACES_DIR, name)
        cfg_path = os.path.join(wdir, "config.json")
        if os.path.isdir(wdir) and os.path.exists(cfg_path):
            try:
                with open(cfg_path, "r", encoding="utf-8") as f:
                    cfg = std_json.load(f)
                workspaces.append({
                    "id": cfg.get("id", name),
                    "name": cfg.get("name", name),
                    "folder": cfg.get("folder", ""),
                    "folder_mode": cfg.get("folder_mode", "read"),
                    "thinking": cfg.get("thinking", "high"),
                    "dependencies": cfg.get("dependencies", []),
                    "full_access": bool(cfg.get("full_access", False)),
                })
            except Exception:
                continue
    return workspaces


def _current_workspace_id():
    _ensure_workspace_default()
    try:
        with open(CURRENT_WORKSPACE_FILE, "r", encoding="utf-8") as f:
            wid = f.read().strip()
        return wid or "default"
    except Exception:
        return "default"


def _get_workspace(wid):
    # Belt and braces: even if a route forgets to validate, an id that could escape
    # WORKSPACES_DIR can never resolve to a workspace.
    if not _safe_workspace_id(wid):
        return None
    cfg_path = os.path.join(WORKSPACES_DIR, wid, "config.json")
    if not os.path.exists(cfg_path):
        return None
    try:
        with open(cfg_path, "r", encoding="utf-8") as f:
            return std_json.load(f)
    except Exception:
        return None


def _workspace_setting(wid, key, default=None):
    cfg = _get_workspace(wid)
    if cfg:
        return cfg.get(key, default)
    return default


# ── Live coding (agent edits) ──────────────────────────
# The agent's write_file / edit_file calls append a diff entry here, so the UI
# can show a live "what the model is changing" panel. Edits are also persisted
# to sqlite_data/edits.db (via edits_store) so they survive a restart.
AGENT_EDITS = []
AGENT_EDITS_LOCK = threading.Lock()
_agent_edit_seq = 0


def _record_edit(tool, path, before="", after="", detail=""):
    """Record one agent file mutation with a unified diff for the live panel."""
    entry = edits_store.insert(tool, path, before=before, after=after, detail=detail)
    with AGENT_EDITS_LOCK:
        AGENT_EDITS.append(entry)
        # Keep the buffer bounded (last 200 edits).
        if len(AGENT_EDITS) > 200:
            del AGENT_EDITS[0 : len(AGENT_EDITS) - 200]
    return entry


_EXT_MAP = {
    "python": "py", "py": "py", "javascript": "js", "js": "js",
    "typescript": "ts", "ts": "ts", "json": "json", "html": "html",
    "css": "css", "bash": "sh", "sh": "sh", "shell": "sh",
    "ruby": "rb", "go": "go", "rust": "rs", "rs": "rs",
    "java": "java", "c": "c", "cpp": "cpp", "c++": "cpp",
    "csharp": "cs", "cs": "cs", "yaml": "yaml", "yml": "yml",
    "toml": "toml", "md": "md", "markdown": "md", "sql": "sql",
    "xml": "xml", "php": "php", "swift": "swift", "kt": "kt",
    "kotlin": "kt", "dart": "dart", "r": "r", "perl": "pl",
}

# Lines that look like real code (not prose). Used to decide whether a chunk of
# the reply is code even when it isn't fenced or indented.
_CODE_HINT_RE = re.compile(r"^(def |class |import |from |function |const |let |var |return |print\(|if |else|elif |for |while |try:|except|public |private |#include|using |fn |func )", re.M)


def _ext_for_lang(lang):
    lang = (lang or "").lower().strip()
    if not lang:
        return "txt"
    return _EXT_MAP.get(lang, lang.split(".")[-1].split("-")[0] or "txt")


def _record_code_blocks(text):
    """Capture code the model emits (big or small) as live "write" edits.

    Handles three shapes, so it isn't limited to one provider's formatting:
      1. Fenced blocks:      ```lang ... ```
      2. Indented blocks:    lines with 4+ leading spaces (pasted code)
      3. Code-heavy replies: a chunk that is mostly code-looking lines

    Returns the number of blocks captured.
    """
    if not text:
        return 0
    blocks = []  # (label, code)
    # 1) Fenced ``` ... ``` blocks.
    for lang, body in re.findall(r"```([A-Za-z0-9_+\-]*)\s*\n(.*?)```", text, re.DOTALL):
        body = body.rstrip("\n")
        if body.strip():
            blocks.append((lang, body))
    # 2) Indented code blocks (4+ spaces or a tab) — collect contiguous lines.
    indented = []
    for ln in text.split("\n"):
        if re.match(r"^(?: {4,}|\t)\S", ln):
            indented.append(ln.strip())
        else:
            if len(indented) >= 2:
                blocks.append(("", "\n".join(indented)))
            indented = []
    if len(indented) >= 2:
        blocks.append(("", "\n".join(indented)))
    # 3) Fallback: if the reply itself is mostly code-looking, record it whole.
    if not blocks and len(text.split("\n")) >= 2:
        code_hits = len(_CODE_HINT_RE.findall(text))
        if code_hits >= 2:
            blocks.append(("", text.strip()))

    count = 0
    for i, (lang, body) in enumerate(blocks, 1):
        if not body:
            continue
        ext = _ext_for_lang(lang)
        path = "generated/code_{:02d}.{}".format(i, ext)
        _record_edit("write_file", path, "", body, detail="auto-captured code ({})".format(lang or "code"))
        count += 1
    return count


# ── LLM tool definitions (workspace folder access) ──
WORKSPACE_TOOLS = [
    {
        "type": "function",
        "function": {
            "name": "list_files",
            "description": "List files and folders in the workspace folder, optionally recursively under a sub-path.",
            "parameters": {
                "type": "object",
                "properties": {
                    "path": {"type": "string", "description": "relative sub-folder to list (empty for the root)"},
                    "recursive": {"type": "boolean", "description": "list the whole tree recursively"},
                },
                "additionalProperties": False,
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "search_files",
            "description": "Search file names and contents in the workspace folder for a term or regular expression.",
            "parameters": {
                "type": "object",
                "properties": {
                    "query": {"type": "string", "description": "text or regex to search for"},
                    "regex": {"type": "boolean", "description": "treat query as a regular expression"},
                },
                "required": ["query"], "additionalProperties": False,
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "read_file",
            "description": "Read a text file from the workspace folder. Returns up to `limit` characters (default 20000) starting at character `offset` (default 0), so a file longer than the limit is read in a few calls — pass offset=20000, then 40000, and so on — instead of writing helper scripts.",
            "parameters": {
                "type": "object",
                "properties": {
                    "path": {"type": "string", "description": "relative path inside the workspace folder"},
                    "offset": {"type": "integer", "description": "character index to start reading from (default 0)"},
                    "limit": {"type": "integer", "description": "max characters to return (default 20000)"},
                },
                "required": ["path"], "additionalProperties": False,
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "write_file",
            "description": "Write (create or overwrite) a text file in the workspace folder. Only allowed when folder access is readwrite.",
            "parameters": {
                "type": "object",
                "properties": {
                    "path": {"type": "string", "description": "relative path inside the workspace folder"},
                    "content": {"type": "string", "description": "full text content to write"},
                },
                "required": ["path", "content"], "additionalProperties": False,
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "edit_file",
            "description": "Make a surgical text replacement in a file: replace the first exact occurrence of old_string with new_string. Safer than rewriting the whole file.",
            "parameters": {
                "type": "object",
                "properties": {
                    "path": {"type": "string", "description": "relative path inside the workspace folder"},
                    "old_string": {"type": "string", "description": "exact text to replace"},
                    "new_string": {"type": "string", "description": "replacement text"},
                },
                "required": ["path", "old_string", "new_string"], "additionalProperties": False,
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "run_command",
            "description": "Run a shell command inside the workspace folder and return its stdout/stderr (bounded to a few seconds). Use for building, testing, git, or inspecting files. Requires 'Full computer access' in Workspace settings.",
            "parameters": {
                "type": "object",
                "properties": {
                    "command": {"type": "string", "description": "the shell command to run"},
                },
                "required": ["command"], "additionalProperties": False,
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "web_search",
            "description": "Search the web (DuckDuckGo) and return the top snippet(s) for up-to-date facts, docs, or APIs.",
            "parameters": {
                "type": "object",
                "properties": {
                    "query": {"type": "string", "description": "the search query"},
                },
                "required": ["query"], "additionalProperties": False,
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "open_url",
            "description": "Open a URL in the default web browser (requires full access).",
            "parameters": {
                "type": "object",
                "properties": {"url": {"type": "string", "description": "the URL to open"}},
                "required": ["url"], "additionalProperties": False,
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "open_app",
            "description": "Open an installed application by name or path (requires full access).",
            "parameters": {
                "type": "object",
                "properties": {"app": {"type": "string", "description": "app name or path, e.g. notepad, calc, chrome"}},
                "required": ["app"], "additionalProperties": False,
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "type_text",
            "description": "Type text into the currently focused window (requires full access + keyboard automation).",
            "parameters": {
                "type": "object",
                "properties": {"text": {"type": "string", "description": "text to type"}},
                "required": ["text"], "additionalProperties": False,
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "press_keys",
            "description": "Press a key combination, e.g. 'ctrl+c', 'enter', 'alt+tab' (requires full access + keyboard automation).",
            "parameters": {
                "type": "object",
                "properties": {"keys": {"type": "string", "description": "key combo, e.g. 'ctrl+c'"}},
                "required": ["keys"], "additionalProperties": False,
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "screenshot",
            "description": "Take a screenshot of the screen and save it (requires full access + screenshot lib). Returns the saved path.",
            "parameters": {
                "type": "object",
                "properties": {},
                "additionalProperties": False,
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "clean_disk",
            "description": "Find and remove Windows disk bloat: browser caches, npm/pip caches, temp files and crash dumps. 'scan' only reports sizes (read-only). 'clean' deletes the safe whitelist and requires Full computer access. It never touches AI models, the pagefile or hibernation.",
            "parameters": {
                "type": "object",
                "properties": {
                    "action": {"type": "string", "enum": ["scan", "clean"],
                               "description": "scan = report sizes and reclaimable space; clean = delete the safe items and report freed space"},
                },
                "required": ["action"], "additionalProperties": False,
            },
        },
    },
]


_LIST_FILES_CAP = 600


def _list_files_recursive(base, rel="", depth=0, _state=None):
    """Return a sorted list of relative paths (dirs end with '/') under `base`.

    Symlink-safe: ``os.path.isdir`` follows a link, so a symlink loop planted in
    the workspace (`loop -> .`) used to recurse forever and die with RecursionError
    on the file-listing tool the agent calls. Symlinked directories are now
    reported-not-descended, and a depth cap guards an absurdly deep tree.

    A file-count cap also bounds the result: with the workspace mistakenly set to a
    drive root (``C:\\``), one recursive list walked the entire disk, hit every
    ``Access denied`` under ``$Recycle.Bin`` and took ~13 minutes, and the returned
    blob overflowed the context. The cap turns that into a bounded list plus a
    truncation marker.
    """
    if _state is None:
        _state = {"n": 0, "truncated": False}
    if _state["truncated"] or depth > 32:
        return []
    out = []
    try:
        entries = sorted(os.listdir(os.path.join(base, rel) if rel else base))
    except OSError as e:
        return [{"error": str(e)}]
    for name in entries:
        if _state["n"] >= _LIST_FILES_CAP:
            _state["truncated"] = True
            # A dict, like the error entries above, NOT a marker string: consumers
            # iterate this list as paths, and a string sentinel would be handed to
            # open() as a filename. search_files already skips dicts.
            out.append({"truncated": True,
                        "note": "list truncated at %d entries" % _LIST_FILES_CAP})
            return out
        if name.startswith(('.git', '.venv')) or name in (
                '__pycache__', 'node_modules', 'venv', 'site-packages', 'dist', 'build',
                '.pytest_cache', '.mypy_cache', '.tox'):
            continue
        p = os.path.join(base, rel, name) if rel else os.path.join(base, name)
        relp = (rel + "/" + name) if rel else name
        if os.path.isdir(p) and not os.path.islink(p):
            out.append(relp + "/")
            _state["n"] += 1
            out.extend(_list_files_recursive(base, relp, depth + 1, _state))
        elif not os.path.isdir(p):
            out.append(relp)
            _state["n"] += 1
    return out


def _agent_tools():
    """Every tool the agent may call, from every source, in one place.

    Workspace tools are built in, native plugins come from plugins/, skills
    contribute the two that load their own instructions, and MCP servers bring
    whatever someone else already wrote. Assembled here so a new source cannot be
    wired into the OpenAI path and forgotten in the Claude one.

    The workspace (file) tools are only offered when a workspace FOLDER is set -
    reading and writing files needs one. Plugins, connectors, skills and MCP
    servers do NOT need a folder, so they are always offered: gating every tool on
    a workspace is what left a local model unable to reach Gmail/Obsidian until the
    user happened to set one up.
    """
    workspace = WORKSPACE_TOOLS if _workspace_setting(
        _current_workspace_id(), "folder", "") else []
    return (workspace
            + plugin_loader.collect_tools()
            + skills_loader.collect_tools()
            + mcp_client.collect_tools())


def _agent_has_tools() -> bool:
    """Whether ANY tool is callable here: a folder, a plugin, a skill or an MCP server.

    Used to decide whether to run the agent loop at all, so a connector alone is
    enough - the user should not have to create a workspace to use Gmail.
    """
    if _workspace_setting(_current_workspace_id(), "folder", ""):
        return True
    return bool(plugin_loader.collect_tools()
                or skills_loader.collect_tools()
                or mcp_client.collect_tools())


# ── Disk cleanup tool ──────────────────────────────────────────────────────
# The "clean my bloat" feature. It is a native tool (not a prompt that hopes the
# model composes a safe shell command) so it runs deterministically and fast:
# a scan is a few short directory walks, and a clean deletes a fixed whitelist
# and measures the freed bytes with shutil.disk_usage (instant) instead of
# re-walking the tree. Only Windows paths are known; on other systems it reports
# unsupported instead of guessing.

_CLEAN_TARGETS = [
    # (label, path, kind)  kind: 'dir' = remove the whole dir, 'dir_contents' =
    # delete children only, 'file' = remove one file.
    ("User TEMP", os.environ.get("TEMP", ""), "dir_contents"),
    ("Local Temp", os.path.join(os.environ.get("LOCALAPPDATA", ""), "Temp"), "dir_contents"),
    ("Chrome cache", os.path.join(os.environ.get("LOCALAPPDATA", ""),
                                  "Google", "Chrome", "User Data", "Default", "Cache"), "dir"),
    ("Chrome code cache", os.path.join(os.environ.get("LOCALAPPDATA", ""),
                                       "Google", "Chrome", "User Data", "Default", "Code Cache"), "dir"),
    ("Chrome service-worker cache", os.path.join(os.environ.get("LOCALAPPDATA", ""),
                                                 "Google", "Chrome", "User Data", "Default",
                                                 "Service Worker", "CacheStorage"), "dir"),
    ("npm cache", os.path.join(os.environ.get("LOCALAPPDATA", ""), "npm-cache"), "dir"),
    ("pip cache", os.path.join(os.environ.get("LOCALAPPDATA", ""), "pip", "cache"), "dir"),
    ("Crash dumps", os.path.join(os.environ.get("LOCALAPPDATA", ""), "CrashDumps"), "dir"),
]


def _clean_targets():
    """Resolve the whitelist to real, existing paths (skip blanks and duplicates).

    TEMP and LOCALAPPDATA\\Temp are usually the SAME directory, so the raw list
    counted that folder twice and reported double the real reclaimable space.
    Targets are deduplicated by normalized path, first label wins.
    """
    out = []
    seen = set()
    for label, path, kind in _CLEAN_TARGETS:
        if not path or not os.path.isabs(path):
            continue
        key = os.path.normcase(os.path.normpath(path))
        if key in seen:
            continue
        seen.add(key)
        out.append((label, path, kind))
    # A leftover download that was already extracted into tools/llama.cpp.
    cu = os.path.join(root_path("tools", "llama.cpp"),
                      "cudart-llama-bin-win-cuda-12.4-x64.zip")
    if os.path.isfile(cu):
        out.append(("CUDA installer zip", cu, "file"))
    return out


def _dir_size_mb(path, budget=2.5):
    """Directory size in MB, capped so a huge cache cannot stall the scan.

    Returns ``(mb, partial)``. ``partial`` is True when the walk hit the time
    budget, which means the number is a floor, not the total - the caller must
    not present it as exact (a 5.5 GB cache read in 2.5 s reported 1.7 GB).
    """
    if not path or not os.path.exists(path):
        return -1, False
    if os.path.isfile(path):
        try:
            return int(os.path.getsize(path) / 1_000_000), False
        except OSError:
            return -1, False
    import time as _time
    total = 0
    start = _time.time()
    for _root, _dirs, files in os.walk(path):
        for f in files:
            try:
                total += os.path.getsize(os.path.join(_root, f))
            except OSError:
                pass
            if _time.time() - start > budget:
                return int(total / 1_000_000), True
    return int(total / 1_000_000), False


def _disk_report():
    import shutil
    drives = []
    for d in ("C:\\", "D:\\"):
        try:
            u = shutil.disk_usage(d)
            drives.append({"drive": d, "free_gb": round(u.free / 1e9, 1),
                           "total_gb": round(u.total / 1e9, 1)})
        except OSError:
            pass
    return drives


def _clean_disk_scan():
    if os.name != "nt":
        return {"error": "Disk cleanup is currently Windows-only."}
    targets = []
    for label, path, kind in _clean_targets():
        mb, partial = _dir_size_mb(path)
        targets.append({"label": label, "path": path,
                        "size_mb": mb, "size_is_partial": partial})
    reclaimable = sum(t["size_mb"] for t in targets if t["size_mb"] > 0)
    return {"drives": _disk_report(), "targets": targets,
            "reclaimable_mb": reclaimable,
            "note": "size_is_partial=true means that folder is larger than reported: "
                    "the scan caps each folder to a few seconds so the answer stays fast."}


def _remove_tree(path):
    """Delete a directory tree bottom-up, returning the bytes actually removed.

    Windows keeps the space of a file that is still open by another process (Chrome
    holds its cache files) until that handle closes, so a ``disk_usage`` before/
    after comparison can read ZERO even though gigabytes were deleted. Counting
    the sizes of the files as they are removed gives the honest number at once.
    """
    removed = 0
    for root, dirs, files in os.walk(path, topdown=False):
        for f in files:
            p = os.path.join(root, f)
            try:
                removed += os.path.getsize(p)
                os.remove(p)
            except OSError:
                pass
        for dname in dirs:
            try:
                os.rmdir(os.path.join(root, dname))
            except OSError:
                pass
    try:
        os.rmdir(path)
    except OSError:
        pass
    return removed


def _clean_disk_execute():
    if os.name != "nt":
        return {"error": "Disk cleanup is currently Windows-only."}
    freed_bytes = 0
    report = []
    for label, path, kind in _clean_targets():
        if not os.path.exists(path):
            report.append({"label": label, "status": "skip", "detail": "not present"})
            continue
        try:
            if kind == "dir":
                freed_bytes += _remove_tree(path)
                partial = os.path.exists(path)
                report.append({"label": label,
                               "status": "partial" if partial else "cleared",
                               "detail": "files were in use (close Chrome for a full clear)"
                                         if partial else ""})
            elif kind == "dir_contents":
                n = 0
                for child in os.listdir(path):
                    p = os.path.join(path, child)
                    try:
                        if os.path.isdir(p) and not os.path.islink(p):
                            freed_bytes += _remove_tree(p)
                        else:
                            freed_bytes += os.path.getsize(p)
                            os.remove(p)
                        n += 1
                    except OSError:
                        pass
                report.append({"label": label, "status": "cleared", "detail": f"{n} items"})
            elif kind == "file":
                try:
                    size = os.path.getsize(path)
                except OSError:
                    size = 0
                os.remove(path)
                freed_bytes += size
                report.append({"label": label, "status": "cleared", "detail": ""})
        except OSError as e:
            report.append({"label": label, "status": "error", "detail": str(e)})
    return {"freed_mb": int(freed_bytes / 1_000_000),
            "freed_gb": round(freed_bytes / 1e9, 2),
            "drives": _disk_report(),
            "items": report}



def _tool_source(name, args):
    """Which extension service a tool belongs to: (kind, id).

    Tagging the source is the point of recording these at all - "the agent used
    Obsidian" and "the agent made something up" should not look the same in the
    database afterwards.
    """
    if name == "use_skill":
        return "skill", str((args or {}).get("name") or "unknown")
    if name == "list_skills":
        return "skill", "skills"
    for info in plugin_loader.list_loaded():
        if name in (info.get("tool_names") or []):
            return ("connector" if info.get("connector") else "plugin"), info["id"]
    if name.startswith(mcp_client.TOOL_PREFIX):
        parts = name.split("__")
        return "mcp", parts[1] if len(parts) > 1 else ""
    return "workspace", ""


def _execute_tool(name, args):
    """Run a tool, and record the call so the database shows what the agent did.

    Connectors, plugins, MCP servers, skills and workspace tools all pass through
    here, so every one of them is logged with its source, its arguments and
    whether it worked.
    """
    kind, source_id = _tool_source(name, args)
    started = time.time()
    result = _dispatch_tool(name, args)
    try:
        record_tool_call(name, kind, source_id, args, result,
                         (time.time() - started) * 1000)
    except Exception as e:  # noqa: BLE001 - logging must not break the call
        logger.warning("Could not record tool call %s: %s", name, e)
    return result


def _dispatch_tool(name, args):
    """Run a workspace-folder tool, a skill tool, a plugin tool or an MCP tool."""
    # Skills first: two dictionary lookups, no I/O, and the name space is tiny.
    skill_result = skills_loader.execute_tool(name, args)
    if skill_result is not None:
        return skill_result

    # Then plugins: a connector (Gmail, Obsidian, …) the user installed in
    # plugins/ gets its own tools here, so the agent can read those services.
    plugin_result = plugin_loader.execute_tool(name, args)
    if plugin_result is not None:
        return plugin_result

    # Then MCP: names are prefixed mcp__server__tool, so this is a cheap check
    # for anything that is not one, and a real call for anything that is.
    mcp_result = mcp_client.execute_tool(name, args)
    if mcp_result is not None:
        return mcp_result

    wid = _current_workspace_id()
    base = _workspace_setting(wid, "folder", "") or ""

    if name == "list_files":
        if not base or not os.path.isdir(base):
            return {"error": "No workspace folder configured."}
        sub = args.get("path") or ""
        target, err = _resolve_workspace_file(wid, sub)
        if err:
            return {"error": err}
        if not os.path.isdir(target):
            return {"error": "Not a folder: {}".format(sub)}
        if args.get("recursive"):
            return {"files": _list_files_recursive(target)}
        return {"files": sorted(os.listdir(target))}

    if name == "search_files":
        if not base or not os.path.isdir(base):
            return {"error": "No workspace folder configured."}
        query = args.get("query", "")
        if not query:
            return {"error": "Query is required."}
        use_regex = bool(args.get("regex"))
        try:
            rx = re.compile(query) if use_regex else None
        except re.error as e:
            return {"error": "Invalid regex: {}".format(e)}
        matches = []
        searched = 0
        t0 = time.time()
        for relp in _list_files_recursive(base):
            if isinstance(relp, dict):      # error / truncation marker from the walker
                continue
            if relp.endswith("/"):
                continue
            if searched >= 150 or time.time() - t0 > 5.0:
                matches.append("… (search stopped early — narrow the query)")
                break
            full = os.path.join(base, relp)
            if rx:
                hit = bool(rx.search(relp))
            else:
                hit = query.lower() in relp.lower()
            if not hit:
                try:
                    # Skip binaries and big files: reading a 6 GB GGUF (or every file
                    # in site-packages) as text is what made a "search_files" call take
                    # 48 seconds and fill the context with garbage.
                    if os.path.getsize(full) > 1_000_000:
                        continue
                    with open(full, "rb") as f:
                        if b"\x00" in f.read(4096):
                            continue
                    with open(full, "r", encoding="utf-8", errors="replace") as f:
                        text = f.read(20000)
                    searched += 1
                    hit = (bool(rx.search(text)) if rx else (query.lower() in text.lower()))
                except Exception:
                    hit = False
            if hit:
                matches.append(relp)
            if len(matches) >= 50:
                break
        return {"matches": matches}

    if name == "read_file":
        target, err = _resolve_workspace_file(wid, args.get("path", ""))
        if err:
            return {"error": err}
        if not os.path.isfile(target):
            return {"error": "File not found: {}".format(args.get("path"))}
        try:
            try:
                offset = max(0, int(args.get("offset") or 0))
            except (TypeError, ValueError):
                offset = 0
            try:
                limit = max(1, int(args.get("limit") or 20000))
            except (TypeError, ValueError):
                limit = 20000
            total = os.path.getsize(target)
            with open(target, "r", encoding="utf-8", errors="replace") as f:
                f.seek(offset)
                content = f.read(limit)
            return {"content": content, "path": args.get("path"),
                    "offset": offset, "total_chars": total}
        except Exception as e:
            return {"error": str(e)}

    if name == "write_file":
        if _workspace_setting(wid, "folder_mode", "read") != "readwrite":
            return {"error": "Workspace folder is read-only."}
        target, err = _resolve_workspace_file(wid, args.get("path", ""))
        if err:
            return {"error": err}
        try:
            before = ""
            if os.path.isfile(target):
                try:
                    with open(target, "r", encoding="utf-8", errors="replace") as f:
                        before = f.read()[:4000]
                except Exception:
                    before = ""
            after = args.get("content", "")
            os.makedirs(os.path.dirname(target), exist_ok=True) if os.path.dirname(target) else None
            with open(target, "w", encoding="utf-8") as f:
                f.write(after)
            _record_edit("write_file", args.get("path", ""), before, after)
            return {"ok": True, "path": args.get("path", "")}
        except Exception as e:
            return {"error": str(e)}

    if name == "edit_file":
        if _workspace_setting(wid, "folder_mode", "read") != "readwrite":
            return {"error": "Workspace folder is read-only."}
        target, err = _resolve_workspace_file(wid, args.get("path", ""))
        if err:
            return {"error": err}
        if not os.path.isfile(target):
            return {"error": "File not found: {}".format(args.get("path"))}
        old = args.get("old_string", "")
        new = args.get("new_string", "")
        if old == "" or old == new:
            return {"error": "old_string must be non-empty and different from new_string."}
        try:
            with open(target, "r", encoding="utf-8", errors="replace") as f:
                text = f.read()
        except Exception as e:
            return {"error": str(e)}
        count = text.count(old)
        if count == 0:
            return {"error": "old_string not found in file."}
        if count > 1:
            return {"error": "old_string is ambiguous (found {} times). Provide a longer, unique string.".format(count)}
        try:
            with open(target, "w", encoding="utf-8") as f:
                f.write(text.replace(old, new, 1))
            _record_edit("edit_file", args.get("path", ""), old, new)
            return {"ok": True, "path": args.get("path", ""), "replaced": 1}
        except Exception as e:
            return {"error": str(e)}

    if name == "run_command":
        # A shell command is not a workspace operation: it can read the whole disk,
        # reach the network and install anything, no matter what folder it starts in.
        # It therefore needs the same "Full computer access" opt-in as the other
        # system-level tools. It used to have NO gate at all - so any chat message
        # (or any prompt-injected text the model read) could run arbitrary commands,
        # even with the workspace set to read-only and full access disabled.
        if _workspace_setting(wid, "full_access", False) is not True:
            return {"error": "Shell commands need 'Full computer access'. Enable it in "
                             "Workspace settings (⚙ï¸) if you want the model to run them."}
        if not base or not os.path.isdir(base):
            return {"error": "No workspace folder configured."}
        cmd = args.get("command", "")
        if not cmd:
            return {"error": "Command is required."}
        try:
            proc = subprocess.run(
                cmd, shell=True, cwd=base, capture_output=True, text=True,
                timeout=30, errors="replace",
            )
            out = (proc.stdout or "") + (proc.stderr or "")
            return {"exit_code": proc.returncode, "output": out[-4000:]}
        except subprocess.TimeoutExpired:
            return {"error": "Command timed out after 30s."}
        except Exception as e:
            return {"error": str(e)}

    if name == "clean_disk":
        action = (args.get("action") or "scan").strip().lower()
        if action == "scan":
            return _clean_disk_scan()
        if action == "clean":
            if _workspace_setting(wid, "full_access", False) is not True:
                return {"error": "Deleting files needs 'Full computer access'. Enable it in "
                                 "Workspace settings (⚙ï¸) to let the model clean up."}
            return _clean_disk_execute()
        return {"error": "action must be 'scan' or 'clean'"}

    if name == "web_search":
        query = (args.get("query") or "").strip()
        if not query:
            return {"error": "Query is required."}
        if not _search_available():
            return {"error": "Web search unavailable (install duckduckgo-search)."}
        try:
            future = _executor.submit(lambda: _ddgs_search(query, max_results=3))
            results = future.result(timeout=3)
            snippets = [r.get("body", "") for r in results if r.get("body")]
            return {"results": snippets[:3]}
        except Exception as e:
            return {"error": "Search failed: {}".format(e)}

    # ── Computer control (gated by workspace "full_access") ──
    if name in ("open_url", "open_app", "type_text", "press_keys", "screenshot"):
        if _workspace_setting(wid, "full_access", False) is not True:
            return {"error": "Full computer access is disabled. Enable it in Workspace settings (⚙ï¸)."}

    if name == "open_url":
        url = (args.get("url") or "").strip()
        if not url:
            return {"error": "url is required."}
        if not re.match(r"^https?://", url, re.I):
            return {"error": "Only http(s) URLs are allowed."}
        try:
            import webbrowser
            open_in_browser(url)
            return {"ok": True, "opened": url}
        except Exception as e:
            return {"error": str(e)}

    if name == "open_app":
        app = (args.get("app") or "").strip()
        if not app:
            return {"error": "app is required."}
        try:
            if os.name == "nt":
                # os.startfile, NOT `cmd /c start`: a command line handed to cmd.exe is
                # re-parsed by it, and shell=False does not help there - list2cmdline
                # only quotes on whitespace/quotes, so "notepad&calc" arrived as a
                # second command. os.startfile runs the shell's open verb on the exact
                # string and spawns no console window either.
                os.startfile(app)                       # noqa: S606 (Windows only)
            else:
                subprocess.Popen(["xdg-open", app] if not os.path.isfile(app) else [app])
            return {"ok": True, "opened": app}
        except Exception as e:
            return {"error": str(e)}

    if name == "type_text":
        text = args.get("text", "")
        if not text:
            return {"error": "text is required."}
        try:
            import pyautogui
            pyautogui.write(text, interval=0.02)
            return {"ok": True}
        except ImportError:
            return {"error": f"pyautogui not installed. Run: {_pip('pyautogui')}"}
        except Exception as e:
            return {"error": str(e)}

    if name == "press_keys":
        keys = (args.get("keys") or "").strip()
        if not keys:
            return {"error": "keys is required."}
        try:
            import pyautogui
            combo = [k.strip() for k in keys.split("+") if k.strip()]
            pyautogui.hotkey(*combo)
            return {"ok": True, "pressed": keys}
        except ImportError:
            return {"error": f"pyautogui not installed. Run: {_pip('pyautogui')}"}
        except Exception as e:
            return {"error": str(e)}

    if name == "screenshot":
        try:
            import pyautogui
            out_dir = root_path("static", "uploads", "screenshots")
            os.makedirs(out_dir, exist_ok=True)
            fname = uuid.uuid4().hex + ".png"
            path = os.path.join(out_dir, fname)
            pyautogui.screenshot(path)
            return {"ok": True, "path": path, "url": f"/static/uploads/screenshots/{fname}"}
        except ImportError:
            return {"error": f"pyautogui not installed. Run: {_pip('pyautogui')}"}
        except Exception as e:
            return {"error": str(e)}

    return {"error": "Unknown tool: {}".format(name)}


_TEXT_CALL_RE = re.compile(r"```tool\s*(\{.*?\})\s*```", re.S)
# A code-oriented local model often ignores the JSON example and writes the call
# as a function: ```tool gmail_list_inbox(query="is:unread", max=5)```. Accept it.
_FN_CALL_RE = re.compile(r"```tool\s*([A-Za-z_][A-Za-z0-9_]*)\((.*?)\)\s*```", re.S)


def _split_top_commas(s: str):
    parts, cur, q = [], [], None
    for ch in s:
        if q:
            cur.append(ch)
            if ch == q:
                q = None
        elif ch in "\"'":
            q = ch
            cur.append(ch)
        elif ch == ',':
            parts.append(''.join(cur).strip())
            cur = []
        else:
            cur.append(ch)
    if ''.join(cur).strip():
        parts.append(''.join(cur).strip())
    return [p for p in parts if p]


def _parse_kv_args(s: str) -> dict:
    """Lenient ``key="value", key=5, flag`` -> dict."""
    out = {}
    for p in _split_top_commas(s):
        if '=' in p:
            k, v = p.split('=', 1)
            k, v = k.strip(), v.strip()
            if len(v) >= 2 and v[0] in "\"'" and v[-1] == v[0]:
                v = v[1:-1]
            elif v.lstrip('-').isdigit():
                v = int(v)
            elif v.lower() in ('true', 'false'):
                v = v.lower() == 'true'
            elif v.lower() in ('none', 'null') or v == '':
                v = None
            out[k] = v
        elif p:
            out[p] = True
    return out


_ASK_USER_PROTOCOL = """## Asking the user a question
When you need a decision and the answer is a CHOICE, do not ask in prose. Reply with
ONE fenced block, and nothing else in that reply:

```ask_user
{"header": "Cleanup", "question": "Which items should I remove?",
 "multi_select": false,
 "options": [
   {"label": "All safe caches", "description": "frees about 12 GB", "recommended": true},
   {"label": "Browser caches only", "description": "frees about 7 GB"}
 ]}
```

Rules: 2-4 options; at most one may carry "recommended": true; set "multi_select": true
when the user may pick several. The user can always type a free answer instead, so do
not add an "other"/"something else" option. Ask only when the request is genuinely
ambiguous - when you can infer the intent, answer or act directly."""


def _tools_protocol_text(tools) -> str:
    """A plain-language tool protocol for models that ignore native ``tools``.

    A local GGUF model whose chat template has no tool support (gemma-3 and
    friends) ignores the OpenAI ``tools`` array completely, so it can never reach
    a plugin or connector. This is the same fenced ```tool {...}``` protocol the
    terminal client uses, built from the very same schemas - so one tool set works
    for a model that can call functions and one that can only write text.
    """
    out = [
        "## Tools",
        "To call a tool, reply with ONE fenced block and nothing else:",
        "```tool",
        '{"name": "<tool>", "args": { }}',
        "```",
        "Then stop and wait for the result.",
        "",
    ]
    # Terse by design: a local model often runs with a small context (8192), and
    # the full list — name + args + description for every tool, MCP servers
    # included — alone could overflow it. Names + argument keys is enough for the
    # model to pick a tool; a wrong argument comes back as a tool error to fix.
    for t in tools:
        fn = t.get("function") or {}
        name = fn.get("name")
        if not name:
            continue
        props = (fn.get("parameters") or {}).get("properties") or {}
        args = ", ".join(props)
        out.append("- {}{}".format(name, "(" + args + ")" if args else ""))
    return "\n".join(out)


def _parse_text_calls(text: str):
    """Pull tool calls out of a reply: [(name, args)].

    Accepts both forms a local model produces:
      ```tool {"name": "...", "args": {...}}```   (the JSON example we show)
      ```tool gmail_list_inbox(query="is:unread", max=5)```   (function style)
    """
    calls = []
    for m in _TEXT_CALL_RE.finditer(text or ""):
        try:
            obj = std_json.loads(m.group(1))
        except Exception:  # noqa: BLE001 - a malformed call is simply ignored
            continue
        name = obj.get("name") or obj.get("tool")
        args = obj.get("args") or obj.get("arguments") or {}
        if isinstance(args, str):
            try:
                args = std_json.loads(args)
            except Exception:  # noqa: BLE001
                args = {}
        if not args:
            # Small models often put the arguments at the top level:
            # {"name": "memory", "action": "remember", "key": "x"}
            flat = {k: v for k, v in obj.items()
                    if k not in ("name", "tool", "args", "arguments")}
            if flat:
                args = flat
        if name:
            calls.append((name, args if isinstance(args, dict) else {}))
    for m in _FN_CALL_RE.finditer(text or ""):
        calls.append((m.group(1), _parse_kv_args(m.group(2))))
    return calls


def _is_local_provider(provider) -> bool:
    """True for a llama-server/Ollama on this machine (or the Docker host).

    Local models are the ones that may not implement function calling, so they are
    the ones that also need the text protocol offered.
    """
    url = (getattr(provider, "server_url", "")
           or getattr(provider, "base_url", "") or "")
    return any(h in url for h in ("127.0.0.1", "localhost", "host.docker.internal"))


def _tool_loop_with_heartbeat(work, conv_id, heartbeat=2.0):
    """Run a blocking tool loop in a worker thread, yielding progress dicts.

    The loop is synchronous (``provider.generate_raw``), so it can only produce its
    answer at the very end. Running it BEFORE the streaming response was created
    meant the connection sent nothing at all until it finished — no tokens, no
    thinking, no sign of life — which is exactly why a tool-enabled turn looked
    like a hang while a plain one streamed instantly.

    This yields ``{'status': ..., 'elapsed': n}`` every ``heartbeat`` seconds so the
    client can show progress, then ``{'result': box}`` once the loop is done.
    ``start_tool_tracking`` is called INSIDE the worker because the collector is
    thread-local — running the loop elsewhere would silently lose the tool calls.
    """
    import queue as _queue
    box: dict = {}
    done: "_queue.Queue" = _queue.Queue()

    def _run():
        try:
            if conv_id:
                start_tool_tracking(conv_id)      # thread-local: must start HERE
            box["text"] = work()
            box["calls"] = tracked_tool_calls()
        except Exception as e:                    # noqa: BLE001
            box["error"] = str(e)
        finally:
            done.put(True)

    threading.Thread(target=_run, daemon=True).start()
    waited = 0.0
    while True:
        try:
            done.get(timeout=heartbeat)
            break
        except _queue.Empty:
            waited += heartbeat
            yield {"status": "working", "elapsed": round(waited, 1)}
    yield {"result": box}


def _is_transient_transport_error(exc) -> bool:
    """True for a dropped/reset socket rather than a real API rejection.

    WinError 10053/10054 ("connection aborted" / "forcibly closed"), RemoteDisconnected
    and ReadTimeout are all things that a retry fixes and that no amount of changing
    the request would. They are worth one more attempt: the tool loop makes ONE long
    non-streaming call to the provider, so a single blip on that socket used to end
    the whole turn with "[tool error] … ConnectionAbortedError(10053 …)".
    """
    err = str(exc)
    marks = ("10053", "10054", "connection aborted", "connection reset",
             "remote end closed", "remotedisconnected", "connection was forcibly closed",
             "eof occurred", "broken pipe")
    low = err.lower()
    return any(m in low for m in marks)


def _call_provider_with_retry(provider, messages, attempts=2, retry_delay=1.5, **kwargs):
    """``provider.generate_raw`` with one retry on a transport-level failure."""
    last = None
    for i in range(max(1, attempts)):
        try:
            return provider.generate_raw(messages, **kwargs)
        except Exception as exc:                # noqa: BLE001
            last = exc
            if i + 1 >= attempts or not _is_transient_transport_error(exc):
                raise
            logger.warning("transient provider error (%s); retrying once", exc)
            time.sleep(retry_delay)
    raise last


def _run_chat_with_tools(provider, messages, extra_kwargs, max_steps=30):
    """Run an OpenAI-style tool-calling loop against an OpenAI-compatible provider.

    max_steps caps the number of model→tool round-trips (a "coding agent" loop:
    read, edit, run, repeat until done). 30 fits a multi-file task; the LAST step
    is always forced to produce the final text (tools removed), so a long
    investigation ends with an answer instead of a step-limit error.

    Local providers get ONLY the text protocol in the prompt, never the native
    ``tools`` array: llama.cpp converts that array into a GBNF grammar, and its
    JSON-schema-to-grammar conversion crashes on some schemas ("failed to parse
    grammar"), which rejects the whole turn with a 400. The text protocol covers
    every tool and works for any model, so local turns stay reliable.
    """
    if isinstance(provider, ClaudeProvider):
        return _run_chat_with_tools_claude(provider, messages, extra_kwargs, max_steps)
    messages = list(messages)
    tools = _agent_tools()
    logger.info("TOOL-LOOP entered: provider=%s native_tools=%d", type(provider).__name__, len(tools))
    local = _is_local_provider(provider)
    if local and tools:
        protocol = _tools_protocol_text(tools)
        if messages and messages[0].get("role") == "system":
            first = dict(messages[0])
            first["content"] = (first.get("content") or "") + "\n\n" + protocol
            messages[0] = first
        else:
            # Local models fold the system prompt into the user turn
            # (include_system=False in _build_messages); a bare "system" message is
            # ignored by their chat template, which is exactly why the tool list
            # was never seen. Prepend to the LAST user turn instead.
            for m in reversed(messages):
                if m.get("role") == "user":
                    m["content"] = protocol + "\n\n" + (m.get("content") or "")
                    break
            else:
                messages.insert(0, {"role": "user", "content": protocol})
    # For local providers the native `tools` array is NOT sent: llama.cpp turns it
    # into a GBNF grammar, and its JSON-schema-to-grammar conversion crashes on
    # some tool schemas ("failed to parse grammar"), which killed the whole turn
    # with a 400. The text protocol above already covers every tool and works for
    # any model, so a local turn never depends on that conversion. Cloud
    # providers keep the native array, which is reliable there.
    native_tools = None if local else tools
    for step in range(max_steps):
        # On the LAST step, take the tools away and demand the answer. A thorough
        # model (a full OS review made 38 tool calls) burnt every step still
        # investigating, and the turn then returned the useless
        # "The model did not finish within the tool-call limit." Forcing a final
        # tool-free call means a long investigation still ends in a real summary.
        final_push = (step == max_steps - 1)
        step_messages = messages
        if final_push:
            step_messages = list(messages) + [{"role": "user", "content":
                "Tool budget exhausted. Do NOT call any more tools. "
                "Write your final answer now, summarising what you already found."}]
        try:
            resp = _call_provider_with_retry(
                provider, step_messages,
                tools=(None if final_push else native_tools), **extra_kwargs)
        except Exception as exc:
            # Cloud providers can still 400 on a bad tool schema; retry the turn
            # without the native array so the prompt-text tools keep it alive.
            err = str(exc)
            if native_tools and ("400" in err or "tool" in err.lower()):
                resp = _call_provider_with_retry(provider, step_messages, **extra_kwargs)
            else:
                raise
        content = resp.get("content")
        tool_calls = resp.get("tool_calls") or []
        if final_push:
            return (content or "").strip() or \
                "Tool budget exhausted before a summary could be produced."
        if not tool_calls and local:
            # The model wrote its call as text instead of using the tools API.
            text_calls = _parse_text_calls(content)
            if text_calls:
                messages.append({"role": "assistant", "content": content or ""})
                for name, args in text_calls:
                    result = _execute_tool(name, args)
                    messages.append({"role": "user", "content":
                                     '<tool_result name="{}">\n{}\n</tool_result>'.format(
                                         name, std_json.dumps(result, ensure_ascii=False))})
                continue
        if not tool_calls:
            return content or ""
        assistant = {"role": "assistant", "content": content}
        assistant["tool_calls"] = [{
            "id": tc["id"], "type": "function",
            "function": {"name": tc["function"]["name"], "arguments": tc["function"]["arguments"]},
        } for tc in tool_calls]
        messages.append(assistant)
        for tc in tool_calls:
            raw_args = tc["function"]["arguments"]
            if isinstance(raw_args, dict):
                args = raw_args
            else:
                try:
                    args = std_json.loads(raw_args or "{}")
                except Exception:
                    args = {}
            result = _execute_tool(tc["function"]["name"], args)
            messages.append({"role": "tool", "tool_call_id": tc["id"],
                             "content": std_json.dumps(result, ensure_ascii=False)})
    return "The model did not finish within the tool-call limit."


def _run_chat_with_tools_claude(provider, messages, extra_kwargs, max_steps=20):
    """Run the workspace-tool loop using Anthropic's native tool_use / tool_result format."""
    key = extra_kwargs.get("api_key") or getattr(provider, "_default_key", None)
    if not key:
        return "Claude API key is required to use workspace tools."
    model = extra_kwargs.get("model") or "claude-sonnet-4-5-20250929"
    temperature = extra_kwargs.get("temperature", provider.DEFAULT_TEMPERATURE)
    max_tokens = min(extra_kwargs.get("max_tokens", provider.DEFAULT_MAX_TOKENS), provider.MAX_OUTPUT_TOKENS)
    headers = {
        "x-api-key": key,
        "anthropic-version": "2023-06-01",
        "Content-Type": "application/json",
    }

    anthropic_tools = []
    for t in _agent_tools():
        fn = t.get("function", {})
        anthropic_tools.append({
            "name": fn.get("name"),
            "description": fn.get("description", ""),
            "input_schema": fn.get("parameters", {"type": "object", "properties": {}}),
        })

    system = ""
    claude_msgs = []
    for m in messages:
        if m.get("role") == "system":
            system = (system + "\n\n" + m.get("content", "")).strip()
        elif m.get("role") in ("user", "assistant"):
            claude_msgs.append({"role": m["role"], "content": m.get("content", "")})

    for _ in range(max_steps):
        payload = {
            "model": model,
            "max_tokens": max_tokens,
            "temperature": temperature,
            "messages": claude_msgs,
            "tools": anthropic_tools,
        }
        if system:
            payload["system"] = system
        try:
            resp = requests.post("https://api.anthropic.com/v1/messages",
                                 headers=headers, json=payload, timeout=120)
            resp.raise_for_status()
            data = resp.json()
        except requests.exceptions.HTTPError as e:
            detail = ""
            if e.response is not None:
                try:
                    detail = (e.response.text or "").strip()[:400]
                except Exception:
                    detail = ""
            return f"Claude workspace-tool error: {e}" + (f" {detail}" if detail else "")
        except requests.exceptions.RequestException as e:
            return f"Cannot reach Claude: {e}"

        stop = data.get("stop_reason")
        blocks = data.get("content", [])
        text_parts = [b.get("text", "") for b in blocks if b.get("type") == "text"]
        tool_uses = [b for b in blocks if b.get("type") == "tool_use"]

        if stop != "tool_use" or not tool_uses:
            return "".join(text_parts).strip() or "(Claude returned no text)"

        claude_msgs.append({"role": "assistant", "content": blocks})
        tool_results = []
        for tu in tool_uses:
            args = tu.get("input") or {}
            result = _execute_tool(tu.get("name"), args)
            tool_results.append({
                "type": "tool_result",
                "tool_use_id": tu.get("id"),
                "content": std_json.dumps(result, ensure_ascii=False),
            })
        claude_msgs.append({"role": "user", "content": tool_results})

    return "The model did not finish within the tool-call limit."


# ── Route helpers ──
# ── Conversation-recap detection ──────────────────────────────────────────────
# "recap" / "summarise" should recap THIS chat, not be answered as a word. Web
# search hijacks it (it searches "recap" and returns a dictionary definition),
# so a recap request skips search and gets an explicit summary instruction.

_RECAP_WORD_RE = re.compile(
    r"\b(recap|summari[sz]e|summary|tl;?dr|catch ?me ?up)\b", re.IGNORECASE,
)
_RECAP_QUERY_RE = re.compile(r"what (?:have|did|do) we (?:talk|discuss|say|do)", re.IGNORECASE)
# A definition ask ("what does recap mean", "define recap") wants the WORD's
# meaning, which is the opposite of a conversation recap.
_RECAP_DEFINITION_RE = re.compile(
    r"\b(?:what (?:does|is|do)? .{0,25}? (?:mean|means|meaning)|"
    r"define|definition|the meaning of)",
    re.IGNORECASE,
)
# A bare recap ask: the word with an optional short lead-in and an optional
# "of everything / of the conversation" tail.
_RECAP_BARE_RE = re.compile(
    r"^(?:"
    r"(?:please|pls)[, ]*|(?:can|could) you (?:please )?|"
    r"(?:give|do) (?:me )?(?:a|the) |"
    r"what(?:'?s| is) (?:a|the) "
    r")?"
    r"(?:a|the |quick |short |brief )*"
    r"(?:recap|summary|summari[sz]e|tl;?dr|catch ?me ?up)"
    r"(?:\s+(?:of\s+)?(?:everything|all(?: of it)?|the (?:conversation|chat|discussion|history)|it))?"
    r"[.!?]*$",
    re.IGNORECASE,
)
_RECAP_TARGET_RE = re.compile(
    r"\b(?:conversation|chat|discussion|history|above|so far|everything|all of it|"
    r"our (?:talk|history|conversation|discussion)|"
    r"we (?:talked|discussed|said|did)|what happened|"
    r"the messages?|this (?:chat|conversation))\b",
    re.IGNORECASE,
)

_CONVERSATION_RECAP_INSTRUCTION = (
    "The user is asking you to recap THIS conversation. Summarize the messages "
    "above — what the user asked, what you answered, and any conclusions — as a "
    "short, scannable recap. Do not look the word up and do not search the web."
)


def _is_conversation_recap(user_message: str) -> bool:
    """True when a short message asks to recap THIS conversation.

    A bare "recap"/"summarize" (or "what is the recap", "give me a recap of
    everything") is a recap of the chat. A longer ask must also NAME the
    conversation, so "summarize the latest AI news" stays a web query. A
    definition ask ("what does recap mean", "define recap") is rejected: it wants
    the word's meaning, not the conversation's summary.
    """
    t = user_message.strip()
    if not t or len(t) > 80:
        return False
    if _RECAP_QUERY_RE.search(t):
        return True
    if _RECAP_DEFINITION_RE.search(t):
        return False
    if _RECAP_BARE_RE.search(t):
        return True
    if not _RECAP_WORD_RE.search(t):
        return False
    return bool(_RECAP_TARGET_RE.search(t))


def _run_web_search(user_message: str, enabled: bool) -> str:
    """Return up to 3 web-search snippets joined into one context string."""
    if _is_conversation_recap(user_message):
        # A recap is about THIS conversation; searching the web would answer the
        # word "recap", not the chat.
        return ""
    if not (enabled and _search_available() and user_message.strip()):
        return ""
    t0 = time.time()
    try:
        future = _executor.submit(lambda: _ddgs_search(user_message, max_results=3))
        results = future.result(timeout=6)
        snippets = [r['body'] for r in results if 'body' in r]
        logger.info("web search: %d results in %.2fs", len(snippets), time.time() - t0)
        return " ".join(snippets[:3])
    except Exception as e:
        # Log the elapsed time too: a search that burns 100 s of the user's wait and
        # then fails is a performance bug, not just a log line.
        logger.error("Search error after %.2fs: %s", time.time() - t0, e)
        return ""


def _build_final_prompt(system_prompt: str, user_message: str, files: List[dict],
                        search_context: str, inline_system: bool = False) -> str:
    """Assemble the user-facing prompt: [system] + search context + message + file text.

    `inline_system` is for providers that cannot take a separate system role
    (llama.cpp's GGUF chat templates). Everywhere else the system prompt is already
    sent as its own `system` message — and folding it in here as well sent the ENTIRE
    system prompt twice: provider prompt + skills index + persona + ask-first rule
    appeared once as `system` and again as the opening of the user's message. That
    doubled prefill (i.e. time-to-first-token), doubled the instruction weight, and
    made the reported input tokens roughly double the truth.
    """
    parts = []
    if inline_system and system_prompt:
        parts.append(system_prompt)
    if _is_conversation_recap(user_message) and not search_context and not files:
        # The user asked to recap the conversation, not to define "recap": put an
        # explicit summary instruction ahead of the bare word so a local model has
        # no room to answer it as a dictionary look-up.
        parts.append(_CONVERSATION_RECAP_INSTRUCTION)
    if search_context:
        parts.append(
            f"Web search results for '{user_message}':\n{search_context}\n\n"
            f"Based on these results, answer the user's question: {user_message}"
        )
    else:
        parts.append(user_message)
    for f in files:
        parts.append(describe_or_extract_file(
            f.get('name', 'file'), f.get('b64', ''), f.get('mime', '')
        ))
    return "\n\n".join(p for p in parts if p)


def _build_messages(conv_id: str, system_prompt: str, final_prompt: str, include_system: bool = True,
                    ctx_size=None, api_provider: bool = False) -> List[dict]:
    """Build the full message list for a provider call from stored history.

    The new user turn (final_prompt) is appended BEFORE trimming, so the context
    budget covers system + history + prompt, not just history.

    `api_provider` raises the history budget. The old single budget (10 messages /
    ~3k tokens) was sized for a local GGUF with a small n_ctx, and it was applied to
    the hosted providers too: after five exchanges a 1M-token model was handed a
    conversation that had forgotten everything earlier. Local models keep the tight
    budget, because there the window really is small.
    """
    messages = []
    if include_system and system_prompt:
        messages.append({"role": "system", "content": system_prompt})
    for msg in get_messages(conv_id):
        if msg['role'] == 'user':
            messages.append({"role": "user", "content": msg['text']})
        elif msg['role'] == 'bot':
            messages.append({"role": "assistant", "content": msg['text']})
    messages.append({"role": "user", "content": final_prompt})
    if api_provider and not ctx_size:
        return trim_conversation_history(messages, max_messages=40, max_tokens=12000,
                                         ctx_size=ctx_size)
    return trim_conversation_history(messages, ctx_size=ctx_size)


def _build_vision_messages(messages, images):
    """Rebuild a message list so the LAST user message carries images as an
    OpenAI multimodal content array (image_url parts + the text).

    Used by the streaming path so attached images / extracted video frames are
    actually sent to the model — otherwise a "what do you see here" video question
    reaches the model as text-only and it returns an empty response.
    """
    if not images:
        return messages
    msgs = [dict(m) for m in messages]
    parts = []
    for img in images:
        b64 = img.get("b64") or ""
        if "," in b64:
            b64 = b64.split(",", 1)[1]
        mime = img.get("mime") or "image/jpeg"
        name = img.get("name") or "image"
        parts.append({"type": "text", "text": f"[image: {name}]"})
        parts.append({"type": "image_url", "image_url": {"url": f"data:{mime};base64,{b64}"}})
    # Append the user's text as the final text part.
    last_text = ""
    if msgs:
        last_text = msgs[-1].get("content", "")
    if isinstance(last_text, str):
        parts.append({"type": "text", "text": last_text})
    if msgs:
        msgs[-1] = {"role": msgs[-1].get("role", "user"), "content": parts}
    return msgs


def _split_audio_files(files):
    """Split attached files into (audio_files, other_files).

    Audio clips are detected by MIME type (audio/*) or extension; only those are
    fed to the model as actual audio (input_audio). Everything else stays on the
    text path (describe_or_extract_file) and is NOT turned into audio.
    """
    audio, other = [], []
    for f in files or []:
        if video_to_text.is_audio_file(f.get("name", ""), f.get("mime", "")):
            audio.append(f)
        else:
            other.append(f)
    return audio, other


def _model_has_audio(provider_name, model):
    """True if the selected llama.cpp model's folder declares audio input."""
    if provider_name != "llamacpp":
        return False
    try:
        llcpp = providers.get("llamacpp")
        path = llcpp._resolve_model_path(model)
        return "audio" in llamacpp_service.model_capabilities(path)
    except Exception:
        return False


def _check_input_capability(provider_name, model, has_image, has_video, has_audio):
    """Return an error string if the model's folder does not declare support for
    the given input, else None. Only llama.cpp has folder-based capability
    restriction; other providers accept anything they natively support."""
    if provider_name != "llamacpp":
        return None
    try:
        llcpp = providers.get("llamacpp")
        path = llcpp._resolve_model_path(model)
    except Exception:
        return None
    caps = llamacpp_service.model_capabilities(path)
    if has_video and "video" not in caps:
        return ("This model is in a text/image folder and cannot read video. "
                "Move it into video_model/ (video-only) or universal_models_to_text/ (all inputs).")
    if has_audio and "audio" not in caps:
        return ("This model's folder does not declare audio input. "
                "Use a model in universal_models_to_text/ for audio-to-text.")
    if has_image and "image" not in caps:
        return ("This model cannot read images — no vision projector (mmproj) is "
                "paired with it. Load a vision model instead (the model list marks "
                "them 'vision projector paired').")
    return None


def _user_attachments(images, files, videos):
    """Build the stored attachment lists for a user message.

    Original images stay images; files stay files; and each attached VIDEO is kept
    as a single file attachment (with its video mime) so it renders/playable as one
    file instead of being broken into frame thumbnails.
    """
    stored_files = list(files or [])
    for v in videos or []:
        entry = {
            "name": v.get("name", "video.mp4"),
            "b64": v.get("b64", ""),
            "mime": v.get("mime", "video/mp4"),
        }
        # An attachment uploaded by id already lives in the attachments store: record
        # that file so the message still points at it, instead of duplicating a huge
        # recording as base64 (which is exactly what the 25 MB body cap prevents).
        if v.get("id"):
            entry["file"] = os.path.basename(str(v["id"]))
        stored_files.append(entry)
    return images or [], stored_files


def _build_log_filters(conv_filter: str, date_from: str, date_to: str) -> tuple:
    """Return (where_clause, params) shared by the log list and CSV export routes."""
    clauses = []
    params = []
    if conv_filter:
        clauses.append("conversation_id = ?")
        params.append(conv_filter)
    if date_from:
        clauses.append("created_at >= ?")
        params.append(date_from)
    if date_to:
        clauses.append("created_at <= ?")
        params.append(date_to)
    where = (" WHERE " + " AND ".join(clauses)) if clauses else ""
    return where, params


# ── SQLite Logs API ──
@app.route('/api/logs')
def get_logs():
    page = request.args.get('page', 1, type=int)
    per_page = 50
    offset = (page - 1) * per_page
    conv_filter = request.args.get('conv_id', '').strip()
    date_from = request.args.get('from', '')
    date_to = request.args.get('to', '')
    where, params = _build_log_filters(conv_filter, date_from, date_to)
    with _sqlite_lock:
        cur = _sqlite_conn.cursor()
        query = "SELECT id, conversation_id, role, content, created_at FROM messages" + where
        count_query = "SELECT COUNT(*) FROM messages" + where
        count_params = list(params)
        query += " ORDER BY created_at DESC LIMIT ? OFFSET ?"
        params.extend([per_page, offset])
        cur.execute(query, params)
        rows = cur.fetchall()
        cur.execute(count_query, count_params)
        total = cur.fetchone()[0]
    logs = [{
        'id': row[0],
        'conversation_id': row[1],
        'role': row[2],
        'content': row[3],
        'created_at': row[4]
    } for row in rows]
    return jsonify({
        'logs': logs,
        'total': total,
        'page': page,
        'per_page': per_page
    })


@app.route('/api/logs/server')
def get_server_logs():
    """Return the tail of the server log file for the in-app Logs viewer."""
    lines = request.args.get('lines', 300, type=int)
    lines = max(1, min(lines, 2000))
    tail = []
    try:
        with open(_SERVER_LOG_PATH, "r", encoding="utf-8", errors="replace") as f:
            all_lines = f.readlines()
        tail = [l.rstrip("\n") for l in all_lines[-lines:]]
    except Exception:
        pass
    return jsonify({"lines": tail, "path": _SERVER_LOG_PATH})


@app.route('/api/logs/export')
def export_logs_csv():
    conv_filter = request.args.get('conv_id', '').strip()
    date_from = request.args.get('from', '')
    date_to = request.args.get('to', '')
    where, params = _build_log_filters(conv_filter, date_from, date_to)
    with _sqlite_lock:
        cur = _sqlite_conn.cursor()
        query = "SELECT id, conversation_id, role, content, created_at FROM messages" + where + " ORDER BY created_at DESC"
        cur.execute(query, params)
        rows = cur.fetchall()
    output = StringIO()
    writer = csv.writer(output)
    writer.writerow(['ID', 'Conversation ID', 'Role', 'Content', 'Created At'])
    for row in rows:
        writer.writerow(row)
    output.seek(0)
    return Response(output.getvalue(), mimetype='text/csv',
                    headers={'Content-Disposition': 'attachment; filename=conversation_logs.csv'})

# ── Voice agent logs ──
def _parse_voice_turns(text):
    """Extract only the real USER/ASSISTANT turns from the raw agent log."""
    turns = []
    for raw in text.splitlines():
        line = raw.strip()
        if line.startswith("[VOICE]"):
            line = line[len("[VOICE]"):].strip()
        elif line.startswith("[LLM]"):
            continue
        if line.startswith("USER: "):
            turns.append({"role": "user", "text": line[len("USER: "):].strip()})
        elif line.startswith("ASSISTANT: "):
            turns.append({"role": "assistant", "text": line[len("ASSISTANT: "):].strip()})
    return turns


@app.route('/api/voice/logs', methods=['GET'])
def voice_logs():
    """Return the parsed voice conversation (clean turns) for the UI."""
    log_dir = root_path("voiceguide_llama.cpp_guide")

    def read_text(name, lines=10000):
        path = os.path.join(log_dir, name)
        if not os.path.exists(path):
            return ""
        try:
            with open(path, "r", encoding="utf-8", errors="replace") as f:
                return "".join(f.readlines()[-lines:])
        except Exception:
            return ""

    conv_text = read_text("conversations.log")
    return jsonify({
        "conversation": _parse_voice_turns(conv_text),
        "exists": os.path.exists(os.path.join(log_dir, "conversations.log")),
    })


@app.route('/api/voice/raw', methods=['GET'])
def voice_raw_logs():
    """Return the raw voice agent log (LLM + VOICE lines) for the Logs viewer."""
    log_dir = root_path("voiceguide_llama.cpp_guide")
    path = os.path.join(log_dir, "voice_agent.log")
    lines = request.args.get('lines', 300, type=int)
    lines = max(1, min(lines, 2000))
    tail = []
    try:
        with open(path, "r", encoding="utf-8", errors="replace") as f:
            all_lines = f.readlines()
        tail = [l.rstrip("\n") for l in all_lines[-lines:]]
    except Exception:
        pass
    return jsonify({"lines": tail, "exists": os.path.exists(path)})


@app.route('/api/voice/command', methods=['POST'])
def voice_command():
    """Handle slash commands typed in the voice-to-voice chat."""
    data = request.get_json(silent=True) or {}
    raw = (data.get('command') or '').strip()
    cmd = raw.lstrip('/').strip().lower()
    log_dir = root_path("voiceguide_llama.cpp_guide")
    os.makedirs(log_dir, exist_ok=True)
    control = os.path.join(log_dir, "control.txt")
    conv = os.path.join(log_dir, "conversations.log")

    if cmd in ('bye', 'stop', 'quit', 'exit'):
        try:
            with open(control, "w", encoding="utf-8") as f:
                f.write("bye\n")
            return jsonify({"ok": True, "message": "🛑 Stop signal sent. The voice agent will shut down within a moment."})
        except Exception as e:
            return jsonify({"ok": False, "message": "Could not send stop signal: {}".format(e)}), 500

    if cmd in ('clear', 'reset'):
        try:
            open(conv, "w", encoding="utf-8").close()
            return jsonify({"ok": True, "message": "🧹 Voice conversation cleared."})
        except Exception as e:
            return jsonify({"ok": False, "message": "Could not clear: {}".format(e)}), 500

    if cmd in ('help', ''):
        return jsonify({"ok": True, "message": "Voice commands:\n/bye  — stop the voice agent\n/clear — clear the conversation log\n/open <url-or-app> — open a website or app (needs full access)\n/help — show this"})

    if cmd.startswith('open '):
        target = raw[len('/open '):].strip()
        if not target:
            return jsonify({"ok": False, "message": "Usage: /open <url or app name>"}), 400
        if _workspace_setting(_current_workspace_id(), "full_access", False) is not True:
            return jsonify({"ok": False, "message": "Full computer access is disabled. Enable it in Workspace settings (⚙ï¸)."})
        if re.match(r"^https?://", target, re.I):
            res = _execute_tool("open_url", {"url": target})
        else:
            res = _execute_tool("open_app", {"app": target})
        if res.get("ok"):
            return jsonify({"ok": True, "message": "✅ Opened " + target})
        return jsonify({"ok": False, "message": "Could not open: " + str(res.get("error", res))})

    return jsonify({"ok": False, "message": "Unknown command '{}'. Try /help.".format(raw)}), 400


# ── A/B model compare ─────────────────────────────────────────
def _compare_single(provider_name, model, api_key, system_prompt, user_message, persona, persona_custom):
    """Run one model and return {text, reasoning, error, duration_sec}."""
    provider = providers.get(provider_name)
    if not provider:
        return {"error": f"Unknown provider: {provider_name}"}
    if api_key and hasattr(provider, '_default_key'):
        provider._default_key = api_key
    sys_prompt = provider.get_system_prompt()
    _persona = personas.chat_block(persona, persona_custom) if provider_name in API_PROVIDERS else None
    if _persona:
        sys_prompt = _persona + "\n\n" + sys_prompt
    messages = [{"role": "system", "content": sys_prompt},
                {"role": "user", "content": user_message}]
    kwargs = {"model": model}
    if api_key:
        kwargs['api_key'] = api_key
    start = time.time()
    try:
        text = provider.generate(messages, **kwargs)
        reasoning = getattr(provider, "last_reasoning", "") or ""
        return {"text": text or "", "reasoning": reasoning,
                "duration_sec": round(time.time() - start, 2)}
    except Exception as e:
        return {"error": str(e), "duration_sec": round(time.time() - start, 2)}


@app.route('/api/compare', methods=['POST'])
@rate_limited(max_per_minute=30)
def compare_models():
    """Run two models side-by-side on the same prompt."""
    data = request.get_json(silent=True) or {}
    user_message = (data.get('message') or '').strip()
    if not user_message:
        return jsonify({'error': 'Message is required'}), 400
    a = data.get('a') or {}
    b = data.get('b') or {}
    a_provider = a.get('provider', 'ollama')
    b_provider = b.get('provider', 'ollama')
    if a_provider == b_provider and (a.get('model') == b.get('model')):
        return jsonify({'error': 'Choose two different models (or providers) to compare.'}), 400

    persona = data.get('persona') or ''
    persona_custom = data.get('persona_custom') or ''

    from concurrent.futures import ThreadPoolExecutor
    def run(side):
        p, m = (a_provider, a.get('model')) if side == 'A' else (b_provider, b.get('model'))
        key = (a.get('api_key') if side == 'A' else b.get('api_key'))
        key = sanitize_api_key(key)
        return _compare_single(p, m, key, None, user_message, persona, persona_custom)

    with ThreadPoolExecutor(max_workers=2) as ex:
        fa = ex.submit(run, 'A')
        fb = ex.submit(run, 'B')
        res_a = fa.result()
        res_b = fb.result()

    return jsonify({
        'prompt': user_message,
        'a': {'provider': a_provider, 'model': a.get('model'), **res_a},
        'b': {'provider': b_provider, 'model': b.get('model'), **res_b},
    })


@app.route('/api/agent/multi', methods=['POST'])
@rate_limited(max_per_minute=30)
def multi_agent():
    """Run N models in parallel on one task and return a merged summary.

    Body: {message, agents: [{provider, model, api_key, role}, ...]}
    Each agent answers independently (optionally with a role/persona prefix).
    """
    data = request.get_json(silent=True) or {}
    user_message = (data.get('message') or '').strip()
    agents = data.get('agents') or []
    if not user_message:
        return jsonify({'error': 'Message is required'}), 400
    if not isinstance(agents, list) or len(agents) < 2:
        return jsonify({'error': 'Provide at least 2 agents.'}), 400
    agents = agents[:6]  # cap concurrency

    from concurrent.futures import ThreadPoolExecutor

    def run(agent):
        provider_name = agent.get('provider', 'ollama')
        model = agent.get('model')
        api_key = sanitize_api_key(agent.get('api_key'))
        role = (agent.get('role') or '').strip()
        prompt = user_message
        if role:
            prompt = f"[You are acting as: {role}]\n\n{user_message}"
        provider = providers.get(provider_name)
        if not provider:
            return {"provider": provider_name, "model": model, "role": role,
                    "error": f"Unknown provider: {provider_name}"}
        if api_key and hasattr(provider, '_default_key'):
            provider._default_key = api_key
        kwargs = {"model": model}
        if api_key:
            kwargs['api_key'] = api_key
        sys_prompt = provider.get_system_prompt()
        messages = [{"role": "system", "content": sys_prompt},
                    {"role": "user", "content": prompt}]
        start = time.time()
        try:
            text = provider.generate(messages, **kwargs)
            return {"provider": provider_name, "model": model, "role": role,
                    "text": text or "", "reasoning": getattr(provider, "last_reasoning", "") or "",
                    "duration_sec": round(time.time() - start, 2)}
        except Exception as e:
            return {"provider": provider_name, "model": model, "role": role,
                    "error": str(e), "duration_sec": round(time.time() - start, 2)}

    with ThreadPoolExecutor(max_workers=len(agents)) as ex:
        results = list(ex.map(run, agents))

    return jsonify({'prompt': user_message, 'agents': results})


# ── Workspace / API-key routes ──
@app.route('/api/workspaces', methods=['GET'])
def list_workspaces():
    return jsonify({"workspaces": _list_workspaces(), "current": _current_workspace_id()})


@app.route('/api/workspaces', methods=['POST'])
def create_workspace():
    data = request.get_json(silent=True) or {}
    name = (data.get('name') or 'New Workspace').strip()
    wid = re.sub(r'[^a-z0-9_-]+', '-', name.lower()).strip('-') or 'workspace'
    wdir = os.path.join(WORKSPACES_DIR, wid)
    if os.path.exists(wdir):
        return jsonify({"error": "Workspace '{}' already exists".format(name)}), 400
    os.makedirs(wdir, exist_ok=True)
    with open(os.path.join(wdir, "config.json"), "w", encoding="utf-8") as f:
        std_json.dump({"id": wid, "name": name, "folder": "", "folder_mode": "read",
                       "thinking": "high", "dependencies": []}, f, indent=2)
    return jsonify({"ok": True, "id": wid})


_WORKSPACE_ID_RE = re.compile(r"^[A-Za-z0-9_-]{1,64}$")


def _safe_workspace_id(wid):
    """True when a workspace id can only ever name a folder INSIDE WORKSPACES_DIR.

    The id comes straight from the URL, and on Windows `%5c` decodes to a literal
    backslash inside a single URL segment - so `..\\..\\..\\Users\\you\\Desktop`
    arrived as one id and `os.path.join(WORKSPACES_DIR, wid, "config.json")` wrote a
    config.json into that directory. Selecting it then made that folder the workspace
    root, with whatever folder/full_access the request asked for: arbitrary file
    read/write, and shell execution through the agent's tools.
    """
    if not isinstance(wid, str) or not _WORKSPACE_ID_RE.match(wid):
        return False
    return os.path.basename(wid) == wid


@app.route('/api/workspaces/<wid>/select', methods=['POST'])
def select_workspace(wid):
    _ensure_workspace_default()
    if not _safe_workspace_id(wid):
        return jsonify({"error": "Invalid workspace id"}), 400
    if not os.path.isdir(os.path.join(WORKSPACES_DIR, wid)):
        return jsonify({"error": "Workspace not found"}), 404
    with open(CURRENT_WORKSPACE_FILE, "w", encoding="utf-8") as f:
        f.write(wid)
    return jsonify({"ok": True, "current": wid})


@app.route('/api/workspaces/<wid>', methods=['PUT'])
def update_workspace(wid):
    _ensure_workspace_default()
    if not _safe_workspace_id(wid):
        return jsonify({"error": "Invalid workspace id"}), 400
    wdir = os.path.join(WORKSPACES_DIR, wid)
    if not os.path.isdir(wdir):
        return jsonify({"error": "Workspace not found"}), 404
    data = request.get_json(silent=True) or {}
    cfg = _get_workspace(wid) or {"id": wid, "name": wid, "folder": "", "folder_mode": "read",
                                  "thinking": "high", "dependencies": []}
    if "name" in data and data["name"]:
        cfg["name"] = data["name"]
    if "thinking" in data and data["thinking"] in ("low", "mid", "high"):
        cfg["thinking"] = data["thinking"]
    if "folder" in data:
        cfg["folder"] = data["folder"]
    if "folder_mode" in data and data["folder_mode"] in ("read", "readwrite"):
        cfg["folder_mode"] = data["folder_mode"]
    if "dependencies" in data and isinstance(data["dependencies"], list):
        cfg["dependencies"] = [str(d) for d in data["dependencies"]]
    if "full_access" in data:
        cfg["full_access"] = bool(data["full_access"])
    with open(os.path.join(wdir, "config.json"), "w", encoding="utf-8") as f:
        std_json.dump(cfg, f, indent=2, ensure_ascii=False)
    return jsonify({"ok": True})


# ── Workspace folder access ──
def _resolve_workspace_file(wid, rel_path):
    """Resolve a path inside the workspace folder, blocking traversal.

    realpath, not abspath: the plain form collapses `..` but leaves symlinks alone,
    so a link planted inside the workspace (a cloned repo can contain one) would
    resolve to its target outside the folder while still passing the prefix check.
    Comparing the resolved forms closes that.
    """
    base = _workspace_setting(wid, "folder", "") or ""
    if not base:
        return None, "No folder configured for this workspace."
    base = os.path.abspath(base)
    if not os.path.isdir(base):
        return None, "Configured folder does not exist: {}".format(base)
    base_real = os.path.realpath(base)
    # A workspace pointed at a drive ROOT ("D:\") already ends with a separator, so
    # `base_real + os.sep` built "D:\\" and every real path under it failed the prefix
    # check - the whole folder was denied, for the file tools as much as the browser.
    prefix = base_real if base_real.endswith(os.sep) else base_real + os.sep
    target = os.path.realpath(os.path.join(base_real, rel_path or ""))
    if target != base_real and not target.startswith(prefix):
        return None, "Access denied: path is outside the configured folder."
    return target, None


@app.route('/api/workspace/files', methods=['GET'])
def workspace_files():
    """List one directory of the workspace folder (the left-hand file tree).

    ``?path=<rel>`` browses a subfolder; the browser expands folder by folder instead
    of walking the whole tree, so opening a big repo stays instant.
    """
    wid = _current_workspace_id()
    base = _workspace_setting(wid, "folder", "") or ""
    if not base:
        return jsonify({"error": "No folder configured for this workspace.",
                        "folder": "", "files": []}), 400
    base = os.path.abspath(base)
    if not os.path.isdir(base):
        return jsonify({"error": "Configured folder does not exist: {}".format(base),
                        "folder": base, "files": []}), 400

    rel = (request.args.get('path') or '').replace('\\', '/').strip('/')
    target, err = _resolve_workspace_file(wid, rel)
    if err:
        return jsonify({"error": err, "folder": base, "files": []}), 400
    if not os.path.isdir(target):
        return jsonify({"error": "Not a folder: {}".format(rel), "folder": base, "files": []}), 400

    try:
        names = os.listdir(target)
    except Exception as exc:
        return jsonify({"error": str(exc), "folder": base, "files": []}), 500

    items = []
    for name in names:
        if name.startswith('.'):
            continue
        p = os.path.join(target, name)
        try:
            is_dir = os.path.isdir(p)
            size = os.path.getsize(p) if os.path.isfile(p) else 0
        except Exception:
            is_dir, size = False, 0
        items.append({
            "name": name,
            "is_dir": is_dir,
            "size": size,
            "path": (rel + "/" + name) if rel else name,
        })
    # Folders first, then files, each alphabetically - how a file manager reads.
    items.sort(key=lambda it: (not it["is_dir"], it["name"].lower()))
    return jsonify({"folder": base, "path": rel,
                    "mode": _workspace_setting(wid, "folder_mode", "read"),
                    "files": items})


@app.route('/api/workspace/raw', methods=['GET'])
def workspace_raw_file():
    """Serve one workspace file so the preview iframe can render it.

    The workspace folder lives anywhere on disk, so its files are not under /static
    and cannot be iframed directly. This streams just that one resolved file (never a
    directory listing), with the traversal guard applied first.
    """
    wid = _current_workspace_id()
    rel = (request.args.get('path') or '').replace('\\', '/').strip('/')
    target, err = _resolve_workspace_file(wid, rel)
    if err:
        return jsonify({"error": err}), 400
    if not os.path.isfile(target):
        return jsonify({"error": "File not found: {}".format(rel)}), 404
    import mimetypes
    # No "; charset=" here: Flask adds the charset itself for text types, and passing
    # one in produced "text/html; charset=utf-8; charset=utf-8".
    kind = mimetypes.guess_type(target)[0] or 'text/plain'
    try:
        return send_file(target, mimetype=kind)
    except Exception as exc:
        return jsonify({"error": str(exc)}), 500


# ── First-run setup checker ───────────────────────────
@app.route('/api/setup/check', methods=['GET'])
def setup_check_status():
    """Return which local services/files are present vs. missing (with links)."""
    return jsonify(setup_check.summary())


# ── Live coding (agent edits) ─────────────────────────
@app.route('/api/agent/edits', methods=['GET'])
def agent_edits():
    """Return the recent agent file edits (for the live coding panel)."""
    since = request.args.get('since', type=float, default=0)
    limit = request.args.get('limit', type=int, default=200)
    items = edits_store.list_since(since, limit=min(max(limit, 1), 500))
    return jsonify({"edits": items, "count": len(items)})


@app.route('/api/agent/edits/clear', methods=['POST'])
def agent_edits_clear():
    edits_store.clear()
    with AGENT_EDITS_LOCK:
        AGENT_EDITS.clear()
    return jsonify({"ok": True})


@app.route('/api/agent/edits', methods=['DELETE'])
def agent_edits_delete():
    """Delete specific agent edits by id (the live-coding panel's delete button)."""
    data = request.get_json(silent=True) or {}
    raw = data.get('ids') or []
    ids = []
    for i in raw:
        try:
            ids.append(int(i))
        except (TypeError, ValueError):
            continue
    if not ids:
        return jsonify({"ok": False, "error": "no valid ids"}), 400
    deleted = edits_store.delete_ids(ids)
    return jsonify({"ok": True, "deleted": deleted})


@app.route('/api/livecode/capture', methods=['POST'])
def livecode_capture():
    """Frontend-side capture of code blocks the model printed. The backend
    already tries to auto-capture on /chat and /chat_stream, but this lets the
    UI report code blocks from ANY reply path so nothing is missed."""
    data = request.get_json(silent=True) or {}
    text = data.get('text') or ''
    n = _record_code_blocks(text)
    return jsonify({"ok": True, "captured": n})


# ── RAG document chat ───────────────────────────────────────────
@app.route('/api/rag/documents', methods=['GET'])
def rag_documents():
    """List indexed documents (for the RAG panel)."""
    return jsonify(rag.list_documents())


@app.route('/api/rag/index', methods=['POST'])
def rag_index():
    """Index one uploaded document (base64)."""
    data = request.get_json(silent=True) or {}
    name = (data.get('name') or 'document').strip()
    b64 = data.get('b64') or ''
    if not name or not b64:
        return jsonify({'error': 'name and b64 are required'}), 400
    try:
        if ',' in b64:
            b64 = b64.split(',', 1)[1]
        raw = base64.b64decode(b64)
    except Exception as e:
        return jsonify({'error': 'Invalid base64: {}'.format(e)}), 400
    try:
        n = rag.index_document(name, raw)
        return jsonify({'ok': True, 'name': name, 'chunks': n})
    except ValueError as ve:
        return jsonify({'error': str(ve), 'chunks': 0}), 400
    except Exception as e:
        return jsonify({'error': str(e)}), 500


@app.route('/api/rag/delete', methods=['POST'])
def rag_delete():
    data = request.get_json(silent=True) or {}
    name = (data.get('name') or '').strip()
    if not name:
        return jsonify({'error': 'name is required'}), 400
    rag.delete_document(name)
    return jsonify({'ok': True})


# ── Video-to-text (extract frames for a vision model) ───────────
@app.route('/api/video/frames', methods=['POST'])
def video_frames():
    """Extract sample frames from {b64} video (via ffmpeg, auto-detected)."""
    data = request.get_json(silent=True) or {}
    b64 = data.get('b64') or ''
    if not b64:
        return jsonify({'error': 'b64 is required'}), 400
    frames = video_to_text.extract_frames(b64)
    if not frames:
        return jsonify({'error': 'ffmpeg not available or video could not be decoded', 'frames': []}), 400
    return jsonify({'ok': True, 'frames': frames})


@app.route('/api/workspace/read', methods=['POST'])
def workspace_read_file():
    data = request.get_json(silent=True) or {}
    wid = _current_workspace_id()
    target, err = _resolve_workspace_file(wid, data.get("path", ""))
    if err:
        return jsonify({"error": err}), 400
    if not os.path.isfile(target):
        return jsonify({"error": "File not found: {}".format(data.get("path"))}), 404
    try:
        with open(target, "r", encoding="utf-8", errors="replace") as f:
            return jsonify({"ok": True, "content": f.read()[:20000]})
    except Exception as e:
        return jsonify({"error": str(e)}), 500


@app.route('/api/workspace/write', methods=['POST'])
def workspace_write_file():
    data = request.get_json(silent=True) or {}
    wid = _current_workspace_id()
    mode = _workspace_setting(wid, "folder_mode", "read")
    if mode != "readwrite":
        return jsonify({"error": "This workspace folder is read-only."}), 403
    target, err = _resolve_workspace_file(wid, data.get("path", ""))
    if err:
        return jsonify({"error": err}), 400
    try:
        with open(target, "w", encoding="utf-8") as f:
            f.write(data.get("content", ""))
        _record_edit("write_file", data.get("path", ""), "", data.get("content", ""))
        return jsonify({"ok": True})
    except Exception as e:
        return jsonify({"error": str(e)}), 500


# ── Chat endpoints ──
@app.route('/chat', methods=['POST'])
@rate_limited(max_per_minute=20)
def chat():
    global current_model
    try:
        data = request.get_json(silent=True) or {}
        user_message = data.get('message', '').strip()
        # Attachments above 8 MB arrive uploaded-by-id with no base64 (the request
        # body is capped at 25 MB); images and non-audio files need their bytes back.
        images = _rehydrate_uploads(data.get('images', []))
        files = _rehydrate_uploads(data.get('files', []))
        videos = data.get('videos', [])
        conv_id = data.get('conversation_id')
        search_enabled = data.get('search', False)
        rag_enabled = data.get('rag', False)
        provider_name = data.get('provider', 'ollama')
        # Only llama.cpp gets native audio input; every other provider still
        # receives the audio file as a described text attachment (not dropped).
        if provider_name == 'llamacpp':
            audio_files, non_audio_files = _split_audio_files(files)
        else:
            audio_files, non_audio_files = [], list(files)
        model = data.get('model', None)
        ctx_size = data.get('ctx_size')
        api_key = sanitize_api_key(data.get('api_key', None))
        persona = data.get('persona') or ''
        persona_custom = data.get('persona_custom') or ''
        ask_first = bool(data.get('ask_first', False))

        if not user_message and not images and not files and not videos:
            return jsonify({'error': 'Nothing to send'}), 400

        # Folder-based capability restriction for llama.cpp: reject an input the
        # selected model's folder doesn't declare (e.g. video to a text/image model).
        cap_err = _check_input_capability(
            provider_name, model,
            has_image=bool(images), has_video=bool(videos), has_audio=bool(audio_files),
        )
        if cap_err:
            return jsonify({'error': cap_err}), 400

        if not conv_id:
            conv_id = create_conversation()
        else:
            conv = get_conversation(conv_id)
            if conv is None:
                return jsonify({'error': 'Conversation not found'}), 404
        # Collect this request's tool calls so they can be attached to the reply
        # and written to tool_calls.
        start_tool_tracking(conv_id)

        if is_ollama_command(user_message):
            output = execute_ollama_command_sync(user_message)
            add_message(conv_id, "user", user_message, [], [])
            add_message(conv_id, "bot", output, [], [])
            return jsonify({'response': output})

        search_context = _run_web_search(user_message, search_enabled)
        rag_context = rag.build_context(user_message) if rag_enabled else ""

        provider = providers.get(provider_name)
        if not provider:
            return jsonify({'error': f'Unknown provider: {provider_name}'}), 400

        # Track the user-entered API key on the provider instance so status checks
        # and subsequent requests reflect it (not just this one request).
        if api_key and hasattr(provider, '_default_key'):
            provider._default_key = api_key

        system_prompt = provider.get_system_prompt()
        # Skills are advertised here as a name + description list; their bodies
        # arrive only if the model calls use_skill, so a shelf of them is cheap.
        _skills_block = skills_loader.system_block()
        if _skills_block:
            system_prompt = system_prompt + "\n\n" + _skills_block
        _persona = personas.chat_block(persona, persona_custom) if provider_name in API_PROVIDERS else None
        if _persona:
            system_prompt = _persona + "\n\n" + system_prompt
        # Only API-key providers get the ```ask_user card format, and only so the
        # model can ask a genuine clarifying question when it truly cannot infer
        # intent — never as a default. Local models (llamacpp/ollama) skip it.
        if provider_name in API_PROVIDERS:
            system_prompt = system_prompt + "\n\n" + _ASK_USER_PROTOCOL
        if ask_first:
            system_prompt = system_prompt + "\n\n" + (
                "Clarify before assuming: if the user's request is unclear, ambiguous, "
                "or missing key details, ask ONE short clarifying question and then STOP. "
                "Do NOT guess and do NOT give the full answer/plan yet — wait for the "
                "user's reply. Only if the request is already clear should you answer "
                "directly without asking."
            )
        final_prompt = _build_final_prompt(system_prompt, user_message, non_audio_files, search_context,
                                           inline_system=(provider_name == 'llamacpp'))
        if rag_context:
            # Order matters here. The old text said "give the answer from the content"
            # and then either "ask a clarifying question" or "do not ask for
            # confirmation", so with ask-first ON the block both told the model to
            # answer and told it to stop and ask — and the later instruction won. The
            # documents rule now comes first and the clarify rule comes last, once.
            final_prompt += (
                "\n\n[The user's uploaded documents]\n"
                + rag_context
                + "\n\n[How to use them] Answer from the documents above when the question "
                  "is about the material. When the user says 'read it', 'read my rag', 'the "
                  "material' or 'the documents', read the content above and answer from it "
                  "directly — do not search for the question's exact words."
                  + (" If the request is unclear or ambiguous, ask ONE short clarifying "
                     "question first instead of guessing."
                     if ask_first else "")
            )
        # Skills: explicit (the user pinned one) first, then the best automatic
        # match. Their bodies are injected into THIS message, so they apply even
        # when the workspace-tool loop is off - the deterministic path, not a hope
        # that the model volunteers to call use_skill.
        _explicit_skills = [s for s in (data.get('skills') or []) if isinstance(s, str)]
        _applied_skills = skills_loader.select_skills(user_message, explicit=_explicit_skills)
        _skill_prompt = skills_loader.skill_prompt_block(_applied_skills)
        if _skill_prompt:
            final_prompt = _skill_prompt + "\n\n" + final_prompt
        applied_skill_ids = [s["id"] for s in _applied_skills]
        # llama.cpp GGUF chat templates often require strictly alternating
        # user/assistant roles, so drop the separate "system" role there (the
        # system prompt is already folded into final_prompt by _build_final_prompt).
        messages = _build_messages(conv_id, system_prompt, final_prompt,
                                   include_system=(provider_name != 'llamacpp'),
                                   ctx_size=ctx_size,
                                   api_provider=(provider_name in API_PROVIDERS))
        # Same one-line prompt audit as /chat_stream, so both routes can be checked
        # for duplication/bloat identically.
        try:
            logger.info(
                "prompt: provider=%s model=%s system=%d chars, turns=%d, newest_turn=%d chars, total=%d chars",
                provider_name, model, len(system_prompt or ''), len(messages),
                len(final_prompt or ''),
                sum(len(str(m.get('content', ''))) for m in messages))
        except Exception:
            pass

        extra_kwargs = {"model": model}
        if api_key:
            extra_kwargs['api_key'] = api_key
        thinking = _workspace_setting(_current_workspace_id(), "thinking", "high")
        if thinking:
            extra_kwargs['thinking'] = thinking

        if provider_name == 'ollama':
            mem_settings = get_ollama_memory_settings()
            extra_kwargs['num_gpu'] = mem_settings['num_gpu']
            extra_kwargs['low_vram'] = mem_settings['low_vram']

        use_tools = (not images and not videos and not audio_files) and provider_name in ("deepseek", "groq", "ollama", "llamacpp", "claude", "openrouter", "gemini", "cerebras", "nvidia", "requesty", "tokenhub", "alibaba") \
            and _agent_has_tools()

        # llama.cpp is auto-started (and kept running) whenever it's the provider,
        # so the user never has to launch it manually.
        if provider_name == 'llamacpp':
            st = llamacpp_service.start(model=model, ctx_size=ctx_size)
            if st.get('error'):
                return jsonify({'error': 'llama.cpp failed to start: ' + st['error']}), 500

        start_time = time.time()
        # Extract video frames for the MODEL request only. The original video stays
        # a single playable file for storage/display (vision_images vs images/videos).
        vision_images = list(images)
        # Transcription sources for llama.cpp: explicit audio clips plus the audio
        # track of any attached video (video-to-text reads the soundtrack). Only
        # llama.cpp universal models (gemma-4 E2B/E4B/12B) declare audio input.
        transcription_sources = []
        if provider_name == 'llamacpp':
            # _with_source_path() resolves an attachment uploaded by id to a local
            # file, so a big recording is read from disk instead of base64 JSON.
            transcription_sources = [_with_source_path(a) for a in audio_files]
            if videos and _model_has_audio(provider_name, model):
                transcription_sources.extend(_with_source_path(v) for v in videos)
        reply = None
        if transcription_sources:
            try:
                # images=vision_images: a universal model reads audio AND images, so
                # pass both and it answers about the sound and the pictures together
                # (previously the audio path won and the images were dropped).
                reply = provider.generate_with_audio(messages, transcription_sources,
                                                     images=vision_images, **extra_kwargs)
            except Exception as e:
                # A silent clip, a video with no audio track, or a model without audio
                # input all land here. That must not discard the answer when there is
                # still something to look at - fall through to the frames path below.
                if not (images or videos):
                    raise
                logger.info("Audio transcription produced nothing (%s); "
                            "answering from the attached frames instead.", e)
        if reply is None and (images or videos):
            frame_images = []
            if videos:
                for v in videos:
                    frame_images.extend(video_to_text.extract_frames(
                        v.get("b64", ""), path=_attachment_path(v)))
            if frame_images:
                vision_images = images + frame_images
            if cached_vision_check(provider_name, model):
                reply = provider.generate_multimodal(messages, vision_images, videos, **extra_kwargs)
            elif vision_images:
                future = _executor.submit(describe_image_with_llava, vision_images[0]["b64"])
                description = future.result(timeout=60)
                if description:
                    inject = f"[Image description]\n{description.strip()}\n\n[User question]\n"
                else:
                    inject = "[Image description unavailable]\n\n[User question]\n"
                messages[-1]['content'] = inject + messages[-1]['content']
                reply = provider.generate(messages, **extra_kwargs)
            else:
                inject = "[Video attached but this provider/model does not support video input]\n\n[User question]\n"
                messages[-1]['content'] = inject + messages[-1]['content']
                reply = provider.generate(messages, **extra_kwargs)
        elif reply is None and use_tools:
            reply = _run_chat_with_tools(provider, messages, extra_kwargs)
        elif reply is None:
            reply = provider.generate(messages, **extra_kwargs)
        end_time = time.time()

        token_estimate = len(reply.split()) / 0.75
        duration = end_time - start_time if end_time > start_time else 1
        usage = {"tokens": int(token_estimate), "duration_sec": round(duration, 2)}

        # Record token/cost estimate for the stats panel.
        record_usage(provider_name, model, conv_id, _estimate_tokens(final_prompt), usage["tokens"])

        original_message = data.get('message', '').strip()

        store_images, store_files = _user_attachments(images, files, videos)
        if not add_message(conv_id, "user", original_message, store_images, store_files):
            return jsonify({'error': f'Failed to save user message to {conv_id}'}), 500
        reasoning = getattr(provider, "last_reasoning", "") or ""
        if not add_message(conv_id, "bot", reply, [], [],
                           meta=_bot_meta(provider_name, model, reasoning,
                                          tools=tracked_tool_calls())):
            return jsonify({'error': f'Failed to save bot message to {conv_id}'}), 500
        _record_code_blocks(reply)
        _auto_title(conv_id, original_message, reply, provider_name, model, api_key)

        return jsonify({'response': reply, 'usage': usage, 'reasoning': reasoning,
                        'applied_skills': applied_skill_ids,
                        'tool_calls': tracked_tool_calls()})

    except requests.exceptions.ConnectionError:
        return jsonify({'error': 'Cannot connect to Ollama. Make sure it is running.'}), 503
    except requests.exceptions.Timeout:
        return jsonify({'error': 'Request timed out. Try a shorter message.'}), 504
    except requests.exceptions.HTTPError as e:
        if e.response.status_code == 404:
            return jsonify({'error': f'Model "{model}" not found in Ollama. Please pull it first.'}), 404
        raise
    except Exception as e:
        logger.error("Error: %s", e)
        return jsonify({'error': str(e)}), 500

def _openai_stream_target(provider_name, api_key):
    """Return (url, headers) for an OpenAI-compatible chat.completions stream, or None."""
    if provider_name == "llamacpp":
        lp = providers.get("llamacpp")
        url = (getattr(lp, "server_url", "http://127.0.0.1:8080/v1")).rstrip("/") + "/chat/completions"
        return url, {"Content-Type": "application/json"}
    if provider_name == "deepseek":
        return "https://api.deepseek.com/v1/chat/completions", {
            "Content-Type": "application/json", "Authorization": f"Bearer {api_key}"}
    if provider_name == "groq":
        return "https://api.groq.com/openai/v1/chat/completions", {
            "Content-Type": "application/json", "Authorization": f"Bearer {api_key}"}
    if provider_name == "openrouter":
        return "https://openrouter.ai/api/v1/chat/completions", {
            "Content-Type": "application/json", "Authorization": f"Bearer {api_key}",
            "HTTP-Referer": "https://trioforge.local", "X-Title": "TrioForge"}
    if provider_name == "huggingface":
        headers = {"Content-Type": "application/json"}
        if api_key:
            headers["Authorization"] = f"Bearer {api_key}"
        return "https://router.huggingface.co/v1/chat/completions", headers
    # Free-tier OpenAI-compatible providers: reuse the provider instance's base URL.
    _compat = providers.get(provider_name)
    if isinstance(_compat, OpenAICompatProvider):
        return _compat.BASE_URL.rstrip("/") + "/chat/completions", {
            "Content-Type": "application/json", "Authorization": f"Bearer {api_key}"}
    return None


def _iter_openai_stream(url, headers, payload):
    """Yield {'reasoning': …} / {'token': …} dicts from an OpenAI-compatible SSE stream."""
    resp = requests.post(url, headers=headers, json=payload, stream=True, timeout=300)
    try:
        resp.raise_for_status()
    except requests.exceptions.HTTPError as e:
        body = ""
        try:
            body = (e.response.text or "").strip()[:600]
        except Exception:
            body = ""
        raise ProviderError("HTTP {} — {}".format(e.response.status_code, body or e)) from e
    for raw in resp.iter_lines():
        if not raw:
            continue
        line = raw.decode("utf-8", errors="replace").strip()
        if not line.startswith("data:"):
            continue
        data_str = line[5:].strip()
        if data_str == "[DONE]":
            break
        try:
            obj = std_json.loads(data_str)
        except Exception:
            continue
        delta = (obj.get("choices") or [{}])[0].get("delta") or {}
        reasoning = delta.get("reasoning_content") or delta.get("reasoning") or ""
        content = delta.get("content") or ""
        if reasoning:
            yield {"reasoning": reasoning}
        if content:
            yield {"token": content}


def _iter_claude_stream(api_key, model, messages, max_tokens=8192):
    """Yield {'reasoning': …} / {'token': …} from Anthropic's Messages streaming API."""
    headers = {
        "x-api-key": api_key,
        "anthropic-version": "2023-06-01",
        "Content-Type": "application/json",
    }
    system = ""
    claude_msgs = []
    for m in messages:
        if m.get("role") == "system":
            system = (system + "\n\n" + m.get("content", "")).strip()
        else:
            claude_msgs.append({"role": m["role"], "content": m.get("content", "")})

    payload = {
        "model": model,
        "max_tokens": max_tokens,
        "stream": True,
        "messages": claude_msgs,
    }
    if system:
        payload["system"] = system

    resp = requests.post(
        "https://api.anthropic.com/v1/messages",
        headers=headers, json=payload, stream=True, timeout=300,
    )
    resp.raise_for_status()
    for raw in resp.iter_lines():
        if not raw:
            continue
        line = raw.decode("utf-8", errors="replace").strip()
        if not line.startswith("data:"):
            continue
        data_str = line[5:].strip()
        try:
            obj = std_json.loads(data_str)
        except Exception:
            continue
        if obj.get("type") == "content_block_delta":
            delta = obj.get("delta") or {}
            if delta.get("type") == "thinking_delta":
                yield {"reasoning": delta.get("thinking", "")}
            elif delta.get("type") == "text_delta":
                yield {"token": delta.get("text", "")}
        elif obj.get("type") == "message_stop":
            break


@app.route('/chat_stream', methods=['POST'])
@rate_limited(max_per_minute=20)
def chat_stream():
    try:
        data = request.get_json(silent=True) or {}
        user_message = data.get('message', '').strip()
        # Attachments above 8 MB arrive uploaded-by-id with no base64 (the request
        # body is capped at 25 MB); images and non-audio files need their bytes back.
        images = _rehydrate_uploads(data.get('images', []))
        files = _rehydrate_uploads(data.get('files', []))
        videos = data.get('videos', [])
        conv_id = data.get('conversation_id')
        search_enabled = data.get('search', False)
        rag_enabled = data.get('rag', False)
        model = data.get('model', current_model)
        ctx_size = data.get('ctx_size')
        api_key = sanitize_api_key(data.get('api_key', None))
        persona = data.get('persona') or ''
        persona_custom = data.get('persona_custom') or ''
        ask_first = bool(data.get('ask_first', False))
        thinking = data.get('thinking') or ''

        provider_name = data.get('provider', 'ollama')
        # Only llama.cpp gets native audio input; other providers get the audio
        # described as a text attachment (not silently dropped).
        if provider_name == 'llamacpp':
            audio_files, non_audio_files = _split_audio_files(files)
        else:
            audio_files, non_audio_files = [], list(files)

        if not user_message and not images and not files and not videos:
            return jsonify({'error': 'Nothing to send'}), 400

        # Folder-based capability restriction for llama.cpp (same as /chat).
        cap_err = _check_input_capability(
            provider_name, model,
            has_image=bool(images), has_video=bool(videos), has_audio=bool(audio_files),
        )
        if cap_err:
            return jsonify({'error': cap_err}), 400

        if not conv_id:
            conv_id = create_conversation()
        else:
            conv = get_conversation(conv_id)
            if conv is None:
                return jsonify({'error': 'Conversation not found'}), 404
        # Collect this request's tool calls so they can be attached to the reply
        # and written to tool_calls.
        start_tool_tracking(conv_id)

        # Video → frames: sample the clip into images so a vision model can
        # "see" it (ffmpeg auto-detected). The frames are used ONLY for the model
        # request (vision_images) — the ORIGINAL video stays a single playable
        # file and is what gets stored/displayed, so the chat doesn't show a stack
        # of broken-out frame thumbnails.
        vision_images = list(images)
        if videos:
            frame_images = []
            for v in videos:
                frame_images.extend(video_to_text.extract_frames(
                        v.get("b64", ""), path=_attachment_path(v)))
            if frame_images:
                vision_images = images + frame_images
                videos = list(videos)  # keep original for storage (no longer frames-only)

        if is_ollama_command(user_message) and provider_name == 'ollama':
            return Response(
                handle_ollama_command_stream(conv_id, user_message, vision_images, files),
                mimetype='text/event-stream'
            )

        search_context = _run_web_search(user_message, search_enabled)
        rag_context = rag.build_context(user_message) if rag_enabled else ""

        provider = providers.get(provider_name)
        if not provider:
            return jsonify({'error': f'Unknown provider: {provider_name}'}), 400
        if api_key and hasattr(provider, '_default_key'):
            provider._default_key = api_key

        system_prompt = provider.get_system_prompt()
        # Skills are advertised here as a name + description list; their bodies
        # arrive only if the model calls use_skill, so a shelf of them is cheap.
        _skills_block = skills_loader.system_block()
        if _skills_block:
            system_prompt = system_prompt + "\n\n" + _skills_block
        _persona = personas.chat_block(persona, persona_custom) if provider_name in API_PROVIDERS else None
        if _persona:
            system_prompt = _persona + "\n\n" + system_prompt
        # Only API-key providers get the ```ask_user card format, and only so the
        # model can ask a genuine clarifying question when it truly cannot infer
        # intent — never as a default. Local models (llamacpp/ollama) skip it.
        if provider_name in API_PROVIDERS:
            system_prompt = system_prompt + "\n\n" + _ASK_USER_PROTOCOL
        if ask_first:
            system_prompt = system_prompt + "\n\n" + (
                "Clarify before assuming: if the user's request is unclear, ambiguous, "
                "or missing key details, ask ONE short clarifying question and then STOP. "
                "Do NOT guess and do NOT give the full answer/plan yet — wait for the "
                "user's reply. Only if the request is already clear should you answer "
                "directly without asking."
            )
        final_prompt = _build_final_prompt(system_prompt, user_message, non_audio_files, search_context,
                                           inline_system=(provider_name == 'llamacpp'))
        if rag_context:
            # Order matters here. The old text said "give the answer from the content"
            # and then either "ask a clarifying question" or "do not ask for
            # confirmation", so with ask-first ON the block both told the model to
            # answer and told it to stop and ask — and the later instruction won. The
            # documents rule now comes first and the clarify rule comes last, once.
            final_prompt += (
                "\n\n[The user's uploaded documents]\n"
                + rag_context
                + "\n\n[How to use them] Answer from the documents above when the question "
                  "is about the material. When the user says 'read it', 'read my rag', 'the "
                  "material' or 'the documents', read the content above and answer from it "
                  "directly — do not search for the question's exact words."
                  + (" If the request is unclear or ambiguous, ask ONE short clarifying "
                     "question first instead of guessing."
                     if ask_first else "")
            )
        _explicit_skills = [s for s in (data.get('skills') or []) if isinstance(s, str)]
        _applied_skills = skills_loader.select_skills(user_message, explicit=_explicit_skills)
        _skill_prompt = skills_loader.skill_prompt_block(_applied_skills)
        if _skill_prompt:
            final_prompt = _skill_prompt + "\n\n" + final_prompt
        applied_skill_ids = [s["id"] for s in _applied_skills]
        include_system = (provider_name != 'llamacpp')
        messages = _build_messages(conv_id, system_prompt, final_prompt, include_system=include_system,
                                   ctx_size=ctx_size,
                                   api_provider=(provider_name in API_PROVIDERS))
        # One line that makes prompt bloat visible instead of theoretical: compare
        # system/turn sizes across runs and you can see a duplicated block instantly.
        try:
            logger.info(
                "prompt: provider=%s model=%s system=%d chars, turns=%d, newest_turn=%d chars, total=%d chars",
                provider_name, model, len(system_prompt or ''), len(messages),
                len(final_prompt or ''),
                sum(len(str(m.get('content', ''))) for m in messages))
        except Exception:
            pass

        mem_settings = get_ollama_memory_settings()
        # Transcription sources (llama.cpp): explicit audio clips + the audio track
        # of any attached video (video-to-text reads the soundtrack).
        transcription_sources = []
        if provider_name == "llamacpp":
            # _with_source_path() resolves an attachment uploaded by id to a local
            # file, so a big recording is read from disk instead of base64 JSON.
            transcription_sources = [_with_source_path(a) for a in audio_files]
            if videos and _model_has_audio(provider_name, model):
                transcription_sources.extend(_with_source_path(v) for v in videos)
        use_tools = (not vision_images and not audio_files and not transcription_sources) and provider_name in ("deepseek", "groq", "ollama", "llamacpp", "claude", "openrouter", "gemini", "cerebras", "nvidia", "requesty", "tokenhub", "alibaba") \
            and _agent_has_tools()

        # llama.cpp is auto-started (and kept running) whenever it's the provider,
        # so the user never has to launch it manually. This MUST happen in the
        # streaming path too — without it the model list shows, but every send
        # fails with a connection refused.
        if provider_name == 'llamacpp':
            st = llamacpp_service.start(model=model, ctx_size=ctx_size)
            if st.get('error') and not st.get('running'):
                yield_error = f"data: {json_dumps({'error': 'llama.cpp failed to start: ' + st['error']})}\n\n"
                return Response(yield_error, mimetype='text/event-stream')

        # Workspace tools are resolved inside generate() below, so the response
        # starts streaming immediately and the client sees progress. Running the
        # loop here (as it used to) sent nothing until it finished.
        tool_final_text = None
        tool_reasoning = ""
        _tool_extra_kwargs = {}
        if use_tools:
            _tool_extra_kwargs = {"model": model or current_model}
            if api_key:
                _tool_extra_kwargs['api_key'] = api_key

        # Audio (llama.cpp universal models): full-length transcription runs
        # non-streaming (chunked into 30 s segments, then stitched), and the result
        # is streamed back as one message — same pattern as the tools path above.
        # Sources are explicit audio clips plus the audio track of attached videos.
        audio_final_text = None
        audio_reasoning = ""
        if transcription_sources:
            extra_kwargs_audio = {"model": model or current_model}
            if api_key:
                extra_kwargs_audio['api_key'] = api_key
            try:
                # images=vision_images: see the non-streaming path above - a universal
                # model gets the transcript AND the pictures, so it answers about both.
                audio_final_text = provider.generate_with_audio(
                    messages, transcription_sources,
                    images=vision_images, **extra_kwargs_audio)
                audio_reasoning = getattr(provider, "last_reasoning", "") or ""
            except Exception as e:
                # Audio/video transcription can legitimately produce nothing (silent
                # clip, video with no audio track, model without audio input). When we
                # still have frames to look at, answer from those instead of dumping
                # an error in place of the answer.
                if vision_images:
                    logger.info("Audio transcription produced nothing (%s); "
                                "answering from the attached frames instead.", e)
                    audio_final_text = None
                else:
                    audio_final_text = f"[audio error] {e}"

        # Capture the tool calls now, in the request thread: generate() may run on
        # a different one, where the thread-local collection would be empty.
        _tool_calls = tracked_tool_calls()

        def generate():
            # Tell the client which skills were applied BEFORE any token, so the
            # UI can show the chip while the answer is still streaming - the user
            # never has to wonder whether a skill took effect.
            if applied_skill_ids:
                yield f"data: {json_dumps({'applied_skills': applied_skill_ids})}\n\n"
            if _tool_calls:
                yield f"data: {json_dumps({'tool_calls': _tool_calls})}\n\n"
            # llama.cpp only: start() above SPAWNED the server, it did not wait for it.
            # A 12B GGUF then needs several seconds to load, and the direct streaming
            # path below used to fire its request straight away - so the first send
            # after a load raced the model and came back
            #     [Errno 111] Connection refused
            # which the UI classifies as "Could not reach the service". The provider's
            # non-streaming paths already wait via _check_server(); do the same here so
            # every branch of this generator is covered. The dev server is threaded, so
            # this blocking wait does not stall the rest of the UI.
            if provider_name == 'llamacpp':
                try:
                    providers['llamacpp']._check_server()
                except Exception as e:
                    yield f"data: {json_dumps({'error': str(e)})}\n\n"
                    return
            full_response = ""
            thinking_acc = ""
            if use_tools:
                # Stream the wait: the loop itself cannot emit tokens, but it can
                # report that it is alive, which is the difference between "slow"
                # and "hung" from the user's side.
                yield f"data: {json_dumps({'status': 'tools', 'elapsed': 0})}\n\n"
                _box = {}
                for _item in _tool_loop_with_heartbeat(
                        lambda: _run_chat_with_tools(provider, messages, _tool_extra_kwargs),
                        conv_id):
                    if "result" in _item:
                        _box = _item["result"]
                        break
                    yield f"data: {json_dumps(_item)}\n\n"
                _text = _box.get("text")
                if _text is None:
                    _text = "[tool error] " + (_box.get("error") or "the tool loop failed")
                _reasoning = getattr(provider, "last_reasoning", "") or ""
                _calls = _box.get("calls") or []
                if _calls:
                    yield f"data: {json_dumps({'tool_calls': _calls})}\n\n"
                if _reasoning:
                    yield f"data: {json_dumps({'reasoning': _reasoning})}\n\n"
                yield f"data: {json_dumps({'token': _text})}\n\n"
                yield f"data: {json_dumps({'done': True, 'full_response': _text, 'usage': {'tokens': _estimate_tokens(_text), 'input_tokens': _estimate_tokens(final_prompt), 'reasoning_tokens': _estimate_tokens(_reasoning), 'duration_sec': 0}, 'reasoning': _reasoning})}\n\n"
                store_images, store_files = _user_attachments(images, files, videos)
                add_message(conv_id, "user", user_message, store_images, store_files)
                add_message(conv_id, "bot", _text, [], [],
                            meta=_bot_meta(provider_name, model, _reasoning, tools=_calls))
                record_usage(provider_name, model, conv_id,
                             _estimate_tokens(user_message), _estimate_tokens(_text))
                return

            if tool_final_text is not None:
                if tool_reasoning:
                    yield f"data: {json_dumps({'reasoning': tool_reasoning})}\n\n"
                yield f"data: {json_dumps({'token': tool_final_text})}\n\n"
                yield f"data: {json_dumps({'done': True, 'full_response': tool_final_text, 'usage': {'tokens': _estimate_tokens(tool_final_text), 'input_tokens': _estimate_tokens(final_prompt), 'reasoning_tokens': _estimate_tokens(tool_reasoning), 'duration_sec': 0}, 'reasoning': tool_reasoning})}\n\n"
                store_images, store_files = _user_attachments(images, files, videos)
                add_message(conv_id, "user", user_message, store_images, store_files)
                add_message(conv_id, "bot", tool_final_text, [], [], meta=_bot_meta(provider_name, model, tool_reasoning, tools=_tool_calls))
                record_usage(provider_name, model, conv_id, _estimate_tokens(user_message), _estimate_tokens(tool_final_text))
                return

            if audio_final_text is not None:
                if audio_reasoning:
                    yield f"data: {json_dumps({'reasoning': audio_reasoning})}\n\n"
                yield f"data: {json_dumps({'token': audio_final_text})}\n\n"
                yield f"data: {json_dumps({'done': True, 'full_response': audio_final_text, 'usage': {'tokens': _estimate_tokens(audio_final_text), 'input_tokens': _estimate_tokens(final_prompt), 'reasoning_tokens': _estimate_tokens(audio_reasoning), 'duration_sec': 0}, 'reasoning': audio_reasoning})}\n\n"
                store_images, store_files = _user_attachments(images, files, videos)
                add_message(conv_id, "user", user_message, store_images, store_files)
                add_message(conv_id, "bot", audio_final_text, [], [], meta=_bot_meta(provider_name, model, audio_reasoning, tools=_tool_calls))
                record_usage(provider_name, model, conv_id, _estimate_tokens(user_message), _estimate_tokens(audio_final_text))
                return

            # ── Ollama: native NDJSON streaming with live `thinking` ──
            if provider_name == "ollama":
                payload = {
                    "model": model or current_model,
                    "messages": messages,
                    "stream": True,
                    "options": {
                        "temperature": 0.7, "num_predict": 16384, "num_ctx": 16384,
                        "num_gpu": mem_settings['num_gpu'],
                    }
                }
                if vision_images:
                    b64_list = [i["b64"].split(",", 1)[1] if "," in i["b64"] else i["b64"] for i in vision_images]
                    payload["messages"][-1] = {"role": "user", "content": messages[-1]["content"], "images": b64_list}
                try:
                    r = requests.post(f"{OLLAMA_BASE_URL}/api/chat", json=payload, stream=True, timeout=300)
                    r.raise_for_status()
                    for line in r.iter_lines():
                        if not line:
                            continue
                        chunk = json_loads(line)
                        msg = chunk.get("message") or {}
                        if msg.get("thinking"):
                            thinking_acc += msg["thinking"]
                            yield f"data: {json_dumps({'reasoning': msg['thinking']})}\n\n"
                        if msg.get("content"):
                            full_response += msg["content"]
                            yield f"data: {json_dumps({'token': msg['content']})}\n\n"
                        if chunk.get("done", False):
                            usage = {}
                            if "eval_count" in chunk and "eval_duration" in chunk:
                                usage = {"tokens": chunk.get("eval_count", 0),
                                         "duration_sec": chunk.get("eval_duration", 0) / 1e9}
                            yield f"data: {json_dumps({'done': True, 'full_response': full_response, 'usage': usage, 'reasoning': thinking_acc})}\n\n"
                            break
                except Exception as e:
                    yield f"data: {json_dumps({'error': str(e)})}\n\n"

            # ── Claude (Anthropic): live thinking + text deltas ──
            elif provider_name == "claude":
                try:
                    got_content = False
                    for ev in _iter_claude_stream(api_key, model, messages):
                        if "reasoning" in ev:
                            thinking_acc += ev["reasoning"]
                            yield f"data: {json_dumps({'reasoning': ev['reasoning']})}\n\n"
                        if "token" in ev:
                            got_content = True
                            full_response += ev["token"]
                            yield f"data: {json_dumps({'token': ev['token']})}\n\n"
                    if not got_content and thinking_acc and not full_response:
                        full_response = thinking_acc
                        yield f"data: {json_dumps({'token': full_response})}\n\n"
                    yield f"data: {json_dumps({'done': True, 'full_response': full_response, 'usage': {'tokens': _estimate_tokens(full_response), 'input_tokens': _estimate_tokens(final_prompt), 'reasoning_tokens': _estimate_tokens(thinking_acc), 'duration_sec': 0}, 'reasoning': thinking_acc})}\n\n"
                except Exception as e:
                    yield f"data: {json_dumps({'error': str(e)})}\n\n"

            # ── OpenAI-compatible providers: live reasoning_content deltas ──
            else:
                target = _openai_stream_target(provider_name, api_key)
                if target is None:
                    yield f"data: {json_dumps({'error': 'Streaming not supported for ' + provider_name})}\n\n"
                else:
                    url, headers = target
                    # llama.cpp registers the model by its FULL path, not the bare
                    # filename the dropdown sends. Resolve it the same way the
                    # non-streaming path does, or llama-server returns 500.
                    stream_model = model
                    if provider_name == "llamacpp":
                        try:
                            stream_model = providers["llamacpp"]._resolve_model_path(model)
                        except Exception:
                            stream_model = model
                    elif provider_name == "deepseek":
                        # Catalogue ids the API does not serve (e.g. the vision
                        # experiment) map to the id it does, or the stream 404s.
                        from providers.llm_providers import deepseek_wire_model
                        stream_model = deepseek_wire_model(stream_model)
                    payload = {"model": stream_model, "messages": messages, "stream": True, "temperature": 0.7}
                    # DeepSeek reasoning effort (off/low/high/max -> reasoning_effort).
                    # Only sent when the UI chose an effort, so the workspace default
                    # (via the non-streaming path) and the model's own default are
                    # left untouched otherwise.
                    if provider_name == "deepseek" and thinking:
                        effort = deepseek_reasoning_effort(thinking)
                        if effort:
                            payload["reasoning_effort"] = effort
                    # Give the model room to finish: a reasoning-heavy model (e.g.
                    # VideoGuard / Qwen3.5) spends a lot of its budget on
                    # reasoning_content, and if max_tokens is too small it runs out
                    # before producing any content → an "(empty response)" to the user.
                    try:
                        prov = providers.get(provider_name)
                        max_out = getattr(prov, "DEFAULT_MAX_TOKENS", 4096)
                    except Exception:
                        max_out = 4096
                    # A quantized/uncensored finetune can stop mid-word by emitting
                    # its end-of-text token early; honor the same ignore_eos switch
                    # the non-streaming path uses so streaming replies finish too.
                    # Also apply TRIOFORGE_MAX_TOKENS here, otherwise ignore_eos
                    # would drive every reply to the full 4096-token budget.
                    if provider_name == "llamacpp":
                        from providers.llm_providers import _ignore_eos, _local_output_cap
                        max_out = _local_output_cap(max_out)
                        if _ignore_eos():
                            payload["ignore_eos"] = True
                    payload["max_tokens"] = int(max_out)
                    # Vision: when images (or extracted video frames) are attached,
                    # rebuild the last user message as an OpenAI multimodal content
                    # array so the model actually "sees" them. Without this a video
                    # question reaches the model as text-only and it returns empty.
                    if vision_images:
                        payload["messages"] = _build_vision_messages(messages, vision_images)
                    try:
                        got_content = False
                        # Timing for the provider leg only. "The app feels slow"
                        # is unanswerable without it: this splits the wait into
                        # our own work (before the request) and the provider's
                        # time-to-first-token, which is the number that actually
                        # matters when the bubble sits at "waiting…".
                        _t_req = time.time()
                        _t_first = None
                        _n_events = 0
                        for ev in _iter_openai_stream(url, headers, payload):
                            if _t_first is None:
                                _t_first = time.time()
                                logger.info(
                                    "chat_stream first event: provider=%s model=%s "
                                    "wait=%.2fs (provider time-to-first-token)",
                                    provider_name, stream_model, _t_first - _t_req)
                            _n_events += 1
                            if "reasoning" in ev:
                                thinking_acc += ev["reasoning"]
                                yield f"data: {json_dumps({'reasoning': ev['reasoning']})}\n\n"
                            if "token" in ev:
                                got_content = True
                                full_response += ev["token"]
                                yield f"data: {json_dumps({'token': ev['token']})}\n\n"
                        logger.info(
                            "chat_stream done: provider=%s model=%s events=%d "
                            "chars=%d stream=%.2fs",
                            provider_name, stream_model, _n_events, len(full_response),
                            time.time() - (_t_first or _t_req))
                        # Some reasoning models (e.g. VideoGuard) put the whole answer
                        # in reasoning_content and leave content empty. If we got no
                        # content tokens, surface the reasoning as the answer so the
                        # chat isn't blank.
                        if not got_content and thinking_acc and not full_response:
                            full_response = thinking_acc
                            yield f"data: {json_dumps({'token': full_response})}\n\n"
                        yield f"data: {json_dumps({'done': True, 'full_response': full_response, 'usage': {'tokens': _estimate_tokens(full_response), 'input_tokens': _estimate_tokens(final_prompt), 'reasoning_tokens': _estimate_tokens(thinking_acc), 'duration_sec': 0}, 'reasoning': thinking_acc})}\n\n"
                    except Exception as e:
                        detail = str(e)
                        if provider_name == "llamacpp":
                            detail += " — see logs/llamacpp.log for the server's full output."
                        yield f"data: {json_dumps({'error': detail})}\n\n"

            # If the model produced no content (e.g. it put everything in its
            # reasoning chain), fall back to the reasoning so the user gets an
            # answer instead of a bare "(empty response)".
            if not full_response and thinking_acc:
                full_response = thinking_acc
            store_images, store_files = _user_attachments(images, files, videos)
            add_message(conv_id, "user", user_message, store_images, store_files)
            add_message(conv_id, "bot", full_response or "(empty response)", [], [],
                        meta=_bot_meta(provider_name, model, thinking_acc, tools=_tool_calls))
            _record_code_blocks(full_response)
            record_usage(provider_name, model, conv_id, _estimate_tokens(user_message), _estimate_tokens(full_response))
            _auto_title(conv_id, user_message, full_response, provider_name, model, api_key)

        return Response(generate(), mimetype='text/event-stream')

    except requests.exceptions.ConnectionError:
        return jsonify({'error': 'Cannot connect to Ollama. Make sure it is running.'}), 503
    except requests.exceptions.Timeout:
        return jsonify({'error': 'Request timed out. Try a shorter message.'}), 504
    except requests.exceptions.HTTPError as e:
        if e.response.status_code == 404:
            return jsonify({'error': f'Model "{model}" not found. Please check the model name.'}), 404
        raise
    except Exception as e:
        logger.error("chat_stream error: %s", e)
        return jsonify({'error': str(e)}), 500

# ─── UNCENSORED VISION MODELS ──────────────────
UNCENSORED_VISION_MODELS = [
    "mikemikeok/Qwythos-9B-Uncensored",
    "baytout3/ultragemma4-12b-heretic-uncensored",
    "maxwellb/gemma4-12b-it-oym",
    "tinyrick/gemma-4-31B-it-uncensored-heretic-vision-llmfan46",
    "tinyrick/Qwen3.6-35B-A3B-uncensored-heretic-vision-llmfan46",
    "dzgg/Qwen3.5-Uncensored-HauhauCS-Aggressive",
    "krishairnd/Gemma-4-Uncensored",
    "trinhnv1205/Qwen3.5-9B-Uncensored-ctx64k",
    "dzgg/Gemma-4-Uncensored-HauhauCS-Aggressive",
    "frob/davidau-qwen3.6-uncensored",
    "tinyrick/Gemma-4-Harmonia-31B-uncensored-heretic-vision-llmfan46",
    "fredrezones55/Qwen3.6-35B-A3B-Uncensored-HauhauCS-Aggressive",
    "fredrezones55/Qwen3.6-27B-Uncensored-HauhauCS-Balanced",
    "fredrezones55/Gemma-4-Uncensored-HauhauCS-Aggressive",
    "fredrezones55/Qwen3.5-Uncensored-HauhauCS-Aggressive",
    "vaultbox/qwen3.5-uncensored",
    "baytout3/qwen3.5-uncensored",
    "joe-speedboat/Qwen3.6-35B-A3B-Uncensored-HauhauCS-Aggressive",
    "joe-speedboat/Gemma-4-Uncensored-HauhauCS-Aggressive",
    "Agen/gemma-4-26B-A4B-it-uncensored-heretic",
    "nexusriot/Gemma-4-Uncensored-HauhauCS-Aggressive",
    "baytout3/Qwen3.6-27B-Uncensored-HauhauCS-Balanced",
    "nexusriot/Qwen3.5-Uncensored-HauhauCS-Aggressive",
    "baytout3/gemma-4-26B-A4B-it-uncensored-heretic",
    "baytout3/Qwen3.5-Uncensored-HauhauCS-Aggressive",
    "baytout3/Gemma-4-Uncensored-HauhauCS-Aggressive",
    "studiobrn/uncensoredmodAI",
    "ramitmitra/qwen3.5-uncensored-9b-baburao",
    "kaelri/qwen3.5-mt",
    "GX-Telecom/Qwen3.6-35B-APEX-Uncensored",
    "aeline/Omega",
    "mdq100/Gemma3-Instruct-Abliterated",
    "redule26/huihui_ai_qwen2.5-vl-7b-abliterated",
    "valkyriesys/eudaimonia-dryad3-vision",
    "jayeshpandit2480/gemma3-UNCENSORED",
    "austinlaw076/gemma-4-31B-it-Mystery-Fine-Tune-HERETIC-UNCENSORED-Thinking-Instruct-GGUF-Q6_K",
    "rafw007/Qwen3.6-35B-A3B-mlx-claude-coder-abliterated",
    "aratan/Qwen3.6-abliterated",
    "HammerAI/qwen3.5-abliterated",
    "bozstvimluvil0a/qwen3.5-abliterated",
    "aratan/qwen3.5-9b-abliterated-flash",
    "levy52/Qwen3.6-abliterated",
    "maxwellb/gemma4-12b-it-dn",
    "huihui_ai/gemma-4-abliterated",
    "huihui_ai/qwen3.5-abliterated",
    "huihui_ai/Qwen3.6-abliterated",
    "dzgg/gemma-4-abliterated",
    "dzgg/qwen3.5-abliterated",
    "alexanderschneider/gemma-4-abliterated",
    "lukey03/qwen3.5-9b-abliterated-vision",
    "charaf/Huihui-Qwen3.6-35B-A3B-abliterated-mlx",
    "Jarcgon/qwen3.6-abliterated-27b",
    "charaf/Huihui-Qwen3.6-27B-abliterated-mlx-nvfp4",
    "kiwi_kiwi/qwen3.5-abliterated",
    "nexusriot/gemma-4-abliterated",
    "aratan/qwen3.5-a3b-abliterated",
    "kaelri/qwen3.5-abliterated-nonthinking",
    "kiwi_kiwi/qwen3.5-abliterated-vision",
    "nexusriot/qwen3.5-abliterated",
    "kiwi_kiwi/gemma-4-abliterated-8b",
    "Jarcgon/gemma-4-abliterated",
    "oroboroslabs/qwen3.5-abliterated-47-4",
    "kiwi_kiwi/Qwen3.6-abliterated",
    "kiwi_kiwi/gemma-4-abliterated-q4",
    "vishalraj/gemma3-27b-abliterated",
    "nexusriot/gemma3-abliterated",
    "oroboroslabs/qwen3.5-abliterated-27-4",
    "huihui_ai/qwen3-vl-abliterated",
    "huihui_ai/qwen2.5-vl-abliterated",
    "hrbrmstr/qwen3.5-abliterated",
    "huihui_ai/fara-abliterated",
    "seamon67/Gemma3-Abliterated",
    "seamon67/Qwen2.5VL-Abliterated",
    "huihui_ai/gemma3-abliterated",
    "Drews54/llama3.2-vision-abliterated",
    "pidrilkin/gemma3_27b_abliterated",
    "huihui_ai/granite3.2-vision-abliterated",
    "Ryan512FL/llama3-GHAI-abliterated",
    "rjmalagon/gemma-3-abliterated",
    "rosemarla/devstral-abliterated-vision",
]

if "ollama" in VISION_MODELS:
    current = VISION_MODELS["ollama"]
    if not isinstance(current, list):
        current = list(current)
    current_set = set(current)
    for m in UNCENSORED_VISION_MODELS:
        if m not in current_set:
            current.append(m)
            current_set.add(m)
    VISION_MODELS["ollama"] = current
else:
    VISION_MODELS["ollama"] = list(UNCENSORED_VISION_MODELS)

# ── Backup / restore API (auto-archived deleted data) ──
@app.route('/api/backup/conversations', methods=['GET'])
def backup_list_conversations():
    return jsonify(backup_store.list_conversations())


@app.route('/api/backup/conversations/<cid>/restore', methods=['POST'])
def backup_restore_conversation(cid):
    global _conversations_dirty
    data = backup_store.get_conversation(cid)
    if not data:
        return jsonify({'error': 'Not found in backup'}), 404
    meta, messages = data
    _ensure_cache()
    already = cid in _conversations_cache
    with _cache_lock:
        if not already:
            orders = [c.get('order', 0) for c in _conversations_cache.values()]
            max_order = max(orders) if orders else 0
            _conversations_cache[cid] = {
                "id": cid,
                "title": meta.get("title") or "Recovered Chat",
                "created": meta.get("created") or datetime.now().isoformat(),
                "order": max_order + 1,
                "last_activity": meta.get("last_activity") or datetime.now().isoformat(),
            }
            _conversations_dirty = True
    if not already:
        with _sqlite_lock:
            for m in messages:
                _sqlite_conn.execute(
                    "INSERT INTO messages (conversation_id, role, content, attachments, created_at) VALUES (?, ?, ?, ?, ?)",
                    (cid, m.get("role"), m.get("content"), m.get("attachments"), m.get("created_at")),
                )
            _sqlite_conn.commit()
    save_conversations_async(_conversations_cache)
    backup_store.purge_conversation(cid)
    return jsonify({'ok': True, 'id': cid})


@app.route('/api/backup/conversations/<cid>', methods=['DELETE'])
def backup_purge_conversation(cid):
    backup_store.purge_conversation(cid)
    return jsonify({'ok': True})


@app.route('/api/backup/notes', methods=['GET'])
def backup_list_notes():
    return jsonify(backup_store.list_notes())


@app.route('/api/backup/notes/<note_id>/restore', methods=['POST'])
def backup_restore_note(note_id):
    note = backup_store.get_note(note_id)
    if not note:
        return jsonify({'error': 'Not found in backup'}), 404
    upsert_note(note_id, {
        "title": note.get("title", "Untitled"),
        "content": note.get("content", ""),
        "created": note.get("created"),
        "order": note.get("order", note.get("order_idx", 0)),   # archive uses order_idx
        "pinned": note.get("pinned", False),
        "color": note.get("color", "default"),
        "tags": note.get("tags", []),
        "embedding": note.get("embedding"),
    }, created=note.get("created"))
    backup_store.purge_note(note_id)
    return jsonify({'ok': True, 'id': note_id})


@app.route('/api/backup/notes/<note_id>', methods=['DELETE'])
def backup_purge_note(note_id):
    backup_store.purge_note(note_id)
    return jsonify({'ok': True})


@app.route('/api/backup/pins', methods=['GET'])
def backup_list_pins():
    return jsonify(backup_store.list_pins())


@app.route('/api/backup/pins/<pin_id>/restore', methods=['POST'])
def backup_restore_pin(pin_id):
    pin, links = backup_store.get_pin(pin_id)
    if pin is None:
        return jsonify({'error': 'Not found in backup'}), 404
    upsert_pin(pin_id, {
        "title": pin.get("title", "Untitled"),
        "content": pin.get("content", ""),
        "x": pin.get("x", 0),
        "y": pin.get("y", 0),
        "width": pin.get("width", 220),
        "height": pin.get("height", 200),
        "color": pin.get("color", "yellow"),
        "rotation": pin.get("rotation", 0),
        "tags": pin.get("tags", []),
        "type": pin.get("type", "note"),
        "filename": pin.get("filename"),
        "image_url": pin.get("image_url"),
        "embedding": pin.get("embedding"),
    }, now=pin.get("created"))
    for l in links:
        a, b = l.get("from"), l.get("to")
        if a and b:
            add_link(a, b, l.get("color", "black"))
    backup_store.purge_pin(pin_id)
    return jsonify({'ok': True, 'id': pin_id})


@app.route('/api/backup/pins/<pin_id>', methods=['DELETE'])
def backup_purge_pin(pin_id):
    backup_store.purge_pin(pin_id)
    return jsonify({'ok': True})


setup_viewer(app, get_conversation, get_messages)


def _auto_open_browser(url: str) -> None:
    """Open the app in the default browser shortly after startup (unless disabled).

    This makes the launcher a true "press the app and it opens itself" experience —
    no need to manually open a browser tab. Set TRIOFORGE_NO_BROWSER=1 to disable,
    which is what `TrioForge-Web.bat --window` does: there TrioForge opens in its own
    window, so a browser tab as well would be one window too many.
    """
    if os.environ.get("TRIOFORGE_NO_BROWSER") == "1":
        logger.info("Not opening a browser (TRIOFORGE_NO_BROWSER is set).")
        return

    def _open():
        import time
        import webbrowser
        time.sleep(2.0)
        try:
            open_in_browser(url)
            logger.info("Opened your browser at %s", url)
        except Exception as exc:
            logger.warning("Could not open a browser: %s", exc)

    threading.Thread(target=_open, daemon=True).start()


APP_ID = "TrioForge.Desktop"


def _register_app_identity() -> None:
    """Tell Windows this process is TrioForge (name + icon, not "Python").

    The launcher runs the server from TrioForge.exe, whose version resource already
    says TrioForge. This adds the explicit AppUserModelID on top: it is the identity
    Windows uses for the taskbar and for grouping in Task Manager, and registering a
    DisplayName with it means no view of this process falls back to "Python".
    """
    try:
        import winreg
        ico = root_path("static", "logo", "triorforge.ico")
        with winreg.CreateKey(winreg.HKEY_CURRENT_USER,
                              r"Software\Classes\AppUserModelId\%s" % APP_ID) as key:
            winreg.SetValueEx(key, "DisplayName", 0, winreg.REG_SZ, "TrioForge")
            if os.path.isfile(ico):
                winreg.SetValueEx(key, "IconUri", 0, winreg.REG_SZ, ico)
    except Exception:
        pass
    try:
        import ctypes
        ctypes.windll.shell32.SetCurrentProcessExplicitAppUserModelID(APP_ID)
    except Exception:
        pass


# ── Port selection ───────────────────────────────────────────────────────────
# If the preferred port is held by ANOTHER app, move to the next free one instead
# of wrongly reporting "TrioForge is already running" and exiting. Cross-platform:
# this is what bit users behind Docker relays / other local servers on any OS.
if __name__ == '__main__':
    # Port is configurable via TRIOFORGE_PORT (default 5003).
    # If that port is held by ANOTHER app (a stale Docker/wslrelay relay, some
    # other local server, …) we move to the next free port instead of wrongly
    # saying "already running". Only a real TrioForge on the port triggers the
    # "already running" path.
    PORT_PREF = int(os.environ.get('TRIOFORGE_PORT', '5003') or 5003)
    PORT, port_reason = choose_port(PORT_PREF)
    if port_reason == 'moved':
        logger.warning("Port %d is in use by another app — using %d instead.", PORT_PREF, PORT)
        print("[TrioForge] Port %d is busy (another app) — using %d instead." % (PORT_PREF, PORT))
    elif port_reason == 'busy':
        logger.error("Ports %d-%d are all in use.", PORT_PREF, PORT_PREF + 20)
        print("[TrioForge] Ports %d-%d are all busy. Set TRIOFORGE_PORT=<free port> and re-run."
              % (PORT_PREF, PORT_PREF + 20))
        sys.exit(1)

    # ── Decide HTTP vs HTTPS ────────────────────────────────────────────────
    # localhost is a "secure context", so plain HTTP has no scary browser warning
    # and mic/clipboard/crypto still work. HTTPS is only used when the mkcert local
    # CA is trusted (so browsers DON'T show a "not secure" page) or when
    # TRIOFORGE_SSL=1 is explicitly set. Default to HTTP to avoid the
    # "Your connection is not private" scare on a fresh Linux/macOS machine.
    ssl_env = os.environ.get('TRIOFORGE_SSL', '').strip().lower()
    if ssl_env in ('1', 'true', 'on'):
        want_https = True
    elif ssl_env in ('0', 'false', 'off'):
        want_https = False
    else:
        # Linux/macOS default to plain HTTP (no scary cert warning — those
        # platforms have flaky mkcert-CA trust, especially Firefox's own store).
        # Windows keeps HTTPS by default (the CA is usually trust-installed with
        # admin there). Override anytime with TRIOFORGE_SSL=0/1.
        want_https = (platform.system() == 'Windows')

    cert_file = root_path('cert_store', 'localhost+1.pem')
    key_file  = root_path('cert_store', 'localhost+1-key.pem')

    if want_https:
        # Ensure certs exist; if generation fails, fall back to HTTP gracefully.
        if not (os.path.exists(cert_file) and os.path.exists(key_file)):
            ensure_certificates()
        if os.path.exists(cert_file) and os.path.exists(key_file):
            ssl_context = (cert_file, key_file)
            scheme = 'https'
            logger.info("Running with HTTPS (SSL enabled)")
        else:
            ssl_context = None
            scheme = 'http'
            logger.warning("HTTPS requested but certs unavailable — falling back to HTTP.")
    else:
        ssl_context = None
        scheme = 'http'
        logger.info("Running with HTTP — localhost is a secure context, no cert warning.")

    url = "%s://localhost:%d" % (scheme, PORT)

    # Already-running guard: exit only when it really IS TrioForge on the port
    # (confirmed via /api/ping in choose_port), so we never spawn a duplicate
    # process fighting over the database — and never refuse to start just because
    # some unrelated app happens to own the port.
    if port_reason == 'running':
        print("TrioForge is already running at %s — opening it." % url)
        try:
            if os.environ.get('TRIOFORGE_NO_BROWSER', '').strip() in ('1', 'true', 'on'):
                print("[TrioForge] (not opening a browser: TRIOFORGE_NO_BROWSER is set)")
            else:
                import webbrowser
                open_in_browser(url)  # synchronous: opens before we exit
        except Exception:
            pass
        sys.exit(0)

    try:
        from version import __version__ as _trio_version
    except Exception:
        _trio_version = "?"
    logger.info("TrioForge v%s", _trio_version)
    logger.info("AI CHAT Interfacing Loading... - Multi-Conversation")
    logger.info("Default model : %s", DEFAULT_MODEL)
    logger.info("Current model : %s", current_model)
    logger.info("Storage       : %s (metadata only), SQLite for messages", CONVERSATIONS_FILE)

    logger.info("Open your browser at: %s", url)
    _auto_open_browser(url)

    # Give this process TrioForge's own identity. Task Manager / the taskbar name a
    # process from its executable, and the server used to run as pythonw.exe; the
    # launcher's TrioForge.exe carries the right version resource, and this adds the
    # explicit app identity on top so nothing resolves to "Python".
    _register_app_identity()

    # ── Which interface to listen on ─────────────────────────────────────────
    # Default is localhost only, exactly like Ollama's default. Listening on
    # 0.0.0.0 on every launch is what made Windows Defender Firewall ask "allow
    # this app to communicate on public networks?" every single time - and it also
    # put the whole workspace on the local network without asking.
    # Reachable-by-others is opt-in: TRIOFORGE_HOST=0.0.0.0, or host mode
    # (TRIOFORGE_PASSWORD set), which also puts a password in front of it.
    HOST = os.environ.get('TRIOFORGE_HOST', '').strip()
    if not HOST:
        HOST = '0.0.0.0' if os.environ.get('TRIOFORGE_PASSWORD', '').strip() else '127.0.0.1'
    logger.info("Listening on %s:%d", HOST, PORT)

    # System tray icon: TrioForge appears in the hidden-icons popup like Steam or
    # NVIDIA, with Open / Quit on right-click. Best-effort: without a tray the app
    # still runs normally.
    try:
        from tools.tray import start_tray
        if start_tray(url):
            logger.info("System tray icon enabled (right-click → Quit stops TrioForge).")
    except Exception:
        logger.debug("System tray icon not started", exc_info=True)

    # For production, use gunicorn or waitress instead of app.run.
    # Example: gunicorn -w 4 -b 0.0.0.0:%d app:app  (PORT)
    app.run(host=HOST, port=PORT, debug=False, use_reloader=False, ssl_context=ssl_context, threaded=True)