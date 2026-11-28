"""
Automatic, repeatable pruning of call content and caller data (docs/DATA_RETENTION.md).

Two independent policies, both OFF until the owner sets them (0 = keep):
  TRANSCRIPT_RETENTION_DAYS   deletes the stored transcript and clears the summary and recording storage key.
  CALLER_DATA_RETENTION_DAYS  clears the caller's phone number on the call record.
The call row itself (times, duration, status, cost) is kept: usage, credits and billing reconcile against it.
Age is measured from when the call started (or was created), so a call is never pruned early.

Properties: every statement is scoped by organization_id; work proceeds in bounded batches and EACH BATCH is its own transaction
(it commits on its own). A failure rolls back only the batch in flight; batches already committed stay pruned, and the audit row
for the failure records how many rows were durably pruned before it. One organization failing never stops the others; it is retried on
the next pass. Passes are idempotent (a pruned row no longer matches). A batch that makes no progress is a FAILURE (RetentionStuck),
never a success. The audit table stores counts only, never content.
A third policy follows TRANSCRIPT_RETENTION_DAYS: the raw Retell webhook payload kept for idempotency (it carries the whole transcript,
caller number and recording URL) is reduced to its envelope once the event is processed and past the window.
This prunes Atla's own database. It cannot reach what Retell stores; that is governed by RETELL_DATA_RETENTION_DAYS.
"""
import logging
import time
import uuid
from datetime import datetime, timedelta, timezone

from sqlalchemy import and_, delete, exists, func, or_, select, update
from sqlalchemy.orm import Session

from app.config import get_settings
from app.db.models.calls import Call, CallTranscript
from app.db.models.platform import WebhookEvent, WebhookSource
from app.db.models.retention import DataRetentionRun

logger = logging.getLogger("atla.retention")

ORG_PAGE = 200
_last_pass: float | None = None


class RetentionStuck(RuntimeError):
    """A batch matched rows but pruning them changed nothing, so the same rows would match forever."""


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _age():
    return func.coalesce(Call.started_at, Call.created_at)


def _has_content():
    return or_(Call.summary.is_not(None), Call.recording_storage_key.is_not(None), exists().where(CallTranscript.call_id == Call.id))


def _eligible(kind: str, cutoff: datetime):
    cond = _has_content() if kind == "transcripts" else Call.caller_number.is_not(None)
    return and_(_age() < cutoff, cond)


def _call_key():
    """The Retell call id a webhook event belongs to: external_event_id is '<call_id>:<event>'."""
    return func.split_part(WebhookEvent.external_event_id, ":", 1)


def _event_eligible(cutoff: datetime):
    return and_(
        WebhookEvent.source == WebhookSource.retell, WebhookEvent.created_at < cutoff,
        ~WebhookEvent.payload.has_key("scrubbed"),  # noqa: W601 (JSONB key test)
    )


def _scrubbed_envelope():
    """What remains of an event (any status): its name and call id (enough for idempotency and debugging), nothing the caller said."""
    return func.jsonb_build_object("event", WebhookEvent.event_type, "call", func.jsonb_build_object("call_id", _call_key()), "scrubbed", True)


def _changed(db: Session, stmt) -> set:
    """Run an UPDATE/DELETE ... RETURNING and return the keys it really changed (a selected row that changed nothing is not counted)."""
    return set(db.execute(stmt).scalars().all())


def _payload_days(cfg) -> int:
    """A raw payload holds the transcript AND the caller number, so it must go when the EARLIER enabled window passes (0 = that policy is off)."""
    return min([d for d in (cfg.TRANSCRIPT_RETENTION_DAYS, cfg.CALLER_DATA_RETENTION_DAYS) if d] or [0])


def _record(db: Session, org: uuid.UUID, kind: str, cutoff: datetime, rows: int, outcome: str) -> None:
    db.add(DataRetentionRun(organization_id=org, kind=kind, cutoff=cutoff, rows_affected=rows, outcome=outcome))
    db.commit()


def _prune_org(db: Session, org: uuid.UUID, kind: str, cutoff: datetime, batch: int, progress: list[int] | None = None) -> int:
    """Prune one organization in committed batches. `progress[0]` is the number of rows durably pruned so far (readable after a failure)."""
    progress = progress if progress is not None else [0]
    previous: list | None = None
    while True:
        if kind == "webhook_payloads":
            ids = db.execute(
                select(WebhookEvent.id).join(Call, Call.retell_call_id == _call_key()).where(Call.organization_id == org, _event_eligible(cutoff)).order_by(WebhookEvent.id).limit(batch)
            ).scalars().all()
        else:
            ids = db.execute(select(Call.id).where(Call.organization_id == org, _eligible(kind, cutoff)).order_by(Call.id).limit(batch)).scalars().all()
        if not ids:
            return progress[0]
        if ids == previous:  # the same rows matched again: the update did not take. Fail loudly instead of reporting success.
            raise RetentionStuck(f"retention made no progress on {len(ids)} rows (kind={kind})")
        previous = ids
        if kind == "transcripts":
            gone = _changed(db, delete(CallTranscript).where(CallTranscript.call_id.in_(select(Call.id).where(Call.id.in_(ids), Call.organization_id == org))).returning(CallTranscript.call_id))
            cleared = _changed(db, update(Call).where(Call.id.in_(ids), Call.organization_id == org, or_(Call.summary.is_not(None), Call.recording_storage_key.is_not(None)))
                               .values(summary=None, recording_storage_key=None).returning(Call.id))
            changed = gone | cleared
        elif kind == "webhook_payloads":
            changed = _changed(db, update(WebhookEvent).where(WebhookEvent.id.in_(ids), _event_eligible(cutoff)).values(payload=_scrubbed_envelope()).returning(WebhookEvent.id))
        else:
            changed = _changed(db, update(Call).where(Call.id.in_(ids), Call.organization_id == org, Call.caller_number.is_not(None)).values(caller_number=None).returning(Call.id))
        if not changed:  # selected but nothing changed: never report a success for it
            db.rollback()
            raise RetentionStuck(f"retention changed 0 of {len(ids)} selected rows (kind={kind})")
        db.commit()
        progress[0] += len(changed)  # only confirmed, committed changes are counted


