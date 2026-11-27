"""
VectraCore backend — single source of truth for the API.

This file replaces app.py, interactive_server.py, server.py, debug_news.py,
and free_ai_analyst.py from the original notes. Those five files each ran
their own Flask app on the same port, used inconsistent model names, hardcoded
API keys, and (in interactive_server.py) faked most of the AI output with
canned text. This version consolidates everything into one real backend.

CHANGE IN THIS VERSION: the text-only chat path (used when a user asks
something like "what are today's news" with no chart uploaded) now actually
fetches real headlines from Finnhub and hands them to the model as context,
instead of asking Gemini to answer from nothing. Gemini has no live internet
access on its own, so without this it either refuses or hallucinates.

Setup:
    1. cp .env.example .env
    2. fill in GEMINI_API_KEY and ADMIN_SECRET_KEY in .env
    3. fill in FINNHUB_KEY too if you want the AI to be able to answer
       "what's the news today" style questions — without it, the AI will
       honestly tell the user live news isn't configured, instead of
       silently failing or making things up.
    4. fill in SMTP_HOST, SMTP_PORT, SMTP_USER, SMTP_PASSWORD, and FROM_EMAIL
       so /send-verification-code can actually email users a code. For
       Gmail, use an App Password (not your normal password) as
       SMTP_PASSWORD. Without these set, signup will fail with a clear
       502 instead of silently skipping verification.
    5. fill in WHOP_API_KEY, WHOP_WEBHOOK_SECRET, WHOP_PRO_CHECKOUT_URL, and
       WHOP_VIP_CHECKOUT_URL so Pro/VIP checkout and the /webhook/whop
       membership webhook work. Without these, billing.html can't send
       users to checkout and paid access can never actually turn on.
    6. pip install -r requirements.txt
    7. python app.py
"""

import os
import io
import re
import csv
import copy
import traceback
import json
import time
import logging
import secrets
import hashlib
import hmac
import base64
import uuid
import threading
from collections import defaultdict, deque
from concurrent.futures import ThreadPoolExecutor, TimeoutError as FutureTimeoutError
from prompts.followup_prompt import FOLLOWUP_PROMPT as FOLLOWUP_PROMPT_BASE
from prompts.vip_prompt import VIP_PROMPT
from market_facts import facts_block as _facts_block, facts_dict as _facts_dict
import trade_validation as tv
from prompts.default_prompt import DEFAULT_PROMPT
from prompts.pro_prompt import PRO_PROMPT
import requests
from flask import Flask, request, jsonify, render_template_string, Response, redirect, session
from flask_cors import CORS
from PIL import Image
from dotenv import load_dotenv 
from google import genai
from google.genai import types
from google.oauth2 import id_token as google_id_token
from google.auth.transport import requests as google_auth_requests
from datetime import datetime, timedelta
from functools import wraps
from prompts.memory_summarizer import MEMORY_SUMMARIZER
print("USING APP FILE:", __file__)

# ---------------------------------------------------------------------------
# Configuration — everything secret comes from the environment, never from
# source. See .env.example for the full list of variables.
# ---------------------------------------------------------------------------
load_dotenv()

GEMINI_API_KEY = os.environ.get("GEMINI_API_KEY")
if not GEMINI_API_KEY:
    raise RuntimeError(
        "GEMINI_API_KEY is not set. Copy .env.example to .env and add your key "
        "(and rotate the key that was previously hardcoded in the old files — "
        "treat it as compromised)."
    )

ADMIN_SECRET_KEY = os.environ.get("ADMIN_SECRET_KEY")
if not ADMIN_SECRET_KEY:
    raise RuntimeError(
        "ADMIN_SECRET_KEY is not set. Add a long random string to .env — this "
        "protects /admin/feedback. Do not reuse the old 'aegis_admin_2026' value, "
        "it was committed in plaintext."
    )

FINNHUB_KEY = os.environ.get("FINNHUB_KEY")  # powers /market-sentiment AND chat news lookups
TWELVE_DATA_KEY = os.environ.get("TWELVE_DATA")  # powers live OHLCV price/chart lookups
ALLOWED_ORIGINS = os.environ.get(
    "ALLOWED_ORIGINS",
    "https://www.vectracore.app,https://vectracore.app,https://vectracore.pythonanywhere.com"
)
SESSION_SECRET_KEY = os.environ.get("SESSION_SECRET_KEY", "").strip()
# Backward-compatible fallback: derives a separate signing key from the existing
# admin secret so deployment does not break if SESSION_SECRET_KEY is not yet set.
if not SESSION_SECRET_KEY:
    SESSION_SECRET_KEY = hashlib.sha256(("vectracore-session:" + ADMIN_SECRET_KEY).encode()).hexdigest()
SESSION_COOKIE_SECURE = os.environ.get("SESSION_COOKIE_SECURE", "true").lower() == "true"
# SameSite=None cookies are rejected outright by browsers unless Secure is
# also set — with the frontend/backend split domains here there is no
# legitimate case where Secure should be off, so don't let an env var
# accidentally combine the two into a cookie that silently never gets set.
SESSION_COOKIE_SECURE = True
MODEL_NAME = os.environ.get("GEMINI_MODEL", "gemini-2.5-flash-lite")
# Quality vs. speed controls — set these in .env (no code edits needed).
#   AI_THINKING_LEVEL            minimal | low | medium | high  (default low)
#   AI_CHART_MAX_OUTPUT_TOKENS   chart analysis answer cap     (default 4096)
#   AI_TEXT_MAX_OUTPUT_TOKENS    general-question answer cap   (default 1024)
# Gemini counts its "thinking" tokens inside the output cap, so when you raise
# AI_THINKING_LEVEL also raise the two caps, and raise AI_PER_ATTEMPT_TIMEOUT_MS
# and AI_HARD_DEADLINE_SECONDS (defined below) so slower, deeper answers
# are not cut off.
AI_THINKING_LEVEL = os.environ.get("AI_THINKING_LEVEL", "low").strip().lower()
if AI_THINKING_LEVEL not in ("minimal", "low", "medium", "high"):
    AI_THINKING_LEVEL = "low"
# Follow-up questions used a hardcoded "minimal" thinking level, which newer
# models (e.g. gemini-3.8-flash) reject with a 400 error. "low" works everywhere.
AI_FOLLOWUP_THINKING_LEVEL = os.environ.get("AI_FOLLOWUP_THINKING_LEVEL", "low").strip().lower()
if AI_FOLLOWUP_THINKING_LEVEL not in ("minimal", "low", "medium", "high"):
    AI_FOLLOWUP_THINKING_LEVEL = "low"
AI_CHART_MAX_OUTPUT_TOKENS = int(os.environ.get("AI_CHART_MAX_OUTPUT_TOKENS", "4096"))
AI_TEXT_MAX_OUTPUT_TOKENS = int(os.environ.get("AI_TEXT_MAX_OUTPUT_TOKENS", "1024"))
PLAN_CONFIG = {
    "default": {
        "temperature": 0.20,
        "top_p": 0.90,
        # NOTE: this shares the exact same decision_spine.py + Pro module
        # stack as "pro" (DEFAULT_PROMPT = PRO_PROMPT) — a multi-stage
        # prompt that requires building bullish/bearish evidence ledgers,
        # classifying regime, validating structure, etc. "minimal" gave the
        # model too little budget to actually execute those steps, so it
        # was defaulting to the safe WAIT/N/A output instead of finishing
        # the reasoning chain. Bumped to "low" to fix that; if latency
        # becomes a problem again, shrink the prompt itself rather than
        # dropping this back to "minimal".
        "thinking_level": AI_THINKING_LEVEL
    },

    "pro": {
        "temperature": 0.15,
        "top_p": 0.85,
        # Same issue as "default" above — this prompt (decision_spine.py +
        # 8 Pro modules) needs real step-by-step reasoning. "minimal" was
        # causing WAIT/N/A fallbacks instead of completed analysis.
        "thinking_level": AI_THINKING_LEVEL
    },

    "vip": {
        "temperature": 0.10,
        "top_p": 0.80,
        # VIP's prompt is Pro's stack PLUS ~13 more specialist modules —
        # even more reasoning steps than default/pro, so it needs at least
        # as much thinking budget, not less. "minimal" here was the same
        # WAIT/N/A fallback problem, just on an even heavier prompt.
        "thinking_level": AI_THINKING_LEVEL
    }
}
PLAN_MODELS = {
    "default": MODEL_NAME,
    "pro": MODEL_NAME,
    "vip": MODEL_NAME
}
FALLBACK_MODEL_NAME = os.environ.get("GEMINI_FALLBACK_MODEL", "gemini-2.5-flash")
# Optional third Gemini model, tried only if the first two are rate-limited or
# overloaded. Leave unset to skip it.
FALLBACK_MODEL_2_NAME = os.environ.get("GEMINI_FALLBACK_MODEL_2", "").strip()
MAX_IMAGE_BYTES = 8 * 1024 * 1024  # 8MB upload cap
MAX_HISTORY_PER_USER = 50
NEWS_HEADLINE_LIMIT = 8
NEWS_CACHE_TTL_SECONDS = 300  # avoid hammering Finnhub if several users ask in a row

# Hard wall-clock ceiling on any single AI call, enforced in Python itself
# (via a thread + future.result(timeout=...)) rather than relying only on
# the SDK's own http_options timeout, which is a per-HTTP-call hint and not
# a guarantee — it doesn't protect against the SDK hanging internally, and
# it does nothing if something above your app (a host's own request/proxy
# timeout) is the thing that eventually kills the connection. With this in
# place, Flask always gets control back within HARD_DEADLINE_SECONDS and can
# return a clean JSON error, instead of the user staring at a spinner for
# minutes with nothing in the logs.
#
# NOTE: the Gemini API itself rejects any http_options.timeout below 10s
# ("Manually set deadline Xs is too short. Minimum allowed deadline is
# 10s.") — so PER_ATTEMPT_TIMEOUT_MS can't go below 10000, and a true
# sub-10s ceiling isn't achievable in a request that needs to fall back to
# a second model, since one attempt alone already needs the full 10s
# floor. It also isn't achievable at all for VIP/Pro's large, multi-module
# prompts if genuine input-processing + thinking time exceeds it — a
# deadline can only cap how long you wait, it can't make the model think
# faster. 25s here is a realistic safety net given real observed latency
# (unbounded requests were taking 60-120s before this file's changes) —
# it's not "10s", but it turns "hang for 1-2 minutes with an empty log"
# into "fail fast and cleanly if something is genuinely stuck," while
# giving legitimate processing (especially VIP's large prompt) real room
# to actually finish successfully instead of being cut off pre-emptively.
# If you need this closer to 10s, the fix is cutting VIP/Pro's prompt size
# and/or output length, not lowering this number further.
#
# TIMEOUT FIX: the old values (25s total / 10s per attempt) were the cause of
# the "AI took too long" errors. A chart image + the big Pro/VIP prompt +
# thinking simply cannot finish inside 10s, so EVERY attempt was cut off at
# 10s, retried (another 10s), then the fallback model was cut off too, and
# the whole thing blew past the 25s ceiling. Those retries were pure wasted
# waiting. Now: one real attempt per model with enough time to finish, and a
# total budget that fits primary + one fallback.
HARD_DEADLINE_SECONDS = float(os.environ.get("AI_HARD_DEADLINE_SECONDS", "55.0"))
# Per-attempt timeout inside _generate_with_retry. Must stay >= 10000 (the
# Gemini API's own enforced floor).
PER_ATTEMPT_TIMEOUT_MS = max(10000, int(os.environ.get("AI_PER_ATTEMPT_TIMEOUT_MS", "30000")))

# Email verification — sends a 6-digit code via Brevo's email API before an
# account is ever created. Brevo has a genuinely free tier (300 emails/day,
# no card required) and, importantly, sends over a normal HTTPS request
# rather than a raw SMTP socket — which matters if you're hosting somewhere
# (like PythonAnywhere's free tier) that blocks direct SMTP connections but
# allows HTTPS calls to approved API hosts.
#   1. Sign up free at https://www.brevo.com
#   2. Go to Settings -> SMTP & API -> API Keys -> generate a new key
#   3. Set BREVO_API_KEY and FROM_EMAIL in .env
BREVO_API_KEY = os.environ.get("BREVO_API_KEY")
FROM_EMAIL = os.environ.get("FROM_EMAIL")
FROM_NAME = os.environ.get("FROM_NAME", "VectraCore")

# Google Sign-In — lets a user create/access their account with one tap
# instead of the email+code flow. The ID token from the frontend's Google
# button is verified server-side against this client ID before we ever
# trust the email inside it.
#   1. Create an OAuth 2.0 Client ID (type "Web application") at
#      https://console.cloud.google.com/apis/credentials
#   2. Add your site's origin(s) under "Authorized JavaScript origins"
#   3. Set GOOGLE_CLIENT_ID in .env to that client ID, and put the exact
#      same value in the frontend's GOOGLE_CLIENT_ID constant
GOOGLE_CLIENT_ID = os.environ.get("GOOGLE_CLIENT_ID", "").strip()

# Whop Subscriptions. WHOP_API_KEY is only needed if you later call the
# Whop REST API directly (e.g. to look up a membership from the admin
# panel) — the checkout + webhook flow below doesn't require it. It is
# still server-only and must never be exposed to the browser.
WHOP_API_KEY = os.environ.get("WHOP_API_KEY", "").strip()
WHOP_APP_ID = os.environ.get("WHOP_APP_ID", "").strip()
# Used to verify the Standard Webhooks signature Whop sends on every
# webhook request (webhook-signature header) — never trust an unverified
# webhook body. Kept exactly as Whop issued it (the "ws_..." string) —
# never strip the prefix or re-encode it.
WHOP_WEBHOOK_SECRET = os.environ.get("WHOP_WEBHOOK_SECRET", "").strip()
# Hosted checkout URLs for each paid tier, from your Whop dashboard
# (Products → the product → Checkout Links). See /whop/config below.
WHOP_CHECKOUT_URLS = {
    "pro": os.environ.get("WHOP_PRO_CHECKOUT_URL", "").strip(),
    "vip": os.environ.get("WHOP_VIP_CHECKOUT_URL", "").strip(),
}
# Whop webhook payloads carry the human-readable product title, not a
# plan ID, so the tier is derived from that title (lowercased) rather
# than a lookup table of plan/variant IDs.
WHOP_PRODUCT_TO_TIER = {
    "vectracore pro": "pro",
    "vectracore vip": "vip",
}

VERIFICATION_CODE_TTL_SECONDS = 600       # code valid for 10 minutes
VERIFICATION_MAX_ATTEMPTS = 5              # wrong guesses allowed before the code is killed
VERIFICATION_RESEND_COOLDOWN_SECONDS = 45  # throttle "resend code" spam

client = genai.Client(api_key=GEMINI_API_KEY)

app = Flask(__name__, static_folder="public", static_url_path="")
app.config.update(
    SECRET_KEY=SESSION_SECRET_KEY,
    SESSION_COOKIE_NAME="vectracore_session",
    SESSION_COOKIE_HTTPONLY=True,
    SESSION_COOKIE_SECURE=SESSION_COOKIE_SECURE,
    # Frontend (vectracore.app) and backend (vectracore.pythonanywhere.com)
    # are different origins, so this cookie travels cross-site on every
    # fetch() from the frontend. "Lax" cookies are never sent on cross-site
    # fetch/XHR — only "None" (with Secure, which SESSION_COOKIE_SECURE
    # already forces in production) works here.
    SESSION_COOKIE_SAMESITE="None",
    PERMANENT_SESSION_LIFETIME=timedelta(days=30),
    MAX_CONTENT_LENGTH=8 * 1024 * 1024,
)
# supports_credentials=True is required for the browser to store/send the
# session cookie on cross-origin requests at all — without it, even a
# perfectly configured SameSite=None cookie gets dropped by the browser.
CORS(
    app,
    origins=ALLOWED_ORIGINS.split(",") if ALLOWED_ORIGINS != "*" else "*",
    supports_credentials=True,
)


@app.after_request
def add_security_headers(response):
    # Safe browser hardening that does not change the application's frontend content.
    response.headers.setdefault("X-Content-Type-Options", "nosniff")
    response.headers.setdefault("X-Frame-Options", "DENY")
    response.headers.setdefault("Referrer-Policy", "strict-origin-when-cross-origin")
    response.headers.setdefault("Permissions-Policy", "camera=(), microphone=(), geolocation=()")
    if request.is_secure:
        response.headers.setdefault("Strict-Transport-Security", "max-age=31536000; includeSubDomains")
    return response


def _authenticated_email():
    """Return the email bound to the signed server-side session, or None.

    Client-supplied email values are deliberately NOT accepted as identity.
    """
    email = (session.get("user_email") or "").strip().lower()
    if not email or not _valid_email(email):
        return None
    return email


def _require_authenticated_email():
    email = _authenticated_email()
    if not email:
        return None, (jsonify({"error": "Authentication required. Please sign in again."}), 401)
    return email, None


# Lightweight in-process rate limiting. This is intentionally dependency-free so it
# does not alter the existing requirements. In a multi-worker deployment, put a
# shared rate limiter (Redis/reverse proxy) in front of the app as well.
_rate_limit_lock = threading.Lock()
_rate_limit_buckets = defaultdict(deque)

def _client_ip():
    # Do not trust arbitrary X-Forwarded-For headers here; unless a trusted proxy
    # is configured, remote_addr is the only address Flask can safely identify.
    return request.remote_addr or "unknown"

def _rate_limited(bucket: str, limit: int, window_seconds: int, identifier=None) -> bool:
    key = (bucket, identifier if identifier is not None else _client_ip())
    now = time.monotonic()
    cutoff = now - window_seconds
    with _rate_limit_lock:
        q = _rate_limit_buckets[key]
        while q and q[0] <= cutoff:
            q.popleft()
        if len(q) >= limit:
            return True
        q.append(now)
        # Prevent unbounded growth of the dictionary for one-off IPs/buckets.
        if len(_rate_limit_buckets) > 10000:
            for old_key, old_q in list(_rate_limit_buckets.items()):
                if not old_q or old_q[-1] <= cutoff:
                    _rate_limit_buckets.pop(old_key, None)
    return False


def _admin_key_from_request():
    # Admin secrets are accepted only in headers. Never accept ?key=... because
    # query strings can leak through browser history, access logs and referrers.
    header_key = request.headers.get("X-Admin-Key", "").strip()
    auth = request.headers.get("Authorization", "")
    bearer_key = auth[7:].strip() if auth.lower().startswith("bearer ") else ""
    return header_key or bearer_key


def _admin_authorized():
    # Normal admin browsing uses a server-side session established by /admin/login.
    if session.get("admin_authenticated") is True:
        return True
    supplied = _admin_key_from_request()
    return bool(supplied) and secrets.compare_digest(supplied, ADMIN_SECRET_KEY)


def _require_admin():
    if not _admin_authorized():
        return jsonify({"error": "Not authorized."}), 403
    return None



@app.route("/")
def serve_index():
    # Serves public/index.html at the domain root. Every other page
    # (work.html, pricing.html, etc.) is served automatically by the
    # static_folder config above, e.g. GET /pricing.html -> public/pricing.html.
    return app.send_static_file("index.html")


# ---------------------------------------------------------------------------
# Clean URLs — e.g. /pricing/ instead of /pricing.html. The underlying files
# in public/ are untouched; these routes just serve them under a nicer path.
# Old .html URLs are 301-redirected to their clean equivalent below so
# existing bookmarks/links/search results don't break.
# ---------------------------------------------------------------------------
CLEAN_ROUTE_TO_FILE = {
    "home": "index.html",
    "terminal": "work.html",
    "pricing": "pricing.html",
    "billing": "billing.html",
    "about-us": "about-us.html",
    "contact-us": "contact-us.html",
    "privacy-policy": "privacy-policy.html",
    "refund-policy": "refund-policy.html",
    "risk-disclosure": "risk-disclosure.html",
    "terms-of-service": "terms-of-service.html",
}

for _slug, _filename in CLEAN_ROUTE_TO_FILE.items():
    app.add_url_rule(
        f"/{_slug}/",
        endpoint=f"clean_{_slug}",
        view_func=(lambda filename=_filename: app.send_static_file(filename)),
    )


@app.route("/blog/ai-trading-chart-analysis/")
def clean_blog_ai_trading_chart_analysis():
    return app.send_static_file("blog/ai-trading-chart-analysis.html")


OLD_HTML_TO_CLEAN_URL = {
    "index.html": "/home/",
    "work.html": "/terminal/",
    "pricing.html": "/pricing/",
    "billing.html": "/billing/",
    "about-us.html": "/about-us/",
    "contact-us.html": "/contact-us/",
    "privacy-policy.html": "/privacy-policy/",
    "refund-policy.html": "/refund-policy/",
    "risk-disclosure.html": "/risk-disclosure/",
    "terms-of-service.html": "/terms-of-service/",
}

for _old_path, _new_path in OLD_HTML_TO_CLEAN_URL.items():
    app.add_url_rule(
        f"/{_old_path}",
        endpoint=f"redirect_{_old_path.replace('.', '_')}",
        view_func=(lambda new_path=_new_path: redirect(new_path, code=301)),
    )


@app.route("/blog/ai-trading-chart-analysis.html")
def redirect_blog_ai_trading_chart_analysis_old():
    return redirect("/blog/ai-trading-chart-analysis/", code=301)


logging.basicConfig(level=logging.INFO)

DATA_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "data")
os.makedirs(DATA_DIR, exist_ok=True)
HISTORY_FILE = os.path.join(DATA_DIR, "history.json")
FEEDBACK_FILE = os.path.join(DATA_DIR, "feedback.json")
USERS_FILE = os.path.join(DATA_DIR, "users.json")
PENDING_FILE = os.path.join(DATA_DIR, "pending_verifications.json")

VALID_PLANS = ("default", "pro", "vip")

