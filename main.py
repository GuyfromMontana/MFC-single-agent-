"""
Montana Feed Company - Retell AI Webhook with Zep Memory Integration
Version 3.1.1 - 2026-07-31 deep review fixes
- schedule_callback resolves a passed specialist_name against the DB before
  borrowing the cached specialist's email (wrong-recipient fix)
- specialist_email from tool args is validated against the specialists table
  (never email an address the LLM invented)
- transfer numbers normalized to E.164; non-LPS phones omitted from
  lookup_staff_by_name structured output (inferred-transfer guard)
- Zep save claim released when the save fails (other webhook can retry)
- stale recent_specialist dropped at call start; per-slot TTL enforced
- lookup_town Zep save + schedule_callback email are fire-and-forget
- Previous: v3.1.0 2026-06-12 review fixes
"""

import asyncio
import html
from contextlib import asynccontextmanager
import os
import re
import time
import uuid
from datetime import datetime, timezone
from zoneinfo import ZoneInfo

# Railway containers run UTC — anything shown to a human as "MT" must be
# converted explicitly.
MOUNTAIN_TZ = ZoneInfo("America/Denver")

# Initialize Sentry as early as possible so it captures import-time errors and
# all subsequent webhook activity. PII (phone numbers) is intentionally NOT
# sent — this codebase already routes phones through redact_phone() for logs.
import sentry_sdk

_sentry_dsn = os.getenv("SENTRY_DSN")
if _sentry_dsn:
    sentry_sdk.init(
        dsn=_sentry_dsn,
        traces_sample_rate=0.1,
        send_default_pii=False,
        environment=os.getenv("RAILWAY_ENVIRONMENT", "production"),
        release=os.getenv("RAILWAY_DEPLOYMENT_ID"),
    )

import httpx
from fastapi import BackgroundTasks, FastAPI, Request
from fastapi.responses import JSONResponse

from retell_auth import (
    read_and_verify,
    unauthorized_response,
    verify_admin_token,
    forbidden_response,
)

# Import configuration and clients
from config import (
    supabase,
    sb_exec,
    ZEP_API_KEY,
    ZEP_BASE_URL,
    ZEP_HEADERS,
    get_zep_client,
    get_http_client,
    normalize_phone,
    redact_phone,
    lifespan,
    logger,
    ADVISORY_ENABLED,
)

# Import skills
from skills import (
    # Memory
    lookup_caller_fast,
    save_call_to_zep,
    zep_update_user_metadata,
    # Specialists
    lookup_specialist_by_town,
    lookup_staff_by_name,
    is_lps,
    # Knowledge
    search_knowledge_base,
    # Leads
    capture_lead,
    update_lead_with_name,
    create_message_for_specialist,
    update_message_for_specialist,
    mark_message_emailed,
    list_unsent_messages,
    # Customers (Phase 1: caller_contacts phone -> customer + warehouse)
    lookup_customer_by_phone,
    # Warehouses (get_warehouse tool — moved off Vercel to Railway 2026-06-05)
    lookup_warehouse,
    # Products (search_products + get_recommendations — moved off Vercel)
    search_products,
    recommend_products,
)
from skills.memory import _fire_and_forget
from skills.specialists import get_specialist_by_email, lookup_staff_by_phone
from skills.warehouses import lookup_warehouse_by_did

# Main office fallback number for the voice agent. Single source of truth —
# used by lookup_staff, lookup_staff_by_name, and schedule_callback when a
# request can't be routed to a specific person.
MFC_MAIN_OFFICE_PHONE = "406-728-7020"
MFC_MAIN_OFFICE_E164 = "+1" + MFC_MAIN_OFFICE_PHONE.replace("-", "")


def _to_e164(phone) -> str | None:
    """Normalize a US/Canada number to E.164 (+1XXXXXXXXXX).

    The `specialists.phone` column holds mixed formats (bare 10-digit,
    dashed, one row with +1). Retell's transfer flow only dials E.164, so
    anything we hand back as a transfer destination MUST go through here.
    Returns None when the value can't be normalized — callers should fall
    back to the main office rather than passing garbage to the dialer.
    """
    if not phone:
        return None
    digits = "".join(c for c in str(phone) if c.isdigit())
    if len(digits) == 10:
        return "+1" + digits
    if len(digits) == 11 and digits.startswith("1"):
        return "+" + digits
    return None

# ============================================================================
# CALL CACHE - Store Zep lookups from call_started for reuse at call_ended
# ============================================================================
# Keyed by phone number (or widget_<call_id>), stores {"data": dict, "ts": float}.
# Entries auto-expire after CALL_CACHE_TTL_SECONDS so stalled/abandoned calls
# can't leak memory if call_ended never fires.
#
# PROCESS-LOCAL: This cache lives in the Python process. The Procfile pins
# uvicorn to --workers 1 for exactly this reason. If you ever need to scale
# out horizontally, swap this for a shared store (Redis) — otherwise
# call_inbound state won't match call_ended state across workers/pods.

CALL_CACHE_TTL_SECONDS = 60 * 60  # 1 hour — longer than any real call
_CACHE_SWEEP_INTERVAL = 300  # Evict expired entries at most every 5 minutes
_call_cache: dict[str, dict] = {}
_last_cache_sweep: float = 0.0


def _cache_set(key: str, data: dict) -> None:
    _call_cache[key] = {"data": data, "ts": time.time()}
    _cache_evict_expired()


def _cache_get(key: str) -> dict | None:
    entry = _call_cache.get(key)
    if not entry:
        _cache_evict_expired()  # opportunistic sweep on miss
        return None
    if time.time() - entry["ts"] > CALL_CACHE_TTL_SECONDS:
        _call_cache.pop(key, None)
        return None
    return entry["data"]


def _cache_evict_expired() -> None:
    """Drop entries past their TTL. Rate-limited so reads don't scan the
    whole dict on every webhook hit."""
    global _last_cache_sweep
    now = time.time()
    if now - _last_cache_sweep < _CACHE_SWEEP_INTERVAL:
        return
    _last_cache_sweep = now
    expired = [k for k, v in _call_cache.items() if now - v["ts"] > CALL_CACHE_TTL_SECONDS]
    for k in expired:
        _call_cache.pop(k, None)


def _stash_recent_specialist(caller_key: str, *,
                              specialist_id, specialist_name, specialist_email,
                              specialist_phone=None, is_lps=None,
                              source: str = "") -> None:
    """Save the most recent specialist resolution for this caller into the
    per-call cache. Used by `schedule_callback` to fill in arguments when
    the agent calls the tool without specialist info (which happens when
    the LLM forgets to copy values from the prior tool's response), and by
    `transfer_call_tool` so a name-based lookup transfers to the person the
    caller actually asked for instead of re-deriving by territory.

    Source is a free-form tag (e.g. "lookup_town", "lookup_staff_by_name")
    so log lines can show which path filled the gap.
    """
    if not caller_key:
        return
    entry = _call_cache.get(caller_key)
    if not entry:
        entry = {"data": {}, "ts": time.time()}
        _call_cache[caller_key] = entry
    elif not isinstance(entry.get("data"), dict):
        entry["data"] = {}
    entry["data"]["recent_specialist"] = {
        "id": specialist_id,
        "name": specialist_name,
        "email": specialist_email,
        "phone": specialist_phone,
        "is_lps": bool(is_lps),
        "source": source,
        "ts": time.time(),
    }
    entry["ts"] = time.time()


# Both /retell-inbound-webhook and /retell-webhook receive call_ended (when
# both are registered in the Retell dashboard) and both used to save the
# transcript to Zep — appending every message to the same call_{call_id}
# thread twice and polluting returning-caller memory. Whichever webhook
# arrives first claims the call_id here; the other skips the save.
# Process-local like _call_cache (Procfile pins --workers 1).
_ZEP_SAVE_TTL_SECONDS = 60 * 60
_zep_saved_calls: dict[str, float] = {}


def _claim_zep_save(call_id: str) -> bool:
    """Return True if this call_id has not been saved to Zep yet (and mark
    it claimed). Return False if another webhook already saved it."""
    if not call_id:
        return True  # can't dedupe without an id — let the save proceed
    now = time.time()
    expired = [k for k, ts in _zep_saved_calls.items() if now - ts > _ZEP_SAVE_TTL_SECONDS]
    for k in expired:
        _zep_saved_calls.pop(k, None)
    if call_id in _zep_saved_calls:
        return False
    _zep_saved_calls[call_id] = now
    return True


def _release_zep_save(call_id: str) -> None:
    """Un-claim a call_id after a FAILED Zep save so the other webhook's
    call_ended (which usually arrives within seconds) can retry instead of
    skipping — otherwise a transient Zep error permanently loses the
    transcript from caller memory."""
    if call_id:
        _zep_saved_calls.pop(call_id, None)


# ============================================================================
# ONE MESSAGE EMAIL PER CALL (2026-11-14)
# ============================================================================
# The agent may fire schedule_callback several times in one call: it sends as
# soon as it has the gist, the caller corrects it, then gives a name. Each
# call used to insert a callbacks row AND email immediately, so on 2026-11-13
# the Dillon store got three differently-worded emails 19 seconds apart for
# one message (call_cc02c1d3e169d18fbee0176afa7) and had to guess which one
# to trust.
#
# Now the email is HELD, keyed by (call_id, recipient). Repeat calls update
# the same callbacks row and the held email instead of sending again. The
# email goes out once: at call_ended, or after MESSAGE_HOLD_SECONDS with no
# further update (in case call_ended never arrives), or at shutdown.
# Earlier wording is kept in the email under the latest version, because a
# second call may be a separate message rather than a correction.
#
# Process-local like _call_cache (Procfile pins --workers 1). The callbacks
# row is written before the hold starts, so it is the durable record.
#
# DURABILITY (2026-12-10): the hold lives in memory, so a crash/redeploy
# inside it, or Resend being down when it ends, used to lose the email for
# good with nothing left to notice. Now the row carries email_status
# ("pending" -> "sent"): a send is retried, success is recorded on the row,
# and _sweep_unsent_messages re-sends any row still "pending" — at startup
# (covers a crash) and every MESSAGE_SWEEP_SECONDS (covers a Resend outage).
MESSAGE_HOLD_SECONDS = float(os.getenv("MESSAGE_HOLD_SECONDS", "120"))
MESSAGE_SWEEP_SECONDS = float(os.getenv("MESSAGE_SWEEP_SECONDS", "300"))
# Pause before each retry of a failed message email (one initial try + these).
MESSAGE_EMAIL_RETRY_DELAYS = (2.0, 6.0)
_pending_messages: dict[tuple[str, str], dict] = {}
# callbacks ids whose email is being sent right now, so the sweep and a
# flush can never both send the same message.
_sending_callback_ids: set[str] = set()

_PLACEHOLDER_CALLER_NAMES = frozenset(
    {"", "new caller", "caller", "unknown", "unknown caller"}
)


def _is_real_caller_name(name: str | None) -> bool:
    return (name or "").strip().lower() not in _PLACEHOLDER_CALLER_NAMES


def _pending_key(call_id: str, specialist_email: str) -> tuple[str, str] | None:
    if not call_id or not specialist_email:
        return None
    return (call_id, specialist_email.strip().lower())


def _compose_message_versions(versions: list[str]) -> str:
    """Latest wording first; anything said earlier in the call listed below."""
    latest = versions[-1]
    earlier = versions[:-1]
    if not earlier:
        return latest
    lines = [latest, "", "--- Earlier in this same call (the message above is the latest) ---"]
    for i, text in enumerate(earlier, 1):
        lines.append(f"{i}. {text}")
    return "\n".join(lines)


async def _send_message_email(entry: dict, *, retry: bool = True) -> bool:
    """Send one message email and record the result on its callbacks row.

    Retries a failed send (Resend 5xx / timeout) before giving up. On
    success the row is marked sent; on failure it stays "pending" and the
    sweep picks it up later. `retry=False` is for shutdown, where waiting
    out the backoff could outlive the platform's grace period — the startup
    sweep of the next process covers that case instead."""
    callback_id = entry.get("callback_id")
    if callback_id:
        _sending_callback_ids.add(callback_id)
    try:
        delays = MESSAGE_EMAIL_RETRY_DELAYS if retry else ()
        for attempt in range(len(delays) + 1):
            ok = await send_specialist_email(
                specialist_email=entry["specialist_email"],
                specialist_name=entry.get("specialist_name") or "Team",
                caller_name=entry.get("caller_name") or "Unknown caller",
                caller_phone=entry.get("caller_phone") or "unknown",
                caller_location="",
                call_summary=entry["call_summary"],
                duration=None,
            )
            if ok:
                await mark_message_emailed(callback_id)
                return True
            if attempt < len(delays):
                logger.warning(
                    f"[MESSAGE] Email to {entry['specialist_email']} failed "
                    f"(attempt {attempt + 1}) — retrying in {delays[attempt]:.0f}s"
                )
                await asyncio.sleep(delays[attempt])
        logger.error(
            f"[MESSAGE] Email to {entry['specialist_email']} NOT sent after "
            f"{len(delays) + 1} attempt(s) (callback {callback_id or 'none — NO ROW, MESSAGE AT RISK'}); "
            f"{'the sweep will retry it' if callback_id else 'nothing will retry it'}"
        )
        return False
    finally:
        if callback_id:
            _sending_callback_ids.discard(callback_id)


