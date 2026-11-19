import os
import logging
import asyncio
from datetime import datetime

from telegram import Update
from telegram.ext import (
    Application, CommandHandler, MessageHandler, ContextTypes, filters
)
from telegram.request import HTTPXRequest

from app.config import settings, business_now
from app.db import get_session
from app.validator import validate_extension
from app.pipeline import process_upload, ProcessingError
from app.models import Upload, RecordSnapshot, Anomaly
from app.scheduler import evaluate_pending_records
from app.alert_engine import mark_alert_failed
from app.message_renderer import render_full_list

logger = logging.getLogger("fms_bot")

# simple in-process lock so two uploads never process concurrently (section 41)
_processing_lock = asyncio.Lock()


def _is_authorized(update: Update) -> bool:
    user_id = str(update.effective_user.id) if update.effective_user else ""
    chat_id = str(update.effective_chat.id) if update.effective_chat else ""
    if settings.AUTHORIZED_USER_IDS and user_id in settings.AUTHORIZED_USER_IDS:
        return True
    if settings.AUTHORIZED_CHAT_IDS and chat_id in settings.AUTHORIZED_CHAT_IDS:
        return True
    return False


def _raw_field(raw_json, field):
    """Reads one normalized field's raw value out of a RecordSnapshot's
    raw_json. Returns None if missing/blank/unparseable -- never raises."""
    if not raw_json:
        return None
    import json
    try:
        data = json.loads(raw_json)
        value = data.get(field)
        if value is None or (isinstance(value, str) and not value.strip()):
            return None
        return value
    except Exception:
        return None


def _is_saree_item(item_name, send_for=None) -> bool:
    """Condition 6 (30-Sep-2026): defines the SAREE category carved out of
    the whole FMS into its own /saree command. Confirmed with user:
    -- Matches any item whose name STARTS WITH the word SAREE, whatever the
       exact type (SAREE, SAREE STITCH, SAREE BLOUSE SET, SAREE(NO LESS)...).
    -- ALSO matches BLOUSE STITCH specifically (goes together with sarees).
    -- Explicitly does NOT match RMN-D.SAREE, RM SAREE, or any other
       RMN/RM-prefixed variant -- those are Ready-Made items, not "real"
       sarees for this purpose, per user's explicit correction. Since the
       match is "starts with SAREE", these are naturally excluded already
       (they start with RMN/RM, not SAREE) -- no extra exclusion needed.
    REVISED 6-Oct-2026: a new "SEND FOR" column was added to the sheet
    (next to Item name), filled in ONLY for SAREE pieces (what it's being
    sent for -- SAREE STITCH, BLOUSE STITCH, SAREE & BLOUSE STITCH,
    ALTERATION, etc.). Confirmed with user: ANY real value in SEND FOR
    means saree-category, regardless of item_name -- this is what picks
    up pieces like a plain "ALTERATION" item_name that wouldn't otherwise
    match the name-based rule above. SEND FOR has no effect on any other
    report -- it's read only here, for this one decision.
    CORRECTED 6-Oct-2026 (user caught with a real test row): for a non-
    saree piece (e.g. item_name SUIT), the sheet fills SEND FOR with the
    literal text "NA" rather than leaving it truly blank -- and some rows
    leave it truly blank instead. Both must be treated identically (not a
    real value): blank, None, NaN, whitespace-only, "NA", and "N/A" all
    count as "no SEND FOR" here, regardless of which one a given row uses."""
    sf = "" if send_for is None else str(send_for).strip().upper()
    if sf == "NAN":  # str(float('nan')) == "nan" -- pandas missing value passed raw
        sf = ""
    if sf and sf not in ("NA", "N/A"):
        return True
    if not item_name:
        return False
    name = str(item_name).strip().upper()
    if name == "BLOUSE STITCH":
        return True
    return name.startswith("SAREE")


# Which raw-data field holds the relevant deadline date for a piece
# currently sitting at a given stage. Confirmed with user 3-Oct-2026:
# /pending should show this next to each slip. AGENCY has no dedicated
# deadline column in the sheet -- SEND TO AGENCY (when it was sent) is the
# only stage-specific date available, so that's used as a fallback.
_STAGE_DEADLINE_FIELD = {
    "AGENCY": "sent_to_agency",
    "TAILOR": "tailor_deadline",
    "FINISHING": "finishing_deadline",
    "PACKING": "qc_deadline",
}


def _stage_deadline_str(raw_json, stage: str) -> str | None:
    """Reads the CURRENT stage's deadline date out of a RecordSnapshot's
    raw_json and formats it for display. Returns None if there's no field
    mapped for this stage or the value is missing/unparseable."""
    field = _STAGE_DEADLINE_FIELD.get(stage)
    if not field or not raw_json:
        return None
    import json
    import pandas as pd
    try:
        data = json.loads(raw_json)
        value = data.get(field)
        if not value:
            return None
        dt = pd.to_datetime(value, errors="coerce")
        if pd.isna(dt):
            return None
        return dt.strftime("%d-%b %H:%M")
    except Exception:
        return None


# Condition 7 (3-Oct-2026): confirmed Gents item list for the /late report --
# user picked exactly this set, explicitly excluding GF-RMN SUIT (not
# confirmed as Gents). Exact-match on the normalized (trimmed, upper-case)
# item name, same style as _is_saree_item.
_GENTS_ITEMS = {
    "KURTA PAJAMA", "G-COAT PENT", "INDO WESTERN", "J-JKT KURTA",
    "G-SHERWANI", "SHERWANI",
}


def _is_gents_item(item_name) -> bool:
    if not item_name:
        return False
    return str(item_name).strip().upper() in _GENTS_ITEMS


async def cmd_start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not _is_authorized(update):
        await update.message.reply_text("❌ Unauthorized.")
        return
    await update.message.reply_text(
        "🤖 FMS Bot ready.\nSend me the FMS Excel file (.xlsx) to process an upload.\n"
        "Commands: /status /pending /urgent /overdue /tailor /packing /order /saree /late /latefinishing /late_all /late_all_finishing /tailor_reminder /finishing_reminder "
        "/summary /lastupload /health /rules /anomalies"
    )