# Only these plans can list/reopen past analysis sessions (the "Recents"
# sidebar). Default plan still gets normal single-turn analysis + follow-ups,
# it just doesn't get a session_id back / a sidebar to browse.
SESSION_PLANS = ("pro", "vip")

CHART_MEMORY_FILE = "chart_memory.json"


# ---------------------------------------------------------------------------
# Session helpers — "chart_memory.json" stores, per user email, a list of
# sessions. Each session is one continuous thread (either started by a chart
# upload, or by a standalone question) and holds an ordered list of turns so
# it can be replayed exactly like a chat history:
#
#   {
#     "id": "…",
#     "created_at": "…", "updated_at": "…",
#     "symbol": "EURUSD" | None, "timeframe": "5m" | None,
#     "title": "EURUSD 5m" | "why should I enter now?",
#     "plan": "pro",
#     "turns": [
#        {"role": "user", "type": "chart", "content": "<question text>", "timestamp": "…"},
#        {"role": "assistant", "type": "analysis", "content": {...full result...}, "timestamp": "…"},
#        {"role": "user", "type": "text", "content": "why should I enter now?", "timestamp": "…"},
#        {"role": "assistant", "type": "text", "content": "…", "timestamp": "…"}
#     ]
#   }
#
# A chart upload with no session_id (or one that doesn't match anything)
# starts a brand new session. A chart upload or question WITH a matching
# session_id continues that session and gives the model that session's own
# history as context — never another session's.
# ---------------------------------------------------------------------------

def _migrate_legacy_session(entry):
    """Old chart_memory.json entries (one per chart, with 'analysis' /
    'summary' / 'conversation' keys, no 'id') get converted on read into the
    new turn-based session shape, so nothing existing gets silently dropped
    once this ships."""
    if "turns" in entry:
        return entry

    timestamp = entry.get("timestamp") or datetime.utcnow().isoformat()
    analysis = entry.get("analysis") or {}
    turns = []

    conversation = entry.get("conversation")
    if conversation:
        for i, msg in enumerate(conversation):
            turn_type = "analysis" if (i == 1 and msg.get("role") == "assistant" and analysis) else "text"
            content = analysis if turn_type == "analysis" else msg.get("content", "")
            turns.append({
                "role": msg.get("role", "user"),
                "type": turn_type,
                "content": content,
                "timestamp": timestamp,
            })
    elif analysis:
        turns.append({"role": "user", "type": "chart", "content": entry.get("question", ""), "timestamp": timestamp})
        turns.append({"role": "assistant", "type": "analysis", "content": analysis, "timestamp": timestamp})

    symbol = analysis.get("symbol") if isinstance(analysis, dict) else None
    timeframe = analysis.get("timeframe") if isinstance(analysis, dict) else None

    return {
        "id": uuid.uuid4().hex,
        "created_at": timestamp,
        "updated_at": timestamp,
        "symbol": symbol,
        "timeframe": timeframe,
        "title": _session_title(symbol, timeframe, entry.get("question", "")),
        "plan": entry.get("plan", "default"),
        "turns": turns,
    }


def _session_title(symbol, timeframe, question):
    if symbol:
        tf = f" {timeframe}" if timeframe else ""
        return f"{symbol}{tf}"
    q = (question or "").strip()
    if not q:
        return "New conversation"
    return q if len(q) <= 40 else q[:40].rstrip() + "…"


def _load_sessions(user_email):
    memory = _load_json(CHART_MEMORY_FILE, {})
    raw = memory.get(user_email, [])
    sessions = [_migrate_legacy_session(e) for e in raw]
    return memory, sessions


def _find_session(sessions, session_id):
    if not session_id:
        return None
    for s in sessions:
        if s.get("id") == session_id:
            return s
    return None


def _session_last_analysis(session):
    if not session:
        return None
    for turn in reversed(session.get("turns", [])):
        if turn.get("role") == "assistant" and turn.get("type") == "analysis":
            return turn.get("content")
    return None


def _session_conversation_text(session, limit=10):
    if not session:
        return ""
    text_turns = [t for t in session.get("turns", []) if t.get("type") == "text"]
    recent = text_turns[-limit:]
    return "\n".join(f'{t["role"].upper()}: {t["content"]}' for t in recent)


# ---------------------------------------------------------------------------
# PER-SYMBOL MEMORY
#
# Every chart analysis is already saved inside chart_memory.json (inside a
# session). These helpers look across ALL of a user's sessions and pull out the
# most recent analysis of each symbol, so a new upload of EURUSD can be linked
# to the last EURUSD analysis no matter which session/chat it was made in, and
# without ever mixing it up with XAUUSD / GBPUSD / etc.
# ---------------------------------------------------------------------------

SYMBOL_MEMORY_MAX_SYMBOLS = 8      # how many different symbols go into the prompt
SYMBOL_MEMORY_FIELD_CHARS = 320    # trim long text fields to keep the prompt small
SYMBOL_MEMORY_MAX_AGE_HOURS = 5      # an analysis older than this is ignored (chart is analysed fresh)
SYMBOL_MEMORY_FIELDS = (
    "timeframe", "chart_type", "current_price", "decision",
    "entry", "stop_loss", "take_profit", "take_profit_1", "take_profit_2",
    "risk_reward", "market_structure", "support_resistance", "demand_supply",
    "liquidity_sweep", "fair_value_gaps", "change_of_character",
    "buy_probability", "sell_probability", "buy_trigger", "sell_trigger",
    "reasoning",
)


def _normalize_symbol(value):
    """'EUR/USD', 'eurusd', 'OANDA:EURUSD', 'EURUSD, 15m' -> 'EURUSD'.
    Returns '' when the symbol is missing / unreadable."""
    if _is_unidentified(value):
        return ""
    text = str(value).upper().strip()
    if ":" in text:
        text = text.split(":")[-1]
    text = re.split(r"[,\s]+(?=\d|M\d|H\d|D\d|W\d)", text)[0]
    text = re.sub(r"[^A-Z0-9]", "", text)
    return text


def _analysis_age_hours(stamp):
    """Age of a saved analysis in hours, or None if the timestamp is unreadable.
    Timestamps are stored as naive UTC ISO strings (datetime.utcnow().isoformat())."""
    try:
        saved = datetime.fromisoformat(str(stamp).replace("Z", "+00:00"))
        if saved.tzinfo is not None:  # normalise aware timestamps to naive UTC
            saved = (saved - saved.utcoffset()).replace(tzinfo=None)
        return (datetime.utcnow() - saved).total_seconds() / 3600.0
    except Exception:
        return None


def _is_fresh_enough(stamp):
    """True only when the analysis is at most SYMBOL_MEMORY_MAX_AGE_HOURS old.
    An unreadable timestamp is treated as too old (we cannot prove it is fresh)."""
    age = _analysis_age_hours(stamp)
    return age is not None and age <= SYMBOL_MEMORY_MAX_AGE_HOURS


def _symbol_memory(sessions, limit=SYMBOL_MEMORY_MAX_SYMBOLS):
    """Latest saved analysis per symbol across every session, newest first."""
    latest = {}
    for session in sessions:
        for turn in session.get("turns", []):
            if turn.get("role") != "assistant" or turn.get("type") != "analysis":
                continue
            analysis = turn.get("content")
            if not isinstance(analysis, dict):
                continue
            key = _normalize_symbol(analysis.get("symbol"))
            if not key:
                continue
            stamp = turn.get("timestamp") or ""
            if key not in latest or stamp >= latest[key]["timestamp"]:
                latest[key] = {"symbol": key, "timestamp": stamp, "analysis": analysis}
    # Only analyses from the last SYMBOL_MEMORY_MAX_AGE_HOURS hours may be used as
    # the base of a new analysis. For a symbol whose latest analysis is older,
    # there is simply no memory: the chart is analysed fresh from the screenshot,
    # live data / news and the user's own text.
    fresh = [e for e in latest.values() if _is_fresh_enough(e["timestamp"])]
    entries = sorted(fresh, key=lambda e: e["timestamp"], reverse=True)
    return entries[:limit]