async def _flush_pending_message(key: tuple[str, str], *, why: str) -> bool:
    """Send the held email for one (call, recipient). Safe to call twice:
    whoever pops the entry sends it."""
    entry = _pending_messages.pop(key, None)
    if not entry:
        return False
    timer = entry.get("timer")
    if timer and timer is not asyncio.current_task():
        timer.cancel()
    logger.info(
        f"[MESSAGE] Sending held message for call {key[0]} to {key[1]} "
        f"({len(entry['versions'])} version(s), trigger: {why})"
    )
    entry["call_summary"] = _compose_message_versions(entry["versions"])
    return await _send_message_email(entry, retry=(why != "shutdown"))


async def _sweep_unsent_messages() -> int:
    """Re-send message emails whose callbacks row is still "pending": the
    process died during the hold, or every send attempt failed. Returns the
    number sent."""
    if not RESEND_API_KEY:
        return 0
    rows = await list_unsent_messages(min_age_seconds=MESSAGE_HOLD_SECONDS + 60)
    held = {e.get("callback_id") for e in _pending_messages.values()}
    sent = 0
    for row in rows:
        row_id = row.get("id")
        if not row_id or not row.get("specialist_email"):
            continue
        if row_id in held or row_id in _sending_callback_ids:
            continue
        logger.warning(
            f"[MESSAGE] Sweep: callback {row_id} (taken {row.get('created_at')}) "
            f"was never emailed — sending now"
        )
        phone = row.get("caller_phone")
        ok = await _send_message_email(
            {
                "callback_id": row_id,
                "specialist_email": row["specialist_email"],
                "specialist_name": row.get("specialist_assigned"),
                "caller_name": row.get("caller_name"),
                "caller_phone": None if phone == "unknown" else phone,
                "call_summary": row.get("notes") or "(no details provided)",
            },
            retry=False,  # the next sweep is the retry
        )
        sent += 1 if ok else 0
    return sent


async def _sweep_loop() -> None:
    """Run the unsent-message sweep at startup, then on a timer."""
    await asyncio.sleep(5)  # let the HTTP clients finish starting
    while True:
        try:
            await _sweep_unsent_messages()
        except asyncio.CancelledError:
            raise
        except Exception as e:
            logger.error(f"[MESSAGE] Sweep failed: {e}", exc_info=True)
        await asyncio.sleep(MESSAGE_SWEEP_SECONDS)


async def _flush_after_hold(key: tuple[str, str]) -> None:
    await asyncio.sleep(MESSAGE_HOLD_SECONDS)
    await _flush_pending_message(key, why="hold timeout")


def _arm_hold_timer(key: tuple[str, str], entry: dict) -> None:
    old = entry.get("timer")
    if old:
        old.cancel()
    entry["timer"] = asyncio.create_task(_flush_after_hold(key))


async def _flush_call_messages(call_id: str, *, why: str = "call_ended") -> None:
    """Send every held message for this call (one per recipient)."""
    if not call_id:
        return
    for key in [k for k in _pending_messages if k[0] == call_id]:
        await _flush_pending_message(key, why=why)


async def _flush_all_pending_messages() -> None:
    """Shutdown hook: a redeploy must not swallow a held message."""
    for key in list(_pending_messages):
        await _flush_pending_message(key, why="shutdown")


def _extract_args(body: dict) -> dict:
    """Retell has changed its tool-call body shape multiple times. Today
    (2026-05-13) the actual arguments arrive under `body["args"]` with the
    tool's own name as a top-level `body["name"]` field. Earlier versions
    used `body["arguments"]`. Some very early versions sent args flat at
    the top level.

    Read from whichever is present, in order of preference:
        1. body["args"]       (current Retell, 2026-05-13+)
        2. body["arguments"]  (prior Retell)
        3. body itself        (fallback for unwrapped legacy) — with the
           envelope keys stripped, so `body["name"]` (the TOOL name) can
           never masquerade as a caller_name/search arg again.

    Real production failure that prompted this: on 2026-05-13, every
    lookup_staff_by_name call was hitting the endpoint with shape #1, but
    the code only knew about #2. The endpoint was reading body["name"]
    (which holds the TOOL NAME, e.g., "lookup_staff_by_name") as the
    search query and finding 0 matches. Sheryl Shea was three feet away
    in the specialists table the whole time.
    """
    if isinstance(body.get("args"), dict):
        return body["args"]
    if isinstance(body.get("arguments"), dict):
        return body["arguments"]
    return {k: v for k, v in body.items() if k not in _ENVELOPE_KEYS}


# Retell envelope fields that are never tool arguments. Stripped from the
# legacy flat-body fallback in _extract_args so a future Retell shape change
# fails loudly (missing arg) instead of silently searching for a tool's name.
_ENVELOPE_KEYS = frozenset({"name", "call", "execution_message", "args", "arguments"})


def _get_recent_specialist(caller_key: str) -> dict | None:
    """Pull the most-recent specialist context cached for this caller, or
    None if nothing recorded this call. The cache entry's `data` dict is
    set up by call_inbound — `recent_specialist` is the slot maintained by
    `_stash_recent_specialist` above."""
    if not caller_key:
        return None
    entry = _call_cache.get(caller_key)
    if not entry:
        return None
    data = entry.get("data") or {}
    if not isinstance(data, dict):
        return None
    recent = data.get("recent_specialist")
    # Per-slot staleness check: if call_ended never fired for a previous
    # call (crash, missed webhook), the cache entry survives and a later
    # call from the same phone would inherit the old call's specialist.
    # call_inbound also strips this slot on cache hit — this is the
    # belt-and-suspenders for paths that read it directly.
    if recent and time.time() - recent.get("ts", 0) > CALL_CACHE_TTL_SECONDS:
        data.pop("recent_specialist", None)
        return None
    return recent


# Capitalized words 3+ chars long. Used to mine `message_content`/`reason`
# for staff names when the agent fires schedule_callback without specialist
# info. Real-world example that prompted this: caller said "leave a message
# for Sheryl Shea about X" → agent set message_content="Caller asking about
# her mother's health, requesting confirmation" + reason="message" but
# never called lookup_staff_by_name, so the row landed with NULL specialist
# and the email went to catch-all instead of Sheryl. We extract "Sheryl"
# and "Shea" from the args, look each up, and if a single staff member
# matches across all candidates we fill in the missing args.
_NAME_TOKEN_RE = re.compile(r"\b[A-Z][a-zA-Z]{2,}\b")

# Don't search for these — common English capitalized words that aren't names.
_NAME_STOPWORDS = frozenset({
    "Alright", "And", "Anything", "Are", "Bye", "Can", "Caller", "Day",
    "Did", "Does", "Done", "Friday", "Good", "Got", "Have", "Hello", "Hey",
    "Honestly", "I'm", "Just", "Let", "Look", "Looking", "Maybe",
    "Message", "Mom", "Mother", "Monday", "Montana", "Need", "No", "Not",
    "Okay", "Pleased", "Question", "Right", "Saturday", "She", "Sir",
    "Sunday", "Sure", "Take", "Thank", "Thanks", "That", "The", "This",
    "Thursday", "Today", "Tomorrow", "Tuesday", "Wednesday", "Well",
    "What", "When", "Where", "Who", "Why", "Will", "Yeah", "Yes",
    "You", "Your", "MFC", "AI", "Wind", "Rain", "Feed", "Company",
})


async def _scan_args_for_specialist(args: dict, caller_name: str | None) -> dict | None:
    """Mine the agent's tool-call args for a named specialist when the agent
    forgot to pass specialist_id/email. Returns the matched specialist dict
    or None.

    Strategy: extract Capitalized 3+-char tokens from `message_content`,
    `reason`, and any other free-text fields; look each one up against the
    specialists table; succeed only if a SINGLE specialist matches across
    all candidates. Multi-match results are intentionally ignored — sending
    to the wrong specialist is worse than catch-all.
    """
    haystacks = []
    for key in ("message_content", "notes", "reason", "name", "specialist_name"):
        v = args.get(key)
        if v and isinstance(v, str):
            haystacks.append(v)
    if not haystacks:
        return None

    # Exclude the caller's own name so a caller named "Brady" doesn't
    # accidentally route their own message to Brady Johnson.
    excluded = set(_NAME_STOPWORDS)
    if caller_name:
        for tok in caller_name.split():
            excluded.add(tok.title())

    candidates: set[str] = set()
    for hay in haystacks:
        for m in _NAME_TOKEN_RE.findall(hay):
            if m in excluded:
                continue
            candidates.add(m)

    if not candidates:
        return None

    logger.info(f"[SCHEDULE_CALLBACK] Layer 1.5 scanning candidates: {sorted(candidates)}")

    # Run each candidate through the existing fuzzy matcher. Collect unique
    # specialists across all candidates (keyed by id to dedupe matches that
    # the same person triggered via both first and last name).
    matched: dict[str, dict] = {}
    for cand in candidates:
        try:
            for r in await lookup_staff_by_name(cand):
                rid = r.get("id")
                if rid and rid not in matched:
                    matched[rid] = r
        except Exception as e:
            logger.warning(f"[SCHEDULE_CALLBACK] Layer 1.5 lookup error for '{cand}': {e}")

    if len(matched) == 1:
        spec = next(iter(matched.values()))
        logger.info(
            f"[SCHEDULE_CALLBACK] Layer 1.5 extracted {spec.get('full_name')} "
            f"<{spec.get('email')}> from args"
        )
        return spec
    elif len(matched) > 1:
        logger.warning(
            f"[SCHEDULE_CALLBACK] Layer 1.5 found multiple specialists "
            f"({[s.get('full_name') for s in matched.values()]}) — not "
            f"auto-picking, falling through to catch-all"
        )
    return None

# ============================================================================
# EMAIL CONFIGURATION
# ============================================================================

RESEND_API_KEY = os.getenv("RESEND_API_KEY", "")
FROM_EMAIL = os.getenv("FROM_EMAIL", "notifications@axmen.com")

# ---------------------------------------------------------------------------
# OVERSIGHT CC (2026-09-17)
# ---------------------------------------------------------------------------
# Every call notification — the call_ended transcript AND the schedule_callback
# message — also copies this address, so there is one inbox that sees what the
# phone is actually catching and what callers are asking for.
#
# Why this became necessary: before the store lines went live, anything without
# a resolved specialist fell to the catch-all, which IS Guy — so he saw most
# traffic by accident. Store-line calls now route to the store manager instead
# (Kase, Tamra, Brenda, Dan, Kristena), and on 2026-09-12 that silently took
# Guy out of the loop on the first real customer message.
#
# Defaults to CATCHALL_MESSAGE_EMAIL so no new Railway variable is needed.
# Set ALWAYS_CC_EMAIL="" to switch the copies off.
ALWAYS_CC_EMAIL = os.getenv(
    "ALWAYS_CC_EMAIL",
    os.getenv("CATCHALL_MESSAGE_EMAIL", ""),
).strip()

def _email_payload(to_email: str, subject: str, html_content: str) -> dict:
    """Resend payload, adding the oversight CC when one is configured.

    Skipped when the CC address IS the primary recipient — otherwise a call
    that already fell through to the catch-all would deliver twice to the
    same inbox and look like a duplicate-send bug.
    """
    payload = {
        "from": FROM_EMAIL,
        "to": [to_email],
        "subject": subject,
        "html": html_content,
    }
    primary = (to_email or "").strip().lower()
    if ALWAYS_CC_EMAIL and ALWAYS_CC_EMAIL.lower() != primary:
        payload["cc"] = [ALWAYS_CC_EMAIL]
    return payload


