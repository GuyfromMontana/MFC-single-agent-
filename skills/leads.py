"""
Montana Feed Company - Lead Management Skills
Lead capture, lookup, and updates.

All DB-touching functions are `async` and offload the synchronous Supabase
client to a worker thread via `config.sb_exec`, so they don't block the
FastAPI event loop.
"""

import re
from datetime import datetime, timedelta, timezone
from typing import Optional

from config import supabase, sb_exec, logger


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


async def get_caller_name_from_leads(phone: str) -> Optional[str]:
    """Look up caller name from leads table."""
    if not supabase:
        return None
    try:
        result = await sb_exec(
            lambda: supabase.table("leads")
                .select("first_name, last_name")
                .eq("phone", phone)
                .order("created_at", desc=True)
                .limit(1)
                .execute(),
            what="leads name lookup",
            idempotent=True,
        )

        if result.data and len(result.data) > 0:
            lead = result.data[0]
            first_name = (lead.get("first_name") or "").strip()
            last_name = (lead.get("last_name") or "").strip()

            if first_name and first_name.lower() not in ["unknown", "caller", ""]:
                return f"{first_name} {last_name}".strip() if last_name else first_name
        return None
    except Exception as e:
        logger.error(f"Error looking up name in leads: {e}")
        return None


async def update_lead_with_name(phone: str, first_name: str, last_name: str = "") -> bool:
    """Update or create a lead record with the caller's name.

    TODO(perf): collapse SELECT + UPDATE/INSERT into a single `upsert(
    on_conflict="phone")` once a UNIQUE constraint on `leads.phone` is
    confirmed. Without the constraint, Postgres raises
    `ON CONFLICT specification` errors — safer to keep the two-query path
    until the schema is verified.
    """
    if not supabase:
        return False
    try:
        existing = await sb_exec(
            lambda: supabase.table("leads")
                .select("id, first_name")
                .eq("phone", phone)
                .limit(1)
                .execute(),
            what="leads existence check",
            idempotent=True,
        )

        if existing.data and len(existing.data) > 0:
            lead = existing.data[0]
            current_name = (lead.get("first_name") or "").lower()
            if not current_name or current_name in ["unknown", "caller"]:
                await sb_exec(
                    lambda: supabase.table("leads")
                        .update({
                            "first_name": first_name,
                            "last_name": last_name,
                            "updated_at": _now_iso(),
                        })
                        .eq("id", lead["id"])
                        .execute(),
                    what="leads name update",
                    idempotent=True,
                )
                logger.info(f"Updated lead {phone} with name: {first_name} {last_name}")
                return True
        else:
            await sb_exec(
                lambda: supabase.table("leads").insert({
                    "first_name": first_name,
                    "last_name": last_name,
                    "phone": phone,
                    "lead_source": "retell_call",
                    "lead_status": "new",
                    "created_at": _now_iso(),
                    "updated_at": _now_iso(),
                }).execute(),
                what="leads insert (name)",
                idempotent=False,
            )
            logger.info(f"Created new lead for {phone}: {first_name} {last_name}")
            return True
        return False
    except Exception as e:
        logger.error(f"Error updating lead with name: {e}")
        return False


async def capture_lead(name: str, phone: str, location: str, interests: str) -> bool:
    """Capture lead information."""
    if not supabase:
        logger.warning("Cannot capture lead - Supabase not configured")
        return False
    try:
        name_parts = name.strip().split(None, 1)
        first_name = name_parts[0] if name_parts else "Unknown"
        last_name = name_parts[1] if len(name_parts) > 1 else ""

        result = await sb_exec(
            lambda: supabase.table("leads").insert({
                "first_name": first_name,
                "last_name": last_name,
                "phone": phone,
                "city": location,
                "primary_interest": interests,
                "lead_source": "retell_call",
                "lead_status": "new",
                "created_at": _now_iso(),
                "updated_at": _now_iso(),
            }).execute(),
            what="leads insert (capture)",
            idempotent=False,
        )

        logger.info(f"Lead captured: {first_name} {last_name}")
        return bool(result.data)
    except Exception as e:
        logger.error(f"Error capturing lead: {e}")
        return False


_UUID_RE = re.compile(
    r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$", re.I
)


async def _valid_specialist_id(specialist_id: Optional[str]) -> Optional[str]:
    """Return specialist_id only if it is a real `specialists.id`, else None.

    `callbacks.specialist_id` is a FOREIGN KEY to `specialists.id`. Since
    2026-09-17 lookup_staff_by_name also resolves people from `order_users`
    (Kase, Kristena, Brennan, Tillie), whose ids are NOT specialists ids —
    0 of 17 overlap. Passing one made the insert fail, and a failed insert
    used to cancel the message email, so "have Kase call me" reached no one.
    The agent can also pass junk ("", a name) that isn't a uuid at all.
    specialist_email / specialist_assigned still carry who the message is
    for; only the FK column is dropped.
    """
    sid = (specialist_id or "").strip()
    if not sid:
        return None
    if not _UUID_RE.match(sid):
        logger.info(f"[MESSAGE] specialist_id {sid!r} is not a uuid; storing null")
        return None
    try:
        res = await sb_exec(
            lambda: supabase.table("specialists").select("id").eq("id", sid).limit(1).execute(),
            what="specialists id check",
            idempotent=True,
        )
        if res.data:
            return sid
    except Exception as e:
        logger.warning(f"[MESSAGE] specialist_id check failed ({e}); storing null")
        return None
    logger.info(f"[MESSAGE] specialist_id {sid} not in specialists (order_users?); storing null")
    return None