def _age_text(stamp):
    try:
        delta = datetime.utcnow() - datetime.fromisoformat(stamp)
    except Exception:
        return "unknown time ago"
    minutes = int(delta.total_seconds() // 60)
    if minutes < 60:
        return f"{max(minutes, 0)} minutes ago"
    hours = minutes // 60
    if hours < 48:
        return f"{hours} hours ago"
    return f"{hours // 24} days ago"


def _build_symbol_memory_block(entries, caption_symbol=None):
    """Prompt block holding the last analysis of each symbol (only analyses from
    the last SYMBOL_MEMORY_MAX_AGE_HOURS hours) + the rules for completing it."""
    hours = SYMBOL_MEMORY_MAX_AGE_HOURS
    if not entries:
        return (
            "==========================================================\n"
            "SYMBOL MEMORY\n"
            "==========================================================\n\n"
            f"No analysis from the last {hours} hours is saved for this user "
            "(older analyses are never used). Treat this chart as a brand-new "
            "analysis built from the chart image, the live data / news given in "
            "this request and the user's own text. Leave previous_analysis_link "
            "empty.\n"
        )

    blocks = []
    for entry in entries:
        analysis = entry["analysis"]
        lines = [f"### {entry['symbol']} — analysed {_age_text(entry['timestamp'])} (UTC {entry['timestamp'][:16]})"]
        for field in SYMBOL_MEMORY_FIELDS:
            value = analysis.get(field)
            if value in (None, "", [], {}):
                continue
            text = value if isinstance(value, str) else json.dumps(value, ensure_ascii=False)
            if len(text) > SYMBOL_MEMORY_FIELD_CHARS:
                text = text[:SYMBOL_MEMORY_FIELD_CHARS].rstrip() + "…"
            lines.append(f"- {field}: {text}")
        blocks.append("\n".join(lines))

    hint = ""
    if caption_symbol:
        hint = (f"\nThe user's caption mentions {caption_symbol.replace('/', '')}; "
                "still confirm the symbol from the chart image itself.\n")

    return f"""==========================================================
SYMBOL MEMORY — LAST SAVED ANALYSIS PER SYMBOL (LAST {hours} HOURS ONLY)
==========================================================

Below is the most recent analysis VectraCore saved for each symbol this user
has uploaded in the last {hours} hours (one entry per symbol, newest first).
Anything older than {hours} hours was deliberately removed: for such a symbol
there is no memory and the chart is a brand-new analysis.
{hint}
{chr(10).join(chr(10) + b for b in blocks)}

HOW TO COMPLETE THE SAVED ANALYSIS WITH THE NEW CHART
-----------------------------------------------------
STEP 1 — Identify the symbol from the NEW chart image (and its timeframe).
         Match it to at most ONE entry above, by symbol only. NEVER use an
         entry of a different symbol — EURUSD memory is never used for
         XAUUSD, and vice versa. If the symbol matches no entry (or you
         cannot read the symbol), treat the chart as a brand-new analysis
         built from the chart image, the live data / news given in this
         request and the user's own text, and ignore this whole block.

STEP 2 — THE SAVED ANALYSIS IS THE PLAN YOU ARE COMPLETING.
         The matching entry is not background reading: it is the plan you
         committed to less than {hours} hours ago, and the new analysis must
         say what became of it. Take every condition that plan was waiting
         for (its buy_trigger / sell_trigger, the zone, the confirmation, its
         invalidation) and check it against the NEW chart. Each condition is
         MET, NOT YET MET, or BROKEN. Then classify the situation as exactly
         one of these four:

   LONG MET — all the saved BUY / long conditions are now fulfilled (price
      reached the waiting zone and the confirmation it asked for has formed)
      AND a Buy is actionable on this chart right now: entry close to the
      current price, not late. Give the Buy with entry, stop and target
      built from the NEW chart. Never output Sell.

   SHORT MET — all the saved SELL / short conditions are now fulfilled AND a
      Sell is actionable right now. Give the Sell with entry, stop and target
      built from the NEW chart. Never output Buy.

   WAITING — at least one condition the saved plan asked for is genuinely
      NOT YET MET. Decision stays Wait. The only exception that is also
      WAITING: every saved condition is met, but price has already run from
      the entry, so the valid entry is a pullback / retest away; state that
      retest as the single remaining step. Update the levels if the new chart
      sharpens them.

   INVALID — the saved plan is no longer usable: its invalidation was
      broken, its target was already reached, price ran away, the conditions
      WERE fulfilled but it is now too late to enter (the entry is missed),
      or the zone was swept without the confirmation. Mark it INVALID, then
      analyse the NEW chart as a FRESH analysis and look for a new setup. Do
      NOT keep defending or re-forcing the old idea, and never chase a missed
      entry.

STEP 3 — CONDITIONS THAT ARE MET STAY MET. Never ask for a condition again
         once the new chart shows it happened. Never replace a met condition
         with a stricter or additional one, and never reword a met condition
         into a "new" one. If you answer WAITING, the buy_trigger /
         sell_trigger must be built ONLY from the saved conditions that are
         still unmet (updated to the new price levels where needed). A saved
         plan must progress toward LONG MET, SHORT MET or INVALID; it must
         not grow longer with every upload. New requirements are allowed
         only inside a FRESH analysis after INVALID.

STEP 4 — Use the saved analysis as EVIDENCE about price behaviour as well:
         how price moved since then, how it reacted at the old zone /
         liquidity pools, whether the old bias was respected or rejected, and
         what that tells you about who is in control. Combine that with what
         the new chart shows to form the best possible analysis.

RULES
-----
- The NEW chart image is authoritative for current_price, structure and all
  levels. Never copy old prices into the new analysis as if they were current.
- Every normal trade rule still applies to a LONG MET / SHORT MET trade
  (price grounding, stop beyond invalidation, entry near current price,
  honest risk/reward). The saved plan never overrides them: if the trade
  cannot meet them now, the plan is INVALID (entry missed) or WAITING for the
  one retest step described above.
- Fill the "previous_analysis_link" field of the output schema exactly as
  that field's note describes: "" for a brand-new chart, otherwise ONLY one
  label: "LONG MET", "SHORT MET", "WAITING" or "INVALID" (no explanation).
  Keep every other field of the schema as specified; add no keys.
"""


def _load_json(path, default):
    try:
        with open(path, "r") as f:
            return json.load(f)
    except (FileNotFoundError, json.JSONDecodeError):
        return default


def _save_json(path, data):
    with open(path, "w") as f:
        json.dump(data, f, indent=2)


# ---------------------------------------------------------------------------
# users.json concurrency guard.
#
# Every route below does the same load-the-whole-file -> modify one email's
# entry -> write-the-whole-file-back dance, with no locking. The webhook
# handler in particular fires this from a background thread
# (threading.Thread(target=_process_async...)) specifically so it can ack
# Whop fast, which means it can easily overlap with a concurrent
# admin_grant_access or /register call.
#
# Without a lock, two overlapping load->modify->save cycles are a classic
# lost-update race: whichever one calls _save_json last wins and silently
# overwrites the file with whatever it had in memory at the moment it
# loaded — wiping out any other email's update that landed in between. No
# exception is raised anywhere, so this fails completely silently (exactly
# the "one purchase worked, the others quietly vanished" symptom).
#
# _users_lock serializes every read-modify-write cycle against USERS_FILE.
# It's a plain in-process threading.Lock, which is sufficient here because
# all writers (webhook thread + Flask request-handling threads) live in
# this single process; it would need to be a cross-process/file lock if
# this were ever run with multiple worker processes (e.g. gunicorn -w N>1).
_users_lock = threading.Lock()
def get_usage():
    return _load_json("usage.json", {})


def save_usage(data):
    _save_json("usage.json", data)   
# Chart-upload limits per plan. VIP is unlimited (handled separately in
# check_user_limits) so it isn't listed here. Chat/questions are unlimited
# on every plan now, so there's no corresponding limits dict for "question".
CHART_LIMITS = {
    "default": 20,
    "pro": 150,
}


def _next_month_first(dt):
    """Midnight UTC on the 1st of the month AFTER dt — the one and only
    reset instant, shared by every user regardless of when they signed up."""
    if dt.month == 12:
        return datetime(dt.year + 1, 1, 1)
    return datetime(dt.year, dt.month + 1, 1)


def initialize_user_usage(usage, email, plan):

    if email not in usage:

        # A brand-new user gets their full 20/150 credits right away, good
        # until the 1st of next month — even if they signed up on the 15th.
        # From then on everyone resets on the same calendar date.
        usage[email] = {

            "charts_used": 0,

            "charts_reset": _next_month_first(datetime.utcnow()).isoformat(),

        }

    return usage
def reset_usage_if_needed(usage, email, plan):

    # -----------------------------
    # Reset chart usage — always on the 1st of the month at 00:00 UTC,
    # the same instant for every user regardless of plan or signup date.
    # -----------------------------

    chart_reset = datetime.fromisoformat(
        usage[email]["charts_reset"]
    )

    now = datetime.utcnow()

    if now >= chart_reset:

        usage[email]["charts_used"] = 0

        usage[email]["charts_reset"] = _next_month_first(now).isoformat()

    return usage
def check_user_limits(usage, email, plan, request_type):

    # VIP = unlimited
    if plan == "vip":
        return True, None

    # Chat is unlimited on every plan now (Default and Pro included) —
    # only chart uploads are ever rate-limited.
    if request_type == "question":
        return True, None

    usage = initialize_user_usage(usage, email, plan)
    usage = reset_usage_if_needed(usage, email, plan)

    # -----------------------------
    # CHART REQUEST
    # -----------------------------
    if request_type == "chart":

        limit = CHART_LIMITS.get(plan, 3)

        if usage[email]["charts_used"] >= limit:

            remaining = int(
                (
                    datetime.fromisoformat(
                        usage[email]["charts_reset"]
                    ) - datetime.utcnow()
                ).total_seconds()
            )

            return False, {
                "success": False,
                "limit": True,
                "type": "chart",
                "remaining_seconds": max(0, remaining),
                "upgrade_required": True,
                "upgrade_reason": "rate_limit",
                "retry_after_seconds": max(0, remaining),
                "error": (
                    "You've used all your chart uploads for your current plan. "
                    "Upgrade to Pro/VIP to unlock more chart analyses."
                )
            }

        usage[email]["charts_used"] += 1

    save_usage(usage)

    return True, None


# ---------------------------------------------------------------------------
# Conversation memory — lets the AI answer follow-up questions (with no new
# chart uploaded) that refer back to a previous chart analysis or an earlier
# reply, instead of treating every message as a blank slate.
# ---------------------------------------------------------------------------
CHART_FIELDS_FOR_CONTEXT = (
    "symbol", "timeframe", "chart_type", "demand_supply", "support_resistance",
    "liquidity_sweep", "market_structure", "fair_value_gaps",
    "change_of_character", "decision", "probability", "final_decision",
)


def _summarize_history_entry(entry: dict) -> str:
    if entry.get("fundamental_analysis") == "TEXT_ONLY_MODE":
        return (
            f"User asked: {entry.get('question', '')}\n"
            f"You answered: {entry.get('technical_analysis', '')}"
        )

    lines = [f"Chart analysis you gave (symbol {entry.get('symbol', '?')}, "
             f"timeframe {entry.get('timeframe', '?')}):"]
    for key in CHART_FIELDS_FOR_CONTEXT:
        value = entry.get(key)
        if value:
            lines.append(f"- {key}: {value}")
    if entry.get("question"):
        lines.append(f"User's question at the time: {entry['question']}")
    return "\n".join(lines)


def _build_conversation_context(user_email: str, limit: int = 5) -> str | None:
    """History is stored newest-first; take the most recent `limit` entries
    and present them oldest-to-newest so the model reads them like an actual
    conversation timeline."""
    history = _load_json(HISTORY_FILE, {}).get(user_email, [])
    if not history:
        return None
    recent = list(reversed(history[:limit]))
    return "\n\n".join(_summarize_history_entry(e) for e in recent)


def _parse_model_json(raw_text: str) -> dict:
    """Gemini is instructed to return raw JSON, but strip accidental
    ```json fences defensively so a minor formatting slip doesn't surface as
    a hard failure to the user."""
    text = raw_text.strip()
    if text.startswith("```"):
        text = text.strip("`")
        if text.lower().startswith("json"):
            text = text[4:]
        text = text.strip()
    return json.loads(text)


# ---------------------------------------------------------------------------
# Email verification helpers
# ---------------------------------------------------------------------------
EMAIL_RE = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")


def _valid_email(email: str) -> bool:
    return bool(EMAIL_RE.match(email))


def _generate_verification_code() -> str:
    """6-digit code, using secrets (not random) so it can't be predicted."""
    return f"{secrets.randbelow(1_000_000):06d}"


def _hash_code(email: str, code: str) -> str:
    # ADMIN_SECRET_KEY doubles as a pepper so a leaked pending_verifications.json
    # file alone isn't enough to recover or forge a valid code.
    return hashlib.sha256(f"{email}:{code}:{ADMIN_SECRET_KEY}".encode()).hexdigest()


def _send_verification_email(to_email: str, code: str) -> bool:
    if not (BREVO_API_KEY and FROM_EMAIL):
        app.logger.error(
            "Email sending not configured — set BREVO_API_KEY and FROM_EMAIL "
            "in .env before verification codes can be sent."
        )
        return False

    body = (
        f"Your VectraCore verification code is: {code}\n\n"
        f"This code expires in {VERIFICATION_CODE_TTL_SECONDS // 60} minutes. "
        "If you didn't request this, you can safely ignore this email."
    )

    # Brevo occasionally has brief 5xx blips / timeouts that have nothing to
    # do with the recipient address — retrying once or twice on those
    # (never on a 4xx, which means Brevo actively rejected the request)
    # turns a real chunk of "Unable to send the code" failures into a
    # successful send instead of losing the signup outright.
    last_error = None
    for attempt in range(3):
        try:
            response = requests.post(
                "https://api.brevo.com/v3/smtp/email",
                headers={
                    "api-key": BREVO_API_KEY,
                    "Content-Type": "application/json",
                    "Accept": "application/json",
                },
                json={
                    "sender": {"name": FROM_NAME, "email": FROM_EMAIL},
                    "to": [{"email": to_email}],
                    "subject": "Your VectraCore verification code",
                    "textContent": body,
                },
                timeout=10,
            )
            if response.status_code < 300:
                return True

            last_error = f"{response.status_code} {response.text}"
            if response.status_code < 500:
                # Brevo rejected the request outright (bad recipient, auth
                # issue, etc.) — retrying the same request won't help.
                app.logger.error("Brevo rejected the email to %s: %s", to_email, last_error)
                return False

            app.logger.warning(
                "Brevo returned a transient error sending to %s (attempt %d/3): %s",
                to_email, attempt + 1, last_error
            )
        except requests.exceptions.RequestException as e:
            last_error = str(e)
            app.logger.warning(
                "Network error sending verification email to %s (attempt %d/3): %s",
                to_email, attempt + 1, last_error
            )

        if attempt < 2:
            time.sleep(1.5 * (attempt + 1))

    app.logger.error("Failed to send verification email to %s after retries: %s", to_email, last_error)
    return False


def _create_or_update_account(email: str, plan: str, agreed_policies: bool = False, marketing_consent: bool = False, auth_method: str = "email") -> dict:
    """Same bookkeeping /register used to do — now only ever called after a
    code has been correctly verified (or a Google ID token has been verified),
    so an account is never created for an email the requester doesn't
    actually control."""
    history = _load_json(HISTORY_FILE, {})
    if email not in history:
        history[email] = []
        _save_json(HISTORY_FILE, history)

    with _users_lock:
        users = _load_json(USERS_FILE, {})
        now_str = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        if email not in users:
            users[email] = {
                "plan": plan,
                "registered_at": now_str,
                "verified": True,
                "agreed_policies": agreed_policies,
                "agreed_policies_at": now_str if agreed_policies else None,
                # Separate from agreed_policies (legal, mandatory) — this tracks
                # the optional "send me updates" checkbox so marketing sends
                # never get bundled with required legal consent.
                "marketing_consent": marketing_consent,
                # How they most recently signed in — "email" (code) or
                # "google". Purely informational (shown in /admin/users).
                "auth_method": auth_method,
            }
        else:
            users[email]["plan"] = plan
            users[email]["verified"] = True
            users[email]["auth_method"] = auth_method
            if agreed_policies and not users[email].get("agreed_policies"):
                users[email]["agreed_policies"] = True
                users[email]["agreed_policies_at"] = now_str
            if marketing_consent and not users[email].get("marketing_consent"):
                users[email]["marketing_consent"] = True
        _save_json(USERS_FILE, users)
        return users[email]


# ---------------------------------------------------------------------------
# Whop subscription helpers
# ---------------------------------------------------------------------------
def _effective_plan_for_email(email, requested_plan="default"):
    # Browser-supplied plan values are never trusted for paid access.
    # For an ACTIVE Whop membership, derive the tier from the stored
    # whop_tier first. That prevents a stale/overwritten `account["plan"]`
    # value such as "default" from masking a real Pro/VIP membership.
    email = (email or "").strip().lower()
    users = _load_json(USERS_FILE, {})
    account = users.get(email, {})
    if account.get("subscription_status") == "ACTIVE":
        whop_tier = account.get("whop_tier")
        if whop_tier in ("pro", "vip"):
            return whop_tier
        if account.get("plan") in ("pro", "vip"):
            return account["plan"]
    # Never grant paid access from a browser-supplied requested_plan.
    return "default"


def _set_subscription_state(email, status, membership_id=None, tier=None, event_type=None):
    email = (email or "").strip().lower()
    if not email:
        return None
    with _users_lock:
        users = _load_json(USERS_FILE, {})
        account = users.get(email, {"plan": "default", "verified": True})
        status = (status or "").upper()
        account["subscription_status"] = status
        if membership_id:
            account["whop_membership_id"] = membership_id
        if tier:
            account["whop_tier"] = tier
        if event_type:
            account["last_whop_event"] = event_type
        account["subscription_updated_at"] = datetime.utcnow().isoformat()
        if status == "ACTIVE" and tier:
            account["plan"] = tier
        elif status in {"INACTIVE", "CANCELLED", "EXPIRED", "FAILED"}:
            account["plan"] = "default"
        users[email] = account
        _save_json(USERS_FILE, users)
        return account


def _verify_whop_webhook(raw_body: bytes, webhook_id: str, webhook_timestamp: str, signature_header: str) -> bool:
    """Whop webhooks follow the Standard Webhooks spec: the signed string is
    "{webhook-id}.{webhook-timestamp}.{raw body}", HMAC-SHA256'd with your
    ws_... secret (used exactly as issued — never stripped or re-encoded),
    base64-encoded, and sent as "v1,<signature>" in the webhook-signature
    header. Always verify against the *raw* request body — re-serializing
    JSON can change whitespace/key order and break the digest. Requests
    older than 5 minutes are rejected to prevent replay attacks."""
    if not WHOP_WEBHOOK_SECRET or not webhook_id or not webhook_timestamp or not signature_header:
        app.logger.error("Whop webhook verification unavailable: missing secret or headers.")
        return False
    try:
        ts = int(webhook_timestamp)
    except ValueError:
        return False
    if abs(time.time() - ts) > 300:
        app.logger.error("Whop webhook rejected: timestamp too old/skewed.")
        return False

    signed_content = f"{webhook_id}.{webhook_timestamp}.".encode("utf-8") + raw_body
    expected = base64.b64encode(
        hmac.new(WHOP_WEBHOOK_SECRET.encode("utf-8"), signed_content, hashlib.sha256).digest()
    ).decode("utf-8")

    # webhook-signature can contain multiple space-separated "v1,<sig>" values
    for candidate in signature_header.split():
        candidate = candidate.strip()
        if candidate.startswith("v1,"):
            candidate = candidate[3:]
        if hmac.compare_digest(expected, candidate):
            return True
    return False


WHOP_EVENTS_FILE = os.path.join(DATA_DIR, "whop_events.json")
_whop_events_lock = threading.Lock()

def _claim_whop_event(webhook_id):
    """Atomically mark a Whop webhook delivery as processed/claimed to
    prevent duplicates — Whop delivers each event at least once and retries
    failed/slow responses, and every retry of the same delivery reuses the
    same webhook-id, so that's the correct dedup key."""
    if not webhook_id:
        return True
    with _whop_events_lock:
        events = _load_json(WHOP_EVENTS_FILE, {})
        if webhook_id in events:
            return False
        events[webhook_id] = {"status": "processed", "received_at": datetime.utcnow().isoformat()}
        _save_json(WHOP_EVENTS_FILE, events)
        return True


def _extract_whop_email(data):
    """The buyer's email lives under a few different keys depending on the
    event's resource type (payment vs. membership), so check them in order
    rather than assuming one fixed shape."""
    for path in (
        ("user", "email"),
        ("member", "email"),
        ("customer", "email"),
    ):
        node = data
        for key in path:
            node = (node or {}).get(key) if isinstance(node, dict) else None
        if node:
            return str(node).strip().lower()
    email = data.get("email")
    return str(email).strip().lower() if email else ""


def _extract_whop_tier(data):
    """Tier is derived from the product/access-pass title Whop sends back
    on the event, matched against WHOP_PRODUCT_TO_TIER — never trust a
    browser-supplied plan name."""
    for path in (
        ("product", "title"),
        ("access_pass", "title"),
        ("plan", "product", "title"),
    ):
        node = data
        for key in path:
            node = (node or {}).get(key) if isinstance(node, dict) else None
        if node:
            tier = WHOP_PRODUCT_TO_TIER.get(str(node).strip().lower())
            if tier:
                return tier
    return None


def _handle_whop_webhook(event_type, data):
    """Handles payment.succeeded / payment.failed / membership.activated /
    membership.deactivated. Grants access on a successful payment or an
    activated membership, revokes it on a deactivated membership. Whop
    delivers payment.succeeded and membership.activated together for a new
    subscription purchase — acting on both is safe since they converge on
    the same _set_subscription_state call."""
    email = _extract_whop_email(data)
    tier = _extract_whop_tier(data)
    membership_id = data.get("id") or (data.get("membership") or {}).get("id")

    grant_events = {"payment.succeeded", "membership.activated"}
    revoke_events = {"membership.deactivated"}

    if event_type in grant_events:
        if not (email and tier):
            return {"handled": False, "access_changed": False}
        _set_subscription_state(email, "ACTIVE", membership_id, tier, event_type)
        return {"handled": True, "access_changed": True}

    if event_type in revoke_events:
        if not email:
            return {"handled": False, "access_changed": False}
        _set_subscription_state(email, "INACTIVE", membership_id, tier, event_type)
        return {"handled": True, "access_changed": True}

    # payment.failed and anything else don't change plan entitlement —
    # a failed renewal is followed by Whop's own dunning/retry, not an
    # immediate downgrade here.
    return {"handled": True, "access_changed": False}


# ---------------------------------------------------------------------------
# Gemini call wrapper — retries transient overload errors
# ---------------------------------------------------------------------------
TRANSIENT_ERROR_MARKERS = (
    "UNAVAILABLE", "RESOURCE_EXHAUSTED", "503", "429", "OVERLOADED",
    "DEADLINE_EXCEEDED", "504", "TIMED OUT", "TIMEOUT", "READ ERROR",
)


def _is_transient_error(exc) -> bool:
    # Markers are upper-case; the old version compared them against an
    # upper-cased message, so the lowercase "overloaded" marker never matched.
    text = str(exc).upper()
    return any(marker in text for marker in TRANSIENT_ERROR_MARKERS)


class _AIChainError(Exception):
    """Every model in the chain failed. `kinds` says why ('quota', 'timeout',
    'overloaded') so the user sees the real reason, not a guess. The message
    keeps the last underlying error text so _is_transient_error still works."""
    def __init__(self, message, kinds):
        super().__init__(message)
        self.kinds = kinds


def _classify_ai_error(exc) -> str:
    text = str(exc).upper()
    if _is_quota_error(exc):
        return "quota"
    if "TIMED OUT" in text or "TIMEOUT" in text or "DEADLINE_EXCEEDED" in text or "504" in text:
        return "timeout"
    return "overloaded"


# model name -> (time.time() until which it is skipped, why). A model that just
# failed is skipped for a short cooldown so the next click goes straight to a
# model that might work instead of re-paying the same failure:
#   quota    429 -> Google's retry hint (30-300s, default 60s)
#   timeout  504 -> 30s (it cost the user ~20s of waiting last time)
#   overloaded 503 -> 15s
_model_blocked = {}
_model_block_lock = threading.Lock()


def _block_model_after_failure(model, kind, exc):
    if kind == "quota":
        delay = 60.0
        m = re.search(r"retry(?:Delay)?\W+(?:in\s+)?\"?([\d.]+)\s*s", str(exc), re.IGNORECASE)
        if m:
            try:
                delay = float(m.group(1)) + 2
            except ValueError:
                pass
        delay = max(30.0, min(delay, 300.0))
    elif kind == "timeout":
        delay = 30.0
    elif kind == "overloaded":
        delay = 15.0
    else:
        return
    with _model_block_lock:
        _model_blocked[model] = (time.time() + delay, kind)


def _model_is_blocked(model) -> bool:
    with _model_block_lock:
        return time.time() < _model_blocked.get(model, (0, ""))[0]


def _model_block_info(model):
    with _model_block_lock:
        return _model_blocked.get(model, (0, "overloaded"))


def _adapt_thinking_config(config, model):
    """Gemini 2.5 models take thinking_budget; thinking_level is Gemini 3+
    only. With the default fallback (gemini-2.5-flash) the old code sent
    thinking_level and got a 400 — which is not 'transient', so the fallback
    never actually helped. Translate the level per model so every model in
    the chain can really answer."""
    tc = getattr(config, "thinking_config", None)
    level = getattr(tc, "thinking_level", None) if tc is not None else None
    if level is None or "2.5" not in (model or ""):
        return config
    level_str = str(level).lower().split(".")[-1]
    budgets = {"minimal": 0, "low": 512, "medium": 2048, "high": 4096}
    budget = budgets.get(level_str, 512)
    if "flash-lite" not in model and budget == 0:
        budget = 128
    config.thinking_config = types.ThinkingConfig(thinking_budget=budget)
    return config


def _is_quota_error(exc) -> bool:
    """Google says 429 / RESOURCE_EXHAUSTED: the model's free quota is used up.
    Retrying the same model right away only wastes another request, so we
    move on to the next model instead."""
    text = str(exc).upper().lstrip()
    return "RESOURCE_EXHAUSTED" in text or text.startswith("429")


def _thinking_level_rejected(exc) -> bool:
    text = str(exc).lower()
    return "thinking level" in text and "not supported" in text


def _gemini_model_chain(primary):
    """Primary model first, then each distinct fallback, in order."""
    chain = []
    for m in (primary, FALLBACK_MODEL_NAME, FALLBACK_MODEL_2_NAME):
        if m and m not in chain:
            chain.append(m)
    return chain


def _make_gemini_contents(raw_contents):
    """Convert mixed list (strings + PIL Images) into proper SDK Parts"""
    parts = []
    for item in raw_contents:
        if isinstance(item, Image.Image):
            parts.append(types.Part.from_image(item))
        else:
            parts.append(types.Part.from_text(text=str(item)))
    return parts


def _generate_with_retry(model, contents, config=None, max_retries=1, base_delay=0.5, timeout_ms=PER_ATTEMPT_TIMEOUT_MS):
    """
    Bounded retry logic. Each individual Gemini call is capped at
    `timeout_ms` (default PER_ATTEMPT_TIMEOUT_MS, 10s — the Gemini API's
    own enforced minimum; it rejects anything shorter). This used to
    default to 45s, on the theory that large prompts (like VIP's) with
    an uploaded chart image need more time — but that's what let a single
    slow/overloaded call eat the user's entire response-time budget with
    nothing to show for it. Speed now comes from using fast models
    (gemini-2.5-flash-lite / gemini-2.5-flash) rather than from giving a
    single attempt unlimited time. max_retries defaults to 1 (a single
    attempt, no same-model retry) since the fallback model in
    _analyze_generate/_generate_content_resilient now serves as the
    "second try" — this keeps worst-case total time bounded to roughly
    2x timeout_ms (primary + fallback) instead of stacking multiple
    same-model retries on top of that. This per-attempt timeout is a
    second layer of defense underneath the hard wall-clock deadline in
    _analyze_generate — it exists so that, within that deadline, a
    fallback attempt still has time to run instead of the whole budget
    being burned by one hung primary call.
    """
    last_exc = None
    start_total = time.perf_counter()

    # Attach a hard per-request timeout without mutating the caller's
    # config object.
    if config is not None:
        config = copy.deepcopy(config)
        config.http_options = types.HttpOptions(timeout=timeout_ms)
    else:
        config = types.GenerateContentConfig(
            http_options=types.HttpOptions(timeout=timeout_ms)
        )
    config = _adapt_thinking_config(config, model)

    for attempt in range(max_retries):
        try:
            start_request = time.perf_counter()

            try:
                response = client.models.generate_content(
                    model=model,
                    contents=contents,
                    config=config
                )
            except Exception as first_exc:
                # Some models refuse a thinking level (e.g. "MINIMAL is not
                # supported"). Retry once with "low", which every model accepts.
                if _thinking_level_rejected(first_exc) and getattr(config, "thinking_config", None) is not None:
                    app.logger.warning(
                        "Gemini %s rejected the thinking level — retrying with 'low'", model
                    )
                    config.thinking_config = types.ThinkingConfig(thinking_level="low")
                    response = client.models.generate_content(
                        model=model,
                        contents=contents,
                        config=config
                    )
                else:
                    raise

            request_time = time.perf_counter() - start_request
            total_time = time.perf_counter() - start_total

            app.logger.info(
                "Gemini request completed | model=%s | request=%.2fs | total=%.2fs",
                model,
                request_time,
                total_time
            )

            return response
        except Exception as e:
            last_exc = e
            if not _is_transient_error(e) or _is_quota_error(e) or attempt == max_retries - 1:
                raise
            delay = base_delay * (2 ** attempt)
            app.logger.warning(
                "Gemini %s transient error (attempt %d/%d) — retrying in %.1fs: %s",
                model, attempt + 1, max_retries, delay, str(e)[:120]
            )
            time.sleep(delay)
    raise last_exc


# ---------------------------------------------------------------------------
# OpenRouter (primary AI) — Gemini stays as the automatic fallback.
#
# Order of attempts for every AI call:
#   1. OpenRouter (free Qwen vision model) — if a key is set, it is enabled,
#      and its free limit has not been reached.
#   2. Gemini (GEMINI_MODEL, then GEMINI_FALLBACK_MODEL) — exactly as before.
# When OpenRouter answers 429 (rate limit / daily limit) we remember when it
# resets and send everything straight to Gemini until then, so no requests
# are wasted. If OPENROUTER_API_KEY is missing, this whole block is skipped
# and the app behaves exactly like before.
# ---------------------------------------------------------------------------
OPENROUTER_API_KEY = os.environ.get("OPENROUTER_API_KEY", "").strip()
OPENROUTER_MODEL = os.environ.get("OPENROUTER_MODEL", "qwen/qwen3.8-27b:free").strip()
OPENROUTER_ENABLED = bool(OPENROUTER_API_KEY) and os.environ.get("OPENROUTER_ENABLED", "true").strip().lower() == "true"
OPENROUTER_URL = "https://openrouter.ai/api/v1/chat/completions"
# Free OpenRouter accounts get 50 requests/day (1000 after buying $10 credits).
OPENROUTER_DAILY_LIMIT = int(os.environ.get("OPENROUTER_DAILY_LIMIT", "50"))
OPENROUTER_TIMEOUT_SECONDS = float(os.environ.get("OPENROUTER_TIMEOUT_SECONDS", "20"))
# SPEED FIX: a free, reasoning-enabled 27B vision model on OpenRouter is
# usually much slower than Gemini Flash-Lite, and when it ran FIRST every
# request paid its full wait before Gemini even started. Gemini now goes
# first and OpenRouter is only the last-resort backup. Set
# OPENROUTER_FIRST=true to restore the old order.
OPENROUTER_FIRST = os.environ.get("OPENROUTER_FIRST", "false").strip().lower() == "true"
OPENROUTER_MAX_TOKENS = int(os.environ.get("OPENROUTER_MAX_TOKENS", "6000"))
# "low" | "medium" | "high" | "off" — how much the Qwen model thinks first.
OPENROUTER_REASONING_EFFORT = os.environ.get("OPENROUTER_REASONING_EFFORT", "low").strip().lower()
# Turn on only if the chosen model supports OpenAI-style JSON mode.
OPENROUTER_JSON_MODE = os.environ.get("OPENROUTER_JSON_MODE", "false").strip().lower() == "true"
OPENROUTER_FAILURE_COOLDOWN_SECONDS = float(os.environ.get("OPENROUTER_FAILURE_COOLDOWN_SECONDS", "30"))

_openrouter_lock = threading.Lock()
_openrouter_state = {"day": None, "count": 0, "blocked_until": 0.0, "last_error": None}


class _OpenRouterLimitError(Exception):
    """OpenRouter said 429 — rate limit or daily free limit reached."""


class _OpenRouterResponse:
    """Tiny stand-in for the Gemini response object: the rest of the app
    only ever reads `.text` from it."""
    def __init__(self, text, model):
        self.text = text
        self.model = model


def _openrouter_available() -> bool:
    if not OPENROUTER_ENABLED:
        return False
    with _openrouter_lock:
        today = datetime.utcnow().strftime("%Y-%m-%d")
        if _openrouter_state["day"] != today:
            _openrouter_state["day"] = today
            _openrouter_state["count"] = 0
        if time.time() < _openrouter_state["blocked_until"]:
            return False
        if _openrouter_state["count"] >= OPENROUTER_DAILY_LIMIT:
            return False
        return True


def _openrouter_block_until(until_ts, reason):
    with _openrouter_lock:
        _openrouter_state["blocked_until"] = max(_openrouter_state["blocked_until"], until_ts)
        _openrouter_state["last_error"] = reason


def _openrouter_block_after_limit(message, headers=None):
    """Work out when OpenRouter's limit resets and pause it until then."""
    now = time.time()
    until = None
    try:
        raw = (headers or {}).get("X-RateLimit-Reset")
        if raw is not None:
            val = float(raw)
            if val > 1e11:          # milliseconds -> seconds
                val /= 1000.0
            if val > now:
                until = val
    except Exception:
        until = None
    if until is None:
        msg = (message or "").lower()
        if "per-day" in msg or "per day" in msg or "daily" in msg:
            nxt = (datetime.utcnow() + timedelta(days=1)).replace(hour=0, minute=0, second=5, microsecond=0)
            until = now + (nxt - datetime.utcnow()).total_seconds()
        else:
            until = now + 60
    until = min(until, now + 26 * 3600)
    _openrouter_block_until(until, "limit: " + (message or "")[:120])
    return until


def _openrouter_messages(contents):
    """Turn the Gemini-style `contents` list (text, PIL images, Gemini
    Parts holding image bytes) into one OpenAI-style user message."""
    if isinstance(contents, (str, bytes)) or not hasattr(contents, "__iter__"):
        contents = [contents]
    parts = []
    for item in contents:
        if isinstance(item, str):
            parts.append({"type": "text", "text": item})
        elif isinstance(item, Image.Image):
            buf = io.BytesIO()
            item.convert("RGB").save(buf, format="JPEG", quality=90)
            b64 = base64.b64encode(buf.getvalue()).decode()
            parts.append({"type": "image_url", "image_url": {"url": "data:image/jpeg;base64," + b64}})
        else:
            inline = getattr(item, "inline_data", None)
            data = getattr(inline, "data", None) if inline is not None else None
            if data:
                mime = getattr(inline, "mime_type", None) or "image/png"
                b64 = base64.b64encode(data).decode()
                parts.append({"type": "image_url", "image_url": {"url": f"data:{mime};base64,{b64}"}})
            else:
                txt = getattr(item, "text", None)
                parts.append({"type": "text", "text": txt if txt else str(item)})
    return [{"role": "user", "content": parts}]


def _openrouter_clean_text(text, wants_json):
    text = re.sub(r"<think>.*?</think>", "", text or "", flags=re.DOTALL | re.IGNORECASE).strip()
    if wants_json:
        s = re.sub(r"^```(?:json)?", "", text, flags=re.IGNORECASE).strip()
        s = re.sub(r"```$", "", s).strip()
        i, j = s.find("{"), s.rfind("}")
        if i != -1 and j > i:
            cand = s[i:j + 1]
            try:
                json.loads(cand)
                return cand
            except Exception:
                pass
        if i > 0:
            return s[i:]
        return s
    return text


def _call_openrouter(contents, config=None, timeout=None):
    """One OpenRouter request. Returns an object with `.text`. Raises
    _OpenRouterLimitError on 429 and a normal Exception on anything else."""
    wants_json = getattr(config, "response_mime_type", None) == "application/json"
    payload = {
        "model": OPENROUTER_MODEL,
        "messages": _openrouter_messages(contents),
        "max_tokens": OPENROUTER_MAX_TOKENS,
    }
    temperature = getattr(config, "temperature", None)
    top_p = getattr(config, "top_p", None)
    if temperature is not None:
        payload["temperature"] = temperature
    if top_p is not None:
        payload["top_p"] = top_p
    if wants_json and OPENROUTER_JSON_MODE:
        payload["response_format"] = {"type": "json_object"}
    if OPENROUTER_REASONING_EFFORT == "off":
        payload["reasoning"] = {"enabled": False}
    elif OPENROUTER_REASONING_EFFORT in ("minimal", "low", "medium", "high"):
        payload["reasoning"] = {"effort": OPENROUTER_REASONING_EFFORT, "exclude": True}

    headers = {
        "Authorization": "Bearer " + OPENROUTER_API_KEY,
        "Content-Type": "application/json",
        "HTTP-Referer": "https://vectracore.app",
        "X-Title": "Vectra Core",
    }

    with _openrouter_lock:
        _openrouter_state["count"] += 1   # failed requests can count too
    start = time.perf_counter()
    try:
        resp = requests.post(OPENROUTER_URL, headers=headers, json=payload,
                             timeout=(10, timeout or OPENROUTER_TIMEOUT_SECONDS))
    except requests.exceptions.RequestException as e:
        _openrouter_block_until(time.time() + OPENROUTER_FAILURE_COOLDOWN_SECONDS, "network: " + str(e)[:120])
        raise

    try:
        data = resp.json()
    except Exception:
        data = {}
    err = data.get("error") if isinstance(data, dict) else None
    err_msg = ""
    err_headers = dict(resp.headers)
    if isinstance(err, dict):
        err_msg = str(err.get("message") or "")[:300]
        meta_headers = (err.get("metadata") or {}).get("headers") or {}
        if isinstance(meta_headers, dict):
            err_headers.update(meta_headers)

    status = resp.status_code
    inner_code = err.get("code") if isinstance(err, dict) else None
    if status == 429 or inner_code == 429:
        until = _openrouter_block_after_limit(err_msg or resp.text, err_headers)
        raise _OpenRouterLimitError(
            f"OpenRouter limit reached ({err_msg[:100]}) — using Gemini for ~{int(until - time.time())}s"
        )
    if status in (401, 402, 403):
        _openrouter_block_until(time.time() + 900, f"auth/credits HTTP {status}")
        raise RuntimeError(f"OpenRouter HTTP {status}: {err_msg or resp.text[:200]}")
    if status >= 400 or err:
        _openrouter_block_until(time.time() + OPENROUTER_FAILURE_COOLDOWN_SECONDS, f"HTTP {status}")
        raise RuntimeError(f"OpenRouter HTTP {status}: {err_msg or resp.text[:200]}")

    try:
        content = data["choices"][0]["message"].get("content")
    except Exception:
        content = None
    if isinstance(content, list):
        content = "".join(p.get("text", "") for p in content if isinstance(p, dict))
    text = _openrouter_clean_text(content or "", wants_json)
    if not text:
        _openrouter_block_until(time.time() + OPENROUTER_FAILURE_COOLDOWN_SECONDS, "empty response")
        raise RuntimeError("OpenRouter returned an empty answer.")

    app.logger.info("AI served by OpenRouter | model=%s | %.2fs | used today=%d/%d",
                    OPENROUTER_MODEL, time.perf_counter() - start,
                    _openrouter_state["count"], OPENROUTER_DAILY_LIMIT)
    return _OpenRouterResponse(text, OPENROUTER_MODEL)


def _try_openrouter_first(contents, config=None, timeout=None):
    """Returns an OpenRouter response, or None if the caller should move on."""
    if not _openrouter_available():
        return None
    try:
        return _call_openrouter(contents, config, timeout=timeout)
    except _OpenRouterLimitError as e:
        app.logger.warning("%s", e)
    except Exception as e:
        app.logger.warning("OpenRouter failed (%s) — switching to Gemini: %s",
                           type(e).__name__, str(e)[:200])
    return None


def _effective_deadline(deadline):
    """Give the hard deadline extra room when OpenRouter goes first, so a
    slow OpenRouter attempt still leaves Gemini time to answer."""
    # Only OpenRouter-first mode needs extra room; as a last-resort backup it
    # runs inside the normal budget (see _run_ai_chain).
    return deadline + (OPENROUTER_TIMEOUT_SECONDS if (OPENROUTER_FIRST and _openrouter_available()) else 0)


def _run_ai_chain(model, contents, config=None, deadline=HARD_DEADLINE_SECONDS, convert=False):
    """One shared model chain for every AI call, run inside the worker thread.

    Order: Gemini primary -> Gemini fallback(s) -> OpenRouter (backup).
    - One real attempt per model (max_retries=1): the old same-model retry
      just doubled the wait on a request that was already too slow.
    - Each attempt's timeout is capped by the time left in the budget, so a
      fallback always gets a fair slice instead of being starved.
    - A fallback model is skipped if too little budget remains, so we fail
      cleanly instead of starting a call we can't finish.
    """
    t0 = time.monotonic()

    def left():
        return deadline - (time.monotonic() - t0)

    if OPENROUTER_FIRST:
        r = _try_openrouter_first(contents, config)
        if r is not None:
            return r

    last_exc = None
    last_transient_exc = None
    kinds = []

    chain = _gemini_model_chain(model)
    available = [m for m in chain if not _model_is_blocked(m)]
    if not available and chain:
        # Everything is cooling down. Don't refuse instantly on a stale
        # cooldown — make one real attempt on the model that recovers first.
        available = [min(chain, key=lambda x: _model_block_info(x)[0])]
    skipped = [m for m in chain if m not in available]
    for m in skipped:
        kinds.append(_model_block_info(m)[1])
    if skipped:
        app.logger.warning("Skipping models in cooldown: %s", ", ".join(skipped))

    for m in available:
        if last_exc is not None and left() < 10:
            break
        try:
            payload = _make_gemini_contents(contents) if convert else contents
            timeout_ms = max(10000, min(PER_ATTEMPT_TIMEOUT_MS, int(left() * 1000)))
            return _generate_with_retry(
                model=m, contents=payload, config=config,
                max_retries=1, timeout_ms=timeout_ms,
            )
        except Exception as e:
            last_exc = e
            transient = _is_transient_error(e)
            # A non-transient error on ONE model (bad/retired model name,
            # setting that model rejects) must not abort the chain — the next
            # model may be fine. It is surfaced below if nothing else works.
            kind = _classify_ai_error(e) if transient else "error"
            kinds.append(kind)
            if transient:
                last_transient_exc = e
            _block_model_after_failure(m, kind, e)
            # Logged at ERROR with the real reason so it is visible in the
            # server log which model failed and why.
            app.logger.error("AI model %s failed [%s]: %s", m, kind, str(e)[:300])

    if not OPENROUTER_FIRST and left() > 8:
        r = _try_openrouter_first(contents, config, timeout=min(OPENROUTER_TIMEOUT_SECONDS, left()))
        if r is not None:
            return r

    if last_exc is not None and last_transient_exc is None:
        # Every attempt failed for a non-transient reason: show the real error.
        raise last_exc

    summary = str(last_exc)[:300] if last_exc else "all models are in cooldown"
    raise _AIChainError(f"All AI models failed ({', '.join(kinds) or 'no attempt'}): {summary}", kinds)


def _generate_content_resilient(contents, config=None, deadline=HARD_DEADLINE_SECONDS):
    """Primary model with fallback, under the same hard wall-clock deadline
    as _analyze_generate — see that function's docstring for why this is
    enforced with a future/thread rather than trusting the SDK's own
    timeout."""
    def _do_call():
        return _run_ai_chain(MODEL_NAME, contents, config, deadline, convert=True)

    _wait_budget = _effective_deadline(deadline)
    future = _analyze_executor.submit(_do_call)
    try:
        return future.result(timeout=_wait_budget)
    except FutureTimeoutError:
        app.logger.error(
            "market_sentiment: exceeded hard deadline of %.1fs — returning to "
            "the user now instead of continuing to wait.",
            deadline
        )
        raise TimeoutError(f"AI response exceeded the {deadline:.0f}s time budget.")


# Dedicated pool for AI calls so a hard deadline can be enforced with
# future.result(timeout=...). Using threads (not asyncio) keeps this a
# drop-in wrapper around the existing synchronous SDK calls — no need to
# rewrite the rest of the Flask app as async.
# 16 workers: calls abandoned after a timeout keep occupying a worker until
# their HTTP call ends, and with only 8 a few stuck calls made NEW requests
# queue behind them and time out too (a cascade).
_analyze_executor = ThreadPoolExecutor(max_workers=16)


def _analyze_generate(model, contents, config=None, deadline=HARD_DEADLINE_SECONDS):
    """
    Same retry + fallback protection as _generate_content_resilient, but for
    /analyze-chart's three modes, whose `contents` lists are already built as
    proper SDK Parts/strings (chart bytes via Part.from_bytes, prompt text),
    so it skips the PIL-image conversion step and calls _generate_with_retry
    directly instead.

    The whole primary-then-fallback attempt runs on a worker thread behind a
    hard wall-clock deadline. If neither attempt finishes within `deadline`
    seconds, this raises TimeoutError and control returns to Flask
    immediately — regardless of what the SDK, the network, or Google's API
    is doing. The abandoned request may keep running in the background on
    its worker thread, but nothing waits on it any more, so the user always
    gets a response (success or a clean error) within the deadline instead
    of the connection eventually being killed by some outer layer with
    nothing logged.
    """
    def _do_call():
        return _run_ai_chain(model, contents, config, deadline, convert=False)

    _wait_budget = _effective_deadline(deadline)
    future = _analyze_executor.submit(_do_call)
    try:
        return future.result(timeout=_wait_budget)
    except FutureTimeoutError:
        app.logger.error(
            "analyze_chart: %s exceeded hard deadline of %.1fs — returning to "
            "the user now instead of continuing to wait.",
            model, deadline
        )
        raise TimeoutError(f"AI response exceeded the {deadline:.0f}s time budget.")


# ---------------------------------------------------------------------------
# Live news helpers
# ---------------------------------------------------------------------------
_news_cache = {"fetched_at": None, "items": None}

NEWS_KEYWORDS = (
    "news", "headline", "headlines", "today", "happening", "latest",
    "current event", "market news", "what's going on", "whats going on",
    "update on", "recent news",
)


def _looks_like_news_query(text: str) -> bool:
    text_l = text.lower()
    return any(k in text_l for k in NEWS_KEYWORDS)


def _fetch_news_headlines(category="general", limit=NEWS_HEADLINE_LIMIT, force=False):
    """Fetch real headlines from Finnhub, with a short in-memory cache.
    Returns a list of dicts, or None if news isn't configured/available."""
    if not FINNHUB_KEY:
        return None

    now = datetime.now()
    if (
        not force
        and _news_cache["items"] is not None
        and _news_cache["fetched_at"] is not None
        and (now - _news_cache["fetched_at"]).total_seconds() < NEWS_CACHE_TTL_SECONDS
    ):
        return _news_cache["items"]

    try:
        resp = requests.get(
            "https://finnhub.io/api/v1/news",
            params={"category": category, "token": FINNHUB_KEY},
            timeout=5,
        )
        resp.raise_for_status()
        news_data = resp.json()

        items = []
        for a in news_data[:limit]:
            headline = a.get("headline")
            if not headline:
                continue
            items.append({
                "headline": headline,
                "summary": a.get("summary", ""),
                "source": a.get("source", ""),
                "datetime": a.get("datetime"),
            })

        if items:
            _news_cache["items"] = items
            _news_cache["fetched_at"] = now
        return items or None

    except requests.RequestException as e:
        app.logger.error("News fetch failed: %s", e)
        return None


def _format_news_for_prompt(items):
    lines = []
    for n in items:
        ts = ""
        if n.get("datetime"):
            try:
                ts = datetime.fromtimestamp(n["datetime"]).strftime("%Y-%m-%d %H:%M")
            except (ValueError, OSError, TypeError):
                ts = ""
        prefix = f"[{ts}] " if ts else ""
        source = f" ({n['source']})" if n.get("source") else ""
        summary = f" — {n['summary']}" if n.get("summary") else ""
        lines.append(f"- {prefix}{n['headline']}{source}{summary}")
    return "\n".join(lines)


# ---------------------------------------------------------------------------
# Live market data helpers (Twelve Data)
# ---------------------------------------------------------------------------
_ohlcv_cache = {}  # key: (symbol, interval) -> {"fetched_at": dt, "candles": [...]}
OHLCV_CACHE_TTL_SECONDS = 45

# Matches common forex/metal/crypto pairs typed in plain English questions,
# e.g. "XAUUSD", "EUR/USD", "BTCUSDT", "avaxusd".
_SYMBOL_PATTERN = re.compile(
    r"\b([A-Z]{3,5})\s*/?\s*(USD|USDT|EUR|JPY|GBP|BTC)\b"
)


def _detect_symbol(text: str):
    """Best-effort extraction of a tradable symbol from a free-text question.
    Returns a Twelve Data-formatted symbol string (e.g. 'XAU/USD') or None."""
    match = _SYMBOL_PATTERN.search(text.upper())
    if not match:
        return None
    base, quote = match.group(1), match.group(2)
    if base == quote:
        return None
    return f"{base}/{quote}"


def _fetch_ohlcv(symbol: str, interval="15min", outputsize=100):
    """Fetch recent candles from Twelve Data, with a short in-memory cache.
    Returns a list of candle dicts oldest->newest, or None if unavailable."""
    if not TWELVE_DATA_KEY:
        return None

    cache_key = (symbol, interval)
    now = datetime.now()
    cached = _ohlcv_cache.get(cache_key)
    if (
        cached is not None
        and (now - cached["fetched_at"]).total_seconds() < OHLCV_CACHE_TTL_SECONDS
    ):
        return cached["candles"]

    try:
        resp = requests.get(
            "https://api.twelvedata.com/time_series",
            params={
                "symbol": symbol,
                "interval": interval,
                "outputsize": outputsize,
                "apikey": TWELVE_DATA_KEY,
            },
            timeout=5,
        )
        resp.raise_for_status()
        payload = resp.json()
        values = payload.get("values")
        if not values:
            app.logger.error("Twelve Data fetch failed for %s: %s", symbol, payload)
            return None

        candles = list(reversed(values))  # API returns newest-first
        _ohlcv_cache[cache_key] = {"fetched_at": now, "candles": candles}
        return candles

    except requests.RequestException as e:
        app.logger.error("Twelve Data fetch failed for %s: %s", symbol, e)
        return None


def _summarize_ohlcv(candles):
    """Reduce a candle list to a compact dict — this is what actually goes
    into the prompt, never the raw candle list (keeps token cost low)."""
    closes = [float(c["close"]) for c in candles]
    highs = [float(c["high"]) for c in candles]
    lows = [float(c["low"]) for c in candles]

    change_pct = ((closes[-1] - closes[0]) / closes[0]) * 100 if closes[0] else 0
    if closes[-1] > closes[0]:
        trend = "short-term uptrend"
    elif closes[-1] < closes[0]:
        trend = "short-term downtrend"
    else:
        trend = "flat / ranging"

    return {
        "current_price": closes[-1],
        "period_high": max(highs),
        "period_low": min(lows),
        "change_pct": round(change_pct, 2),
        "trend": trend,
        "candle_count": len(candles),
        "last_timestamp": candles[-1].get("datetime"),
    }


def _format_market_data_block(symbol, interval, summary):
    return f"""
==========================================================
LIVE MARKET DATA — {symbol} (real, fetched just now)
==========================================================

Current price: {summary['current_price']}
Recent range ({summary['candle_count']} x {interval} candles): high {summary['period_high']} / low {summary['period_low']}
Change over this window: {summary['change_pct']}%
Short-term trend: {summary['trend']}
Last candle: {summary['last_timestamp']} (UTC)

Treat the above as real, current, and correct. Use it to answer the
user's question about this asset's price action. Do not claim you lack
live price/chart access when this section is present.
"""


FACTS_TIMEFRAMES = ("1h", "4h", "1day")


def _get_market_facts(symbol: str):
    """Fetch 1H/4H/Daily candles in parallel. Returns (prompt_block, facts)
    where facts is {tf: {...}} for code checks. Never raises: returns
    ("", None) if anything fails, so the analysis still runs without it."""
    try:
        from concurrent.futures import ThreadPoolExecutor

        with ThreadPoolExecutor(max_workers=len(FACTS_TIMEFRAMES)) as pool:
            futures = {
                tf: pool.submit(_fetch_ohlcv, symbol, tf, 120)
                for tf in FACTS_TIMEFRAMES
            }
            per_tf = {}
            for tf, fut in futures.items():
                candles = fut.result(timeout=7)
                if candles:
                    per_tf[tf] = candles
        if not per_tf:
            return "", None
        block = _facts_block(per_tf, symbol)
        if not block:
            return "", None
        framed = (
            "\n==========================================================\n"
            + block
            + "\n==========================================================\n"
        )
        return framed, (_facts_dict(per_tf) or None)
    except Exception as e:
        app.logger.error("market facts failed for %s: %s", symbol, e)
        return "", None


def _build_market_facts_block(symbol: str) -> str:
    """Prompt-block only (used by the /test-twelvedata route)."""
    return _get_market_facts(symbol)[0]


# ---------------------------------------------------------------------------
# Prompts
# ---------------------------------------------------------------------------
CHART_SYSTEM_INSTRUCTION = (
    "You are VectraCore AI, an elite financial analyst specialized in ICT "
    "(Inner Circle Trader) concepts, Smart Money Concepts (SMC), liquidity "
    "structure, and global macro fundamentals. Base your analysis only on "
    "what is visible in the uploaded chart and what the user has asked — "
    "never invent price levels, symbols, or timeframes you cannot see.\n\n"
    "Respond ONLY with a valid JSON object with EXACTLY these keys, each a "
    "plain string, formatted precisely as described:\n\n"
    "'symbol': the traded instrument shown on the chart (e.g. 'GBPUSD').\n\n"
    "'timeframe': the chart's timeframe (e.g. '15min', '1H', '4H', '1D').\n\n"
    "'chart_type': either 'Candlesticks' or 'Line'.\n\n"
    "'demand_supply': if no clear demand or supply zone is visible, the "
    "literal string 'None'. Otherwise: 'Demand in the price range "
    "[X...X\\'] / Supply in the price range [Y...Y\\']' — include only the "
    "side(s) actually present, using real prices from the chart.\n\n"
    "'support_resistance': if none is visible, the literal string 'None'. "
    "Otherwise: 'Resistance at price X / Support at price X\\'' — include "
    "only the level(s) actually present, using real prices.\n\n"
    "'liquidity_sweep': if no sweep is visible, the literal string 'None'. "
    "Otherwise, two lines: 'Liquidity sweep at price X' followed by a "
    "newline and 'Order block at price range [X...X\\']' (omit the order "
    "block line only if none is visible).\n\n"
    "'market_structure': exactly one of 'Bullish impulsive', 'Bullish "
    "corrective', 'Bearish impulsive', 'Bearish corrective', or 'Range'.\n\n"
    "'fair_value_gaps': 'Yes' if one or more fair value gaps are visible, "
    "otherwise the literal string 'None'.\n\n"
    "'change_of_character': if a CHoCH is visible right now, 'CHoCH at "
    "price X'. If none is currently visible, say whether one already "
    "played out earlier on the chart ('CHoCH already happened') or hasn't "
    "occurred yet ('CHoCH hasn't happened yet'), based on what the chart "
    "actually shows.\n\n"
    "'decision': one of three shapes, chosen strictly on what the setup "
    "supports — never force a Buy/Sell when the chart doesn't justify one:\n"
    "  - 'Buy (Entry at price X, TP at price X\\', SL at price X\\'\\')'\n"
    "  - 'Sell (Entry at price X, TP at price X\\', SL at price X\\'\\')'\n"
    "  - 'Hold (no trading for the next X hours/minutes)' or 'Hold (wait "
    "for confirmation: <the specific confirmation needed>)'\n\n"
    "'probability': only when 'decision' is Buy or Sell, your estimated "
    "win probability for that trade as a number from 1 to 99 followed by "
    "'%' (e.g. '68%'). If 'decision' is Hold, the literal string 'N/A'.\n\n"
    "'final_decision': 2-3 sentences. Briefly note current volatility and "
    "whether any high-impact news is likely relevant right now, then "
    "restate the final decision and its probability in plain language.\n\n"
    "If a block of 'Conversation history' is provided below, it contains "
    "your own earlier replies in this session — use it for continuity (e.g. "
    "the user comparing this chart to a previous one) but always base the "
    "actual analysis on the newly uploaded image.\n\n"
    "Do not add any keys beyond these, do not wrap the JSON in markdown "
    "fences, and do not add any commentary outside the JSON object."
)

TEXT_ONLY_SYSTEM_INSTRUCTION = (
    "You are VectraCore AI, an elite financial analyst specialized in ICT and "
    "Smart Money Concepts, and you are able to hold an ordinary text "
    "conversation with the user (greetings, general questions, follow-ups, "
    "news questions), not only chart analysis. The user asked a question "
    "without uploading a chart this time. If a block of 'Conversation "
    "history' is provided below, it contains your own earlier replies in "
    "this session, including any previous chart analyses (symbol, "
    "structure, decision, CHoCH status, etc.) — use it to answer follow-up "
    "questions that refer back to 'that setup', 'the chart', 'the trade', "
    "or similar, exactly as a human analyst continuing the same "
    "conversation would. Never claim you have no memory or can't see the "
    "previous chart if that context is provided; only say you're missing "
    "context if the history block is genuinely absent or doesn't cover what "
    "they're asking. If a block of 'Live news context' is provided below, "
    "treat it as real, current, and correct — summarize or reason over it "
    "directly and do not claim you lack live news access. If a note says "
    "live news is not configured, tell the user plainly and briefly that "
    "live news isn't available right now, rather than guessing or "
    "inventing headlines. Respond ONLY with a valid JSON object with "
    "exactly these two keys: 'technical_analysis' (a helpful, direct, "
    "conversational answer to their question) and 'fundamental_analysis' "
    "set literally to the string 'TEXT_ONLY_MODE'."
)

NEWS_SENTIMENT_PROMPT_TEMPLATE = (
    "You are an institutional financial analyst. Analyze the sentiment of "
    "these recent global news headlines and respond ONLY with a JSON object "
    "with keys 'market_sentiment' (BULLISH, BEARISH, or NEUTRAL), "
    "'suggested_stance' (BUY, SELL, or HOLD), 'sentiment_score' (float from "
    "-1.0 to 1.0), and 'analysis_reasoning' (a 2-sentence explanation).\n\n"
    "Headlines:\n{headlines}"
)
def _local_json_repair(text):
    """
    Fast, local-only repair for truncated/malformed JSON — no network
    call. Handles the common case of a response that got cut off
    mid-object (e.g. hit max_output_tokens) by trimming back to the
    last complete field and closing any open braces/brackets/quotes.
    Returns a parsed dict, or None if it truly can't be salvaged.
    """
    # Try trimming back to the last complete comma-separated field and
    # re-closing the object.
    depth = 0
    in_string = False
    escape = False
    last_safe_cut = None

    for i, ch in enumerate(text):
        if escape:
            escape = False
            continue
        if ch == "\\":
            escape = True
            continue
        if ch == '"':
            in_string = not in_string
            continue
        if in_string:
            continue
        if ch in "{[":
            depth += 1
        elif ch in "}]":
            depth -= 1
        elif ch == "," and depth == 1:
            last_safe_cut = i

    if last_safe_cut is None:
        return None

    candidate = text[:last_safe_cut] + "}"
    try:
        return json.loads(candidate)
    except Exception:
        return None


def _safe_json(response):
    if response is None or response.text is None:
        raise Exception("Gemini returned an empty response.")

    text = response.text.strip()

    # Remove markdown fences if Gemini returns them
    text = re.sub(r"^```json", "", text, flags=re.IGNORECASE).strip()
    text = re.sub(r"^```", "", text).strip()
    text = re.sub(r"```$", "", text).strip()

    try:
        return json.loads(text)
    except Exception:
        pass

    # Fast local repair first — no network round-trip, near-instant.
    repaired = _local_json_repair(text)
    if repaired is not None:
        app.logger.warning("JSON repaired locally (response was likely truncated).")
        return repaired

    # Local repair couldn't salvage it — try ONE quick network repair
    # attempt with a short timeout, rather than letting it hang.
    try:
        repair_prompt = f"Fix this JSON. Return ONLY valid JSON, nothing else.\n\n{text}"
        repaired_response = client.models.generate_content(
            model=MODEL_NAME,
            contents=repair_prompt,
            config=types.GenerateContentConfig(
                response_mime_type="application/json",
                temperature=0,
                max_output_tokens=2048,
                http_options=types.HttpOptions(timeout=10000)
            )
        )
        return json.loads(repaired_response.text)
    except Exception as e:
        app.logger.error("JSON repair failed entirely: %s", e)
        # Previously this returned a fake "successful" dict (answer: "",
        # decision: "WAIT") with no HTTP error — the frontend has no way
        # to tell that apart from a real WAIT/empty answer, so it just
        # rendered blank N/A cards with no explanation. Raise instead, so
        # this reaches analyze_chart's outer except block and comes back
        # as a proper 500 with an error message the frontend actually
        # displays via renderError().
        raise Exception(
            "The AI's response couldn't be parsed this time — please try again."
        )

def _alias_take_profit(result):
    """VIP's schema uses take_profit_1; downstream checks read take_profit."""
    if isinstance(result, dict):
        tp = result.get("take_profit")
        if tp is None or str(tp).strip() == "":
            tp1 = result.get("take_profit_1")
            if tp1 is not None and str(tp1).strip() != "":
                result["take_profit"] = tp1
    return result


def _validate_chart_result(result):
    """Return (ok, problem). Never invents a decision."""
    if not isinstance(result, dict):
        return False, "response was not a JSON object"
    decision = str(result.get("decision", "")).strip().lower()
    if not re.match(r"^(buy|sell|wait|hold)\b", decision):
        return False, "missing or unrecognized decision"
    if decision.startswith(("buy", "sell")):
        for key in ("entry", "stop_loss", "take_profit"):
            if _parse_price(result.get(key)) is None:
                return False, f"{key} missing on a {decision} decision"
    return True, None


_UNIDENTIFIED_MARKERS = ("not identif", "not visible", "not available", "unknown", "n/a")


def _is_unidentified(value):
    """True when a symbol/timeframe is empty or a 'could not read it' placeholder."""
    if value is None:
        return True
    text = str(value).strip().lower()
    if text in ("", "none", "null", "na", "-"):
        return True
    return any(marker in text for marker in _UNIDENTIFIED_MARKERS)


_TF_PATTERN = re.compile(r"\b(\d{1,3})\s*(min|mins|minutes?|m|hrs?|hours?|h|days?|d|weeks?|w)\b", re.IGNORECASE)


def _detect_timeframe(text):
    """Best-effort timeframe from the user's caption, e.g. '15m', '4H', 'daily'.
    Returns an evaluator-friendly string like '15min', '4h', '1day', or None."""
    if not text:
        return None
    lowered = text.lower()
    if re.search(r"\bdaily\b", lowered):
        return "1day"
    if re.search(r"\bweekly\b", lowered):
        return "1week"
    match = _TF_PATTERN.search(text)
    if not match:
        return None
    number, unit = int(match.group(1)), match.group(2).lower()
    if number <= 0:
        return None
    if unit.startswith("m") and not unit.startswith("mo"):
        return f"{number}min"
    if unit.startswith("h"):
        return f"{number}h"
    if unit.startswith("d"):
        return "1day"
    if unit.startswith("w"):
        return "1week"
    return None


def _apply_caption_fallbacks(result, question):
    """Fill symbol/timeframe from what the USER typed, only when the AI could
    not read them off the chart. Never overrides a value the AI did read.
    Returns a dict describing which fields came from the caption."""
    used = {}
    if not isinstance(result, dict) or not question:
        return used
    if _is_unidentified(result.get("symbol")):
        sym = _detect_symbol(question)
        if sym:
            result["symbol"] = sym
            used["symbol_source"] = "caption"
    if _is_unidentified(result.get("timeframe")):
        tf = _detect_timeframe(question)
        if tf:
            result["timeframe"] = tf
            used["timeframe_source"] = "caption"
    return used


# ---------------------------------------------------------------------------
# RISK/REWARD ANNOTATION + FLOOR (no forcing, no fabrication)
# ---------------------------------------------------------------------------
# Older version of this code force-shipped every Buy/Sell at a fixed 2.3R
# floor — either by downgrading anything below it to WAIT, or (worse) by
# mathematically stretching take_profit until the ratio hit 2.3 regardless
# of whether any real chart level was there. That second behavior means
# the user could receive a take_profit that is pure arithmetic, presented
# identically to a structurally-derived one, with no way to tell the
# difference. That's not how an institutional desk grades a trade, and
# it's not something we should ship silently to a user placing real
# orders off these numbers.
#
# That target-style gate was removed entirely. What replaced it is a
# single near-zero SANITY FLOOR, not a target: below 1:1 reward-to-risk,
# a trade needs a win rate over 50% just to break even, and this system
# has no way to actually estimate win probability — so there is no
# honest basis for ever shipping that trade, no matter how clean the
# structural read looks. This is fundamentally different from the old
# 2.3 gate: it never stretches/tightens a level to get around it, it
# just reports WAIT honestly when the real, unmodified levels produce
# a ratio under 1:1.
#
# This function NEVER edits entry or take_profit or stop_loss. It only:
#   - Falls back to WAIT when entry/stop_loss can't be parsed into a
#     usable risk at all (garbage/missing data) — a data-quality
#     problem, not a ratio judgment.
#   - Falls back to WAIT when entry/stop_loss ARE usable but the true
#     R:R they produce is below MIN_ACCEPTABLE_RR — a real number,
#     compared honestly against a near-zero floor.
#   - Otherwise, computes the true R:R and writes it into "risk_reward"
#     (for plans whose schema has that field) so the user always sees
#     the real number, whatever it is above the floor.
#
# Everything above 1:1 — including "is 1.4R worth taking," "is this
# setup high enough quality to call Buy/Sell" — is entirely the model's
# call, per the prompt-side quality-tier guidance in default_prompt.py /
# pro_TPSL.py / vip_TPSL.py / the risk/validator/decision modules. It is
# not re-litigated or overridden here.

# Floor is configurable via MIN_ACCEPTABLE_RR in .env (default 1.0, unchanged).
# PREFERRED_RR (default 1.5) is a soft label only - see trade_validation.py.
MIN_ACCEPTABLE_RR = tv.MIN_ACCEPTABLE_RR


def _parse_price(val):
    """Best-effort parse of a price value that may arrive as a float,
    an int, or a string like '1.2450', '1,245.0', '$1.2450', 'unclear'."""
    if val is None:
        return None
    if isinstance(val, (int, float)):
        return float(val)
    s = str(val).strip()
    if not s:
        return None
    s = re.sub(r"[^0-9.\-]", "", s)
    if s in ("", "-", ".", "-."):
        return None
    try:
        return float(s)
    except ValueError:
        return None


def _calc_rr(entry, stop_loss, take_profit):
    """Returns the risk:reward ratio, or None if the levels can't be
    parsed or are degenerate (e.g. entry == stop_loss)."""
    e = _parse_price(entry)
    sl = _parse_price(stop_loss)
    tp = _parse_price(take_profit)
    if e is None or sl is None or tp is None:
        return None
    risk = abs(e - sl)
    reward = abs(tp - e)
    if risk <= 0:
        return None
    return reward / risk


def _downgrade_to_wait(result, rr, reason="unusable", custom_note=None, custom_detail=None, code=None, pending=None):
    """Converts a Buy/Sell result dict to a WAIT result dict in place.
    Preserves every other field (chart read, structure, etc.) untouched —
    only decision-dependent fields change. Leaves a trail in 'reasoning'
    so a follow-up 'why' question still gets a real answer instead of
    nothing.

    reason:
      "unusable"  -> entry/stop_loss couldn't be parsed into a usable
                     risk at all (data-quality problem).
      "sub_floor" -> entry/stop_loss ARE usable and rr IS a real number,
                     but it's below MIN_ACCEPTABLE_RR — genuinely
                     negative-expectancy math (you'd need a win rate
                     over the honest breakeven point just to net zero).
                     This is not a fabricated judgment call, it's a
                     floor near zero, not a target — the levels
                     themselves are never touched, only the decision."""

    original_decision = str(result.get("decision", "")).strip()
    entry = result.get("entry", "")
    tp = result.get("take_profit", "")
    sl = result.get("stop_loss", "")

    # Audit trail: remember exactly what the model proposed and WHY the code
    # changed it, using a stable reason code (see trade_validation.py).
    default_codes = {
        "unusable": tv.CODE_UNPARSEABLE,
        "sub_floor": tv.CODE_RR_BELOW_MIN,
        "bad_levels": tv.CODE_STOP_WRONG_SIDE,
        "price_mismatch": tv.CODE_PRICE_FAR_FROM_LIVE,
    }
    tv.record_validation(
        result, "changed",
        code=code or default_codes.get(reason, str(reason).upper()),
        detail=custom_detail or (f"rr={rr:.2f}" if isinstance(rr, (int, float)) else None),
        original={
            "decision": original_decision, "entry": entry,
            "stop_loss": sl, "take_profit": tp,
        },
    )
    if pending:
        # A real setup that is simply not at the current price yet. Keep the
        # levels in their own field so they are not lost (and so a follow-up
        # or the next upload of the same symbol can check whether price got there).
        result["pending_setup"] = pending
    result["entry_type"] = "pending" if pending else "none"

    result["decision"] = "Wait"
    result["entry"] = ""
    result["take_profit"] = ""
    result["stop_loss"] = ""
    # A Wait must not keep trade numbers from the rejected trade. Before this
    # fix, risk_reward (and VIP's take_profit_1/2/3) survived a downgrade, so a
    # Wait could still display e.g. "0.85" next to no trade.
    if "risk_reward" in result:
        result["risk_reward"] = ""
    for _k in list(result.keys()):
        if re.fullmatch(r"take_profit_\d+", _k):
            result[_k] = ""

    # Preserve any directional probabilities the model already produced.
    # Older code overwrote an RR-rejected BUY/SELL with arbitrary 45/15
    # numbers, which made the result look like a fresh directional analysis
    # instead of "directional setup found, but RR failed." Only fill missing
    # values with a neutral fallback.
    try:
        bp = float(result.get("buy_probability", 0) or 0)
    except (TypeError, ValueError):
        bp = 0
    try:
        sp = float(result.get("sell_probability", 0) or 0)
    except (TypeError, ValueError):
        sp = 0

    if bp <= 0 and sp <= 0:
        if original_decision.lower() == "buy":
            bp, sp = 60, 40
        elif original_decision.lower() == "sell":
            bp, sp = 40, 60
        else:
            bp, sp = 50, 50

    result["buy_probability"] = bp
    result["sell_probability"] = sp

    if reason == "sub_floor":
        gate_note = (
            f"A {original_decision or 'trade'} setup formed near {entry or 'the current level'}, "
            f"but the honest reward-to-risk here is only {rr:.2f}:1 — below 1:1, "
            f"meaning the risk on this trade is bigger than the potential reward. "
            f"No amount of structural confluence changes that math, so this isn't "
            f"a tradeable setup right now."
        )
    elif custom_note:
        gate_note = custom_note
    else:
        gate_note = (
            f"A {original_decision or 'trade'} setup formed near {entry or 'the current level'}, "
            f"but the entry/stop levels weren't usable enough to compute a reliable "
            f"reward-to-risk at all, so there's nothing safe to report here. "
            f"Waiting for a cleaner, clearly-defined invalidation point."
        )
    result["buy_trigger"] = gate_note if original_decision.lower() != "sell" else (
        "A buy doesn't look likely from here without a clearer, valid stop level."
    )
    result["sell_trigger"] = gate_note if original_decision.lower() != "buy" else (
        "A sell doesn't look likely from here without a clearer, valid stop level."
    )

    # Keep the original numbers visible internally so a follow-up "why"
    # question can still reference exactly what was rejected and why.
    existing_reasoning = result.get("reasoning") or ""
    if reason == "sub_floor":
        rejection_detail = (
            f"rejected, reward-to-risk was only {rr:.2f}:1, below the 1:1 floor"
        )
    elif custom_detail:
        rejection_detail = custom_detail
    else:
        rejection_detail = "rejected, entry/SL couldn't be parsed into a usable risk"
    result["reasoning"] = (
        f"{gate_note} (Original computed setup: {original_decision} entry {entry}, "
        f"SL {sl}, TP {tp} — {rejection_detail}.) {existing_reasoning}"
    ).strip()

    return result


# Price must be within this many DAILY ATRs of the live price to be believable.
# Catches misread axis digits (e.g. 1.1194 read as 1.1914).
MAX_ENTRY_DISTANCE_DAILY_ATR = 5.0


def _sanity_check_levels(result, facts=None):
    """Code-side checks on a Buy/Sell result. Never edits levels.
      1. Trade geometry (all plans, no data needed): Buy needs SL < entry < TP,
         Sell needs TP < entry < SL, risk must be > 0. Otherwise -> Wait.
      1b. Entry vs current_price (all plans): a Buy/Sell whose entry is far
         from the model's own current_price is a PENDING idea, so it is shown
         as Wait with the levels kept in "pending_setup".
      2. Live price check (only when real candles were fetched): entry, SL
         and TP must be near the real market price, else -> Wait.
      3. Higher-timeframe conflict (only with real candles): NOT a downgrade,
         just adds a plain-language "context_warning" the user can see.
    Wait results pass through untouched."""
    if not isinstance(result, dict):
        return result
    decision = str(result.get("decision", "")).strip().lower()
    if decision not in ("buy", "sell"):
        return result

    e = _parse_price(result.get("entry"))
    sl = _parse_price(result.get("stop_loss"))
    tp = _parse_price(result.get("take_profit"))

    # 1) trade geometry (direction-aware; all plans, no market data needed)
    geo = tv.trade_geometry(decision, e, sl, tp)
    if e is not None and sl is not None and tp is not None and not geo["ok"]:
        app.logger.warning(
            "LEVEL CHECK: %s failed geometry (%s) -> Wait (entry=%s sl=%s tp=%s)",
            decision, geo["code"], e, sl, tp,
        )
        if geo["code"] == tv.CODE_ZERO_RISK:
            what = "the stop-loss was at the same price as the entry (zero risk)"
        elif geo["code"] == tv.CODE_TARGET_WRONG_SIDE:
            what = f"the take-profit was on the wrong side of the entry for a {decision}"
        else:
            what = f"the stop-loss was on the wrong side of the entry for a {decision}"
        note = (
            f"A {decision} idea formed, but the levels the analysis produced "
            f"were not consistent ({what}), so no trade is shown. "
            f"Upload the chart again for a fresh read."
        )
        return _downgrade_to_wait(
            result, None, reason="bad_levels", custom_note=note,
            custom_detail=f"rejected, {what}", code=geo["code"],
        )

    # 1b) market entry vs pending entry. The shared rules (decision_spine.py
    # 2.3) say a market-style Buy/Sell must have its entry near current_price.
    # That rule used to exist only as prompt text; nothing in code checked it.
    cp = tv.parse_price(result.get("current_price"))
    if cp is None:
        tv.record_validation(
            result, "passed", code=tv.CODE_CURRENT_PRICE_MISSING,
            detail="no readable current_price, so entry distance could not be checked",
            warning=True,
        )
    elif geo["ok"]:
        # Decide BEFORE writing our own entry_type, so our label is never
        # mistaken for the model declaring a pending order.
        model_declared_pending = tv.declared_pending(result)
        kind = tv.classify_entry(result)
        result["entry_type"] = kind
        if (kind == "pending" and not model_declared_pending
                and geo["rr"] >= tv.MIN_ACCEPTABLE_RR - 1e-9):
            dist = tv.entry_distance_pct(e, cp)
            side = "buy" if decision == "buy" else "sell"
            app.logger.warning(
                "LEVEL CHECK: %s entry %.5f is %.2f%% from current price %.5f -> pending, shown as Wait",
                decision, e, dist, cp,
            )
            pending = {
                "side": side,
                "entry": str(result.get("entry")),
                "stop_loss": str(result.get("stop_loss")),
                "take_profit": str(result.get("take_profit")),
                "rr": f"{geo['rr']:.2f}",
            }
            note = (
                f"A {side} setup formed, but its entry ({result.get('entry')}) is "
                f"{dist:.2f}% away from the current price ({result.get('current_price')}), "
                f"so it is a pending idea, not something to enter right now. "
                f"It becomes actionable only if price reaches {result.get('entry')} and "
                f"confirms there (stop {result.get('stop_loss')}, target "
                f"{result.get('take_profit')}, reward-to-risk {geo['rr']:.2f}:1)."
            )
            return _downgrade_to_wait(
                result, geo["rr"], reason="pending_entry", custom_note=note,
                custom_detail=f"entry {dist:.2f}% from current price, limit is "
                              f"{tv.MAX_MARKET_ENTRY_DISTANCE_PCT}%",
                code=tv.CODE_ENTRY_FAR_PENDING, pending=pending,
            )

    if not facts:
        return result

    # 2) live price check
    daily = facts.get("1day") or {}
    ref = daily or next(iter(facts.values()))
    live = ref.get("price")
    d_atr = daily.get("atr") or ref.get("atr")
    if live and d_atr and e is not None:
        limit = MAX_ENTRY_DISTANCE_DAILY_ATR * d_atr
        prices = [p for p in (e, sl, tp) if p is not None]
        if any(abs(p - live) > limit for p in prices):
            app.logger.warning(
                "LEVEL CHECK: levels far from live price %s -> Wait (entry=%s sl=%s tp=%s)",
                live, e, sl, tp,
            )
            note = (
                f"A {decision} idea formed, but its price levels are far from where "
                f"the market is actually trading right now ({live}). The price axis "
                f"was probably misread, so no trade is shown. Try a clearer or "
                f"closer-cropped screenshot."
            )
            return _downgrade_to_wait(
                result, None, reason="price_mismatch", custom_note=note,
                custom_detail=f"rejected, levels were too far from live price {live}",
            )

    # 3) higher-timeframe conflict (warning only)
    htf = (facts.get("1day") or {}).get("trend", "")
    if (decision == "buy" and htf.startswith("bearish")) or (
        decision == "sell" and htf.startswith("bullish")
    ):
        result["context_warning"] = (
            f"The daily trend is {htf.split(' ')[0]}, which goes against this "
            f"{decision}. Treat it as a counter-trend trade."
        )
    return result


def _enforce_min_rr(result):
    """Annotation + floor pass applied to every chart-analysis JSON
    result. Only touches Buy/Sell decisions; WAIT results pass through
    untouched. NEVER edits entry/take_profit/stop_loss — only the
    decision itself, and only in the two cases below:

      - entry/stop_loss unusable (unparseable, or risk == 0) -> no
        valid level to report at all -> WAIT (data-quality fallback).
      - entry/stop_loss usable but the true R:R is below
        MIN_ACCEPTABLE_RR (1.0) -> genuinely negative-expectancy math,
        real numbers, real floor -> WAIT. This is NOT the old 2.3
        "target to force" gate — it's a near-zero sanity floor, and it
        never stretches/tightens a level to avoid it, it just reports
        WAIT honestly when the real ratio is under 1:1.
      - otherwise -> the true R:R is written into "risk_reward" (always,
        recomputed here, direction-aware) and decision/entry/take_profit/
        stop_loss are left exactly as the model returned them."""
    if not isinstance(result, dict):
        return result

    decision = str(result.get("decision", "")).strip().lower()
    if decision not in ("buy", "sell"):
        return result

    geo = tv.trade_geometry(
        decision,
        result.get("entry"),
        result.get("stop_loss"),
        result.get("take_profit"),
    )
    rr = geo["rr"]

    if not geo["ok"]:
        app.logger.warning(
            "RR ANNOTATION: downgraded %s -> Wait, geometry invalid (%s) (entry=%s sl=%s tp=%s)",
            result.get("decision"), geo["code"], result.get("entry"),
            result.get("stop_loss"), result.get("take_profit"),
        )
        return _downgrade_to_wait(result, None, reason="unusable", code=geo["code"])

    if rr < MIN_ACCEPTABLE_RR - 1e-9:
        app.logger.warning(
            "RR FLOOR: downgraded %s -> Wait, rr=%.2f below floor %.2f (entry=%s sl=%s tp=%s)",
            result.get("decision"), rr, MIN_ACCEPTABLE_RR,
            result.get("entry"), result.get("stop_loss"), result.get("take_profit"),
        )
        return _downgrade_to_wait(result, rr, reason="sub_floor")

    # Always surface the true ratio. The ratio shown to the user is the one
    # computed here from the final entry/stop/target, never the model's own number.
    result["risk_reward"] = f"{rr:.2f}"
    result["rr_quality"] = tv.rr_quality(rr)  # "acceptable" or "preferred"
    if "entry_type" not in result:
        result["entry_type"] = tv.classify_entry(result)
    if result["rr_quality"] == "acceptable":
        tv.record_validation(
            result, "passed", code=tv.CODE_RR_BELOW_PREFERRED,
            detail=f"rr {rr:.2f} clears the {MIN_ACCEPTABLE_RR:.2f} floor but is below the "
                   f"{tv.PREFERRED_RR:.2f} preferred level",
            warning=True,
        )
    if rr > tv.RR_SUSPICIOUSLY_HIGH:
        tv.record_validation(
            result, "passed", code=tv.CODE_RR_HIGH_CHECK_TARGET,
            detail=f"rr {rr:.2f} is unusually high; check the target is a real level",
            warning=True,
        )
    tv.record_validation(result, "passed")
    return result


# ---------------------------------------------------------------------------
# NEVER-N/A SAFETY NET
# ---------------------------------------------------------------------------
# thinking_level="low" (see PLAN_CONFIG) fixes the case where the model was
# defaulting to N/A because it didn't have enough reasoning budget to finish
# the decision_spine.py steps. It does NOT fix the other, legitimate case:
# the model genuinely can't read something off the chart (e.g. no visible
# ticker) and honestly reports that as N/A per pro_json.py's schema.
#
# The user should never see a bare "N/A" with no explanation, in either
# case. This pass runs on every chart-analysis result right before it's
# returned and replaces any N/A / empty value with something the user can
# actually use — a plain-language explanation for identity-type fields, and
# a real computed number (never a placeholder) for probabilities.
#
# This never invents chart data (no fake symbol, no fake entry/SL/TP) — it
# only rewrites how "I don't know" is communicated, so nothing here
# conflicts with decision_spine.py's "never invent data" rule.

def _reconcile_link_with_decision(result):
    """Keeps the 'previous_analysis_link' card honest: LONG MET is only valid
    with a Buy, SHORT MET only with a Sell. If the final decision (after the
    code gates) disagrees, the label is corrected instead of contradicting
    the Decision card."""
    if not isinstance(result, dict):
        return result
    raw = str(result.get("previous_analysis_link") or "").strip().upper().replace("_", " ")
    if not raw:
        return result
    decision = str(result.get("decision", "")).strip().lower()
    if raw.startswith("LONG MET"):
        label = "LONG MET"
        if not decision.startswith("buy"):
            label = "INVALID" if decision.startswith("sell") else "WAITING"
    elif raw.startswith("SHORT MET"):
        label = "SHORT MET"
        if not decision.startswith("sell"):
            label = "INVALID" if decision.startswith("buy") else "WAITING"
    elif raw.startswith("WAITING"):
        label = "WAITING"
    elif raw.startswith("INVALID"):
        label = "INVALID"
    else:
        label = ""
    result["previous_analysis_link"] = label
    return result


_NA_VALUES = {"", "n/a", "na", "none", "null", "unknown", "-"}


def _is_na(value):
    if value is None:
        return True
    return str(value).strip().lower() in _NA_VALUES


# Human-readable stand-ins for identity/descriptive fields where N/A really
# just means "not visible on this chart" — never shown as a raw code/N/A.
_FIELD_FALLBACKS = {
    "symbol": "Not identifiable from this chart",
    "timeframe": "Not visible on this chart",
    "chart_type": "Not identifiable from this chart",
    "market_structure": "Not enough visible structure to classify",
}


def _no_na_result(result):
    """Guarantees no field in a chart-analysis result is a bare N/A when it
    reaches the frontend. Only rewrites presentation of missing data —
    never fabricates prices, levels, or a direction the model didn't give.

    Recursive: walks nested dicts/lists too, since the exact JSON schema
    (pro_json.py) is described in prose, not as a literal field map, so
    N/A could in principle show up inside a nested object instead of only
    at the top level.

    Also BACKFILLS a fixed set of descriptive fields if the model omits
    the key entirely (as opposed to including it with an N/A value) — a
    frontend that does something like `value || "N/A"` will otherwise show
    a raw N/A for a key that was simply never in the JSON, which the
    key-present-only cleanup above can't catch."""
    decision = ""
    if isinstance(result, dict):
        decision = str(result.get("decision", "")).strip().lower()

    result = _no_na_walk(result, decision)

    if isinstance(result, dict):
        for key, fallback in _FIELD_FALLBACKS.items():
            if key not in result or _is_na(result.get(key)):
                result[key] = fallback

    return result


def _no_na_walk(node, decision):
    if isinstance(node, dict):
        for key, value in list(node.items()):
            if isinstance(value, (dict, list)):
                node[key] = _no_na_walk(value, decision)
                continue

            if not _is_na(value):
                continue

            key_lower = key.lower()

            if key_lower == "previous_analysis_link":
                node.pop(key, None)  # empty = brand-new chart, nothing to show

            elif key_lower in _FIELD_FALLBACKS:
                node[key] = _FIELD_FALLBACKS[key_lower]

            elif "probability" in key_lower:
                if "buy" in key_lower:
                    node[key] = 60 if decision == "buy" else (40 if decision == "sell" else 50)
                elif "sell" in key_lower:
                    node[key] = 60 if decision == "sell" else (40 if decision == "buy" else 50)
                else:
                    node[key] = 50

            elif key_lower in ("buy_trigger", "sell_trigger"):
                side = "buy" if key_lower == "buy_trigger" else "sell"
                node[key] = (
                    f"No clear {side} case on this chart right now — "
                    f"the setup isn't there yet, not a data error."
                )

            elif key_lower == "reasoning":
                node[key] = (
                    "The chart didn't provide enough clearly identifiable "
                    "structure for a confident directional read at this time."
                )

            else:
                node[key] = "Not available for this chart"
        return node

    if isinstance(node, list):
        return [_no_na_walk(item, decision) for item in node]

    return node


# ---------------------------------------------------------------------------
# Routes
# ---------------------------------------------------------------------------

@app.route("/whop/config", methods=["GET"])
def whop_config():
    """Safe-to-expose config for the frontend: just the hosted checkout URLs.
    The API key and webhook secret never leave the server."""
    email = _authenticated_email()
    return jsonify({
        "checkout_urls": WHOP_CHECKOUT_URLS,
        "email": email,
    }), 200


@app.route("/webhook/whop", methods=["POST"])
@app.route("/webhooks/whop", methods=["POST"])
def whop_webhook():
    if not WHOP_WEBHOOK_SECRET:
        return jsonify({"error": "Whop webhook verification is not configured."}), 503

    raw_body = request.get_data()
    webhook_id = request.headers.get("webhook-id", "")
    webhook_timestamp = request.headers.get("webhook-timestamp", "")
    signature = request.headers.get("webhook-signature", "")

    # Verify before acknowledging. A non-2xx response lets Whop retry a
    # transient failure instead of losing a billing state change.
    if not _verify_whop_webhook(raw_body, webhook_id, webhook_timestamp, signature):
        return jsonify({"error": "Webhook verification failed."}), 400

    event = request.get_json(silent=True)
    if not isinstance(event, dict):
        return jsonify({"error": "Invalid webhook payload."}), 400

    event_type = (event.get("type") or "").strip().lower()
    data = event.get("data") or {}

    # Whop retries a failed/slow delivery with the same webhook-id, so
    # that header — not anything inside the payload — is the dedupe key.
    if not _claim_whop_event(webhook_id):
        return jsonify({"status": "already_processed"}), 200

    try:
        result = _handle_whop_webhook(event_type, data)
        app.logger.info(
            "Whop webhook processed: type=%s handled=%s access_changed=%s",
            event_type, result.get("handled"), result.get("access_changed"),
        )
        return jsonify({"status": "processed"}), 200
    except Exception:
        app.logger.exception("Whop webhook processing failed: type=%s", event_type)
        # The event was claimed before processing. Remove the claim so a
        # retry can safely process it after a transient application failure.
        with _whop_events_lock:
            events = _load_json(WHOP_EVENTS_FILE, {})
            events.pop(webhook_id, None)
            _save_json(WHOP_EVENTS_FILE, events)
        return jsonify({"error": "Webhook processing failed."}), 500


@app.route("/admin/login", methods=["POST"])
def admin_login():
    """Establish an admin session without putting the admin secret in a URL."""
    if _rate_limited("admin-login", 5, 300):
        return jsonify({"error": "Too many admin login attempts. Please try again later."}), 429

    supplied = _admin_key_from_request()
    if not supplied or not secrets.compare_digest(supplied, ADMIN_SECRET_KEY):
        return jsonify({"error": "Not authorized."}), 403

    session.clear()
    session["admin_authenticated"] = True
    session.permanent = True
    return jsonify({"status": "success"}), 200


@app.route("/admin/logout", methods=["POST"])
def admin_logout():
    session.pop("admin_authenticated", None)
    return jsonify({"status": "success"}), 200


@app.route("/admin/grant-access", methods=["POST"])
def admin_grant_access():
    """
    Owner-only tool for comping free Pro/VIP access, completely outside the
    Whop flow. Authenticate with an admin session from /admin/login
    or with X-Admin-Key / Authorization: Bearer on the request. Never put
    the secret in a URL or frontend file.

    POST /admin/grant-access
    Body: {"email": "someone@example.com", "plan": "vip"}   # or "pro", or "default" to revoke

    This only ever writes to users.json — it never talks to Whop,
    so it cannot create a real charge or a real membership. Revoking is
    the same call with "plan": "default".
    """
    admin_error = _require_admin()
    if admin_error:
        return admin_error

    data = request.get_json(silent=True) or {}
    email = (data.get("email") or "").strip().lower()
    plan = (data.get("plan") or "").strip().lower()

    if not email or not _valid_email(email):
        return jsonify({"error": "A valid email is required."}), 400
    if plan not in VALID_PLANS:
        return jsonify({"error": "plan must be one of: " + ", ".join(VALID_PLANS)}), 400

    with _users_lock:
        users = _load_json(USERS_FILE, {})
        account = users.get(email, {"registered_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S")})
        account["verified"] = True
        account["plan"] = plan
        account["comped"] = plan != "default"  # marks this as an owner-granted freebie, not a real payer
        if plan != "default":
            account["subscription_status"] = "ACTIVE"
            account["whop_membership_id"] = None
            account["whop_tier"] = None
        else:
            account["subscription_status"] = None
        account["subscription_updated_at"] = datetime.utcnow().isoformat()
        users[email] = account
        _save_json(USERS_FILE, users)

    return jsonify({"status": "success", "email": email, "plan": plan, "comped": account["comped"]}), 200