async def send_specialist_email(specialist_email: str, specialist_name: str, caller_name: str, 
                                caller_phone: str, caller_location: str, call_summary: str,
                                duration: int = None):
    """Send email notification to specialist about new call"""
    if not RESEND_API_KEY:
        logger.warning("RESEND_API_KEY not set - skipping email")
        return False
    
    try:
        # Format duration nicely
        duration_str = f"{duration}s" if duration else "Unknown"
        if duration and duration >= 60:
            minutes = duration // 60
            seconds = duration % 60
            duration_str = f"{minutes}m {seconds}s"
        
        # Subject is a plain text field — Resend handles escaping.
        subject = f"New Call from {caller_name or caller_phone}"

        # Escape every caller-/ASR-supplied field before it lands in HTML.
        # Transcripts are arbitrary user speech and can contain `<`, `>`, `&`,
        # or even literal HTML/script fragments that most mail clients will
        # render. Treat them all as untrusted.
        safe_specialist = html.escape(specialist_name or "")
        safe_caller = html.escape(caller_name or "Unknown")
        safe_phone = html.escape(caller_phone or "")
        safe_location = html.escape(caller_location or "Not specified")
        safe_duration = html.escape(duration_str)
        safe_time = html.escape(datetime.now(MOUNTAIN_TZ).strftime("%Y-%m-%d %I:%M %p MT"))
        safe_summary = html.escape(call_summary or "No transcript available")

        html_content = f"""
        <h2>New Call Received</h2>
        <p><strong>Specialist:</strong> {safe_specialist}</p>
        <hr>
        <p><strong>Caller:</strong> {safe_caller}</p>
        <p><strong>Phone:</strong> {safe_phone}</p>
        <p><strong>Location:</strong> {safe_location}</p>
        <p><strong>Duration:</strong> {safe_duration}</p>
        <p><strong>Time:</strong> {safe_time}</p>
        <hr>
        <h3>Conversation:</h3>
        <p style="white-space: pre-wrap; font-family: monospace; background: #f5f5f5; padding: 10px; border-radius: 5px;">{safe_summary}</p>
        <hr>
        <p><small>This is an automated notification from Montana Feed Company voice system.</small></p>
        """
        
        # Send via Resend API using the persistent outbound client — avoids
        # a TCP+TLS handshake on every send.
        client = get_http_client()
        if client is None:
            logger.error("❌ Outbound HTTP client not initialized — email skipped")
            return False

        response = await client.post(
            "https://api.resend.com/emails",
            headers={
                "Authorization": f"Bearer {RESEND_API_KEY}",
                "Content-Type": "application/json",
            },
            json=_email_payload(specialist_email, subject, html_content),
        )

        if response.status_code == 200:
            cc_note = ""
            if ALWAYS_CC_EMAIL and ALWAYS_CC_EMAIL.lower() != (specialist_email or "").strip().lower():
                cc_note = f" (cc {ALWAYS_CC_EMAIL})"
            logger.info(f"✅ Email sent to {specialist_email}{cc_note}")
            return True
        else:
            logger.error(f"❌ Email failed: {response.status_code} - {response.text}")
            return False
                
    except Exception as e:
        logger.error(f"❌ Email error: {e}", exc_info=True)
        return False

# ============================================================================
# FASTAPI APPLICATION
# ============================================================================

@asynccontextmanager
async def _app_lifespan(app):
    """config.lifespan plus the unsent-message sweep and a shutdown flush of
    held message emails. Both run inside the config context so the Resend
    client is open."""
    async with lifespan(app):
        sweeper = asyncio.create_task(_sweep_loop())
        yield
        sweeper.cancel()
        await _flush_all_pending_messages()


app = FastAPI(
    title="Montana Feed Retell Webhook",
    lifespan=_app_lifespan
)

# ============================================================================
# WEBHOOK ENDPOINTS
# ============================================================================

@app.get("/health")
async def health_check():
    """Public health check. Keep the payload to boolean feature flags and
    static service metadata — do NOT leak runtime state like live call
    counts here (use /debug/state behind the admin token for that)."""
    return {
        "status": "healthy",
        "service": "montana-feed-retell-webhook",
        "version": "3.1.1",
        "memory_enabled": bool(ZEP_API_KEY),
        "supabase_enabled": supabase is not None,
        "email_enabled": bool(RESEND_API_KEY),
        # Boolean feature flag, same as the others — lets a deploy be verified
        # as advisory-off without placing a test call.
        "advisory_enabled": ADVISORY_ENABLED,
        "persistent_client": get_zep_client() is not None,
        "timestamp": datetime.now(timezone.utc).isoformat(),
    }


@app.get("/debug/state")
async def debug_state(request: Request):
    """Admin-only runtime state (cache size, bg task count). Requires the
    same X-Admin-Token used by /fix-zep-user and /set-user-location."""
    if not verify_admin_token(request):
        return forbidden_response()
    from skills.memory import _background_tasks
    return {
        "active_calls_cached": len(_call_cache),
        "background_tasks": len(_background_tasks),
        "timestamp": datetime.now(timezone.utc).isoformat(),
    }