async def create_message_for_specialist(
    specialist_id: Optional[str],
    specialist_name: Optional[str],
    specialist_email: Optional[str],
    caller_name: Optional[str],
    caller_phone: Optional[str],
    message: str,
    reason: str = "message",
) -> Optional[str]:
    """
    Create a callback row in the `callbacks` table representing a message
    left by a caller for a specific staff member.

    The existing `callbacks` table has exactly the right columns for this
    (specialist_id, specialist_email, specialist_assigned, caller_phone,
    caller_name, reason, notes, status). The `schedule_callback` tool
    historically dumped everything into `leads` instead — this function is
    the correct path for any "please tell X that..." flow.

    Returns the new callback row id on success, None on failure.
    """
    if not supabase:
        logger.warning("[MESSAGE] Cannot create message - Supabase not configured")
        return None
    try:
        specialist_id = await _valid_specialist_id(specialist_id)
        payload = {
            "caller_phone": caller_phone or "unknown",
            "caller_name": caller_name,
            "specialist_id": specialist_id,
            "specialist_email": specialist_email,
            "specialist_assigned": specialist_name,
            "reason": reason,
            "notes": message,
            "status": "pending",
            # Email outbox marker: "pending" until main.py confirms Resend
            # accepted the message email, then "sent". NULL = no recipient
            # (or a row written before 2026-12-10) and is never re-sent.
            "email_status": "pending" if specialist_email else None,
            "created_at": _now_iso(),
            "updated_at": _now_iso(),
        }
        result = await sb_exec(
            lambda: supabase.table("callbacks").insert(payload).execute(),
            what="callbacks insert",
            idempotent=False,
        )
        if result.data and len(result.data) > 0:
            row_id = result.data[0].get("id")
            logger.info(
                f"[MESSAGE] Created callback {row_id} for "
                f"{specialist_name or 'unknown'} from {caller_name or caller_phone}"
            )
            return row_id
        return None
    except Exception as e:
        logger.error(f"[MESSAGE] Error creating callback: {e}")
        return None


async def update_message_for_specialist(
    callback_id: str,
    *,
    message: str,
    caller_name: Optional[str] = None,
) -> bool:
    """Rewrite the notes (and caller name, when now known) on a callbacks row
    taken earlier in the SAME call. Used when the agent fires
    schedule_callback again to correct or add to a message, so one call
    leaves one row instead of several near-duplicates."""
    if not supabase or not callback_id:
        return False
    try:
        payload = {"notes": message, "updated_at": _now_iso()}
        if caller_name:
            payload["caller_name"] = caller_name
        await sb_exec(
            lambda: supabase.table("callbacks").update(payload).eq("id", callback_id).execute(),
            what="callbacks update",
            idempotent=True,
        )
        logger.info(f"[MESSAGE] Updated callback {callback_id} with corrected message")
        return True
    except Exception as e:
        logger.error(f"[MESSAGE] Error updating callback {callback_id}: {e}")
        return False


async def mark_message_emailed(callback_id: Optional[str]) -> bool:
    """Record that the message email for this callbacks row was accepted by
    Resend, so the unsent-message sweep leaves it alone."""
    if not supabase or not callback_id:
        return False
    try:
        payload = {"email_status": "sent", "email_sent_at": _now_iso()}
        await sb_exec(
            lambda: supabase.table("callbacks").update(payload).eq("id", callback_id).execute(),
            what="callbacks mark emailed",
            idempotent=True,
        )
        return True
    except Exception as e:
        logger.error(f"[MESSAGE] Could not mark callback {callback_id} emailed: {e}")
        return False


async def list_unsent_messages(*, min_age_seconds: float, max_age_hours: float = 48) -> list:
    """Callbacks rows whose message email was never confirmed sent.

    `min_age_seconds` keeps the sweep away from messages still inside the
    per-call hold; `max_age_hours` stops it resurrecting stale rows after a
    long outage (those surface in the table, not as a surprise email)."""
    if not supabase:
        return []
    now = datetime.now(timezone.utc)
    newest = (now - timedelta(seconds=min_age_seconds)).isoformat()
    oldest = (now - timedelta(hours=max_age_hours)).isoformat()
    try:
        result = await sb_exec(
            lambda: (
                supabase.table("callbacks")
                .select("id, caller_name, caller_phone, specialist_email, specialist_assigned, notes, created_at")
                .eq("email_status", "pending")
                .lte("created_at", newest)
                .gte("created_at", oldest)
                .order("created_at")
                .limit(50)
                .execute()
            ),
            what="callbacks unsent sweep",
            idempotent=True,
        )
        return result.data or []
    except Exception as e:
        logger.error(f"[MESSAGE] Unsent-message sweep query failed: {e}")
        return []