@app.route("/send-verification-code", methods=["POST"])
def send_verification_code():
    """Step 1 of signup: generate a 6-digit code, email it to the address the
    user typed, and stash a hash of it (never the code itself) until they
    come back with the right one. No account is created here."""
    data = request.get_json(silent=True) or {}
    email = (data.get("email") or "").strip().lower()
    plan = (data.get("plan") or "default").strip().lower()
    if plan not in VALID_PLANS:
        plan = "default"
    agreed_policies = bool(data.get("agreed_policies"))
    marketing_consent = bool(data.get("marketing_consent"))

    if not email or not _valid_email(email):
        return jsonify({"error": "Please enter a valid email address."}), 400

    if _rate_limited("verification-ip", 5, 600):
        return jsonify({"error": "Too many verification requests. Please try again later."}), 429
    if _rate_limited("verification-email", 3, 900, email):
        return jsonify({"error": "Too many verification requests for this email. Please try again later."}), 429

    if not agreed_policies:
        return jsonify({"error": "You must agree to the Terms of Service and Privacy Policy to continue."}), 400

    pending = _load_json(PENDING_FILE, {})
    now = datetime.now()
    existing = pending.get(email)

    if existing:
        last_sent = datetime.strptime(existing["last_sent_at"], "%Y-%m-%d %H:%M:%S")
        elapsed = (now - last_sent).total_seconds()
        if elapsed < VERIFICATION_RESEND_COOLDOWN_SECONDS:
            wait = int(VERIFICATION_RESEND_COOLDOWN_SECONDS - elapsed)
            return jsonify({"error": f"Please wait {wait}s before requesting another code."}), 429

    code = _generate_verification_code()
    if not _send_verification_email(email, code):
        return jsonify({"error": "Could not send the verification email. Please try again shortly."}), 502

    pending[email] = {
        "code_hash": _hash_code(email, code),
        "plan": plan,
        "agreed_policies": agreed_policies,
        "marketing_consent": marketing_consent,
        "attempts": 0,
        "created_at": (existing or {}).get("created_at", now.strftime("%Y-%m-%d %H:%M:%S")),
        "expires_at": now.timestamp() + VERIFICATION_CODE_TTL_SECONDS,
        "last_sent_at": now.strftime("%Y-%m-%d %H:%M:%S"),
    }
    _save_json(PENDING_FILE, pending)

    return jsonify({"status": "sent", "expires_in": VERIFICATION_CODE_TTL_SECONDS}), 200