@app.post("/retell-inbound-webhook")
async def retell_inbound_webhook(request: Request, background_tasks: BackgroundTasks):
    """Inbound webhook - handles call_started and call_ended events."""
    ok, _raw, body = await read_and_verify(request)
    if not ok:
        return unauthorized_response()
    try:
        event = body.get("event")

        logger.info(f"=== INBOUND WEBHOOK ===")
        logger.info(f"Event: {event}")

        # ========================================================================
        # CALL STARTED - Set dynamic variables with memory context
        # ========================================================================
        if event in ["call_inbound", "call_started"]:
            # Try both data structures
            call_data = body.get("call_inbound") or body.get("call", {})
            from_number = call_data.get("from_number", "")
            to_number = call_data.get("to_number", "")
            agent_id = call_data.get("agent_id", "")

            # Widget calls have no from_number — use call_id as fallback
            call_id = call_data.get("call_id", "")
            is_widget = not from_number
            caller_key = from_number or f"widget_{call_id}"

            logger.info(f"Inbound: {redact_phone(caller_key)} -> {redact_phone(to_number)} (agent: {agent_id}, {'widget' if is_widget else 'phone'})")

            # Per-store routing (Option B, 2026-08-04): which store line did
            # they dial? Runs FRESH on every event — never from the caller
            # cache, since the same caller can ring different store lines.
            # Returns None for the shared/widget number (all vars stay "").
            store = await lookup_warehouse_by_did(to_number) if to_number else None

            # Check if we already cached this caller (call_inbound fires before call_started)
            redacted_key = redact_phone(caller_key)
            cached = _cache_get(caller_key)
            if cached is not None:
                memory_data = cached
                # A new call is starting — any recent_specialist in the entry
                # is left over from a previous call whose call_ended never
                # cleaned up (crash/missed webhook). No tool call has run yet
                # this call, so the slot can't legitimately exist here. Drop
                # it so schedule_callback can't route this call's message to
                # the LAST call's specialist.
                if isinstance(memory_data, dict) and memory_data.pop("recent_specialist", None):
                    logger.info(f"[CACHE HIT] Dropped stale recent_specialist for {redacted_key}")
                logger.info(f"[CACHE HIT] Using cached caller data for {redacted_key}")
            elif is_widget:
                # Widget caller — no Zep history possible, return new caller defaults
                memory_data = {
                    "found": False, "user_id": f"widget_{call_id}",
                    "caller_name": None, "caller_location": None,
                    "caller_specialist": None, "conversation_history": "",
                    "message": "Widget caller",
                    "customer_id": "", "primary_warehouse": "",
                    "is_existing_customer": False,
                    "staff_name": "", "staff_role": "",
                }
                _cache_set(caller_key, memory_data)
                logger.info(f"[WIDGET] New widget caller, cached as {redacted_key}")
            else:
                # First event for this call — Zep lookup + customer_contacts lookup
                # in parallel, then merge. Customer data trumps "Caller"/"Unknown"
                # name placeholders from Zep but doesn't override a real Zep name
                # (a caller may have introduced themselves differently than the
                # billing record knows them).
                memory_data, customer_data, staff_match = await asyncio.gather(
                    lookup_caller_fast(caller_key),
                    lookup_customer_by_phone(caller_key),
                    lookup_staff_by_phone(caller_key),
                )

                # Staff recognition: if the caller's number belongs to an active
                # employee in `specialists`, surface that to the agent. Their
                # name from the staff table beats a Zep placeholder.
                if staff_match:
                    memory_data["staff_name"] = staff_match["full_name"]
                    memory_data["staff_role"] = staff_match.get("role") or ""
                    # The employee directory is AUTHORITATIVE for a staff
                    # member's name — it beats whatever Zep learned, not just a
                    # placeholder. Hannah Imer's cell is the phone on the Kraft
                    # Farms account (caller_contacts C-200171, "KRAFT FARMS -
                    # HANNAH IMER"), so an early call taught Zep that as her
                    # name. Once Zep held it, it was no longer a placeholder and
                    # the old condition below never fired again — she was
                    # greeted "Kraft Farms - Hannah Imer" on every call since.
                    memory_data["caller_name"] = staff_match["full_name"]
                else:
                    memory_data["staff_name"] = ""
                    memory_data["staff_role"] = ""

                if customer_data:
                    # Prefer Zep name when set + non-placeholder; otherwise use
                    # customer name from caller_contacts. Never for staff — an
                    # employee whose cell is listed on a customer account (as a
                    # ranch's contact person) must stay themselves.
                    zep_name = (memory_data.get("caller_name") or "").strip()
                    placeholder = (
                        not staff_match
                        and zep_name.lower() in {"", "caller", "unknown", "new caller"}
                    )
                    if placeholder and customer_data.get("customer_name"):
                        memory_data["caller_name"] = customer_data["customer_name"]
                        logger.info(
                            f"[CUSTOMER] Filled caller_name from caller_contacts: "
                            f"{customer_data['customer_name']}"
                        )

                    # Always copy the operational fields the agent needs even when
                    # Zep already had a name.
                    memory_data["customer_id"] = customer_data.get("customer_id") or ""
                    memory_data["primary_warehouse"] = customer_data.get("primary_warehouse") or ""
                    memory_data["is_existing_customer"] = bool(customer_data.get("is_existing_customer"))
                    memory_data["customer_city"] = customer_data.get("city") or ""
                    memory_data["customer_last_purchase"] = customer_data.get("last_purchase") or ""
                else:
                    # Zero out the customer fields so downstream code can rely on
                    # them being present regardless of match status.
                    memory_data["customer_id"] = ""
                    memory_data["primary_warehouse"] = ""
                    memory_data["is_existing_customer"] = False
                    memory_data["customer_city"] = ""
                    memory_data["customer_last_purchase"] = ""

                _cache_set(caller_key, memory_data)
                logger.info(f"[CACHE MISS] Looked up Zep+customer_contacts, cached for {redacted_key}")

            caller_name = memory_data.get("caller_name")
            caller_location = memory_data.get("caller_location")
            caller_specialist = memory_data.get("caller_specialist")
            conversation_history = memory_data.get("conversation_history", "")
            primary_warehouse = memory_data.get("primary_warehouse", "")
            is_existing_customer = memory_data.get("is_existing_customer", False)

            # Always include all variables as strings (no None values). Booleans
            # become "true"/"false" so the agent prompt can compare them cleanly.
            dynamic_vars = {
                "name": caller_name if caller_name else "New caller",
                "is_returning": "true" if caller_name else "false",
                "conversation_history": conversation_history or "",
                "location": caller_location or "",
                "specialist": caller_specialist or "",
                # Phase 1 customer-aware routing additions
                "warehouse": primary_warehouse or "",
                "is_customer": "true" if is_existing_customer else "false",
                "customer_city": memory_data.get("customer_city", "") or "",
                "last_purchase": memory_data.get("customer_last_purchase", "") or "",
                # Staff recognition (2026-08-04): set when the caller's number
                # matches an active row in `specialists`.
                "is_staff": "true" if memory_data.get("staff_name") else "false",
                "staff_role": memory_data.get("staff_role", "") or "",
                # Per-store routing (2026-08-04): set when to_number matches a
                # warehouses.retell_did. Empty on the shared/widget number.
                "is_store_line": "true" if store else "false",
                "store_name": (store.get("city") or "") if store else "",
                "store_manager": (store.get("manager_name") or "") if store else "",
                "store_hours": (store.get("operating_hours") or "") if store else "",
                "store_phone": (store.get("phone") or "") if store else "",
            }

            # Stash the store's routing info on the caller's cache entry so
            # call_ended / schedule_callback can prefer the store manager over
            # the global catch-all. Overwritten every call, so a caller who
            # rings a different store next time gets the right routing.
            memory_data["store_name"] = (store.get("city") or "") if store else ""
            memory_data["store_manager"] = (store.get("manager_name") or "") if store else ""
            memory_data["store_manager_email"] = (store.get("manager_email") or "") if store else ""
            _cache_set(caller_key, memory_data)

            logger.info(
                f"[INBOUND] Dynamic vars: name={dynamic_vars['name']}, "
                f"location={dynamic_vars['location'] or 'None'}, "
                f"specialist={dynamic_vars['specialist'] or 'None'}, "
                f"warehouse={dynamic_vars['warehouse'] or 'None'}, "
                f"is_customer={dynamic_vars['is_customer']}"
            )
            
            if conversation_history:
                logger.info(f"[INBOUND] Context: {conversation_history[:100]}")

            return JSONResponse(content={
                "call_inbound": {
                    "dynamic_variables": dynamic_vars
                }
            })

        # ========================================================================
        # CALL ENDED - Save to Supabase conversations + messages tables
        # ========================================================================
        elif event == "call_ended":
            call_data = body.get("call", {})
            from_number = call_data.get("from_number", "")
            to_number = call_data.get("to_number", "")
            call_id = call_data.get("call_id", "")
            agent_id = call_data.get("agent_id", "")
            
            # Get transcript if available
            transcript = call_data.get("transcript", "")
            transcript_object = call_data.get("transcript_object", [])
            
            # Get call duration and timestamps
            start_time = call_data.get("start_timestamp")
            end_time = call_data.get("end_timestamp")
            duration_seconds = None
            start_datetime = None
            end_datetime = None
            
            if start_time and end_time:
                duration_seconds = int((end_time - start_time) / 1000)
                start_datetime = datetime.fromtimestamp(start_time / 1000, tz=timezone.utc)
                end_datetime = datetime.fromtimestamp(end_time / 1000, tz=timezone.utc)
            
            # Widget calls have no from_number — use call_id as fallback
            is_widget = not from_number
            caller_key = from_number or f"widget_{call_id}"

            logger.info(f"[CALL_ENDED] {redact_phone(caller_key)} ({'widget' if is_widget else 'phone'}), duration: {duration_seconds}s")

            # Send any message email held during the call — first, so nothing
            # below can fail before it goes out.
            _fire_and_forget(_flush_call_messages(call_id), label=f"flush_messages({call_id})")

            # Use cached memory data if available, otherwise fall back to Zep
            cached = _cache_get(caller_key)
            # A tool call can create a cache entry holding ONLY
            # recent_specialist (_stash_recent_specialist on a cache miss,
            # e.g. after a mid-call redeploy). That is not caller data —
            # treating it as a hit skipped the lookup and mailed "Unknown
            # Caller". Only an entry call_inbound wrote (it has "found") counts.
            if isinstance(cached, dict) and "found" in cached:
                memory_data = cached
                logger.info(f"[CACHE HIT] Using cached Zep data for call_ended")
            elif is_widget:
                memory_data = {
                    "found": False, "caller_name": None,
                    "caller_location": None, "caller_specialist": None
                }
                logger.info(f"[WIDGET] No cached data for widget caller")
            else:
                logger.info(f"[CACHE MISS] No cached data - looking up Zep for call_ended")
                memory_data = await lookup_caller_fast(caller_key)

            caller_name = memory_data.get("caller_name")
            caller_location = memory_data.get("caller_location")
            specialist_name = memory_data.get("caller_specialist")

            logger.info(f"[MEMORY] Name: {caller_name or 'Unknown'}")
            logger.info(f"[MEMORY] Location: {caller_location or 'Unknown'}")
            logger.info(f"[MEMORY] Specialist: {specialist_name or 'Unknown'}")

            # Save transcript to Zep if available (use phone for Zep, skip for widget)
            if transcript_object and len(transcript_object) > 0:
                if is_widget:
                    logger.info(f"[WIDGET] Skipping Zep save (no phone number for memory)")
                elif not _claim_zep_save(call_id):
                    logger.info(f"[SAVE] Zep save for {call_id} already handled by the other webhook — skipping")
                else:
                    logger.info(f"[SAVE] Saving {len(transcript_object)} messages to Zep")
                    save_result = await save_call_to_zep(from_number, transcript_object, call_id, caller_name)
                    if not save_result.get("success"):
                        _release_zep_save(call_id)
                        logger.warning(f"[SAVE] Zep save failed for {call_id} — claim released for retry")

            # Create a formatted summary from transcript
            call_summary = ""
            if transcript_object:
                messages = []
                for msg in transcript_object:
                    role = "Caller" if msg.get("role") == "user" else "Agent"
                    content = msg.get("content", "")
                    if content:
                        messages.append(f"{role}: {content}")
                call_summary = "\n\n".join(messages)
            elif transcript:
                call_summary = transcript

            # ====================================================================
            # SAVE TO SUPABASE
            # ====================================================================
            conversation_id = None
            
            if supabase:
                try:
                    now_iso = datetime.now(timezone.utc).isoformat()

                    # Per-store attribution (2026-09-11). Prefer the cache set at
                    # call_inbound; fall back to a fresh DID lookup if this pod
                    # never saw call_inbound (multi-worker, or a restart mid-call).
                    store_code = ""
                    store_city = (cached or {}).get("store_name") or ""
                    if to_number:
                        store_row = await lookup_warehouse_by_did(to_number)
                        if store_row:
                            store_code = store_row.get("warehouse_code") or ""
                            store_city = store_row.get("city") or store_city

                    conversation_data = {
                        "id": str(uuid.uuid4()),
                        "phone_number": from_number or f"widget_{call_id}",
                        "conversation_type": "voice_call",
                        "direction": "inbound",
                        "status": "completed",
                        "start_time": start_datetime.isoformat() if start_datetime else None,
                        "end_time": end_datetime.isoformat() if end_datetime else None,
                        "duration_seconds": duration_seconds,
                        "vapi_call_id": call_id,
                        # ai_summary is `text` in Postgres with no length limit, but
                        # this was clipped to 500 chars — which silently truncated
                        # every call over ~90 seconds and made the stored transcript
                        # useless for reviewing what actually happened. Store it all.
                        "ai_summary": call_summary or None,
                        "to_number": to_number or None,
                        "store_code": store_code or None,
                        "store_name": store_city or None,
                        "created_at": now_iso,
                        "updated_at": now_iso,
                    }

                    # Wrap blocking Supabase call so it doesn't block the event loop
                    conversation_result = await sb_exec(
                        lambda: supabase.table("conversations").insert(conversation_data).execute(),
                        what="conversations insert",
                        idempotent=False,
                    )

                    if conversation_result.data and len(conversation_result.data) > 0:
                        conversation_id = conversation_result.data[0]["id"]
                        logger.info(f"✅ Created conversation: {conversation_id}")

                        # Defensive: only iterate if we actually have a list of dicts
                        if isinstance(transcript_object, list) and transcript_object:
                            messages_payload = []
                            for msg in transcript_object:
                                if not isinstance(msg, dict):
                                    continue
                                content = msg.get("content", "")
                                if not content:
                                    continue
                                messages_payload.append({
                                    "id": str(uuid.uuid4()),
                                    "conversation_id": conversation_id,
                                    "content": content,
                                    "sender": "user" if msg.get("role") == "user" else "assistant",
                                    "message_type": "voice",
                                    "created_at": now_iso,
                                })

                            if messages_payload:
                                # Single batched insert instead of N inserts
                                await sb_exec(
                                    lambda: supabase.table("conversation_messages").insert(messages_payload).execute(),
                                    what="conversation_messages insert",
                                    idempotent=False,
                                )
                                logger.info(f"✅ Saved {len(messages_payload)} messages to conversation_messages (batched)")

                except Exception as e:
                    logger.error(f"❌ Failed to save to Supabase: {e}", exc_info=True)

            # ====================================================================
            # SEND EMAIL — store line → store manager; else specialist; else catch-all
            # ====================================================================
            # Store-line calls go to the STORE MANAGER first (2026-09-24).
            # Before, a returning caller's remembered specialist won — and
            # lookup_caller_fast auto-assigns one to anyone with a known
            # location — so most Dillon-line transcripts went to the LPS
            # instead of Kase. A call on a store's own line belongs to that
            # store. The shared main line still routes to the specialist.
            specialist_email = None
            cached = _cache_get(caller_key) or {}
            store_email = cached.get("store_manager_email") or ""
            store_label = cached.get("store_name") or ""
            if not store_email and to_number:
                store_row = await lookup_warehouse_by_did(to_number)
                if store_row:
                    store_email = store_row.get("manager_email") or ""
                    store_label = store_row.get("city") or ""
            if store_email:
                specialist_email = store_email
                specialist_name = f"{store_label} store manager"
                logger.info(f"[EMAIL] Store-line call — routing transcript to {store_label} manager")

            if not specialist_email and specialist_name and supabase:
                try:
                    # Sanity-cap inputs before sending to ilike()
                    name_parts = specialist_name.split(None, 1)
                    first_name = name_parts[0][:50]
                    last_name = (name_parts[1] if len(name_parts) > 1 else "")[:50]

                    logger.info(f"[EMAIL] Looking up email for: {first_name} {last_name}")

                    result = await sb_exec(
                        lambda: supabase.table("specialists")
                            .select("email, first_name, last_name")
                            .ilike("first_name", first_name)
                            .ilike("last_name", last_name)
                            .eq("is_active", True)
                            .execute(),
                        what="specialist email lookup",
                        idempotent=True,
                    )

                    if result.data and len(result.data) > 0:
                        specialist_email = result.data[0].get("email")
                        logger.info(f"[EMAIL] Found email: {specialist_email}")
                    else:
                        logger.warning(f"[EMAIL] No specialist found matching: {first_name} {last_name}")

                except Exception as e:
                    logger.error(f"[EMAIL] Specialist lookup error: {e}")

            # Catch-all: if no specialist could be resolved, send the
            # full-transcript email to a triage inbox instead of dropping it.
            # Configurable via CATCHALL_MESSAGE_EMAIL env var.
            if not specialist_email and RESEND_API_KEY:
                catchall = os.getenv("CATCHALL_MESSAGE_EMAIL", FROM_EMAIL).strip()
                if catchall:
                    specialist_email = catchall
                    specialist_name = specialist_name or "Montana Feed Team (catch-all)"
                    logger.warning(
                        f"[EMAIL] No specialist identified for this call — "
                        f"routing transcript to catch-all {catchall}"
                    )

            if specialist_email and RESEND_API_KEY:
                # Fire email in the background so the webhook can return immediately.
                background_tasks.add_task(
                    send_specialist_email,
                    specialist_email=specialist_email,
                    specialist_name=specialist_name,
                    caller_name=caller_name or "Unknown Caller",
                    caller_phone=from_number,
                    caller_location=caller_location or "Unknown",
                    call_summary=call_summary or "No transcript available",
                    duration=duration_seconds,
                )
                logger.info(f"[EMAIL] Queued notification email to {specialist_email} ({specialist_name})")
            else:
                if not specialist_email:
                    logger.warning("[EMAIL] No email recipient resolved (catch-all also empty?)")
                if not RESEND_API_KEY:
                    logger.warning("[EMAIL] RESEND_API_KEY not configured")

            # Clean up cache for this caller
            _call_cache.pop(caller_key, None)
            logger.info(f"[CACHE] Cleaned up cache for {redact_phone(caller_key)}")

            return JSONResponse(content={
                "call_id": call_id,
                "conversation_id": conversation_id,
                "messages_saved": len(transcript_object) if transcript_object else 0,
                "email_sent": bool(specialist_email and RESEND_API_KEY)
            })

        # ========================================================================
        # CALL ANALYZED
        # ========================================================================
        elif event == "call_analyzed":
            logger.info(f"Call analyzed event received")
            return JSONResponse(content={})

        # ========================================================================
        # CHAT INBOUND (SMS)
        # ========================================================================
        elif event == "chat_inbound":
            chat_inbound = body.get("chat_inbound", {})
            logger.info(f"SMS inbound from: {chat_inbound.get('from_number', '')}")
            return JSONResponse(content={"chat_inbound": {}})

        else:
            logger.warning(f"Unknown inbound event: {event}")
            return JSONResponse(content={})

    except Exception as e:
        logger.error(f"Inbound webhook error: {e}", exc_info=True)
        return JSONResponse(content={})