async def cmd_health(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not _is_authorized(update):
        await update.message.reply_text("❌ Unauthorized.")
        return
    await update.message.reply_text("✅ Bot is online.")


async def cmd_status(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not _is_authorized(update):
        await update.message.reply_text("❌ Unauthorized.")
        return
    session = get_session()
    try:
        last_upload = session.query(Upload).order_by(Upload.id.desc()).first()
        pending = session.query(RecordSnapshot).filter(
            RecordSnapshot.status == "PENDING", RecordSnapshot.is_removed == False  # noqa: E712
        ).count()

        if not last_upload:
            await update.message.reply_text("🤖 FMS BOT STATUS\n\nBot: ONLINE\nNo uploads yet.")
            return

        text = (
            "🤖 FMS BOT STATUS\n\n"
            "Bot: ONLINE\n"
            f"Last Excel: {last_upload.upload_timestamp}\n"
            f"Last File: {last_upload.filename}\n"
            f"Rows: {last_upload.row_count}\n"
            f"Last Processing: {last_upload.processing_status}\n"
            f"Pending: {pending}\n"
            "Database: CONNECTED\n"
            f"Last Error: {last_upload.errors or 'None'}"
        )
        await update.message.reply_text(text)
    finally:
        session.close()


async def cmd_pending(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await _stage_list(update, status_filter="PENDING")


async def cmd_tailor(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Confirmed with user 24-Aug-2026 (Condition 2 revision): replaces
    RULE_002's 3 deleted individual alerts. Shows every piece currently
    PENDING at the TAILOR stage (received by tailor, not yet TAILOR COMPLETE)
    whose ALTERATION SLIP DATE is within the last RECENT_ALERT_WINDOW_DAYS
    (default 7) -- no item-count cap.
    REVISED 25-Aug-2026 (Condition 5): order-tagged pieces are excluded
    entirely -- they now live only in /order.
    REVISED 30-Sep-2026 (Condition 6): SAREE-category pieces are excluded
    entirely -- they now live only in /saree."""
    if not _is_authorized(update):
        await update.message.reply_text("❌ Unauthorized.")
        return
    import json
    import pandas as pd
    from datetime import timedelta

    session = get_session()
    try:
        rows = session.query(RecordSnapshot).filter(
            RecordSnapshot.stage == "TAILOR",
            RecordSnapshot.status == "PENDING",
            RecordSnapshot.is_removed == False,  # noqa: E712
            RecordSnapshot.order_ocs.is_(None),
        ).all()
        rows = [r for r in rows if not _is_saree_item(r.item_name, _raw_field(r.raw_json, "send_for"))]

        cutoff = business_now() - timedelta(days=settings.RECENT_ALERT_WINDOW_DAYS)
        recent_rows = []
        for r in rows:
            try:
                data = json.loads(r.raw_json) if r.raw_json else {}
                slip_date = pd.to_datetime(data.get("slip_date"), errors="coerce")
                if pd.notna(slip_date) and slip_date >= cutoff:
                    recent_rows.append(r)
            except Exception:
                continue

        if not recent_rows:
            await update.message.reply_text("No pieces currently pending at Tailor in the last 7 days.")
            return

        recent_rows.sort(key=lambda r: (r.slip_no or ""))
        lines = [f"Slip {r.slip_no} — {r.item_name}" for r in recent_rows]

        chunks = render_full_list("✂️ TAILOR — PENDING (last 7 days)", lines, total_count=len(recent_rows))
        for chunk in chunks:
            await update.message.reply_text(chunk)
    finally:
        session.close()


async def cmd_packing(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Confirmed with user 25-Aug-2026 (Condition 4 revision): completely
    replaces RULE_011 (deleted, all lead-time alerts removed). Shows every
    piece currently PENDING at the PACKING stage (finishing complete, packing
    not yet complete) -- NO date filter, ALL such pieces regardless of age,
    no item-count cap.
    REVISED 25-Aug-2026 (Condition 5): order-tagged pieces are excluded
    entirely -- they now live only in /order.
    REVISED 30-Sep-2026 (Condition 6): SAREE-category pieces are excluded
    entirely -- they now live only in /saree."""
    if not _is_authorized(update):
        await update.message.reply_text("❌ Unauthorized.")
        return
    session = get_session()
    try:
        rows = session.query(RecordSnapshot).filter(
            RecordSnapshot.stage == "PACKING",
            RecordSnapshot.status == "PENDING",
            RecordSnapshot.is_removed == False,  # noqa: E712
            RecordSnapshot.order_ocs.is_(None),
        ).all()
        rows = [r for r in rows if not _is_saree_item(r.item_name, _raw_field(r.raw_json, "send_for"))]

        if not rows:
            await update.message.reply_text("No pieces currently pending at Packing.")
            return

        rows.sort(key=lambda r: (r.slip_no or ""))
        lines = [f"Slip {r.slip_no} — {r.item_name}" for r in rows]

        chunks = render_full_list("📦 PACKING — PENDING", lines, total_count=len(rows))
        for chunk in chunks:
            await update.message.reply_text(chunk)
    finally:
        session.close()


async def cmd_urgent(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """REVISED 25-Aug-2026 (Condition 5): order-tagged pieces are excluded
    entirely -- they now live only in /order.
    REVISED 30-Sep-2026 (Condition 6): SAREE-category pieces are excluded
    entirely -- they now live only in /saree."""
    if not _is_authorized(update):
        await update.message.reply_text("❌ Unauthorized.")
        return
    session = get_session()
    try:
        rows = session.query(RecordSnapshot).filter(
            RecordSnapshot.status == "PENDING",
            RecordSnapshot.slip_type == "Urgent",
            RecordSnapshot.is_removed == False,  # noqa: E712
            RecordSnapshot.order_ocs.is_(None),
        ).all()
        rows = [r for r in rows if not _is_saree_item(r.item_name, _raw_field(r.raw_json, "send_for"))]

        if not rows:
            await update.message.reply_text("No urgent pending items.")
            return

        rows.sort(key=lambda r: (r.slip_no or ""))
        lines = [f"Slip {r.slip_no} — {r.stage}" for r in rows]

        chunks = render_full_list("🚨 URGENT PENDING", lines, total_count=len(rows))
        for chunk in chunks:
            await update.message.reply_text(chunk)
    finally:
        session.close()


async def cmd_overdue(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not _is_authorized(update):
        await update.message.reply_text("❌ Unauthorized.")
        return
    from app.models import AlertHistory
    session = get_session()
    try:
        rows = session.query(AlertHistory).filter_by(alert_stage="OVERDUE", status="ACTIVE").all()
        if not rows:
            await update.message.reply_text("No active overdue alerts.")
            return
        lines = [f"{r.record_id} — rule {r.rule_id}" for r in rows]
        chunks = render_full_list("🔴 OVERDUE", lines, total_count=len(rows))
        for chunk in chunks:
            await update.message.reply_text(chunk)
    finally:
        session.close()


async def _stage_list(update: Update, status_filter: str):
    """REVISED 25-Aug-2026 (Condition 5): order-tagged pieces are excluded
    entirely from /pending -- they now live only in /order.
    REVISED 29-Sep-2026 (user request): /pending should stop at PACKING
    COMPLETE -- a piece that has packing_complete set (stage == DELIVERY,
    still waiting only on DELIVERED TO CUSTOMER) should no longer count as
    "pending" here. Confirmed with user: packing complete is the actual
    end of the process for /pending's purposes; DELIVERY/delivered_customer
    should not keep a piece showing up. This filter is scoped to /pending
    only -- it does not touch the underlying stage/status fields used by
    RecordSnapshot elsewhere (RULE_007's upstream guard, DQ checks, /order,
    etc.), so nothing else changes behavior.
    REVISED 30-Sep-2026 (Condition 6): SAREE-category pieces (see
    _is_saree_item) are excluded entirely -- they now live only in /saree.
    REVISED 30-Sep-2026 (user request): grouped by stage instead of one
    flat slip-number-sorted list -- confirmed with user: AGENCY pieces all
    together, then TAILOR, then FINISHING, then PACKING (process order),
    slip number still the sort within each group. Same info as before,
    just organized.
    REVISED 3-Oct-2026 (user request): each slip now also shows the
    deadline date tied to its CURRENT stage (see _stage_deadline_str) --
    e.g. TAILOR DATE for a piece sitting at TAILOR, FINISHING DATE for one
    at FINISHING. Nothing else changed -- user explicitly asked for just
    this one addition."""
    if not _is_authorized(update):
        await update.message.reply_text("❌ Unauthorized.")
        return
    session = get_session()
    try:
        rows = session.query(RecordSnapshot).filter(
            RecordSnapshot.status == status_filter,
            RecordSnapshot.is_removed == False,  # noqa: E712
            RecordSnapshot.order_ocs.is_(None),
            RecordSnapshot.stage != "DELIVERY",
        ).all()
        rows = [r for r in rows if not _is_saree_item(r.item_name, _raw_field(r.raw_json, "send_for"))]

        if not rows:
            await update.message.reply_text("Nothing to show.")
            return

        # Confirmed with user 24-Aug-2026: no more silent 30/60-item caps --
        # show EVERY matching piece. Grouped stage-wise (process order),
        # slip number sorted within each stage; any stage not in the
        # expected list falls back to the end, alphabetically, so nothing
        # is ever silently dropped if new stage values appear.
        STAGE_ORDER = ["AGENCY", "TAILOR", "FINISHING", "PACKING"]
        by_stage: dict[str, list] = {}
        for r in rows:
            by_stage.setdefault(r.stage or "OTHER", []).append(r)

        ordered_stages = [s for s in STAGE_ORDER if s in by_stage]
        ordered_stages += sorted(s for s in by_stage if s not in STAGE_ORDER)

        lines = []
        for stage in ordered_stages:
            group = sorted(by_stage[stage], key=lambda r: (r.slip_no or ""))
            lines.append(f"📍 {stage} ({len(group)})")
            for r in group:
                date_str = _stage_deadline_str(r.raw_json, stage)
                suffix = f" — {date_str}" if date_str else ""
                item_str = f" — {r.item_name}" if r.item_name else ""
                lines.append(f"Slip {r.slip_no} ({r.slip_type}){item_str}{suffix}")
            lines.append("")  # blank line between stage groups

        chunks = render_full_list(f"⏳ {status_filter}", lines, total_count=len(rows))
        for chunk in chunks:
            await update.message.reply_text(chunk)
    finally:
        session.close()


async def cmd_order(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """NEW 25-Aug-2026 (Condition 5): completely replaces RULE_009 (deleted,
    no more delivery-reminder/overdue push alerts). Shows every PENDING
    order-tagged piece (ORDER OCS is set) across ANY stage -- no date filter,
    no item-count cap. Fully completed/delivered order pieces are excluded
    entirely (status == PENDING filters those out). TAILOR-stage order
    pieces are shown minimally (just Order + Slip, per user spec -- these
    are still mid-stitching and don't need a stage label); every other
    stage is shown with its stage label. These pieces are excluded from
    /pending, /urgent, /tailor and /packing -- /order is their only home.
    REVISED 30-Sep-2026 (user request, same treatment as /pending): stop at
    PACKING COMPLETE -- an order piece with packing_complete already set
    (stage == DELIVERY, only waiting on DELIVERED TO CUSTOMER) no longer
    counts as pending here either. Ready-to-pack (or earlier) is what
    matters; delivered_customer doesn't keep it showing up.
    REVISED 30-Sep-2026 (Condition 6): SAREE-category pieces are excluded
    entirely, even here -- they now live only in /saree (no overlap exists
    in the real workbook today, but this keeps the "no other report" rule
    true if it ever does)."""
    if not _is_authorized(update):
        await update.message.reply_text("❌ Unauthorized.")
        return
    session = get_session()
    try:
        rows = session.query(RecordSnapshot).filter(
            RecordSnapshot.order_ocs.isnot(None),
            RecordSnapshot.status == "PENDING",
            RecordSnapshot.is_removed == False,  # noqa: E712
            RecordSnapshot.stage != "DELIVERY",
        ).all()
        rows = [r for r in rows if not _is_saree_item(r.item_name, _raw_field(r.raw_json, "send_for"))]

        if not rows:
            await update.message.reply_text("No pending order pieces.")
            return

        rows.sort(key=lambda r: (r.stage or "", r.slip_no or ""))
        lines = []
        for r in rows:
            item_str = f" — {r.item_name}" if r.item_name else ""
            if r.stage == "TAILOR":
                lines.append(f"Order {r.order_ocs} — Slip {r.slip_no}{item_str}")
            else:
                lines.append(f"Order {r.order_ocs} — Slip {r.slip_no}{item_str} — {r.stage}")

        chunks = render_full_list("📋 ORDER PIECES — PENDING", lines, total_count=len(rows))
        for chunk in chunks:
            await update.message.reply_text(chunk)
    finally:
        session.close()


async def cmd_saree(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """NEW 30-Sep-2026 (Condition 6): carves the whole SAREE category (see
    _is_saree_item -- any item starting with the word SAREE, plus BLOUSE
    STITCH; explicitly NOT RMN-D.SAREE / RM-prefixed variants) out of every
    other report into its own command. Shows every SAREE-category piece
    that hasn't completed up to PACKING yet -- same "ready to pack" pending
    definition as /pending and /order (status PENDING, stage != DELIVERY)
    -- no date filter, no item-count cap. These pieces are excluded
    entirely from /pending, /urgent, /tailor, /packing and /order --
    /saree is their only home.
    REVISED 6-Oct-2026: also matches via the new SEND FOR column (see
    _is_saree_item) -- picks up pieces like a plain ALTERATION item_name
    that's actually saree-linked. When SEND FOR has a value, it's shown
    next to the item (e.g. "SAREE STITCH", "ALTERATION") since that's the
    more specific, useful label for these pieces."""
    if not _is_authorized(update):
        await update.message.reply_text("❌ Unauthorized.")
        return
    session = get_session()
    try:
        rows = session.query(RecordSnapshot).filter(
            RecordSnapshot.status == "PENDING",
            RecordSnapshot.is_removed == False,  # noqa: E712
            RecordSnapshot.stage != "DELIVERY",
        ).all()
        rows = [r for r in rows if _is_saree_item(r.item_name, _raw_field(r.raw_json, "send_for"))]

        if not rows:
            await update.message.reply_text("No pending saree pieces.")
            return

        rows.sort(key=lambda r: (r.stage or "", r.slip_no or ""))
        lines = []
        for r in rows:
            send_for = _raw_field(r.raw_json, "send_for")
            label = f"{r.item_name} ({send_for})" if send_for else r.item_name
            lines.append(f"Slip {r.slip_no} — {label} — {r.stage}")

        chunks = render_full_list("🥻 SAREE — PENDING", lines, total_count=len(rows))
        for chunk in chunks:
            await update.message.reply_text(chunk)
    finally:
        session.close()


async def cmd_late(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """NEW 3-Oct-2026 (Condition 7 -- a separate, standalone report; user
    explicitly said not to touch /pending, /tailor, or anything else).
    CORRECTED 3-Oct-2026 (user caught own mistake): lateness is TAILOR
    COMPLETE compared against TAILOR DATE -- i.e. the piece must have
    actually finished tailoring (TAILOR COMPLETE filled in) and done so
    AFTER its TAILOR DATE deadline (positive = late), same convention as
    the sheet's own TAILOR HRS column. Confirmed with user: this is NOT
    restricted to current stage == TAILOR / still-pending pieces (that
    population can never have TAILOR COMPLETE filled, which was the
    original mistake) -- a piece counts whether or not FINISHING has since
    happened too. Window stays as earlier confirmed: rolling last 10 days,
    based on TAILOR DATE.
    Excludes, confirmed with user:
      - order-tagged pieces (ORDER OCS set)
      - SAREE-category items (_is_saree_item)
      - Gents items (_is_gents_item): KURTA PAJAMA, G-COAT PENT,
        INDO WESTERN, J-JKT KURTA, G-SHERWANI, SHERWANI
      - SLIP TYPE == Urgent, entirely ("totally ignore" -- only Normal
        slips are considered for this report)
    Shows each late piece's lateness as hours+minutes (TAILOR COMPLETE -
    TAILOR DATE)."""
    if not _is_authorized(update):
        await update.message.reply_text("❌ Unauthorized.")
        return
    import json
    import pandas as pd
    from datetime import timedelta

    session = get_session()
    try:
        rows = session.query(RecordSnapshot).filter(
            RecordSnapshot.is_removed == False,  # noqa: E712
            RecordSnapshot.order_ocs.is_(None),
        ).all()
        rows = [
            r for r in rows
            if not _is_saree_item(r.item_name, _raw_field(r.raw_json, "send_for"))
            and not _is_gents_item(r.item_name)
            and (r.slip_type or "").strip().lower() != "urgent"
        ]

        now = business_now()
        window_start = now - timedelta(days=10)

        late_rows = []
        for r in rows:
            try:
                data = json.loads(r.raw_json) if r.raw_json else {}
                deadline = pd.to_datetime(data.get("tailor_deadline"), errors="coerce")
                completed = pd.to_datetime(data.get("tailor_complete"), errors="coerce")
                if pd.isna(deadline) or pd.isna(completed):
                    continue  # piece hasn't finished tailoring yet -- not a "late" completion to report
                if not (window_start <= deadline <= now):
                    continue
                late_minutes = (completed - deadline).total_seconds() / 60
                if late_minutes <= 0:
                    continue  # completed on time or early -- not late
                late_rows.append((r, deadline, completed, late_minutes))
            except Exception:
                continue

        if not late_rows:
            await update.message.reply_text("No late Tailor completions in the last 10 days.")
            return

        late_rows.sort(key=lambda x: -x[3])  # most late first
        lines = []
        for r, deadline, completed, late_minutes in late_rows:
            h, m = divmod(int(late_minutes), 60)
            lines.append(
                f"Slip {r.slip_no} — late by {h}h {m}m "
                f"(Tailor Date: {deadline.strftime('%d-%b %H:%M')}, "
                f"Completed: {completed.strftime('%d-%b %H:%M')})"
            )

        chunks = render_full_list("🔴 LATE — TAILOR (last 10 days)", lines, total_count=len(late_rows))
        for chunk in chunks:
            await update.message.reply_text(chunk)
    finally:
        session.close()


async def cmd_latefinishing(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """NEW 11-Oct-2026 -- same idea as /late, but for the FINISHING stage
    instead of TAILOR. Lateness is FINISHING COMPLETE compared against
    FINISHING DATE (positive = late), same convention as the sheet's own
    FINISHING HRS column. Not restricted to current stage -- a piece
    counts whether or not PACKING has since happened too. Window: rolling
    last 10 days, based on FINISHING DATE.
    Excludes, same as /late:
      - order-tagged pieces (ORDER OCS set)
      - SAREE-category items (_is_saree_item)
      - Gents items (_is_gents_item): KURTA PAJAMA, G-COAT PENT,
        INDO WESTERN, J-JKT KURTA, G-SHERWANI, SHERWANI
      - SLIP TYPE == Urgent, entirely
    Shows each late piece's lateness as hours+minutes (FINISHING COMPLETE -
    FINISHING DATE)."""
    if not _is_authorized(update):
        await update.message.reply_text("❌ Unauthorized.")
        return
    import json
    import pandas as pd
    from datetime import timedelta

    session = get_session()
    try:
        rows = session.query(RecordSnapshot).filter(
            RecordSnapshot.is_removed == False,  # noqa: E712
            RecordSnapshot.order_ocs.is_(None),
        ).all()
        rows = [
            r for r in rows
            if not _is_saree_item(r.item_name, _raw_field(r.raw_json, "send_for"))
            and not _is_gents_item(r.item_name)
            and (r.slip_type or "").strip().lower() != "urgent"
        ]

        now = business_now()
        window_start = now - timedelta(days=10)

        late_rows = []
        for r in rows:
            try:
                data = json.loads(r.raw_json) if r.raw_json else {}
                deadline = pd.to_datetime(data.get("finishing_deadline"), errors="coerce")
                completed = pd.to_datetime(data.get("finishing_complete"), errors="coerce")
                if pd.isna(deadline) or pd.isna(completed):
                    continue  # piece hasn't finished the finishing stage yet -- not a "late" completion to report
                if not (window_start <= deadline <= now):
                    continue
                late_minutes = (completed - deadline).total_seconds() / 60
                if late_minutes <= 0:
                    continue  # completed on time or early -- not late
                late_rows.append((r, deadline, completed, late_minutes))
            except Exception:
                continue

        if not late_rows:
            await update.message.reply_text("No late Finishing completions in the last 10 days.")
            return

        late_rows.sort(key=lambda x: -x[3])  # most late first
        lines = []
        for r, deadline, completed, late_minutes in late_rows:
            h, m = divmod(int(late_minutes), 60)
            lines.append(
                f"Slip {r.slip_no} — late by {h}h {m}m "
                f"(Finishing Date: {deadline.strftime('%d-%b %H:%M')}, "
                f"Completed: {completed.strftime('%d-%b %H:%M')})"
            )

        chunks = render_full_list("🔴 LATE — FINISHING (last 10 days)", lines, total_count=len(late_rows))
        for chunk in chunks:
            await update.message.reply_text(chunk)
    finally:
        session.close()


async def _late_all_report(update: Update, stage_label: str, deadline_field: str, complete_field: str):
    """Shared body for /late_all (TAILOR) and /late_all_finishing (FINISHING).

    Same lateness rule as /late and /latefinishing (COMPLETE - DEADLINE, only
    positive = late), but: Normal AND Urgent both count, delivered pieces
    count too, and there is NO 10-day window -- everything in the uploaded
    data is checked. Only SAREE-category and Gents items are excluded.
    Each entry shows slip no, late time, article name, deadline/completion."""
    import json
    import pandas as pd

    session = get_session()
    try:
        rows = session.query(RecordSnapshot).filter(
            RecordSnapshot.is_removed == False,  # noqa: E712
        ).all()
        rows = [
            r for r in rows
            if not _is_saree_item(r.item_name, _raw_field(r.raw_json, "send_for"))
            and not _is_gents_item(r.item_name)
        ]

        late_rows = []
        for r in rows:
            try:
                data = json.loads(r.raw_json) if r.raw_json else {}
                deadline = pd.to_datetime(data.get(deadline_field), errors="coerce")
                completed = pd.to_datetime(data.get(complete_field), errors="coerce")
                if pd.isna(deadline) or pd.isna(completed):
                    continue
                late_minutes = (completed - deadline).total_seconds() / 60
                if late_minutes <= 0:
                    continue
                late_rows.append((r, deadline, completed, late_minutes))
            except Exception:
                continue

        if not late_rows:
            await update.message.reply_text(f"No late {stage_label.title()} completions found.")
            return

        late_rows.sort(key=lambda x: -x[3])
        lines = []
        for r, deadline, completed, late_minutes in late_rows:
            h, m = divmod(int(late_minutes), 60)
            urgent_tag = " [URGENT]" if (r.slip_type or "").strip().lower() == "urgent" else ""
            article = _raw_field(r.raw_json, "article_name") or r.item_name or "-"
            lines.append(
                f"Slip {r.slip_no}{urgent_tag} — {h}h {m}m late — {article}\n"
                f"   Due {deadline.strftime('%d-%b %H:%M')} → Done {completed.strftime('%d-%b %H:%M')}\n"
            )

        chunks = render_full_list(
            f"🔴 LATE ALL — {stage_label}", lines, total_count=len(late_rows)
        )
        for chunk in chunks:
            await update.message.reply_text(chunk)
    finally:
        session.close()


async def cmd_late_all(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """NEW 16-Oct-2026 -- /late_all: TAILOR lateness, Normal + Urgent, delivered
    or not. Excludes only SAREE and Gents items."""
    if not _is_authorized(update):
        await update.message.reply_text("❌ Unauthorized.")
        return
    await _late_all_report(update, "TAILOR", "tailor_deadline", "tailor_complete")


async def cmd_late_all_finishing(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """NEW 16-Oct-2026 -- /late_all_finishing: FINISHING lateness, Normal + Urgent,
    delivered or not. Excludes only SAREE and Gents items."""
    if not _is_authorized(update):
        await update.message.reply_text("❌ Unauthorized.")
        return
    await _late_all_report(update, "FINISHING", "finishing_deadline", "finishing_complete")


# --- /tailor_reminder (NEW 17-Oct-2026) ------------------------------------
_TR_NAMED_ITEMS = {
    "RMN-LEHENGA", "RMN-D.SAREE", "RMN-DRESS", "RMN-GOWN", "GF-RMN SUIT",
    "LEHENGA-BD", "BD-PEPLUM", "DRESS", "RMN-SUIT",
}
_TR_SAREE_SUIT_ITEMS = {
    "SAREE", "SAREE BLOUSE SET", "SAREE STITCH", "BLOUSE STITCH",
    "SUIT", "SUIT-STICH", "SUIT-STITCH",
}
_TR_EXCLUDED_ITEMS = {"J-JKT KURTA", "G-SHERWANI", "INDO WESTERN", "K-KP SET", "FABRIC"}


def _tr_group(item_name, send_for=None) -> str | None:
    """Which /tailor_reminder bucket an item belongs to: 'NAMED' (RMN/RM etc.,
    needs tailor scan), 'SAREE_SUIT' (needs only a TAILOR DATE), or None."""
    import re
    name = " ".join(str(item_name or "").replace("\xa0", " ").split()).upper()
    if not name or name in _TR_EXCLUDED_ITEMS:
        return None
    # Anything saree-related (name has SAREE/SARI/BLOUSE, or SEND FOR marks it
    # saree-category) or a SUIT-list item: only needs a TAILOR DATE.
    if (name in _TR_SAREE_SUIT_ITEMS
            or re.search(r"SAREE|SARI|BLOUSE", name)
            or _is_saree_item(item_name, send_for)):
        return "SAREE_SUIT"
    if name in _TR_NAMED_ITEMS or re.match(r"^RMN?[\s\-]", name):
        return "NAMED"
    return None


def _tr_collect(session):
    """Returns (normal_rows, order_rows); each row =
    (record, tailor_deadline, delay_minutes_or_None). Pending = TAILOR DATE set,
    TAILOR COMPLETE blank, FINISHING COMPLETE blank (finishing already done =
    ignored). NAMED items and order pieces additionally need the tailor scan
    (RECEIVED BY TAILOR); SAREE/SUIT items only need TAILOR DATE."""
    import json
    import pandas as pd

    now = business_now()
    normal, orders = [], []
    for r in session.query(RecordSnapshot).filter(RecordSnapshot.is_removed == False).all():  # noqa: E712
        try:
            data = json.loads(r.raw_json) if r.raw_json else {}
            name = " ".join(str(r.item_name or "").replace("\xa0", " ").split()).upper()
            if name in _TR_EXCLUDED_ITEMS:
                continue
            is_order = r.order_ocs is not None
            group = _tr_group(r.item_name, _raw_field(r.raw_json, "send_for"))
            if not is_order and group is None:
                continue
            deadline = pd.to_datetime(data.get("tailor_deadline"), errors="coerce")
            if pd.isna(deadline):
                continue
            if pd.notna(pd.to_datetime(data.get("tailor_complete"), errors="coerce")):
                continue
            if pd.notna(pd.to_datetime(data.get("finishing_complete"), errors="coerce")):
                continue
            needs_scan = is_order or group == "NAMED"
            if needs_scan and pd.isna(pd.to_datetime(data.get("received_by_tailor"), errors="coerce")):
                continue
            delay = (now - deadline).total_seconds() / 60
            row = (r, deadline, delay if delay > 0 else None)
            (orders if is_order else normal).append(row)
        except Exception:
            continue
    key = lambda x: (-(x[2] or 0), x[1])
    normal.sort(key=key)
    orders.sort(key=key)
    return normal, orders


def _tr_tailor_name(r) -> str:
    """Tailor name for reminder reports (raw_json 'tailor_name'); '-' if blank."""
    v = _raw_field(r.raw_json, "tailor_name")
    return str(v).strip() if v is not None and str(v).strip() and str(v).strip().lower() != "nan" else "-"


def _tr_delay_str(delay) -> str:
    if delay is None:
        return "not yet due"
    h, m = divmod(int(delay), 60)
    return f"{h}h {m}m late"


def _tr_order_no(v) -> str:
    try:
        return str(int(float(v)))
    except Exception:
        return str(v)


def _tr_build_xlsx(normal, orders, dept="TAILOR") -> bytes:
    """Excel in the user's 'Tailor Pending Reminders' layout:
    Department | Slip No. | Priority | Item Type | Date / Time, plus Delay and
    Order No. appended after it."""
    import io
    from openpyxl import Workbook
    from openpyxl.styles import Font, PatternFill, Alignment, Border, Side

    wb = Workbook()
    ws = wb.active
    ws.title = "Sheet1"
    headers = ["Department", "Slip No.", "Priority", "Item Type", "Date / Time", "Delay", "Tailor Name", "Order No."]
    head_font = Font(name="Calibri", size=16, bold=True, color="FFFFFFFF")
    head_fill = PatternFill("solid", fgColor="FF1F4E78")
    thin = Side(style="thin")
    border = Border(left=thin, right=thin, top=thin, bottom=thin)
    for i, h in enumerate(headers, 1):
        c = ws.cell(row=1, column=i, value=h)
        c.font, c.fill, c.border = head_font, head_fill, border
        c.alignment = Alignment(horizontal="center")
    body_font = Font(name="Calibri", size=16)

    def add(dept, r, deadline, delay, order_no):
        ws.append([
            dept, r.slip_no, r.slip_type, r.item_name,
            deadline.strftime("%d-%b %H:%M"), _tr_delay_str(delay), _tr_tailor_name(r), order_no,
        ])
        for c in ws[ws.max_row]:
            c.font, c.border = body_font, border

    for r, deadline, delay in normal:
        add(dept, r, deadline, delay, None)
    for r, deadline, delay in orders:
        add(f"{dept} (ORDER)", r, deadline, delay, _tr_order_no(r.order_ocs))
    for col, w in zip("ABCDEFGH", (22, 12, 12, 24, 20, 18, 22, 14)):
        ws.column_dimensions[col].width = w
    buf = io.BytesIO()
    wb.save(buf)
    return buf.getvalue()


async def cmd_tailor_reminder(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """NEW 17-Oct-2026 -- /tailor_reminder: pieces scanned/assigned to tailor
    whose TAILOR COMPLETE is still blank (and FINISHING COMPLETE blank), with
    the TAILOR DATE and how late they are. Order pieces listed separately.
    Also attaches an Excel in the user's reminder layout."""
    if not _is_authorized(update):
        await update.message.reply_text("❌ Unauthorized.")
        return
    import io
    session = get_session()
    try:
        normal, orders = _tr_collect(session)
        if not normal and not orders:
            await update.message.reply_text("No pending Tailor reminders.")
            return

        lines = []
        for r, deadline, delay in normal:
            lines.append(
                f"Slip {r.slip_no} ({r.slip_type}) — {r.item_name} — "
                f"{deadline.strftime('%d-%b %H:%M')} — {_tr_delay_str(delay)} — Tailor: {_tr_tailor_name(r)}"
            )
        if normal:
            for chunk in render_full_list("⏰ TAILOR REMINDER — PENDING", lines, total_count=len(normal)):
                await update.message.reply_text(chunk)

        if orders:
            olines = [
                f"Order {_tr_order_no(r.order_ocs)} — Slip {r.slip_no} ({r.slip_type}) — {r.item_name} — "
                f"{deadline.strftime('%d-%b %H:%M')} — {_tr_delay_str(delay)} — Tailor: {_tr_tailor_name(r)}"
                for r, deadline, delay in orders
            ]
            for chunk in render_full_list("📋 TAILOR REMINDER — ORDER PIECES", olines, total_count=len(orders)):
                await update.message.reply_text(chunk)

        data = _tr_build_xlsx(normal, orders)
        await update.message.reply_document(
            document=io.BytesIO(data), filename="Tailor_Pending_Reminders.xlsx"
        )
    finally:
        session.close()


def _fr_collect(session):
    """/finishing_reminder population. Returns (normal_rows, order_rows) like
    _tr_collect, but for FINISHING: TAILOR COMPLETE set (piece reached
    finishing), FINISHING DATE set, FINISHING COMPLETE blank. Delay = now -
    FINISHING DATE. Only the named RM/RMN-type items (+ order pieces) count;
    EXCLUDED items and everything saree-related or SUIT-list are ignored
    entirely."""
    import json
    import pandas as pd

    now = business_now()
    normal, orders = [], []
    for r in session.query(RecordSnapshot).filter(RecordSnapshot.is_removed == False).all():  # noqa: E712
        try:
            data = json.loads(r.raw_json) if r.raw_json else {}
            name = " ".join(str(r.item_name or "").replace("\xa0", " ").split()).upper()
            if name in _TR_EXCLUDED_ITEMS:
                continue
            group = _tr_group(r.item_name, _raw_field(r.raw_json, "send_for"))
            if group == "SAREE_SUIT":
                continue  # saree / related / suits: ignored for finishing
            is_order = r.order_ocs is not None
            if not is_order and group != "NAMED":
                continue
            deadline = pd.to_datetime(data.get("finishing_deadline"), errors="coerce")
            if pd.isna(deadline):
                continue
            if pd.isna(pd.to_datetime(data.get("tailor_complete"), errors="coerce")):
                continue
            if pd.notna(pd.to_datetime(data.get("finishing_complete"), errors="coerce")):
                continue
            delay = (now - deadline).total_seconds() / 60
            row = (r, deadline, delay if delay > 0 else None)
            (orders if is_order else normal).append(row)
        except Exception:
            continue
    key = lambda x: (-(x[2] or 0), x[1])
    normal.sort(key=key)
    orders.sort(key=key)
    return normal, orders


async def cmd_finishing_reminder(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """NEW 17-Oct-2026 -- /finishing_reminder: same style as /tailor_reminder
    but for FINISHING (tailor done, FINISHING COMPLETE blank), lateness vs
    FINISHING DATE. Order pieces separate. Excel attached."""
    if not _is_authorized(update):
        await update.message.reply_text("❌ Unauthorized.")
        return
    import io
    session = get_session()
    try:
        normal, orders = _fr_collect(session)
        if not normal and not orders:
            await update.message.reply_text("No pending Finishing reminders.")
            return

        if normal:
            lines = [
                f"Slip {r.slip_no} ({r.slip_type}) — {r.item_name} — "
                f"{deadline.strftime('%d-%b %H:%M')} — {_tr_delay_str(delay)} — Tailor: {_tr_tailor_name(r)}"
                for r, deadline, delay in normal
            ]
            for chunk in render_full_list("⏰ FINISHING REMINDER — PENDING", lines, total_count=len(normal)):
                await update.message.reply_text(chunk)

        if orders:
            olines = [
                f"Order {_tr_order_no(r.order_ocs)} — Slip {r.slip_no} ({r.slip_type}) — {r.item_name} — "
                f"{deadline.strftime('%d-%b %H:%M')} — {_tr_delay_str(delay)} — Tailor: {_tr_tailor_name(r)}"
                for r, deadline, delay in orders
            ]
            for chunk in render_full_list("📋 FINISHING REMINDER — ORDER PIECES", olines, total_count=len(orders)):
                await update.message.reply_text(chunk)

        data = _tr_build_xlsx(normal, orders, dept="FINISHING")
        await update.message.reply_document(
            document=io.BytesIO(data), filename="Finishing_Pending_Reminders.xlsx"
        )
    finally:
        session.close()


async def cmd_lastupload(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not _is_authorized(update):
        await update.message.reply_text("❌ Unauthorized.")
        return
    session = get_session()
    try:
        u = session.query(Upload).order_by(Upload.id.desc()).first()
        if not u:
            await update.message.reply_text("No uploads yet.")
            return
        await update.message.reply_text(
            f"📁 Last Upload\n\nFile: {u.filename}\nAt: {u.upload_timestamp}\n"
            f"Rows: {u.row_count}\nStatus: {u.processing_status} ({u.validation_status})"
        )
    finally:
        session.close()


async def cmd_summary(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Re-shows the full upload summary (same format as what gets auto-sent
    after every upload) for the most recent upload, on demand."""
    if not _is_authorized(update):
        await update.message.reply_text("❌ Unauthorized.")
        return
    session = get_session()
    try:
        u = session.query(Upload).order_by(Upload.id.desc()).first()
        if not u:
            await update.message.reply_text("No uploads yet — send me an Excel file first.")
            return

        from app.message_renderer import render_upload_summary
        summary = {
            "filename": u.filename,
            "row_count": u.row_count,
            "new_records": u.new_records or 0,
            "updated_records": u.updated_records or 0,
            "completed_records": u.completed_records or 0,
            "new_alerts": u.new_alerts or 0,
            "duplicates_suppressed": u.duplicates_suppressed or 0,
            "anomaly_count": u.anomaly_count or 0,
            "validation_status": u.validation_status,
        }
        text = render_upload_summary(summary)
        text += f"\n\n(from upload at {u.upload_timestamp}, processing: {u.processing_status})"
        await update.message.reply_text(text)
    finally:
        session.close()


async def cmd_rules(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not _is_authorized(update):
        await update.message.reply_text("❌ Unauthorized.")
        return
    from app.config import load_rules_config

    # Only these categories are actually evaluated by rule_engine.py -- rules
    # in other categories (PROCESS_PENDING, ESCALATION) don't currently
    # generate alerts on their own, they're informational/reserved for future
    # use. Labeling this explicitly so /rules doesn't imply they're live.
    ALERTING_CATEGORIES = {"AGENCY_TO_TAILOR_SLA", "STAGE_DEADLINE_TIERED", "MISSING_DEADLINE_ALERT", "DEADLINE"}

    cfg = load_rules_config()
    active_lines, info_lines = [], []
    for r in cfg["rules"]:
        if not r.get("enabled", True):
            continue
        line = f"{r['id']}: {r['name']}"
        if r.get("category") in ALERTING_CATEGORIES:
            active_lines.append(line)
        else:
            info_lines.append(line)

    lines = ["📋 Active Rules (generate alerts)", ""] + active_lines
    if info_lines:
        lines += ["", "ℹ️ Informational only (no alert yet)", ""] + info_lines
    await update.message.reply_text("\n".join(lines))


async def cmd_anomalies(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Confirmed real gap (23-Aug-2026 audit): detect_anomalies() finds data
    quality issues (DQ_001-DQ_006) every upload and stores them, but the
    Telegram side never surfaced the details -- only a count in the upload
    summary. This gives access to the actual list on demand, without
    flooding the chat (which sending each one individually as it's detected
    would do -- can be 2000+ on a big backfill)."""
    if not _is_authorized(update):
        await update.message.reply_text("❌ Unauthorized.")
        return
    from app.models import Anomaly
    session = get_session()
    try:
        rows = session.query(Anomaly).filter_by(status="OPEN").order_by(Anomaly.id.desc()).limit(30).all()
        if not rows:
            await update.message.reply_text("No open data-quality issues.")
            return
        total_open = session.query(Anomaly).filter_by(status="OPEN").count()
        lines = [f"⚠️ DATA QUALITY ISSUES ({len(rows)} shown of {total_open} open)", ""]
        for r in rows:
            lines.append(f"[{r.dq_rule_id}] {r.description}")
        await update.message.reply_text("\n".join(lines))
    finally:
        session.close()


async def handle_document(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not _is_authorized(update):
        await update.message.reply_text("❌ Unauthorized upload.")
        return

    doc = update.message.document
    if not doc or not validate_extension(doc.file_name):
        await update.message.reply_text("❌ Please send a .xlsx or .xlsm file.")
        return

    if _processing_lock.locked():
        await update.message.reply_text("⏳ Another upload is currently being processed. Please wait and retry shortly.")
        return

    async with _processing_lock:
        os.makedirs(settings.TEMP_DIR, exist_ok=True)
        local_path = os.path.join(settings.TEMP_DIR, f"{doc.file_unique_id}_{doc.file_name}")

        try:
            tg_file = await doc.get_file()
            await tg_file.download_to_drive(local_path)

            await update.message.reply_text(f"📥 Received {doc.file_name}, processing...")

            session = get_session()

            # Collect messages instead of firing them off immediately -- sending
            # hundreds of alerts as concurrent fire-and-forget tasks (the old
            # behavior) floods Telegram's connection pool and times most of
            # them out. We queue here and send sequentially afterward instead.
            # fingerprint (record_id, rule_id, alert_stage) travels alongside
            # each alert message so a failed send can be rolled back below.
            pending_messages = []

            def send_fn(chat_id, text, fingerprint=None):
                pending_messages.append((chat_id, text, fingerprint))

            try:
                process_upload(
                    session=session,
                    file_path=local_path,
                    filename=doc.file_name,
                    telegram_user_id=str(update.effective_user.id),
                    telegram_chat_id=str(update.effective_chat.id),
                    send_fn=send_fn,
                )
            except ProcessingError as pe:
                await update.message.reply_text(pe.user_message)
                logger.exception("Processing failed")
            finally:
                session.close()

            # Send the summary / stopped-items report first so the user gets
            # confirmation quickly, then trickle the rest (individual rule
            # alerts) at a safe pace -- Telegram throttles ~1 msg/sec per chat,
            # and a large backfill upload can generate hundreds of alerts.
            priority = [m for m in pending_messages if "UPLOAD SUMMARY" in m[1] or "STOPPED ITEMS" in m[1]]
            rest = [m for m in pending_messages if m not in priority]

            for chat_id, text, fingerprint in priority + rest:
                delivered = False
                for attempt in range(2):  # one retry on transient timeout
                    try:
                        await context.bot.send_message(chat_id=chat_id, text=text)
                        delivered = True
                        break
                    except Exception:
                        if attempt == 0:
                            await asyncio.sleep(1)
                        else:
                            logger.exception(f"Failed to deliver message to {chat_id} after retry")

                if not delivered and fingerprint is not None:
                    # Confirmed real bug 23-Aug-2026: without this rollback, a
                    # failed send was permanently marked "already alerted" in
                    # the DB and would never be retried on a future upload or
                    # periodic check -- the user would just silently never get it.
                    rollback_session = get_session()
                    try:
                        mark_alert_failed(rollback_session, *fingerprint)
                        logger.info(f"Rolled back failed alert {fingerprint} for retry")
                    finally:
                        rollback_session.close()

                await asyncio.sleep(0.35)  # stay under Telegram's per-chat rate limit

        finally:
            if os.path.exists(local_path):
                os.remove(local_path)  # temp file cleanup -- DB is the persistent record


async def periodic_check_job(context: ContextTypes.DEFAULT_TYPE):
    """Runs every TIME_BASED_CHECK_INTERVAL_MINUTES (default 5) via PTB's
    JobQueue, on the SAME asyncio event loop as the bot -- no extra thread
    needed. Re-checks every pending record's deadlines against the current
    time and sends any newly-crossed-threshold alerts, independent of
    whether a new Excel was uploaded."""
    if not settings.ENABLE_TIME_BASED_MONITORING:
        return
    if not settings.AUTHORIZED_CHAT_IDS:
        return

    session = get_session()
    try:
        results = evaluate_pending_records(session)
    finally:
        session.close()

    if not results:
        return

    if settings.DRY_RUN:
        logger.info(f"Periodic check (DRY_RUN): would send {len(results)} alert(s), skipping actual send")
        return

    logger.info(f"Periodic check: sending {len(results)} alert(s)")
    for chat_id in settings.AUTHORIZED_CHAT_IDS:
        for msg, fingerprint in results:
            delivered = False
            for attempt in range(2):
                try:
                    await context.bot.send_message(chat_id=chat_id, text=msg)
                    delivered = True
                    break
                except Exception:
                    if attempt == 0:
                        await asyncio.sleep(1)
                    else:
                        logger.exception(f"Failed to deliver periodic alert to {chat_id}")

            if not delivered:
                rollback_session = get_session()
                try:
                    mark_alert_failed(rollback_session, *fingerprint)
                    logger.info(f"Rolled back failed periodic alert {fingerprint} for retry")
                finally:
                    rollback_session.close()

            await asyncio.sleep(0.35)  # stay under Telegram's per-chat rate limit


def build_app() -> Application:
    if not settings.TELEGRAM_BOT_TOKEN:
        raise RuntimeError("TELEGRAM_BOT_TOKEN is not set")

    # Default connection pool is small (historically 1 in python-telegram-bot),
    # shared between the long-polling getUpdates() loop and every outgoing
    # send_message() call. Under a busy upload (hundreds of trickled alerts,
    # see app/telegram_bot.py's handle_document) this causes
    # "PoolTimeout: All connections in the connection pool are occupied" --
    # explicitly widen it and give some breathing room on timeouts.
    request = HTTPXRequest(
        connection_pool_size=16,
        connect_timeout=20,
        read_timeout=20,
        write_timeout=20,
        pool_timeout=20,
    )

    application = (
        Application.builder()
        .token(settings.TELEGRAM_BOT_TOKEN)
        .request(request)
        .build()
    )

    application.add_handler(CommandHandler("start", cmd_start))
    application.add_handler(CommandHandler("health", cmd_health))
    application.add_handler(CommandHandler("status", cmd_status))
    application.add_handler(CommandHandler("pending", cmd_pending))
    application.add_handler(CommandHandler("urgent", cmd_urgent))
    application.add_handler(CommandHandler("tailor", cmd_tailor))
    application.add_handler(CommandHandler("packing", cmd_packing))
    application.add_handler(CommandHandler("order", cmd_order))
    application.add_handler(CommandHandler("saree", cmd_saree))
    application.add_handler(CommandHandler("late", cmd_late))
    application.add_handler(CommandHandler("latefinishing", cmd_latefinishing))
    application.add_handler(CommandHandler("late_all", cmd_late_all))
    application.add_handler(CommandHandler("late_all_finishing", cmd_late_all_finishing))
    application.add_handler(CommandHandler("tailor_reminder", cmd_tailor_reminder))
    application.add_handler(CommandHandler("finishing_reminder", cmd_finishing_reminder))
    application.add_handler(CommandHandler("overdue", cmd_overdue))
    application.add_handler(CommandHandler("lastupload", cmd_lastupload))
    application.add_handler(CommandHandler("summary", cmd_summary))
    application.add_handler(CommandHandler("rules", cmd_rules))
    application.add_handler(CommandHandler("anomalies", cmd_anomalies))
    application.add_handler(MessageHandler(filters.Document.ALL, handle_document))

    if settings.ENABLE_TIME_BASED_MONITORING and application.job_queue:
        interval_seconds = settings.TIME_BASED_CHECK_INTERVAL_MINUTES * 60
        application.job_queue.run_repeating(
            periodic_check_job, interval=interval_seconds, first=30
        )
        logger.info(
            f"Periodic time-based monitoring enabled: every "
            f"{settings.TIME_BASED_CHECK_INTERVAL_MINUTES} minute(s)"
        )

    return application