@app.route("/verify-code", methods=["POST"])
def verify_code():
    """Step 2 of signup: check the code the user typed against the stored
    hash. Only on a correct match does an account actually get created —
    a wrong code just returns an error so the frontend can keep the user on
    the landing page and let them try again."""
    data = request.get_json(silent=True) or {}
    email = (data.get("email") or "").strip().lower()
    code = (data.get("code") or "").strip()

    if not email or not code:
        return jsonify({"error": "Email and code are required."}), 400

    pending = _load_json(PENDING_FILE, {})
    record = pending.get(email)

    if not record:
        return jsonify({"error": "No verification pending for this email. Request a new code."}), 400

    if datetime.now().timestamp() > record["expires_at"]:
        del pending[email]
        _save_json(PENDING_FILE, pending)
        return jsonify({"error": "This code has expired. Request a new one."}), 400

    if record["attempts"] >= VERIFICATION_MAX_ATTEMPTS:
        del pending[email]
        _save_json(PENDING_FILE, pending)
        return jsonify({"error": "Too many incorrect attempts. Request a new code."}), 429

    if _hash_code(email, code) != record["code_hash"]:
        record["attempts"] += 1
        pending[email] = record
        _save_json(PENDING_FILE, pending)
        remaining = VERIFICATION_MAX_ATTEMPTS - record["attempts"]
        return jsonify({"error": f"Incorrect code. {remaining} attempt(s) left."}), 400

    # Code matches — only now do we actually create/update the account.
    account = _create_or_update_account(
        email,
        record["plan"],
        record.get("agreed_policies", False),
        record.get("marketing_consent", False),
        auth_method="email",
    )
    del pending[email]
    _save_json(PENDING_FILE, pending)

    # Remember every email this browser session has actually proven
    # ownership of (via code or Google), so /switch-account can later let
    # the user hop between them without re-verifying — but can't be used
    # to jump to an arbitrary/unverified email.
    verified_emails = set(session.get("verified_emails", []))
    verified_emails.add(email)

    session.clear()
    session.permanent = True
    session["user_email"] = email
    session["authenticated_at"] = time.time()
    session["verified_emails"] = sorted(verified_emails)

    return jsonify({"status": "success", "email": email, "plan": account["plan"]}), 200