@app.post("/retell-webhook")
async def retell_webhook(request: Request):
    """
    Agent webhook - ONLY handles call_ended for analytics.
    Function calls are handled directly by /retell/functions/* endpoints.
    """
    ok, _raw, body = await read_and_verify(request)
    if not ok:
        return unauthorized_response()
    try:
        event_type = body.get("event", "unknown")
        logger.info(f"[AGENT] Webhook: {event_type}")

        call_data = body.get("call", {})
        call_id = call_data.get("call_id", "unknown")
        phone = call_data.get("from_number", "")
        transcript = call_data.get("transcript_object", [])

        is_widget = not phone
        caller_key = phone or f"widget_{call_id}"

        if event_type == "call_ended":
            _fire_and_forget(_flush_call_messages(call_id), label=f"flush_messages({call_id})")

        if event_type == "call_ended" and transcript and caller_key:
            logger.info(f"[SAVE] Saving {len(transcript)} messages ({'widget' if is_widget else 'phone'})")

            # Dynamic vars live under call.retell_llm_dynamic_variables, and
            # ours is named "name" (set by the call_inbound response above) —
            # the old read (top-level body, key "caller_name") was always None.
            caller_name = (call_data.get("retell_llm_dynamic_variables") or {}).get("name")
            if not caller_name or caller_name == "New caller":
                # Try cache first, then Zep
                cached = _cache_get(caller_key)
                if cached is not None:
                    caller_name = cached.get("caller_name")
                    logger.info(f"[CACHE HIT] Got caller name from cache: {caller_name}")
                elif not is_widget:
                    memory_data = await lookup_caller_fast(phone)
                    caller_name = memory_data.get("caller_name")

            if is_widget:
                logger.info(f"[WIDGET] Skipping Zep save for widget call {call_id}")
                save_result = {"success": True, "message": "Widget call - no Zep save"}
            elif not _claim_zep_save(call_id):
                logger.info(f"[SAVE] Zep save for {call_id} already handled by the other webhook — skipping")
                save_result = {"success": True, "message": "Already saved by other webhook"}
            else:
                save_result = await save_call_to_zep(phone, transcript, call_id, caller_name)
                if not save_result.get("success"):
                    _release_zep_save(call_id)
                    logger.warning(f"[SAVE] Zep save failed for {call_id} — claim released for retry")

            if save_result.get("extracted_name"):
                logger.info(f"[SAVE] Name extracted: {save_result['extracted_name']}")
            if save_result.get("extracted_location"):
                logger.info(f"[SAVE] Location extracted: {save_result['extracted_location']}")

            return JSONResponse(content={
                "call_id": call_id,
                "memory_saved": save_result.get("success", False)
            })

        return JSONResponse(content={"call_id": call_id})

    except Exception as e:
        logger.error(f"[AGENT] Webhook error: {e}", exc_info=True)
        return JSONResponse(status_code=500, content={"error": "Internal server error"})


@app.post("/fix-zep-user")
async def fix_zep_user(request: Request):
    """Fix Zep user data. Admin-only — requires matching X-Admin-Token header."""
    if not verify_admin_token(request):
        return forbidden_response()
    try:
        body = await request.json()
        phone = body.get("phone", "")
        name = body.get("name", "")

        if not phone or not name:
            return {"error": "Provide phone and name"}

        user_id = f"caller_{normalize_phone(phone)}"

        _zep_client = get_zep_client()
        if not _zep_client:
            return {"error": "Zep client not available"}

        response = await _zep_client.patch(
            f"{ZEP_BASE_URL}/users/{user_id}",
            headers=ZEP_HEADERS,
            json={"first_name": name}
        )

        if response.status_code == 200:
            name_parts = name.split(None, 1)
            await update_lead_with_name(phone, name_parts[0], name_parts[1] if len(name_parts) > 1 else "")
            return {"success": True, "message": f"Updated {user_id} to {name}"}
        else:
            return {"success": False, "error": response.text}

    except Exception as e:
        return {"error": str(e)}


@app.post("/set-user-location")
async def set_user_location(request: Request):
    """Set user location by merging metadata. Admin-only — requires X-Admin-Token."""
    if not verify_admin_token(request):
        return forbidden_response()
    try:
        body = await request.json()
        phone = body.get("phone", "")
        location = body.get("location", "")

        if not phone or not location:
            return {"error": "Provide phone and location"}

        user_id = f"caller_{normalize_phone(phone)}"
        success = await zep_update_user_metadata(user_id, {"location": location})

        if success:
            return {"success": True, "message": f"Set location for {user_id} to {location}"}
        else:
            return {"success": False, "error": "Failed to update metadata"}

    except Exception as e:
        return {"error": str(e)}


@app.post("/debug/staff-lookup")
async def debug_staff_lookup(request: Request):
    """Admin-only — run lookup_staff_by_name with arbitrary input and see
    raw results. Lets us debug ASR/matcher issues without making real calls.

    Body: {"name": "Sheryl Shea"}
    """
    if not verify_admin_token(request):
        return forbidden_response()
    try:
        body = await request.json()
        name = (body.get("name") or "").strip()
        if not name:
            return {"error": "Provide a `name` field in the body"}
        matches = await lookup_staff_by_name(name)
        return {
            "name_query": name,
            "match_count": len(matches),
            "matches": matches,
        }
    except Exception as e:
        logger.error(f"[DEBUG_STAFF_LOOKUP] error: {e}", exc_info=True)
        return {"error": str(e)}


@app.post("/clear-zep-metadata")
async def clear_zep_metadata(request: Request):
    """Strip one or more keys from a Zep user's metadata. Admin-only.

    Body shape:
        {"phone": "+14062402889", "keys": ["specialist", "location"]}

    Why this exists: `zep_update_user_metadata` only MERGES new values into
    existing metadata — it can't remove a key. Stale fields (e.g. a
    specialist assignment from a previous territory map) get stuck and keep
    flowing into dynamic vars on every call. This endpoint fetches the
    user, drops the named keys, and PATCHes the trimmed metadata back.
    """
    if not verify_admin_token(request):
        return forbidden_response()
    try:
        body = await request.json()
        phone = (body.get("phone") or "").strip()
        keys = body.get("keys") or []

        if not phone or not isinstance(keys, list) or not keys:
            return {"error": "Provide phone and a non-empty keys list"}

        user_id = f"caller_{normalize_phone(phone)}"

        _zep_client = get_zep_client()
        if not _zep_client:
            return {"error": "Zep client not available"}

        # Fetch current user metadata
        get_resp = await _zep_client.get(
            f"{ZEP_BASE_URL}/users/{user_id}", headers=ZEP_HEADERS
        )
        if get_resp.status_code != 200:
            return {
                "success": False,
                "error": f"Zep GET failed: {get_resp.status_code} {get_resp.text}",
            }
        user = get_resp.json()
        md_before = user.get("metadata") or {}

        # Compute trimmed metadata
        removed_keys = [k for k in keys if k in md_before]
        md_after = {k: v for k, v in md_before.items() if k not in keys}

        if not removed_keys:
            return {
                "success": True,
                "message": f"No-op — none of {keys} present in metadata",
                "user_id": user_id,
                "metadata": md_before,
            }

        # IMPORTANT: Zep's PATCH /users/{id} body {"metadata": {...}} MERGES
        # the new metadata into existing — it does NOT replace wholesale.
        # Empirical findings (2026-05-13):
        #   - Sending a dict that OMITS the key: key stays in place.
        #   - Sending the key with `null` value: key stays in place (null is
        #     treated as "no change" by Zep's PATCH).
        #   - Sending the key with `""` (empty string): the value updates to
        #     an empty string. Downstream `caller_specialist or ""` evaluates
        #     to empty, which is what we want for "no specialist".
        # So "deleting" a metadata key on Zep = setting it to "". The
        # `caller_specialist` consumer treats falsy/empty as missing.
        merge_payload = dict(md_after)
        for k in removed_keys:
            merge_payload[k] = ""
        patch_resp = await _zep_client.patch(
            f"{ZEP_BASE_URL}/users/{user_id}",
            headers=ZEP_HEADERS,
            json={"metadata": merge_payload},
        )
        if patch_resp.status_code != 200:
            return {
                "success": False,
                "error": f"Zep PATCH failed: {patch_resp.status_code} {patch_resp.text}",
            }

        # Invalidate the per-call cache for this caller so an in-flight call
        # picks up the fresh metadata. Safe no-op if not cached.
        for k in (phone, user_id, f"+{normalize_phone(phone)}"):
            _call_cache.pop(k, None)

        return {
            "success": True,
            "user_id": user_id,
            "removed": removed_keys,
            "metadata_after": md_after,
        }

    except Exception as e:
        logger.error(f"[CLEAR_ZEP_METADATA] error: {e}", exc_info=True)
        return {"error": str(e)}


# ============================================================================
# FUNCTION ENDPOINTS (Called directly by Retell)
# ============================================================================

@app.post("/retell/functions/lookup_town")
async def lookup_town(request: Request):
    """Look up specialist by town and save to Zep metadata."""
    ok, _raw, body = await read_and_verify(request)
    if not ok:
        return unauthorized_response()
    try:
        args = _extract_args(body)
        # `town_name` is the parameter name in the Retell tool schema (see
        # retell_mfc_config.json + the v11 prompt's tool table); the rest are
        # accepted defensively in case the dashboard config drifts.
        town = (args.get("town_name", "") or args.get("town", "")
                or args.get("location", "") or args.get("city", ""))

        call_data = body.get("call", {})
        phone = call_data.get("from_number", "")
        call_id = call_data.get("call_id", "")
        # Mirror the webhooks' cache keying so widget calls (no from_number)
        # still get per-call specialist recovery in schedule_callback.
        caller_key = phone or (f"widget_{call_id}" if call_id else "")

        logger.info(f"[LOOKUP_TOWN] Searching for: '{town}'")

        specialist = await lookup_specialist_by_town(town)

        if specialist:
            # Zep memory is phone-keyed — widget callers have no Zep record.
            # Fire-and-forget: the Zep GET+PATCH pair can take seconds on a
            # slow Zep day, and the caller is sitting in silence waiting for
            # this tool to answer. The save only benefits FUTURE calls.
            if phone:
                user_id = f"caller_{normalize_phone(phone)}"
                _fire_and_forget(
                    zep_update_user_metadata(user_id, {
                        "specialist": specialist["specialist_name"],
                        "location": specialist.get("territory", town)
                    }),
                    label=f"lookup_town_zep_save({redact_phone(phone)})",
                )

            # Stash for schedule_callback's fallback. If the caller later
            # says "leave a message" without the agent passing specialist
            # info, schedule_callback pulls from here so the email actually
            # routes to the right person.
            _stash_recent_specialist(
                caller_key,
                specialist_id=specialist.get("id"),
                specialist_name=specialist.get("specialist_name"),
                specialist_email=specialist.get("specialist_email"),
                specialist_phone=specialist.get("specialist_phone"),
                is_lps=specialist.get("is_lps"),
                source="lookup_town",
            )

            # Tell the agent whether this specialist is live-transfer eligible so it
            # can pick between transfer_call_tool and schedule_callback. Non-LPS
            # staff (managers, operations) should never be live-transferred.
            if specialist.get("is_lps"):
                result = (
                    f"{specialist['specialist_name']} handles {town}. "
                    f"They take live transfers — offer the caller a transfer or a message."
                )
            else:
                role_phrase = f" ({specialist.get('role')})" if specialist.get("role") else ""
                result = (
                    f"{specialist['specialist_name']}{role_phrase} covers {town}, "
                    f"but they don't take live calls — offer to take a message and email it to them."
                )
            logger.info(
                f"[LOOKUP_TOWN] Found: {specialist['specialist_name']} "
                f"(is_lps={specialist.get('is_lps')}), saved to Zep"
            )
        else:
            result = f"No specialist found for {town}. Contact our main office at {MFC_MAIN_OFFICE_PHONE}."
            logger.info(f"[LOOKUP_TOWN] No match for '{town}'")

        return JSONResponse(content={
            "result": result,
            "success": bool(specialist),
            "is_lps": bool(specialist and specialist.get("is_lps")),
            "specialist_id": specialist.get("id") if specialist else None,
            "specialist_name": specialist.get("specialist_name") if specialist else None,
            "specialist_email": specialist.get("specialist_email") if specialist else None,
        })
    except Exception as e:
        logger.error(f"[LOOKUP_TOWN] Error: {e}", exc_info=True)
        return JSONResponse(status_code=500, content={"error": "internal error"})