def _prune_orphan_events(db: Session, cutoff: datetime, batch: int) -> int:
    """Processed Retell events whose call row no longer exists have no organization to attribute to; they are scrubbed too (counted, not audited per org)."""
    total, previous = 0, None
    while True:
        ids = db.execute(
            select(WebhookEvent.id).where(_event_eligible(cutoff), ~exists().where(Call.retell_call_id == _call_key())).order_by(WebhookEvent.id).limit(batch)
        ).scalars().all()
        if not ids:
            return total
        if ids == previous:
            raise RetentionStuck(f"orphan webhook scrub made no progress on {len(ids)} rows")
        previous = ids
        changed = _changed(db, update(WebhookEvent).where(WebhookEvent.id.in_(ids), _event_eligible(cutoff)).values(payload=_scrubbed_envelope()).returning(WebhookEvent.id))
        if not changed:
            db.rollback()
            raise RetentionStuck(f"orphan webhook scrub changed 0 of {len(ids)} selected rows")
        db.commit()
        total += len(changed)


def prune(db: Session, now: datetime | None = None) -> dict:
    """One pass over every organization with something past its retention window. Never raises."""
    cfg = get_settings()
    now = now or _now()
    policies = [(k, d) for k, d in (("transcripts", cfg.TRANSCRIPT_RETENTION_DAYS), ("webhook_payloads", _payload_days(cfg)), ("caller_data", cfg.CALLER_DATA_RETENTION_DAYS)) if d]
    summary: dict = {"transcripts": 0, "webhook_payloads": 0, "caller_data": 0, "orphan_webhook_payloads": 0, "failed_orgs": 0}
    for kind, days in policies:
        cutoff = now - timedelta(days=days)
        last = None
        while True:
            if kind == "webhook_payloads":
                q = select(Call.organization_id).join(WebhookEvent, Call.retell_call_id == _call_key()).where(_event_eligible(cutoff)).group_by(Call.organization_id).order_by(Call.organization_id).limit(ORG_PAGE)
            else:
                q = select(Call.organization_id).where(_eligible(kind, cutoff)).group_by(Call.organization_id).order_by(Call.organization_id).limit(ORG_PAGE)
            if last is not None:
                q = q.where(Call.organization_id > last)
            orgs = db.execute(q).scalars().all()
            if not orgs:
                break
            for org in orgs:
                progress = [0]
                try:
                    n = _prune_org(db, org, kind, cutoff, cfg.RETENTION_BATCH_SIZE, progress)
                    if n:
                        _record(db, org, kind, cutoff, n, "ok")
                        summary[kind] += n
                except Exception:  # noqa: BLE001 - one organization must never stop the others; retried next pass
                    db.rollback()
                    summary["failed_orgs"] += 1
                    summary[kind] += progress[0]  # earlier batches were committed and are real
                    logger.exception("Retention pass failed for one organization (kind=%s); it will be retried", kind)  # ids stay out of the log
                    try:
                        _record(db, org, kind, cutoff, progress[0], "failed")  # rows durably pruned before the failure, not a misleading zero
                    except Exception:  # noqa: BLE001
                        db.rollback()
            last = orgs[-1]
        if kind == "webhook_payloads":
            try:
                summary["orphan_webhook_payloads"] += _prune_orphan_events(db, cutoff, cfg.RETENTION_BATCH_SIZE)
            except Exception:  # noqa: BLE001
                db.rollback()
                summary["failed_orgs"] += 1
                logger.exception("Retention pass failed for orphan webhook payloads; it will be retried")
    return summary


def prune_pass(db: Session) -> dict | None:
    """Hourly gate for the worker loop. Returns None when nothing was due or nothing changed."""
    global _last_pass
    cfg = get_settings()
    if not (cfg.TRANSCRIPT_RETENTION_DAYS or cfg.CALLER_DATA_RETENTION_DAYS):
        return None
    if _last_pass is not None and time.monotonic() - _last_pass < 3600:
        return None
    _last_pass = time.monotonic()
    out = prune(db)
    return out if any(out.values()) else None