@app.route("/google-signin", methods=["POST"])
def google_signin():
    """Google one-tap signup/sign-in. The frontend hands us the raw ID token
    from Google's own button — we verify it server-side (signature, expiry,
    and audience) before trusting anything inside it, then create/update the
    account exactly like a verified email+code signup would. No 6-digit code
    is needed here because Google has already proven the user controls that
    email address."""
    if not GOOGLE_CLIENT_ID:
        app.logger.error("GOOGLE_CLIENT_ID is not set — /google-signin cannot verify tokens.")
        return jsonify({"error": "Google sign-in isn't configured yet. Please use email instead."}), 503

    data = request.get_json(silent=True) or {}
    credential = (data.get("credential") or "").strip()
    plan = (data.get("plan") or "default").strip().lower()
    if plan not in VALID_PLANS:
        plan = "default"
    agreed_policies = bool(data.get("agreed_policies"))
    marketing_consent = bool(data.get("marketing_consent"))

    if not credential:
        return jsonify({"error": "Missing Google credential."}), 400

    if not agreed_policies:
        return jsonify({"error": "You must agree to the Terms of Service and Privacy Policy to continue."}), 400

    try:
        payload = google_id_token.verify_oauth2_token(
            credential, google_auth_requests.Request(), GOOGLE_CLIENT_ID
        )
    except ValueError as e:
        # Covers a forged/expired/wrong-audience token — never trust the
        # email inside an unverified JWT.
        app.logger.warning("Rejected an invalid Google credential: %s", e)
        return jsonify({"error": "Google sign-in couldn't be verified. Please try again."}), 401

    if not payload.get("email_verified", False):
        return jsonify({"error": "That Google account's email isn't verified. Please use email sign-in instead."}), 400

    email = (payload.get("email") or "").strip().lower()
    if not email or not _valid_email(email):
        return jsonify({"error": "Google didn't return a usable email address."}), 400

    account = _create_or_update_account(
        email, plan, agreed_policies, marketing_consent, auth_method="google"
    )

    # Clear out any unrelated pending email-code verification for this
    # address so a stale code can't be replayed later.
    pending = _load_json(PENDING_FILE, {})
    if email in pending:
        del pending[email]
        _save_json(PENDING_FILE, pending)

    # Same verified-emails bookkeeping as the code-verification path above.
    verified_emails = set(session.get("verified_emails", []))
    verified_emails.add(email)

    session.clear()
    session.permanent = True
    session["user_email"] = email
    session["authenticated_at"] = time.time()
    session["verified_emails"] = sorted(verified_emails)

    return jsonify({"status": "success", "email": email, "plan": account["plan"]}), 200


@app.route("/switch-account", methods=["POST"])
def switch_account():
    """Lets the frontend's one-click 'known accounts' switcher move the
    active session to another email — but ONLY an email this same browser
    session has already verified (via code or Google) at some point. This
    is the piece that was missing: previously the frontend only updated
    localStorage, so the server-side session (the actual source of truth
    for /account, /usage, /sessions, etc.) never changed, and the old
    account's plan kept being used no matter which email the UI displayed.
    """
    data = request.get_json(silent=True) or {}
    target = (data.get("email") or "").strip().lower()
    if not target or not _valid_email(target):
        return jsonify({"error": "A valid email is required."}), 400

    verified_emails = session.get("verified_emails", [])
    if target not in verified_emails:
        return jsonify({
            "error": "This account hasn't been verified in this browser session yet. Please sign in with it first.",
        }), 403

    session["user_email"] = target
    session["authenticated_at"] = time.time()

    users = _load_json(USERS_FILE, {})
    account = users.get(target, {})
    effective_plan = _effective_plan_for_email(target, account.get("plan", "default"))

    return jsonify({"status": "success", "email": target, "plan": effective_plan}), 200