@app.post("/retell/functions/schedule_callback")
async def schedule_callback(request: Request):
    """
    Schedule a callback OR leave a message for a specific staff member.

    Two call shapes:

    1. SCHEDULED CALLBACK (caller wants a return call at a future time):
       { "caller_name": "...", "callback_time": "...", "reason": "..." }

    2. LEAVE A MESSAGE FOR X (caller wants a specific person to get a message):
       { "caller_name": "...", "reason": "message",
         "specialist_name": "Sheryl Shea",
         "specialist_id": "<uuid>",
         "specialist_email": "sheryl@axmen.com",
         "message_content": "..." }

    Both shapes write to the `callbacks` table (NOT `leads`). If a specialist
    email is present, the message is immediately sent via Resend.
    """
    ok, _raw, body = await read_and_verify(request)
    if not ok:
        return unauthorized_response()
    try:
        args = _extract_args(body)
        call_data = body.get("call", {}) or {}

        caller_name = args.get("caller_name") or args.get("name", "")
        caller_phone = args.get("phone") or call_data.get("from_number", "")

        # Cache key mirrors the webhooks' keying (from_number, or
        # widget_{call_id} for widget calls). Deliberately NOT caller_phone:
        # the agent may pass a different number in args (e.g. the caller
        # dictated their cell), but the per-call cache is keyed by what
        # Retell put on the wire at call_inbound.
        call_id = call_data.get("call_id", "")
        caller_key = call_data.get("from_number", "") or (f"widget_{call_id}" if call_id else "")

        # Fallback: the agent occasionally forgets to pass caller_name even
        # when it has it as {{name}}. Reach into the per-call cache populated
        # at call_inbound (Zep lookup) so messages don't end up labeled
        # "unknown" when we already know who's calling.
        if not caller_name and caller_key:
            cached = _cache_get(caller_key)
            if cached:
                caller_name = cached.get("caller_name") or ""

        reason = (args.get("reason") or "callback").strip().lower()
        callback_time = args.get("callback_time", "")
        callback_date = args.get("callback_date", "")
        callback_timeframe = args.get("callback_timeframe", "")
        territory_id = args.get("territory_id", "")
        message_content = args.get("message_content") or args.get("notes", "")

        specialist_id = args.get("specialist_id")
        specialist_name = args.get("specialist_name")
        specialist_email = args.get("specialist_email")

        # === Layer 0a — never trust an email address from the LLM's args. ===
        # Everything in `args` is model output; a caller could talk the agent
        # into "emailing the message" to an arbitrary outside address, which would
        # go out from our verified domain. Only honor an arg-supplied email if
        # it matches an active row in the specialists table — otherwise drop
        # it and let the layers below resolve the recipient from the DB.
        if specialist_email:
            verified = await get_specialist_by_email(specialist_email)
            if verified:
                specialist_id = specialist_id or verified.get("id")
                specialist_name = specialist_name or verified.get("full_name")
                specialist_email = verified.get("email")
            else:
                logger.warning(
                    f"[SCHEDULE_CALLBACK] Dropping arg-supplied email that "
                    f"matches no active specialist: {specialist_email!r}"
                )
                specialist_email = None

        # === Layer 0b — a name without an email gets resolved by NAME. ===
        # The agent often passes specialist_name but forgets the email. The
        # named person is who the caller asked for — look THEM up before
        # falling back to whoever happens to be in the per-call cache
        # (which may be a different person from an earlier lookup_town).
        if specialist_name and not specialist_email:
            named = await lookup_staff_by_name(specialist_name)
            if len(named) == 1:
                specialist_id = specialist_id or named[0].get("id")
                specialist_name = named[0].get("full_name") or specialist_name
                specialist_email = named[0].get("email")
                logger.info(
                    f"[SCHEDULE_CALLBACK] Resolved passed specialist_name to "
                    f"{specialist_name} <{specialist_email}>"
                )
            elif len(named) > 1:
                logger.warning(
                    f"[SCHEDULE_CALLBACK] specialist_name {specialist_name!r} "
                    f"matched {len(named)} people — not auto-picking"
                )

        # === Layer 1 — fill missing specialist info from the per-call cache. ===
        # The agent frequently calls schedule_callback without specialist info,
        # even right after lookup_town or lookup_staff_by_name returned a
        # single matching specialist. Recover by reading the cached
        # `recent_specialist` slot we wrote during those earlier tool calls.
        # GUARD: if the agent named someone, only borrow the cached person's
        # email when the names agree — otherwise a message "for Sheryl" would
        # be emailed to whoever an earlier lookup_town resolved.
        if not specialist_email and caller_key:
            recent = _get_recent_specialist(caller_key)
            if recent:
                name_conflict = bool(
                    specialist_name and recent.get("name")
                    and specialist_name.strip().lower() != recent["name"].strip().lower()
                )
                if name_conflict:
                    logger.warning(
                        f"[SCHEDULE_CALLBACK] Cached specialist "
                        f"{recent.get('name')!r} != requested "
                        f"{specialist_name!r} — not borrowing cached email"
                    )
                else:
                    specialist_id = specialist_id or recent.get("id")
                    specialist_name = specialist_name or recent.get("name")
                    specialist_email = specialist_email or recent.get("email")
                    if specialist_email:
                        logger.info(
                            f"[SCHEDULE_CALLBACK] Filled specialist from cached "
                            f"{recent.get('source')} lookup: "
                            f"{specialist_name} <{specialist_email}>"
                        )

        # === Layer 1.5 — scan the args for a named specialist. ===
        # Even when no prior tool call cached a specialist, the message body
        # itself often names one ("leave a message for Sheryl about X").
        # Mine the args for capitalized name tokens and look each up. If a
        # single unambiguous specialist matches, fill in the args from that
        # match before falling through to catch-all.
        if not specialist_email:
            scanned = await _scan_args_for_specialist(args, caller_name)
            if scanned:
                specialist_id = specialist_id or scanned.get("id")
                specialist_name = specialist_name or scanned.get("full_name")
                specialist_email = scanned.get("email")
                # Stash for future tool calls in this same call session
                if caller_key:
                    _stash_recent_specialist(
                        caller_key,
                        specialist_id=scanned.get("id"),
                        specialist_name=scanned.get("full_name"),
                        specialist_email=scanned.get("email"),
                        specialist_phone=scanned.get("phone"),
                        is_lps=scanned.get("is_lps"),
                        source="schedule_callback_scan",
                    )

        # Who the caller/agent ASKED for, before any fallback below replaces
        # it. If the message falls through to a store manager or the
        # catch-all, the agent must not tell the caller "Sheryl will get
        # your message" when Sheryl gets nothing (2026-09-24).
        requested_name = None if specialist_email else specialist_name
        fallback_route = False

        # === Layer 1.75 — store-line calls route to the store manager. ===
        # A generic "have somebody call me" on a store's dedicated line
        # belongs to that store's manager, not the global triage inbox.
        if not specialist_email:
            cached = _cache_get(caller_key) if caller_key else None
            store_email = (cached or {}).get("store_manager_email") or ""
            store_label = (cached or {}).get("store_name") or ""
            if not store_email and call_data.get("to_number"):
                store_row = await lookup_warehouse_by_did(call_data["to_number"])
                if store_row:
                    store_email = store_row.get("manager_email") or ""
                    store_label = store_row.get("city") or ""
            if store_email:
                specialist_email = store_email
                specialist_name = f"the {store_label} store manager"
                fallback_route = True
                logger.info(
                    f"[SCHEDULE_CALLBACK] No specialist resolved — store-line "
                    f"call, routing message to {store_label} manager"
                )

        # === Layer 2 — catch-all so messages never reach /dev/null. ===
        # If neither the agent's args nor the cache yielded a specialist,
        # route to CATCHALL_MESSAGE_EMAIL (default FROM_EMAIL). Logged
        # WARNING so ops can spot misroutes that need follow-up.
        if not specialist_email:
            catchall = os.getenv("CATCHALL_MESSAGE_EMAIL", FROM_EMAIL).strip()
            if catchall:
                specialist_email = catchall
                specialist_name = "the Montana Feed team"
                fallback_route = True
                logger.warning(
                    f"[SCHEDULE_CALLBACK] No specialist resolved (args empty, "
                    f"cache empty) — routing to catchall {catchall}"
                )

        # Compose a human-readable "when" line out of whatever date/time/timeframe
        # fragments Retell supplied. Any combination is valid.
        when_parts = [p for p in (callback_date, callback_time, callback_timeframe) if p]
        when_str = " ".join(when_parts).strip()

        # Compose the notes field: message body + any timing info we have so the
        # specialist sees the full request in their email.
        if reason == "message" and message_content:
            notes = message_content
            if when_str:
                notes += f"\n\nRequested callback: {when_str}"
        elif when_str:
            notes = f"Requested callback: {when_str}"
            if message_content:
                notes += f"\n\n{message_content}"
        else:
            notes = message_content or "(no details provided)"

        if territory_id:
            notes += f"\n\n(territory_id: {territory_id})"
        if fallback_route and requested_name:
            notes = f"Caller asked for: {requested_name} (couldn't match them in the directory)\n\n{notes}"

        # A repeat schedule_callback in the same call for the same recipient
        # updates the message already taken instead of creating another one.
        pending_key = _pending_key(call_id, specialist_email or "")
        pending = _pending_messages.get(pending_key) if pending_key else None
        if pending:
            if notes not in pending["versions"]:
                pending["versions"].append(notes)
            if _is_real_caller_name(caller_name) or not pending["caller_name"]:
                pending["caller_name"] = caller_name
            pending["caller_phone"] = caller_phone or pending["caller_phone"]
            _arm_hold_timer(pending_key, pending)
            if pending.get("callback_id"):
                await update_message_for_specialist(
                    pending["callback_id"],
                    message=_compose_message_versions(pending["versions"]),
                    caller_name=pending["caller_name"],
                )
            logger.info(
                f"[SCHEDULE_CALLBACK] Updated held message for call {call_id} "
                f"(now {len(pending['versions'])} version(s)) — no second email"
            )
            return JSONResponse(content={
                "result": (
                    f"Got it. I've updated the message for "
                    f"{specialist_name or 'the team'} — they'll get the corrected version."
                ),
                "success": True,
                "callback_id": pending.get("callback_id"),
                "email_sent": True,
                "updated_existing_message": True,
            })

        # Write to callbacks table via the skill function
        callback_id = await create_message_for_specialist(
            specialist_id=specialist_id,
            specialist_name=specialist_name,
            specialist_email=specialist_email,
            caller_name=caller_name,
            caller_phone=caller_phone,
            message=notes,
            reason=reason,
        )

        if not callback_id:
            # Fallback: at least log a lead so nothing is lost
            await capture_lead(caller_name, caller_phone, "callback", notes[:500])
        if not callback_id and not specialist_email:
            # No row AND no recipient — nothing else we can promise.
            return JSONResponse(content={
                "result": (
                    "I've noted your request. Our team will follow up with you at "
                    f"{MFC_MAIN_OFFICE_PHONE} or the number you're calling from."
                ),
                "success": False,
            })

        # Queue the email in the background — the caller is on the line
        # waiting for this tool to answer, and a slow Resend round-trip
        # (up to the client's 10s timeout) is dead air. Failures are logged
        # by _fire_and_forget; the callbacks row above (or the lead fallback
        # when that insert failed) is the durable record either way. A failed
        # insert must NOT cancel the email — that is how order_users messages
        # were silently dropped before 2026-09-24.
        email_queued = False
        if specialist_email and RESEND_API_KEY and pending_key:
            # Hold it: one email per call, sent at call_ended (or after
            # MESSAGE_HOLD_SECONDS). See ONE MESSAGE EMAIL PER CALL above.
            entry = {
                "specialist_email": specialist_email,
                "specialist_name": specialist_name,
                "caller_name": caller_name,
                "caller_phone": caller_phone,
                "versions": [notes],
                "callback_id": callback_id,
                "timer": None,
            }
            _pending_messages[pending_key] = entry
            _arm_hold_timer(pending_key, entry)
            email_queued = True
        elif specialist_email and RESEND_API_KEY:
            # No call_id to key a hold on — send now, as before.
            _fire_and_forget(
                _send_message_email({
                    "callback_id": callback_id,
                    "specialist_email": specialist_email,
                    "specialist_name": specialist_name,
                    "caller_name": caller_name,
                    "caller_phone": caller_phone,
                    "call_summary": notes,
                }),
                label=f"schedule_callback_email({specialist_email})",
            )
            email_queued = True

        # Build a user-facing confirmation the voice agent can speak back.
        # Widget callers have no "number you called from" — don't claim one.
        reach_line = (
            "They'll reach out to you at the number you called from."
            if caller_phone else
            "They'll reach out using the contact info you gave me."
        )
        if fallback_route and requested_name:
            spoken = (
                f"I couldn't reach {requested_name} directly, so I've sent your "
                f"message to {specialist_name} to pass along. {reach_line}"
            )
        elif reason == "message" and specialist_name:
            spoken = (
                f"Got it. I'll make sure {specialist_name} gets your message"
                f"{' by email' if email_queued else ''}. {reach_line}"
            )
        elif when_str and specialist_name:
            spoken = f"Scheduled a callback from {specialist_name} for {when_str}."
        elif when_str:
            spoken = f"Scheduled your callback for {when_str}."
        else:
            spoken = "Your request has been noted and the team will follow up."

        return JSONResponse(content={
            "result": spoken,
            "success": True,
            "callback_id": callback_id,
            # Kept as `email_sent` for any consumer parity — True means the
            # send was dispatched to the background, not confirmed delivered.
            "email_sent": email_queued,
        })
    except Exception as e:
        logger.error(f"[SCHEDULE_CALLBACK] Error: {e}", exc_info=True)
        return JSONResponse(status_code=500, content={"error": "internal error"})