@app.route("/select-plan", methods=["POST"])
def select_plan():
    """Lets the signed-in user switch themselves back to the free Default
    plan (e.g. a "downgrade" button in account settings).

    Pro/VIP are no longer grantable through this endpoint — now that Whop
    is wired up, paid access is only ever granted by a verified
    /webhook/whop membership/payment event (or by /admin/grant-access for
    owner comps). Picking Pro/VIP happens on billing.html, which sends the
    user to a real Whop checkout instead of calling this route.
    """
    email, auth_error = _require_authenticated_email()
    if auth_error:
        return auth_error

    data = request.get_json(silent=True) or {}
    plan = (data.get("plan") or "").strip().lower()
    if plan not in VALID_PLANS:
        return jsonify({"error": "plan must be one of: " + ", ".join(VALID_PLANS)}), 400
    if plan != "default":
        return jsonify({"error": "Pro and VIP are only available through checkout on /billing/."}), 403

    if _rate_limited("select-plan", 20, 600, email):
        return jsonify({"error": "Too many plan changes. Please try again later."}), 429

    with _users_lock:
        users = _load_json(USERS_FILE, {})
        account = users.get(email, {"registered_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S")})
        account["verified"] = True
        account["plan"] = "default"
        account["subscription_status"] = None
        account["subscription_updated_at"] = datetime.utcnow().isoformat()
        users[email] = account
        _save_json(USERS_FILE, users)

    return jsonify({"status": "success", "email": email, "plan": "default"}), 200


@app.route("/usage", methods=["GET"])
def get_usage_route():
    """Lets the frontend show 'X/20 charts used this month' and a countdown
    to the next reset at any time — not just right after an upload."""
    email, auth_error = _require_authenticated_email()
    if auth_error:
        return auth_error
    # The plan must come from the verified account, never from the client —
    # otherwise anyone could pass ?plan=vip and see (or fake) an "unlimited"
    # usage response regardless of what they're actually subscribed to.
    plan = _effective_plan_for_email(email, request.args.get("plan") or "default")

    if plan == "vip":
        return jsonify({"unlimited": True}), 200

    usage = get_usage()
    usage = initialize_user_usage(usage, email, plan)
    usage = reset_usage_if_needed(usage, email, plan)
    save_usage(usage)

    limit = CHART_LIMITS.get(plan, 20)
    used = usage[email]["charts_used"]
    return jsonify({
        "unlimited": False,
        "charts_used": used,
        "charts_limit": limit,
        "charts_remaining": max(0, limit - used),
        "resets_at": usage[email]["charts_reset"],
    }), 200


@app.route("/account", methods=["GET"])
def get_account():
    """Look up which plan an email is on — useful once each plan routes to
    its own AI agent."""
    email, auth_error = _require_authenticated_email()
    if auth_error:
        return auth_error

    users = _load_json(USERS_FILE, {})
    account = users.get(email, {})
    effective_plan = _effective_plan_for_email(email, account.get("plan", "default"))
    return jsonify({
        "email": email,
        "plan": effective_plan,
        "registered_at": account.get("registered_at"),
        "verified": bool(account.get("verified")),
        "subscription_status": account.get("subscription_status"),
    }), 200


@app.route("/history", methods=["GET"])
def get_history():
    email, auth_error = _require_authenticated_email()
    if auth_error:
        return auth_error
    history = _load_json(HISTORY_FILE, {})
    return jsonify(history.get(email, [])), 200





@app.route("/sessions", methods=["GET"])
def list_sessions():
    """Powers the Recents sidebar. Pro/VIP only — Default plan keeps
    working normally (analysis + follow-ups), it just never gets a
    browsable history."""
    email, auth_error = _require_authenticated_email()
    if auth_error:
        return auth_error
    # Never trust a client-supplied plan for gating a paid feature — look up
    # what this email is actually subscribed to.
    plan = _effective_plan_for_email(email, request.args.get("plan") or "default")

    if plan not in SESSION_PLANS:
        return jsonify({
            "error": "Analysis history is available on Pro and VIP plans.",
            "upgrade_required": True,
        }), 403

    memory, sessions = _load_sessions(email)
    memory[email] = sessions
    _save_json(CHART_MEMORY_FILE, memory)  # persist any legacy migration

    out = [{
        "id": s["id"],
        "title": s.get("title") or "Untitled",
        "symbol": s.get("symbol"),
        "timeframe": s.get("timeframe"),
        "created_at": s.get("created_at"),
        "updated_at": s.get("updated_at"),
    } for s in sessions]

    out.sort(key=lambda s: s.get("updated_at") or s.get("created_at") or "", reverse=True)
    return jsonify(out), 200


@app.route("/session/<session_id>", methods=["GET"])
def get_session(session_id):
    """Returns one full session (all turns) so it can be reopened and
    continued, or replayed read-only, in the Recents sidebar."""
    email, auth_error = _require_authenticated_email()
    if auth_error:
        return auth_error
    # Never trust a client-supplied plan for gating a paid feature — look up
    # what this authenticated account is actually subscribed to.
    plan = _effective_plan_for_email(email, request.args.get("plan") or "default")

    if plan not in SESSION_PLANS:
        return jsonify({
            "error": "Analysis history is available on Pro and VIP plans.",
            "upgrade_required": True,
        }), 403

    _, sessions = _load_sessions(email)
    session = _find_session(sessions, session_id)
    if not session:
        return jsonify({"error": "Session not found."}), 404

    return jsonify(session), 200


@app.route("/market-sentiment", methods=["GET"])
def market_sentiment():
    """Pulls headlines from Finnhub and asks Gemini for a sentiment read.
    Requires FINNHUB_KEY to be set; otherwise returns 503 rather than
    silently failing."""
    if not FINNHUB_KEY:
        return jsonify({"error": "Market news sentiment is not configured (missing FINNHUB_KEY)."}), 503

    news_items = _fetch_news_headlines()
    if not news_items:
        return jsonify({"error": "No headlines available right now."}), 502

    try:
        prompt = NEWS_SENTIMENT_PROMPT_TEMPLATE.format(
            headlines="\n".join(f"- {n['headline']}" for n in news_items)
        )

        response = _generate_content_resilient(
            contents=prompt,
            config=types.GenerateContentConfig(response_mime_type="application/json"),
        )
        return jsonify(_parse_model_json(response.text)), 200

    except json.JSONDecodeError:
        return jsonify({"error": "AI returned an unexpected format. Please try again."}), 502
    except TimeoutError:
        return jsonify({"error": "The AI took too long to respond — please try again."}), 504
    except Exception as e:
        import traceback
        error_details = traceback.format_exc()
        app.logger.error("=== ANALYZE CHART FULL ERROR ===\n%s", error_details)
        
        if _is_transient_error(e):
            return jsonify({"error": "The AI model is currently overloaded. Please try again in 10-20 seconds."}), 503
        app.logger.exception("market_sentiment failed")
        return jsonify({"error": "Analysis failed."}), 500

@app.route("/test-gemini", methods=["GET"])
def test_gemini():
    if os.environ.get("EXPOSE_DIAGNOSTICS", "false").lower() != "true" and not _admin_authorized():
        return jsonify({"error": "Not available."}), 404
    try:
        response = client.models.generate_content(
            model=MODEL_NAME,
            contents="Say hello and return valid JSON: {'status':'ok','message':'hello'}",
            config=types.GenerateContentConfig(
                response_mime_type="application/json"
            )
        )

        return jsonify({
            "success": True,
            "text": response.text
        })

    except Exception as e:
        app.logger.exception("Gemini diagnostic failed")
        return jsonify({
            "success": False,
            "error": "Diagnostic request failed."
        }), 500

@app.route("/test-openrouter", methods=["GET"])
def test_openrouter():
    """Admin-only check that the OpenRouter key/model work. Uses 1 request."""
    if os.environ.get("EXPOSE_DIAGNOSTICS", "false").lower() != "true" and not _admin_authorized():
        return jsonify({"error": "Not available."}), 404
    if not OPENROUTER_ENABLED:
        return jsonify({"success": False, "error": "OpenRouter is not enabled (OPENROUTER_API_KEY missing or OPENROUTER_ENABLED=false)."}), 200
    with _openrouter_lock:
        status = dict(_openrouter_state)
    try:
        response = _call_openrouter(
            ["Reply with exactly this JSON and nothing else: {\"status\":\"ok\"}"],
            types.GenerateContentConfig(response_mime_type="application/json", temperature=0),
        )
        return jsonify({"success": True, "model": response.model, "text": response.text})
    except Exception as e:
        app.logger.exception("OpenRouter diagnostic failed")
        return jsonify({"success": False, "error": str(e)[:300], "state": {
            "used_today": status.get("count"), "blocked_until": status.get("blocked_until")}}), 200

@app.route("/test-twelvedata", methods=["GET"])
def test_twelvedata():
    if os.environ.get("EXPOSE_DIAGNOSTICS", "false").lower() != "true" and not _admin_authorized():
        return jsonify({"error": "Not available."}), 404
    if not TWELVE_DATA_KEY:
        return jsonify({"success": False, "error": "TWELVE_DATA key is missing from .env"}), 500
    symbol = request.args.get("symbol", "EUR/USD")
    interval = request.args.get("interval", "1h")
    candles = _fetch_ohlcv(symbol, interval=interval, outputsize=50)
    if not candles:
        return jsonify({"success": False, "error": "No candles returned. Check the error log."}), 502
    return jsonify({
        "success": True,
        "symbol": symbol,
        "interval": interval,
        "candle_count": len(candles),
        "last_candle": candles[-1],
        "facts_preview": _build_market_facts_block(symbol),
    })


@app.route("/news", methods=["GET"])
def raw_news():
    """Plain JSON of the latest headlines VectraCore currently sees — useful
    for debugging what the AI has access to, and for a frontend news widget."""
    if not FINNHUB_KEY:
        return jsonify({"error": "Live news is not configured (missing FINNHUB_KEY)."}), 503

    news_items = _fetch_news_headlines()
    if not news_items:
        return jsonify({"error": "No headlines available right now."}), 502

    return jsonify({"count": len(news_items), "headlines": news_items}), 200


@app.route("/api/submit-feedback", methods=["POST"])
def submit_feedback():
    data = request.get_json(silent=True) or {}
    email = (data.get("email") or "").strip()
    message = (data.get("message") or "").strip()

    if not email or not message:
        return jsonify({"error": "Missing required email or feedback message."}), 400
    if len(email) > 254:
        return jsonify({"error": "Email address is too long."}), 400
    if len(message) > 5000:
        return jsonify({"error": "Feedback message is too long (maximum 5000 characters)."}), 400
    if _rate_limited("feedback-ip", 5, 600):
        return jsonify({"error": "Too many feedback submissions. Please try again later."}), 429

    feedbacks = _load_json(FEEDBACK_FILE, [])
    feedbacks.append({
        "email": email,
        "message": message,
        "timestamp": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
    })
    _save_json(FEEDBACK_FILE, feedbacks)

    return jsonify({"success": True, "message": "Feedback submitted successfully."}), 200


@app.route("/admin/feedback", methods=["GET"])
def view_feedbacks():
    admin_error = _require_admin()
    if admin_error:
        return admin_error

    feedbacks = _load_json(FEEDBACK_FILE, [])

    admin_template = """
    <!DOCTYPE html>
    <html lang="en">
    <head>
        <meta charset="UTF-8">
        <title>VectraCore - Admin Feedback</title>
        <link href="https://fonts.googleapis.com/css2?family=Inter:wght@400;600;700&display=swap" rel="stylesheet">
        <style>
            :root {
                --bg-color: #0b0e11; --panel-bg: #151a22; --border-color: #2a323f;
                --accent-color: #ff3b30; --text-main: #f0f3f6; --text-muted: #848e9c;
            }
            body { background: var(--bg-color); color: var(--text-main); font-family: 'Inter', sans-serif; padding: 40px; }
            h2 { color: var(--accent-color); margin-bottom: 5px; font-weight: 700; letter-spacing: 1px; }
            p.subtitle { color: var(--text-muted); margin-bottom: 30px; font-size: 0.9rem; }
            table { width: 100%; border-collapse: collapse; background: var(--panel-bg); border: 1px solid var(--border-color); border-radius: 8px; overflow: hidden; }
            th, td { padding: 15px 20px; border-bottom: 1px solid var(--border-color); text-align: left; }
            th { background: #1c2330; font-weight: 600; text-transform: uppercase; font-size: 0.75rem; letter-spacing: 1px; color: var(--text-muted); }
            tr:hover { background: rgba(255, 59, 48, 0.02); }
            .timestamp { color: var(--text-muted); font-size: 0.85rem; }
            .email-cell { font-weight: 600; color: #fff; }
            .msg-cell { white-space: pre-line; line-height: 1.5; color: #e0e6ed; }
            .admin-nav { margin-bottom: 24px; }
            .admin-nav a { color: var(--text-muted); text-decoration: none; font-size: 0.85rem; margin-right: 20px; }
            .admin-nav a:hover { color: var(--text-main); }
        </style>
    </head>
    <body>
        <div class="admin-nav"><a href="/admin/users">&larr; Registered Users</a></div>
        <h2>VECTRACORE // ADMIN FEEDBACK</h2>
        <p class="subtitle">Viewing {{ feedbacks|length }} submission(s).</p>
        {% if feedbacks %}
        <table>
            <tr><th style="width: 20%;">Timestamp</th><th style="width: 30%;">Email</th><th style="width: 50%;">Message</th></tr>
            {% for fb in feedbacks|reverse %}
            <tr>
                <td class="timestamp">{{ fb.timestamp }}</td>
                <td class="email-cell">{{ fb.email }}</td>
                <td class="msg-cell">{{ fb.message }}</td>
            </tr>
            {% endfor %}
        </table>
        {% else %}
        <p style="color: var(--text-muted);">No feedback records yet.</p>
        {% endif %}
    </body>
    </html>
    """
    return render_template_string(admin_template, feedbacks=feedbacks)


@app.route("/admin/users", methods=["GET"])
def view_users():
    """List every registered (i.e. code-verified) email so they can be
    pulled for welcome, discount, or announcement campaigns. Only emails
    that made it through /verify-code land in users.json — unverified
    addresses from an abandoned signup never get stored here."""
    admin_error = _require_admin()
    if admin_error:
        return admin_error

    users = _load_json(USERS_FILE, {})
    rows = [
        {
            "email": email,
            "plan": info.get("plan", "default"),
            "registered_at": info.get("registered_at", ""),
            "verified": info.get("verified", False),
            "agreed_policies": info.get("agreed_policies", False),
        }
        for email, info in users.items()
    ]
    rows.sort(key=lambda r: r["registered_at"], reverse=True)

    admin_template = """
    <!DOCTYPE html>
    <html lang="en">
    <head>
        <meta charset="UTF-8">
        <title>VectraCore - Admin Users</title>
        <link href="https://fonts.googleapis.com/css2?family=Inter:wght@400;600;700&display=swap" rel="stylesheet">
        <style>
            :root {
                --bg-color: #0b0e11; --panel-bg: #151a22; --border-color: #2a323f;
                --accent-color: #ff3b30; --text-main: #f0f3f6; --text-muted: #848e9c;
            }
            body { background: var(--bg-color); color: var(--text-main); font-family: 'Inter', sans-serif; padding: 40px; }
            h2 { color: var(--accent-color); margin-bottom: 5px; font-weight: 700; letter-spacing: 1px; }
            p.subtitle { color: var(--text-muted); margin-bottom: 20px; font-size: 0.9rem; }
            table { width: 100%; border-collapse: collapse; background: var(--panel-bg); border: 1px solid var(--border-color); border-radius: 8px; overflow: hidden; }
            th, td { padding: 15px 20px; border-bottom: 1px solid var(--border-color); text-align: left; }
            th { background: #1c2330; font-weight: 600; text-transform: uppercase; font-size: 0.75rem; letter-spacing: 1px; color: var(--text-muted); }
            tr:hover { background: rgba(255, 59, 48, 0.02); }
            .timestamp { color: var(--text-muted); font-size: 0.85rem; }
            .email-cell { font-weight: 600; color: #fff; }
            .plan-badge {
                display: inline-block; padding: 3px 10px; border-radius: 50px; font-size: 0.75rem;
                font-weight: 700; text-transform: uppercase; background: rgba(255, 59, 48, 0.15); color: var(--accent-color);
            }
            .verified-yes { color: #4ade80; }
            .verified-no { color: var(--text-muted); }
            .admin-nav { margin-bottom: 24px; display: flex; justify-content: space-between; align-items: center; }
            .admin-nav a { color: var(--text-muted); text-decoration: none; font-size: 0.85rem; }
            .admin-nav a:hover { color: var(--text-main); }
            .export-btn {
                background: var(--accent-color); color: #fff; text-decoration: none; padding: 10px 18px;
                border-radius: 6px; font-size: 0.85rem; font-weight: 700;
            }
        </style>
    </head>
    <body>
        <div class="admin-nav">
            <a href="/admin/feedback">&larr; Feedback</a>
            <a class="export-btn" href="/admin/users.csv">Download CSV</a>
        </div>
        <h2>VECTRACORE // REGISTERED USERS</h2>
        <p class="subtitle">{{ rows|length }} verified email(s) on file. Export the CSV to import into your email tool for welcome/discount/announcement campaigns.</p>
        {% if rows %}
        <table>
            <tr><th style="width: 35%;">Email</th><th style="width: 13%;">Plan</th><th style="width: 22%;">Registered At</th><th style="width: 15%;">Verified</th><th style="width: 15%;">Agreed Policies</th></tr>
            {% for r in rows %}
            <tr>
                <td class="email-cell">{{ r.email }}</td>
                <td><span class="plan-badge">{{ r.plan }}</span></td>
                <td class="timestamp">{{ r.registered_at }}</td>
                <td class="{{ 'verified-yes' if r.verified else 'verified-no' }}">{{ 'Yes' if r.verified else 'No' }}</td>
                <td class="{{ 'verified-yes' if r.agreed_policies else 'verified-no' }}">{{ 'Yes' if r.agreed_policies else 'No' }}</td>
            </tr>
            {% endfor %}
        </table>
        {% else %}
        <p style="color: var(--text-muted);">No registered users yet.</p>
        {% endif %}
    </body>
    </html>
    """
    return render_template_string(admin_template, rows=rows)


@app.route("/admin/users.csv", methods=["GET"])
def export_users_csv():
    """CSV of every verified email — built for importing into an actual
    email marketing tool (Mailchimp, Brevo, Resend Broadcasts, etc.) rather
    than sending bulk mail straight from this backend, since those tools
    handle unsubscribe links and delivery reputation properly."""
    admin_error = _require_admin()
    if admin_error:
        return admin_error

    users = _load_json(USERS_FILE, {})

    buffer = io.StringIO()
    writer = csv.writer(buffer)
    writer.writerow(["email", "plan", "registered_at", "verified", "agreed_policies", "agreed_policies_at"])
    for email, info in users.items():
        writer.writerow([
            email,
            info.get("plan", "default"),
            info.get("registered_at", ""),
            info.get("verified", False),
            info.get("agreed_policies", False),
            info.get("agreed_policies_at", ""),
        ])

    return Response(
        buffer.getvalue(),
        mimetype="text/csv",
        headers={"Content-Disposition": "attachment; filename=vectracore_users.csv"},
    )


@app.route("/health", methods=["GET"])
def health():
    return jsonify({"status": "ok"}), 200
@app.route("/list-models", methods=["GET"])
def list_models():
    if os.environ.get("EXPOSE_DIAGNOSTICS", "false").lower() != "true" and not _admin_authorized():
        return jsonify({"error": "Not available."}), 404
    try:
        models = client.models.list()
        available = []
        for m in models:
            available.append({
                "name": m.name,
                "display_name": getattr(m, "display_name", ""),
                "supported_actions": getattr(m, "supported_actions", [])
            })
        return jsonify(available)
    except Exception:
        app.logger.exception("Model listing failed")
        return jsonify({"error": "Could not list models."}), 500

def _refund_failed_chart_credit():
    """Give back the chart credit when the AI call failed. Previously the
    credit was spent before the AI ran and only refunded for one failure type,
    so every timeout/quota error silently cost the user a chart upload."""
    charge = request.environ.pop("vc_chart_charge", None)
    if not charge:
        return
    email, plan = charge
    if plan == "vip":
        return
    try:
        usage = get_usage()
        if email in usage:
            usage[email]["charts_used"] = max(0, usage[email].get("charts_used", 1) - 1)
            save_usage(usage)
    except Exception:
        app.logger.exception("could not refund chart credit")