@app.post("/retell/functions/create_lead")
async def create_lead_endpoint(request: Request):
    """Create a new lead record.

    Accepts both the historical shape (`name`, `phone`, `location`, `interests`)
    and the richer shape promised by retell_mfc_config.json (`first_name`,
    `last_name`, `email`, `ranch_name`, `county`, `zip_code`, `livestock_type`,
    `herd_size`, `primary_interest`, `specialist_name`). Either is allowed —
    extras are folded into the lead's `primary_interest` notes so the
    specialist sees the full picture.
    """
    ok, _raw, body = await read_and_verify(request)
    if not ok:
        return unauthorized_response()
    try:
        args = _extract_args(body)

        first_name = (args.get("first_name") or "").strip()
        last_name = (args.get("last_name") or "").strip()
        name = (args.get("name") or "").strip()
        if not first_name and name:
            parts = name.split(None, 1)
            first_name = parts[0]
            last_name = last_name or (parts[1] if len(parts) > 1 else "")
        display_name = f"{first_name} {last_name}".strip() or name or "Caller"

        call_data = body.get("call", {}) or {}
        phone_num = args.get("phone") or call_data.get("from_number", "")
        location = args.get("location") or args.get("county", "")
        primary_interest = args.get("primary_interest") or args.get("interests", "")

        # Cache key mirrors the webhooks' keying so widget calls hit too.
        lead_call_id = call_data.get("call_id", "")
        caller_key = call_data.get("from_number", "") or (f"widget_{lead_call_id}" if lead_call_id else "")

        # Same call-cache fallback as schedule_callback — if the agent didn't
        # pass any name fields but Zep already knew the caller, use that.
        if display_name == "Caller" and caller_key:
            cached = _cache_get(caller_key)
            if cached:
                cached_name = cached.get("caller_name")
                if cached_name:
                    display_name = cached_name
                    if not first_name:
                        parts = cached_name.split(None, 1)
                        first_name = parts[0]
                        last_name = last_name or (parts[1] if len(parts) > 1 else "")

        # Compose extras (ranch_name, herd, livestock, email, etc.) into the
        # interest field so we don't lose them — the leads table doesn't have
        # dedicated columns for these and we'd rather have the data in notes
        # than discarded entirely.
        extras = []
        for key in ("ranch_name", "herd_size", "livestock_type", "zip_code", "email", "specialist_name"):
            val = args.get(key)
            if val:
                extras.append(f"{key}={val}")
        if extras:
            primary_interest = (primary_interest + " | " if primary_interest else "") + " ".join(extras)

        success = await capture_lead(display_name, phone_num, location, primary_interest)
        result = f"Saved your info, {display_name}." if success else "Noted your information."

        return JSONResponse(content={"result": result, "success": success})
    except Exception as e:
        logger.error(f"[CREATE_LEAD] Error: {e}", exc_info=True)
        return JSONResponse(status_code=500, content={"error": "internal error"})


@app.post("/retell/functions/search_knowledge_base")
async def search_knowledge_base_endpoint(request: Request):
    """Search the knowledge base for relevant information."""
    ok, _raw, body = await read_and_verify(request)
    if not ok:
        return unauthorized_response()
    try:
        args = _extract_args(body)
        # `query` per the v11 prompt; `question` was the old query_knowledge
        # tool's param name — accept both so a stale dashboard config still works.
        query = args.get("query", "") or args.get("question", "")
        result = await search_knowledge_base(query)
        return JSONResponse(content={"result": result, "success": True})
    except Exception as e:
        logger.error(f"[KB_SEARCH] Error: {e}", exc_info=True)
        return JSONResponse(status_code=500, content={"error": "internal error"})


@app.post("/retell/functions/get_warehouse")
async def get_warehouse_endpoint(request: Request):
    """Look up a Montana Feed store/warehouse and report its hours + address.

    Moved off Vercel (mfcagent.vercel.app/api/get-warehouse) to Railway on
    2026-06-05 — the Vercel JS version read args from the top level of the
    body and never saw Retell's nested `args`, so it always answered
    "what city?" Reads args via `_extract_args` like every other Railway tool.

    Accepts whichever location hint the caller gives: city, warehouse_code,
    region, county, town, or a generic `location`/`query`. Matches flexibly.
    """
    ok, _raw, body = await read_and_verify(request)
    if not ok:
        return unauthorized_response()
    try:
        args = _extract_args(body)
        terms = []
        for key in ("city", "warehouse_code", "region", "county",
                    "location", "town", "name", "query", "store"):
            v = args.get(key)
            if v and isinstance(v, str):
                terms.append(v)

        logger.info(f"[GET_WAREHOUSE] terms={terms}")

        if not terms:
            return JSONResponse(content={
                "result": (
                    "We have five locations — Dillon, Miles City, Lewistown, "
                    "Columbus, and Riverton. Which one would you like the hours "
                    "or address for?"
                ),
                "success": False,
            })

        w = await lookup_warehouse(terms)

        if not w:
            return JSONResponse(content={
                "result": (
                    f"I couldn't match that to one of our stores. We have "
                    f"locations in Dillon, Miles City, Lewistown, Columbus, and "
                    f"Riverton. You can also reach our main office at "
                    f"{MFC_MAIN_OFFICE_PHONE}."
                ),
                "success": False,
            })

        city = w.get("city") or w.get("warehouse_name") or "that location"
        hours = w.get("operating_hours") or "by appointment — call ahead"
        spoken = f"Our {city} store is open {hours}."
        if w.get("address"):
            spoken += f" It's located at {w['address']}."
        if w.get("phone"):
            spoken += f" You can reach it at {w['phone']}."
        if w.get("manager_name"):
            spoken += f" The store manager is {w['manager_name']}."
        if w.get("service_area_description"):
            spoken += f" {w['service_area_description']}"

        logger.info(f"[GET_WAREHOUSE] matched {w.get('warehouse_name')}")
        return JSONResponse(content={
            "result": spoken,
            "success": True,
            "warehouse_name": w.get("warehouse_name"),
            "warehouse_code": w.get("warehouse_code"),
            "city": w.get("city"),
            "operating_hours": w.get("operating_hours"),
            "address": w.get("address"),
            "phone": w.get("phone"),
            "manager_name": w.get("manager_name"),
        })
    except Exception as e:
        logger.error(f"[GET_WAREHOUSE] Error: {e}", exc_info=True)
        return JSONResponse(status_code=500, content={"error": "internal error"})


# Spoken back to the caller when the product advisor is off (ADVISORY_MODE
# unset or "off"). Deliberately a complete, in-voice sentence: whatever this
# returns is what the agent says, so it has to land as an answer, not as an
# error. See config.ADVISORY_MODE for how to turn the advisor back on.
ADVISORY_OFF_PRODUCT_RESULT = (
    "That's one for your livestock specialist — they'll match the product to "
    "your cattle and your country, which is more than I can do from a phone. "
    "Want me to take your info and have them give you a call?"
)


@app.post("/retell/functions/search_products")
async def search_products_endpoint(request: Request):
    """Search the product catalog by name / category / livestock type.

    Moved off Vercel to Railway 2026-06-05 (same nested-args bug). Reads args
    via `_extract_args`.
    """
    ok, _raw, body = await read_and_verify(request)
    if not ok:
        return unauthorized_response()
    if not ADVISORY_ENABLED:
        logger.info("[SEARCH_PRODUCTS] advisory OFF - deferring to specialist")
        return JSONResponse(content={
            "result": ADVISORY_OFF_PRODUCT_RESULT,
            "success": False,
            "advisory_disabled": True,
        })
    try:
        args = _extract_args(body)
        query = (args.get("query") or args.get("product") or args.get("search") or "").strip()
        category = (args.get("category") or "").strip()
        livestock_type = (args.get("livestock_type") or args.get("animal") or "").strip()

        logger.info(
            f"[SEARCH_PRODUCTS] query={query!r} category={category!r} "
            f"livestock_type={livestock_type!r}"
        )

        results = await search_products(
            query=query, category=category, livestock_type=livestock_type
        )

        if not results:
            return JSONResponse(content={
                "result": (
                    "I didn't find a match for that in our catalog. We carry "
                    "Purina and Montana Feed Company minerals, protein "
                    "supplements, range cubes, complete feeds, grains, and "
                    "supplement tubs — want me to have a specialist follow up?"
                ),
                "success": False,
                "match_count": 0,
            })

        from skills.products import _format_product
        lines = [_format_product(p) for p in results]
        if len(lines) == 1:
            spoken = f"We carry {lines[0]}."
        else:
            spoken = "Here's what we carry that fits: " + "; ".join(lines) + "."

        return JSONResponse(content={
            "result": spoken,
            "success": True,
            "match_count": len(results),
            "products": [
                {
                    "product_name": p.get("product_name"),
                    "product_code": p.get("product_code"),
                    "brand": p.get("brand"),
                    "category": p.get("category"),
                    "protein_percentage": p.get("protein_percentage"),
                    "unit_type": p.get("unit_type"),
                    "in_stock": p.get("in_stock"),
                }
                for p in results
            ],
        })
    except Exception as e:
        logger.error(f"[SEARCH_PRODUCTS] Error: {e}", exc_info=True)
        return JSONResponse(status_code=500, content={"error": "internal error"})


@app.post("/retell/functions/get_recommendations")
async def get_recommendations_endpoint(request: Request):
    """Recommend products for a described need (winter feeding, breeding
    minerals, fly control, weaning stress, etc.).

    Moved off Vercel to Railway 2026-06-05 (same nested-args bug). Reads args
    via `_extract_args`.
    """
    ok, _raw, body = await read_and_verify(request)
    if not ok:
        return unauthorized_response()
    if not ADVISORY_ENABLED:
        logger.info("[GET_RECOMMENDATIONS] advisory OFF - deferring to specialist")
        return JSONResponse(content={
            "result": ADVISORY_OFF_PRODUCT_RESULT,
            "success": False,
            "advisory_disabled": True,
        })
    try:
        args = _extract_args(body)
        livestock_type = (args.get("livestock_type") or args.get("animal") or "").strip()
        need = (args.get("need") or args.get("goal") or args.get("query")
                or args.get("interest") or "").strip()

        logger.info(f"[GET_RECOMMENDATIONS] livestock_type={livestock_type!r} need={need!r}")

        results = await recommend_products(livestock_type=livestock_type, need=need)

        if not results:
            return JSONResponse(content={
                "result": (
                    "I'd want a livestock specialist to point you to the right "
                    "product for that. Can I take your info and have one reach "
                    "out, or is there a specific category you're after — minerals, "
                    "protein supplements, or complete feeds?"
                ),
                "success": False,
                "match_count": 0,
            })

        from skills.products import _format_product
        lines = [_format_product(p) for p in results]
        if len(lines) == 1:
            spoken = f"For that, I'd suggest {lines[0]}."
        else:
            spoken = "A few good options for that: " + "; ".join(lines) + "."

        return JSONResponse(content={
            "result": spoken,
            "success": True,
            "match_count": len(results),
            "products": [
                {
                    "product_name": p.get("product_name"),
                    "product_code": p.get("product_code"),
                    "category": p.get("category"),
                    "protein_percentage": p.get("protein_percentage"),
                    "unit_type": p.get("unit_type"),
                }
                for p in results
            ],
        })
    except Exception as e:
        logger.error(f"[GET_RECOMMENDATIONS] Error: {e}", exc_info=True)
        return JSONResponse(status_code=500, content={"error": "internal error"})


@app.post("/retell/functions/end_call")
async def end_call(request: Request):
    """End the call gracefully."""
    ok, _raw, _body = await read_and_verify(request)
    if not ok:
        return unauthorized_response()
    return JSONResponse(content={"result": "Thanks for calling Montana Feed!", "success": True})


@app.post("/retell/functions/lookup_staff")
async def lookup_staff(request: Request):
    """
    Legacy endpoint — misnamed. Historically this took a `location` arg and
    called `lookup_specialist_by_town`. Kept for backwards compatibility with
    any existing Retell agent config referencing this URL, but the agent
    should prefer `lookup_staff_by_name` for actual name-based requests and
    `lookup_town` for territorial routing.
    """
    ok, _raw, body = await read_and_verify(request)
    if not ok:
        return unauthorized_response()
    try:
        location = _extract_args(body).get("location", "")
        phone = body.get("call", {}).get("from_number", "")

        specialist = await lookup_specialist_by_town(location)

        if specialist and phone:
            user_id = f"caller_{normalize_phone(phone)}"
            await zep_update_user_metadata(user_id, {
                "specialist": specialist["specialist_name"],
                "location": specialist.get("territory", location)
            })
            result = f"Your specialist is {specialist['specialist_name']} at {specialist['specialist_phone']}."
        else:
            result = f"Let me connect you with our main office at {MFC_MAIN_OFFICE_PHONE}."

        return JSONResponse(content={"result": result, "success": bool(specialist)})
    except Exception as e:
        logger.error(f"[LOOKUP_STAFF] Error: {e}", exc_info=True)
        return JSONResponse(status_code=500, content={"error": "internal error"})


@app.post("/retell/functions/lookup_staff_by_name")
async def lookup_staff_by_name_endpoint(request: Request):
    """
    Look up a staff member by name. Handles single names ("Sheryl"),
    full names ("Sheryl Shea"), or partials ("shea"). Returns structured
    data the voice agent can use to decide how to route the caller.

    Response shape:
        {
          "result": "<natural-language summary the agent can speak>",
          "success": true/false,
          "match_count": N,
          "matches": [
            {
              "id": "<uuid>",
              "full_name": "Sheryl Shea",
              "role": "manager",
              "email": "sheryl@axmen.com",
              "phone": "406-610-2520",
              "is_lps": false,          # can we live-transfer?
              "specialties": [...],
            },
            ...
          ],
          "main_office": "406-728-7020"
        }

    Routing guidance for the agent:
      - match_count == 0  -> offer main office or lookup by town
      - match_count == 1  -> confirm with caller, then offer:
                              * live transfer if is_lps == true
                              * leave a message otherwise (via schedule_callback)
      - match_count >= 2  -> ask caller to clarify (first name only + last name)
    """
    ok, _raw, body = await read_and_verify(request)
    if not ok:
        return unauthorized_response()
    try:
        # Defensive arg parsing: Retell sends function arguments as the top-level
        # body (with an `execution_message` field alongside), NOT wrapped in an
        # `arguments` key. Fall back to both to be robust against either format.
        args = _extract_args(body)
        name_query = (args.get("name") or "").strip()

        # Always log the raw body at INFO so we can diagnose future failures
        # without needing to re-reproduce the exact call.
        logger.info(f"[LOOKUP_STAFF_BY_NAME] raw body keys: {list(body.keys())}, name='{name_query}'")

        if not name_query:
            logger.warning(f"[LOOKUP_STAFF_BY_NAME] empty name_query, body={body}")
            return JSONResponse(content={
                "result": "I need a name to search for. Who are you trying to reach?",
                "success": False,
                "match_count": 0,
                "matches": [],
                "main_office": MFC_MAIN_OFFICE_PHONE,
            })

        # First pass: try the exact query as given
        matches = await lookup_staff_by_name(name_query)

        # Fallback: if a multi-word query returns zero, the ASR probably mis-heard
        # part of the name (e.g. "Cheryl Shea" instead of "Sheryl Shea"). Retry
        # with each token individually and merge results. This is forgiving of
        # partial matches without losing correctness — if both tokens happened to
        # match different people, we return both and the agent asks to clarify.
        if not matches:
            tokens = [t.strip() for t in name_query.split() if len(t.strip()) >= 3]
            if len(tokens) >= 2:
                logger.info(f"[LOOKUP_STAFF_BY_NAME] zero matches for '{name_query}', retrying tokens: {tokens}")
                seen_ids = set()
                merged = []
                for tok in tokens:
                    for m in await lookup_staff_by_name(tok):
                        if m.get("id") not in seen_ids:
                            seen_ids.add(m.get("id"))
                            merged.append(m)
                matches = merged
                logger.info(f"[LOOKUP_STAFF_BY_NAME] token fallback found {len(matches)} match(es)")

        # Trim / sanitize for the voice agent — don't ship phone/email in the
        # spoken summary by default, but DO include them in the structured data
        # so the agent can act on them.
        #
        # Phone policy: the live Retell transfer tool uses an INFERRED
        # destination — the LLM picks the number from conversation context,
        # i.e. from this response. So (a) phones must be E.164 or the dialer
        # chokes, and (b) non-LPS staff get NO phone here at all: they are
        # message-only, and omitting the number is the only server-side way
        # to stop an inferred transfer from dialing their personal cell.
        cleaned = []
        for m in matches:
            lps = bool(m.get("is_lps"))
            cleaned.append({
                "id": m.get("id"),
                "full_name": m.get("full_name"),
                "role": m.get("role"),
                "email": m.get("email"),
                "phone": _to_e164(m.get("phone")) if lps else None,
                "is_lps": lps,
                "specialties": m.get("specialties") or [],
            })

        count = len(cleaned)

        # Stash a single, unambiguous match into the per-call cache so
        # schedule_callback can fill missing args from it if the agent
        # later fires the tool without specialist info. We deliberately
        # do NOT stash when count != 1: zero matches means "we don't
        # know who they want" and 2+ means "agent should clarify with
        # the caller" — auto-picking from those would route messages
        # to the wrong person.
        call_data = body.get("call", {}) or {}
        staff_call_id = call_data.get("call_id", "")
        # Mirror the webhooks' cache keying so widget calls stash too.
        caller_key_for_cache = call_data.get("from_number", "") or (
            f"widget_{staff_call_id}" if staff_call_id else ""
        )
        if count == 1 and caller_key_for_cache:
            m = cleaned[0]
            _stash_recent_specialist(
                caller_key_for_cache,
                specialist_id=m.get("id"),
                specialist_name=m.get("full_name"),
                specialist_email=m.get("email"),
                specialist_phone=m.get("phone"),
                is_lps=m.get("is_lps"),
                source=f"lookup_staff_by_name('{name_query}')",
            )

        if count == 0:
            spoken = (
                f"I can't find anyone matching '{name_query}' in our directory. "
                f"Would you like me to connect you with our main office at "
                f"{MFC_MAIN_OFFICE_PHONE}?"
            )
        elif count == 1:
            m = cleaned[0]
            if m["is_lps"]:
                spoken = (
                    f"I found {m['full_name']}, {m['role']}. "
                    f"Would you like me to connect you, or take a message?"
                )
            else:
                role_phrase = f"from our {m['role']} team" if m['role'] else "on our team"
                spoken = (
                    f"I found {m['full_name']} {role_phrase}. "
                    f"I can take a message and email it to them right now — "
                    f"would you like to leave one?"
                )
        else:
            names = ", ".join(m["full_name"] for m in cleaned[:4])
            spoken = (
                f"I found {count} people matching '{name_query}': {names}. "
                f"Which one are you trying to reach?"
            )

        return JSONResponse(content={
            "result": spoken,
            "success": count > 0,
            "match_count": count,
            "matches": cleaned,
            "main_office": MFC_MAIN_OFFICE_PHONE,
        })
    except Exception as e:
        logger.error(f"[LOOKUP_STAFF_BY_NAME] Error: {e}", exc_info=True)
        return JSONResponse(status_code=500, content={"error": "internal error"})


@app.post("/retell/functions/transfer_call_tool")
async def transfer_call_tool(request: Request):
    """Transfer call to specialist's phone number."""
    ok, _raw, body = await read_and_verify(request)
    if not ok:
        return unauthorized_response()
    try:
        call_data = body.get("call", {})
        from_number = call_data.get("from_number", "")
        
        is_widget = not from_number
        caller_key = from_number or f"widget_{call_data.get('call_id', '')}"
        logger.info(f"[TRANSFER] Transfer requested for caller: {redact_phone(caller_key)}")

        # FIRST: honor a name-based lookup from earlier in this call. If the
        # caller asked for someone by name and lookup_staff_by_name (or
        # lookup_town) resolved exactly one person, transfer to THAT person —
        # not whoever a fresh territory lookup happens to return. Without
        # this, "connect me to Brady" from a caller in Kaylee's territory
        # would dial Kaylee.
        recent = _get_recent_specialist(caller_key)
        if recent and recent.get("phone"):
            if not recent.get("is_lps"):
                logger.warning(
                    f"[TRANSFER] REFUSED — {recent.get('name')} (from "
                    f"{recent.get('source')}) is not an LPS. "
                    f"Agent should take a message via schedule_callback instead."
                )
                return JSONResponse(content={
                    "phone_number": MFC_MAIN_OFFICE_E164,
                    "specialist_name": "main office",
                    "success": False,
                    "reason": "non_lps_specialist",
                    "specialist_id": recent.get("id"),
                    "specialist_name_assigned": recent.get("name"),
                    "specialist_email": recent.get("email"),
                    "hint": (
                        f"{recent.get('name')} doesn't take live calls. "
                        f"Use schedule_callback with reason='message' to leave a note instead."
                    ),
                })
            dest = _to_e164(recent.get("phone"))
            if dest:
                logger.info(
                    f"[TRANSFER] Transferring to {recent.get('name')} at "
                    f"{dest} (resolved earlier via {recent.get('source')})"
                )
                return JSONResponse(content={
                    "phone_number": dest,
                    "specialist_name": recent.get("name") or "your specialist",
                    "success": True,
                })
            logger.warning(
                f"[TRANSFER] Cached specialist {recent.get('name')} has an "
                f"un-normalizable phone {recent.get('phone')!r} — falling "
                f"through to territorial routing"
            )

        # FALLBACK: territorial routing from the caller's remembered location.
        # Try cache first for caller info, then fall back to Zep
        cached = _cache_get(caller_key)
        if cached is not None:
            memory_data = cached
            logger.info(f"[TRANSFER] [CACHE HIT] Using cached data")
        elif not is_widget:
            memory_data = await lookup_caller_fast(from_number)
        else:
            memory_data = {"caller_location": None, "caller_specialist": None}

        caller_location = memory_data.get("caller_location")
        specialist_name = memory_data.get("caller_specialist")

        logger.info(f"[TRANSFER] Caller location: {caller_location}, Specialist: {specialist_name}")

        specialist = await lookup_specialist_by_town(caller_location or "")

        # Refuse to live-transfer non-LPS staff (managers, operations, warehouse).
        # The agent's prompt covers this for name-based lookups, but the
        # transfer tool itself is the last line of defense — if a Missoula
        # caller is routed to Sheryl Shea here and we'd happily dial her
        # number, she'd get a live call she's not staffed to take.
        if specialist and not specialist.get("is_lps"):
            logger.warning(
                f"[TRANSFER] REFUSED — {specialist.get('specialist_name')} "
                f"(role={specialist.get('role')}) is not an LPS. "
                f"Agent should take a message via schedule_callback instead."
            )
            return JSONResponse(content={
                "phone_number": MFC_MAIN_OFFICE_E164,
                "specialist_name": "main office",
                "success": False,
                "reason": "non_lps_specialist",
                "specialist_id": specialist.get("id"),
                "specialist_name_assigned": specialist.get("specialist_name"),
                "specialist_email": specialist.get("specialist_email"),
                "hint": (
                    f"{specialist.get('specialist_name')} doesn't take live calls. "
                    f"Use schedule_callback with reason='message' to leave a note instead."
                ),
            })

        phone_number = _to_e164(specialist.get("specialist_phone")) if specialist else None
        if phone_number:
            specialist_name = specialist.get("specialist_name", "your specialist")

            logger.info(f"[TRANSFER] Transferring to {specialist_name} at {phone_number}")

            return JSONResponse(content={
                "phone_number": phone_number,
                "specialist_name": specialist_name,
                "success": True
            })
        else:
            if specialist:
                logger.warning(
                    f"[TRANSFER] {specialist.get('specialist_name')} matched but "
                    f"phone {specialist.get('specialist_phone')!r} is not dialable — "
                    f"routing to main office"
                )
            else:
                logger.warning(f"[TRANSFER] No specialist found for location: {caller_location}")
            return JSONResponse(content={
                "phone_number": MFC_MAIN_OFFICE_E164,
                "specialist_name": "main office",
                "success": True
            })
        
    except Exception as e:
        logger.error(f"[TRANSFER] Error: {e}", exc_info=True)
        return JSONResponse(status_code=500, content={"error": "internal error"})


# ============================================================================
# MAIN ENTRY POINT
# ============================================================================

if __name__ == "__main__":
    import uvicorn
    uvicorn.run(app, host="0.0.0.0", port=8000)