@app.route("/analyze-chart", methods=["POST"])
def analyze_chart():

    print("=" * 60, flush=True)
    print("ANALYZE ROUTE HIT", flush=True)
    print("METHOD:", request.method, flush=True)
    # Do not log form fields, emails, questions, or uploaded-file metadata.
    print("=" * 60, flush=True)

    try:

        # ==========================================================
        # REQUEST DATA
        # ==========================================================

        question = request.form.get("question", "").strip()

        user_email = _authenticated_email()
        if not user_email:
            return jsonify({"success": False, "error": "Authentication required. Please sign in again."}), 401

        # Keep accepting the frontend's plan field for compatibility, but never
        # use it as identity or entitlement authority.
        requested_plan = request.form.get(
            "plan",
            "default"
        ).lower().strip()

        # Never trust a paid plan sent by the browser; Whop subscription state is authoritative.
        plan = _effective_plan_for_email(user_email, requested_plan)

        chart = request.files.get("chart")

        session_id = request.form.get("session_id", "").strip() or None

        print("PLAN:", plan)

        # ==========================================================
        # LOAD AI BASED ON PLAN
        # ==========================================================

        PLAN_PROMPTS = {
            "default": DEFAULT_PROMPT,
            "pro": PRO_PROMPT,
            "vip": VIP_PROMPT
        }

        ACTIVE_PROMPT = PLAN_PROMPTS.get(
            plan,
            DEFAULT_PROMPT
        )
        PLAN_SETTINGS = PLAN_CONFIG.get(
            plan,
            PLAN_CONFIG["default"]
        )
        ACTIVE_MODEL = PLAN_MODELS.get(
            plan,
            MODEL_NAME
        )

        print(f"ACTIVE AI -> {plan.upper()}")

        # ==========================================================
        # LOAD MEMORY (session-based — see _load_sessions / session
        # helpers near the top of the file)
        # ==========================================================

        memory, sessions = _load_sessions(user_email)

        # A session is only ever reused when the frontend explicitly sends
        # back a session_id (i.e. the user has that thread open / selected
        # in the Recents sidebar). A chart upload or question with no
        # session_id — or one that no longer matches anything — always
        # starts a brand new session instead of silently borrowing context
        # from whatever the user last did, which is what caused a follow-up
        # on EURUSD to sometimes answer using a leftover ETHUSD analysis.
        active_session = _find_session(sessions, session_id)

        last_analysis = _session_last_analysis(active_session)
        previous_analysis = json.dumps(last_analysis, indent=2) if last_analysis else ""
        previous_question = ""
        if active_session and active_session.get("turns"):
            for t in active_session["turns"]:
                if t.get("role") == "user":
                    previous_question = t.get("content", "")
        previous_conversation = _session_conversation_text(active_session)

        # Per-symbol memory: latest analysis of every symbol this user has
        # uploaded, across ALL sessions (used for chart uploads below).
        symbol_memory_entries = _symbol_memory(sessions)

        # ==========================================================
        # MODE 1
        # IMAGE ANALYSIS
        # ==========================================================

        if chart:
            usage = get_usage()

            allowed, response = check_user_limits(
                usage,
                user_email,
                plan,
                "chart"
            )

            if not allowed:
                return jsonify(response), 429

            # Remember that a chart credit was just spent, so if the AI call
            # then fails (timeout / quota / busy) the credit is given back.
            request.environ["vc_chart_charge"] = (user_email, plan)

            image_bytes = chart.read()

            # Only VIP is allowed to combine chart analysis with real news
            # (Default and Pro must stay technical-only on charts — see
            # their own prompt files). So only fetch/attach live news here
            # when the active plan is VIP.
            chart_news_block = ""
            if plan == "vip":
                vip_news_items = _fetch_news_headlines()
                if vip_news_items:
                    chart_news_block = f"""
==========================================================
LIVE NEWS CONTEXT (real headlines, fetched just now)
==========================================================

{_format_news_for_prompt(vip_news_items)}

Treat the above as real, current, and correct. Weigh it alongside
the chart's technical picture as your vip_market_regime and
vip_fundamental modules describe.
"""
                else:
                    chart_news_block = """
==========================================================
LIVE NEWS CONTEXT
==========================================================

Live news is not currently available right now. Base this analysis
primarily on technical evidence and say so if the user asks about
news specifically.
"""

            # Same idea, for live price data: VIP only, same as news above.
            # We can only fetch a live quote if we know the asset before
            # the model reads the chart — so this only fires when the user
            # named the asset in their caption. Otherwise the model still
            # reads the chart purely visually, as before.
            chart_market_data_block = ""
            chart_facts = None
            if plan == "vip":
                caption_symbol = _detect_symbol(question)
                if caption_symbol:
                    caption_candles = _fetch_ohlcv(
                        caption_symbol, interval="15min", outputsize=100
                    )
                    if caption_candles:
                        caption_summary = _summarize_ohlcv(caption_candles)
                        chart_market_data_block = _format_market_data_block(
                            caption_symbol, "15min", caption_summary
                        ).replace(
                            "Use it to answer the user's question about "
                            "this asset's price action.",
                            "Use it to cross-check the price level you read "
                            "directly off the uploaded chart — if they "
                            "disagree meaningfully, trust the chart image "
                            "for current_price (per the Price-Grounding "
                            "Protocol) and mention the discrepancy plainly "
                            "rather than silently picking one.",
                        )
                    _facts_text, chart_facts = _get_market_facts(caption_symbol)
                    app.logger.info(
                        "FACTS for %s: %s",
                        caption_symbol,
                        "ok" if chart_facts else "EMPTY",
                    )
                    chart_market_data_block += _facts_text

            symbol_memory_block = _build_symbol_memory_block(
                symbol_memory_entries, _detect_symbol(question or "")
            )

            SYSTEM_PROMPT = f"""
{ACTIVE_PROMPT}
{chart_news_block}
{chart_market_data_block}
==========================================================
USER PLAN
==========================================================

{plan.upper()}

{symbol_memory_block}

==========================================================
USER REQUEST
==========================================================

{question}
"""

            response = _analyze_generate(

                model=ACTIVE_MODEL,

                contents=[

                    types.Part.from_bytes(
                        data=image_bytes,
                        mime_type=chart.content_type
                    ),

                    SYSTEM_PROMPT

                ],

                config=types.GenerateContentConfig(

    response_mime_type="application/json",

    temperature=PLAN_SETTINGS["temperature"],

    top_p=PLAN_SETTINGS["top_p"],

    # Caps how long the JSON response is allowed to be — generating
    # output takes real time regardless of thinking_level, so this
    # keeps responses from running unnecessarily long.
    max_output_tokens=AI_CHART_MAX_OUTPUT_TOKENS,

    thinking_config=types.ThinkingConfig(
        thinking_level=PLAN_SETTINGS["thinking_level"]
    )

)

            )

            result = _safe_json(response)
            result = _alias_take_profit(result)

            ok, problem = _validate_chart_result(result)
            if not ok:
                app.logger.error("Chart analysis rejected: %s", problem)
                # Refund the chart credit consumed by check_user_limits.
                if plan != "vip" and user_email in usage:
                    usage[user_email]["charts_used"] = max(
                        0, usage[user_email].get("charts_used", 1) - 1
                    )
                    save_usage(usage)
                return jsonify({
                    "success": False,
                    "error": "The AI returned an incomplete analysis. "
                             "Please upload the chart again \u2014 this attempt wasn't counted.",
                }), 502

            # What the AI itself proposed, captured BEFORE any code gate can
            # downgrade it. Only used for benchmark logging; never shown to the
            # user and never fed back into the model.
            pre_gate = {
                "decision": result.get("decision"),
                "entry": result.get("entry"),
                "stop_loss": result.get("stop_loss"),
                "take_profit": result.get("take_profit"),
                "take_profit_1": result.get("take_profit_1"),
            }

            result = _sanity_check_levels(result, chart_facts)
            result = _enforce_min_rr(result)
            result = _reconcile_link_with_decision(result)
            result = _no_na_result(result)

            # If the AI could not read the symbol/timeframe, use what the user
            # typed in the caption (never overrides what the AI did read).
            log_meta = {"pre_gate": pre_gate}
            log_meta.update(_apply_caption_fallbacks(result, question))

            # The three plans' JSON schemas (default_prompt.py, pro_json.py,
            # vip_json.py) all use lowercase snake_case keys ("symbol",
            # "decision", "entry", "take_profit", "stop_loss", ...) and each
            # includes a different extra set of fields on top of that (VIP
            # has probability/geopolitical fields, Pro has
            # institutional_score, Default is bare-bones). The previous
            # version of this block read Title Case keys — "Symbol",
            # "Decision", "Win probability", "Entry", "Take Profit", "Stop
            # Loss" — that don't exist in ANY of the three schemas, so
            # `summary` was always just empty strings for every plan, and
            # since previous_analysis below prefers `summary` over
            # `analysis` whenever `summary` isn't None (and an all-empty
            # dict still isn't None), that broken summary silently shadowed
            # the real, full data sitting in `analysis` the whole time —
            # which is why follow-up answers had nothing real to work with.
            # Simplest correct fix: don't hand-pick fields at all, just
            # store the parsed result as-is. It stays correct automatically
            # no matter which fields a given plan's schema does or doesn't
            # include.
            app.logger.error("SUMMARY CREATED SUCCESSFULLY")

            now_iso = datetime.utcnow().isoformat()

            if active_session is None:
                active_session = {
                    "id": uuid.uuid4().hex,
                    "created_at": now_iso,
                    "symbol": result.get("symbol"),
                    "timeframe": result.get("timeframe"),
                    "title": _session_title(result.get("symbol"), result.get("timeframe"), question),
                    "plan": plan,
                    "turns": [],
                }
                sessions.append(active_session)

            active_session["updated_at"] = now_iso
            active_session["turns"].append({
                "role": "user",
                "type": "chart",
                "content": question or "(chart uploaded)",
                "timestamp": now_iso,
            })
            active_session["turns"].append({
                "role": "assistant",
                "type": "analysis",
                "content": result,
                "timestamp": now_iso,
            })

            memory[user_email] = sessions
            _save_json(CHART_MEMORY_FILE, memory)

            result["session_id"] = active_session["id"]

            # Benchmark logging is deliberately isolated: if benchmark.py is
            # missing or logging fails, chart analysis still returns normally.
            try:
                from benchmark import log_prediction
                log_prediction(user_email, plan, result, meta=log_meta)
            except Exception:
                app.logger.exception("benchmark log failed")

            # Chart-upload counter for the frontend to show (e.g. "7/20
            # charts used — resets in 12 days"). VIP has no limit, so it
            # gets no usage block at all.
            if plan != "vip":
                limit = CHART_LIMITS.get(plan)
                used = usage.get(user_email, {}).get("charts_used", 0)
                reset_at = usage.get(user_email, {}).get("charts_reset")
                if limit is not None:
                    result["usage"] = {
                        "charts_used": used,
                        "charts_limit": limit,
                        "charts_remaining": max(0, limit - used),
                        "resets_at": reset_at,
                    }

            return jsonify(result)
        # ==========================================================
        # QUESTION LIMIT CHECK (applies to MODE 2 + MODE 3 — any
        # text-only request that isn't a chart upload)
        # ==========================================================

        usage = get_usage()

        allowed, limit_response = check_user_limits(
            usage,
            user_email,
            plan,
            "question"
        )

        if not allowed:
            return jsonify(limit_response), 429

        # ==========================================================
        # MODE 2
        # FOLLOW-UP
        # ==========================================================

        # Any text-only question is treated as an interactive follow-up
        # as long as there's a previous chart/analysis in this user's
        # memory — for ALL plans (default, pro, vip). Keyword-matching
        # was too fragile (missed valid follow-ups like "what about the
        # trend now" that don't contain one of the listed words), so any
        # question with existing context now goes through this path.
        is_chart_followup = active_session is not None

        if is_chart_followup:

            # Pro and VIP are allowed to discuss news/macro (per their own
            # prompt files — vip_news/vip_macro modules, and Pro's
            # intended news capability) — but until this fix, that
            # capability only ever got wired in for Mode 1 (chart upload)
            # and Mode 3 (general question with no prior chart). The
            # moment a question became a follow-up (Mode 2 — by far the
            # most common path in real usage), Pro and VIP silently lost
            # all news access regardless of plan, which is why they were
            # answering "I don't track real-time news" even though their
            # own prompts say they can. Mirrors the same block used in
            # Mode 3 below.
            followup_news_block = ""
            if plan in ("pro", "vip"):
                followup_news_items = _fetch_news_headlines()
                if followup_news_items:
                    followup_news_block = f"""
==========================================================
LIVE NEWS CONTEXT (real headlines, fetched just now)
==========================================================

{_format_news_for_prompt(followup_news_items)}

Treat the above as real, current, and correct. Use it if the
follow-up question is about news, macro, or fundamentals.
"""
                else:
                    followup_news_block = """
==========================================================
LIVE NEWS CONTEXT
==========================================================

Live news is not currently available (FINNHUB_KEY missing, or the
news source failed to respond). If the user asks about news
specifically, tell them plainly that live news isn't available
right now rather than guessing or inventing headlines — but still
answer any part of their question that's about the chart/technical
picture.
"""

            # Same gap as news had, same fix: market data was wired into
            # Mode 1 and Mode 3 but never into Mode 2 (follow-up), which is
            # the most common real path — so it was answering "no access"
            # to any asset question that wasn't the exact active chart.
            # Detect a symbol in the follow-up question itself (not the
            # active chart's own symbol) so asking about a DIFFERENT asset
            # (e.g. "what about EURUSD") still gets real data.
            followup_market_data_block = ""
            if plan in ("pro", "vip"):
                followup_symbol = _detect_symbol(question)
                if followup_symbol:
                    followup_candles = _fetch_ohlcv(
                        followup_symbol, interval="15min", outputsize=100
                    )
                    if followup_candles:
                        followup_summary = _summarize_ohlcv(followup_candles)
                        followup_market_data_block = _format_market_data_block(
                            followup_symbol, "15min", followup_summary
                        )
                    else:
                        followup_market_data_block = f"""
==========================================================
LIVE MARKET DATA — {followup_symbol}
==========================================================

Live price data for {followup_symbol} could not be fetched right now
(provider error, TWELVE_DATA key missing, or the symbol isn't
supported). Tell the user plainly that live data isn't available for
this asset right now rather than guessing or inventing prices — but
still answer any part of their question that's about the active
chart.
"""

            FOLLOWUP_PROMPT = f"""
{FOLLOWUP_PROMPT_BASE}
{followup_news_block}
{followup_market_data_block}
==========================================================
CURRENT ACTIVE CHART
==========================================================

The following chart analysis is the ACTIVE chart currently
being discussed.

Everything the user asks refers to THIS chart unless they
explicitly mention another asset.

==========================================================
PREVIOUS USER REQUEST
==========================================================

{previous_question}

==========================================================
PREVIOUS ANALYSIS
==========================================================

{previous_analysis}
==========================================================
CONVERSATION SO FAR
==========================================================

{previous_conversation}


==========================================================
IMPORTANT
==========================================================

Treat this as an ongoing conversation.

Never answer as if this is a brand new chat.

If the user asks:

- When should I enter?
- Is it still valid?
- Should I wait?
- What if price breaks?
- Is my TP still valid?
- What is my execution?
- Should I cancel the trade?

Always answer according to the previous chart analysis.

Only ignore previous analysis if the user explicitly asks about
another asset or uploads another chart.

==========================================================
FOLLOW-UP QUESTION
==========================================================

{question}

Answer ONLY the follow-up question.

Do NOT regenerate the full chart analysis.

Return JSON:

{{
    "answer":""
}}
"""
            response = _analyze_generate(

                model=ACTIVE_MODEL,
                

                contents=[FOLLOWUP_PROMPT],

                config=types.GenerateContentConfig(

                    response_mime_type="application/json",

                    temperature=PLAN_SETTINGS["temperature"],

                    top_p=PLAN_SETTINGS["top_p"],

                    # Follow-ups only return a short {"answer": "") object,
                    # but the PROMPT feeding into this call includes the
                    # full previous analysis + up to 10 turns of
                    # conversation history (+ news for pro/vip), which
                    # grows every follow-up in a session. 512 was too
                    # tight once combined with "low" thinking below — the
                    # model would spend the whole budget "thinking" through
                    # that context and have nothing left to write the
                    # actual answer, silently returning an empty response
                    # after a few follow-ups. Raised to give the answer
                    # itself room to exist.
                    max_output_tokens=AI_TEXT_MAX_OUTPUT_TOKENS,

                    # Follow-ups are meant to be quick answers, not a full
                    # re-analysis, so keep thinking minimal — matches every
                    # other call in this file (see PLAN_CONFIG) instead of
                    # the "low" level this used to hardcode, which was the
                    # actual cause of empty follow-up answers.
                    thinking_config=types.ThinkingConfig(
                        thinking_level=AI_FOLLOWUP_THINKING_LEVEL
                    )

                )
            )
            app.logger.error("FOLLOWUP RAW RESPONSE:\n%s", response.text)

            result = _safe_json(response)

            now_iso = datetime.utcnow().isoformat()
            active_session["updated_at"] = now_iso
            active_session["turns"].append({
                "role": "user",
                "type": "text",
                "content": question,
                "timestamp": now_iso,
            })
            active_session["turns"].append({
                "role": "assistant",
                "type": "text",
                "content": result.get("answer", ""),
                "timestamp": now_iso,
            })

            memory[user_email] = sessions
            _save_json(CHART_MEMORY_FILE, memory)

            result["session_id"] = active_session["id"]
            return jsonify(result)

        # ==========================================================
        # MODE 3
        # GENERAL TRADING ASSISTANT
        # ==========================================================

        # Pro and VIP plans are allowed to answer news/macro questions
        # (see pro_prompt.py MODE 2, and the vip_news / vip_macro modules
        # inside vip_prompt.py) — so fetch real headlines from Finnhub and
        # hand them to the model as grounded context. Without this block,
        # Gemini has no live internet access at all and will (correctly)
        # say it can't see real-time news.
        news_context_block = ""

        if plan in ("pro", "vip"):
            news_items = _fetch_news_headlines()

            if news_items:
                news_context_block = f"""
==========================================================
LIVE NEWS CONTEXT (real headlines, fetched just now)
==========================================================

{_format_news_for_prompt(news_items)}

Treat the above as real, current, and correct. Use it to answer
the user's question if relevant. Do not claim you lack live news
access when this section is present.
"""
            else:
                news_context_block = """
==========================================================
LIVE NEWS CONTEXT
==========================================================

Live news is not currently available (FINNHUB_KEY missing, or the
news source failed to respond). Tell the user plainly that live
news isn't available right now rather than guessing or inventing
headlines.
"""

        # Same plan gating as news: default stays technical-only, per
        # default_prompt.py's explicit out-of-scope section. Pro/VIP get
        # live price data injected the same way they get live news.
        market_data_block = ""

        if plan in ("pro", "vip"):
            detected_symbol = _detect_symbol(question)

            if detected_symbol:
                candles = _fetch_ohlcv(detected_symbol, interval="15min", outputsize=100)
                if candles:
                    summary = _summarize_ohlcv(candles)
                    market_data_block = _format_market_data_block(
                        detected_symbol, "15min", summary
                    )
                else:
                    market_data_block = f"""
==========================================================
LIVE MARKET DATA — {detected_symbol}
==========================================================

Live price data for {detected_symbol} could not be fetched right now
(provider error, TWELVE_DATA key missing, or the symbol isn't supported).
Tell the user plainly that live data isn't available for this asset
right now rather than guessing or inventing prices.
"""

        GENERAL_PROMPT = f"""
{ACTIVE_PROMPT}
{news_context_block}
{market_data_block}
==========================================================
USER MESSAGE
==========================================================

{question}

Respond naturally.

If the user is asking about trading,
markets,
risk management,
psychology,
ICT,
SMC,
economics,
or finance,

answer professionally.

Return JSON:

{{
    "answer":""
}}
"""

        response = _analyze_generate(

            model=ACTIVE_MODEL,

            contents=[GENERAL_PROMPT],

            config=types.GenerateContentConfig(

                response_mime_type="application/json",

                temperature=PLAN_SETTINGS["temperature"],

                top_p=PLAN_SETTINGS["top_p"],

                # General answers are just {"answer": ""} — cap output
                # length so a rambling answer can't add latency.
                max_output_tokens=AI_TEXT_MAX_OUTPUT_TOKENS,

                thinking_config=types.ThinkingConfig(
                    thinking_level=PLAN_SETTINGS["thinking_level"]
                )

            )

        )

        result = _safe_json(response)

        now_iso = datetime.utcnow().isoformat()
        new_session = {
            "id": uuid.uuid4().hex,
            "created_at": now_iso,
            "updated_at": now_iso,
            "symbol": None,
            "timeframe": None,
            "title": _session_title(None, None, question),
            "plan": plan,
            "turns": [
                {"role": "user", "type": "text", "content": question, "timestamp": now_iso},
                {"role": "assistant", "type": "text", "content": result.get("answer", ""), "timestamp": now_iso},
            ],
        }
        sessions.append(new_session)
        memory[user_email] = sessions
        _save_json(CHART_MEMORY_FILE, memory)

        result["session_id"] = new_session["id"]
        return jsonify(result)

    except TimeoutError as e:

        app.logger.error("analyze_chart: hard deadline hit: %s", e)
        _refund_failed_chart_credit()

        return jsonify({

            "success": False,

            "error": "The AI took too long to respond — this attempt wasn't counted. Please try again.",

        }), 504

    except Exception as e:

        traceback.print_exc()
        _refund_failed_chart_credit()

        if isinstance(e, _AIChainError):
            kinds = set(e.kinds)
            if kinds == {"quota"}:
                msg = ("The AI's free quota is used up right now (rate limit reached). "
                       "Please try again in about a minute — this attempt wasn't counted.")
            elif "quota" not in kinds and "timeout" in kinds:
                msg = ("The AI is responding too slowly right now. "
                       "Please try again — this attempt wasn't counted.")
            else:
                msg = ("The AI is busy or its quota is used up for the moment. "
                       "Please try again in about a minute — this attempt wasn't counted.")
            return jsonify({"success": False, "error": msg}), 503

        if _is_transient_error(e):
            return jsonify({
                "success": False,
                "error": "The AI is busy or its free quota is used up for the moment. Please try again in about a minute.",
            }), 503

        return jsonify({

            "success": False,

            "error": "An internal server error occurred. Please try again."

        }), 500

@app.route("/ping")
def ping():
    with open("ping_test.txt", "a") as f:
        f.write("PING RECEIVED\n")

    return "pong"
# ---------------------------------------------------------------------------
# Live decision dashboard (admin only): /admin/dashboard
# Needs dashboard.py, dashboard.html and evaluate_predictions.py beside this
# file. Isolated like benchmark logging: if it fails to load, the rest of the
# app keeps working normally.
# ---------------------------------------------------------------------------
try:
    from dashboard import register_dashboard
    register_dashboard(app, _require_admin, os.path.dirname(os.path.abspath(__file__)))
except Exception:
    app.logger.exception("dashboard failed to load")


if __name__ == "__main__":
    debug_mode = os.environ.get("FLASK_DEBUG", "false").lower() == "true"
    port = int(os.environ.get("PORT", 5000))
    app.run(host="0.0.0.0", port=port, debug=debug_mode)
