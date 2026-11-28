"""Data retention (services/retention.py): off by default, exact cutoffs, tenant-scoped, idempotent, failure-isolated, audited by counts."""
import uuid
from datetime import datetime, timedelta, timezone

import pytest
from sqlalchemy import delete, func, select

from app.config import Settings, get_settings
from app.db.base import SessionLocal
from app.db.models.calls import Call, CallDirection, CallTranscript
from app.db.models.platform import WebhookEvent, WebhookSource
from app.db.models.retention import DataRetentionRun
from app.services import retention
from tests.billing_helpers import new_org

NOW = datetime.now(timezone.utc)
SECRET_TEXT = "my card number is 4111 1111 1111 1111 and my name is Jane Q Customer"


@pytest.fixture(autouse=True)
def _policy(monkeypatch):
    cfg = get_settings()
    monkeypatch.setattr(cfg, "TRANSCRIPT_RETENTION_DAYS", 30)
    monkeypatch.setattr(cfg, "CALLER_DATA_RETENTION_DAYS", 0)
    monkeypatch.setattr(cfg, "RETENTION_BATCH_SIZE", 500)
    monkeypatch.setattr(retention, "_last_pass", None)


def _call(org, age_days, *, transcript=True, summary=True, rec=True, caller="+15551230000") -> uuid.UUID:
    db = SessionLocal()
    try:
        c = Call(organization_id=org, retell_call_id=f"ret-{uuid.uuid4().hex}", direction=CallDirection.inbound, caller_number=caller,
                 started_at=NOW - timedelta(days=age_days), duration_seconds=60, status="ended", cost_cents=12,
                 summary=SECRET_TEXT if summary else None, recording_storage_key="rec/key" if rec else None)
        db.add(c)
        db.flush()
        if transcript:
            db.add(CallTranscript(call_id=c.id, transcript={"text": SECRET_TEXT, "segments": None}))
        db.commit()
        return c.id
    finally:
        db.close()


def _state(call_id):
    db = SessionLocal()
    try:
        c = db.get(Call, call_id)
        has_t = db.execute(select(func.count()).select_from(CallTranscript).where(CallTranscript.call_id == call_id)).scalar_one() > 0
        return c.summary, c.recording_storage_key, has_t, c.caller_number, c.duration_seconds, c.cost_cents, c.status
    finally:
        db.close()


def _run():
    db = SessionLocal()
    try:
        return retention.prune(db, NOW)
    finally:
        db.close()


def _audit(org):
    db = SessionLocal()
    try:
        return [(r.kind, r.rows_affected, r.outcome) for r in db.execute(select(DataRetentionRun).where(DataRetentionRun.organization_id == org).order_by(DataRetentionRun.created_at)).scalars()]
    finally:
        db.close()


def _org():
    return uuid.UUID(str(new_org("ret")[1]))


def test_disabled_by_default_and_prunes_nothing(monkeypatch):
    assert Settings.model_fields["TRANSCRIPT_RETENTION_DAYS"].default == 0
    assert Settings.model_fields["CALLER_DATA_RETENTION_DAYS"].default == 0
    assert Settings.model_fields["RETELL_DATA_RETENTION_DAYS"].default is None
    monkeypatch.setattr(get_settings(), "TRANSCRIPT_RETENTION_DAYS", 0)
    org = _org()
    cid = _call(org, 4000)
    db = SessionLocal()
    try:
        assert retention.prune_pass(db) is None
    finally:
        db.close()
    assert _state(cid)[0] == SECRET_TEXT and _state(cid)[2] is True


def test_old_content_is_removed_recent_content_is_kept_and_the_call_record_survives():
    org = _org()
    old, recent, edge_in, edge_out = _call(org, 31), _call(org, 5), _call(org, 29), _call(org, 31, transcript=False, summary=False, rec=False)
    out = _run()
    assert out["transcripts"] >= 1
    s, rec, has_t, caller, dur, cost, status = _state(old)
    assert (s, rec, has_t) == (None, None, False)
    assert (caller, dur, cost, status) == ("+15551230000", 60, 12, "ended")  # usage/billing facts and the caller are untouched by this policy
    assert _state(recent)[0] == SECRET_TEXT and _state(recent)[2] is True
    assert _state(edge_in)[2] is True  # 29 days < 30
    assert _state(edge_out)[0] is None
    assert _audit(org) == [("transcripts", 1, "ok")]  # only the call that had content counts


def test_pruning_is_idempotent_and_a_second_pass_changes_nothing():
    org = _org()
    _call(org, 100)
    first = _run()
    assert first["transcripts"] >= 1
    before = _audit(org)
    again = _run()
    assert _audit(org) == before and again["failed_orgs"] == 0


def test_every_organization_is_pruned_and_none_touches_another_tenants_recent_data():
    a, b = _org(), _org()
    a_old, b_old, b_recent = _call(a, 90), _call(b, 90), _call(b, 1)
    _run()
    assert _state(a_old)[0] is None and _state(b_old)[0] is None
    assert _state(b_recent)[0] == SECRET_TEXT
    assert [x[1] for x in _audit(a)] == [1] and [x[1] for x in _audit(b)] == [1]


def test_batches_cover_more_calls_than_the_batch_size(monkeypatch):
    monkeypatch.setattr(get_settings(), "RETENTION_BATCH_SIZE", 3)
    org = _org()
    ids = [_call(org, 60) for _ in range(8)]
    _run()
    assert all(_state(i)[0] is None and _state(i)[2] is False for i in ids)
    assert _audit(org) == [("transcripts", 8, "ok")]


def test_one_organization_failing_is_recorded_and_does_not_stop_the_others(monkeypatch):
    bad, good = _org(), _org()
    bad_call, good_call = _call(bad, 60), _call(good, 60)
    real = retention._prune_org

    def flaky(db, org, kind, cutoff, batch, progress=None):
        if org == bad:
            raise RuntimeError("simulated database error")
        return real(db, org, kind, cutoff, batch, progress)

    monkeypatch.setattr(retention, "_prune_org", flaky)
    out = _run()
    assert out["failed_orgs"] == 1
    assert _state(good_call)[0] is None
    assert _state(bad_call)[0] == SECRET_TEXT  # untouched, still eligible
    assert _audit(bad) == [("transcripts", 0, "failed")]
    monkeypatch.setattr(retention, "_prune_org", real)  # recovery: the next pass finishes the job
    _run()
    assert _state(bad_call)[0] is None and _audit(bad)[-1] == ("transcripts", 1, "ok")


def test_a_failure_in_the_middle_of_a_batch_rolls_that_batch_back(monkeypatch):
    org = _org()
    cid = _call(org, 60)
    db = SessionLocal()
    real_commit = db.commit
    try:
        monkeypatch.setattr(db, "commit", lambda: (_ for _ in ()).throw(RuntimeError("commit failed")))
        with pytest.raises(RuntimeError):
            retention._prune_org(db, org, "transcripts", NOW - timedelta(days=30), 500)
        db.rollback()
        monkeypatch.setattr(db, "commit", real_commit)
    finally:
        db.close()
    assert _state(cid)[0] == SECRET_TEXT and _state(cid)[2] is True  # nothing half-deleted


def test_caller_data_policy_clears_only_the_number_on_old_calls(monkeypatch):
    monkeypatch.setattr(get_settings(), "TRANSCRIPT_RETENTION_DAYS", 0)
    monkeypatch.setattr(get_settings(), "CALLER_DATA_RETENTION_DAYS", 90)
    org = _org()
    old, new = _call(org, 120), _call(org, 10)
    _run()
    assert _state(old)[3] is None and _state(old)[0] == SECRET_TEXT and _state(old)[2] is True  # transcript policy is separate
    assert _state(new)[3] == "+15551230000"
    assert _audit(org) == [("caller_data", 1, "ok")]


def test_the_audit_trail_holds_counts_only_never_content_or_numbers():
    org = _org()
    _call(org, 60)
    _run()
    db = SessionLocal()
    try:
        row = db.execute(select(DataRetentionRun).where(DataRetentionRun.organization_id == org)).scalar_one()
        dumped = " ".join(str(getattr(row, c.name)) for c in DataRetentionRun.__table__.columns)
    finally:
        db.close()
    assert "4111" not in dumped and "Jane" not in dumped and "+1555" not in dumped
    assert {c.name for c in DataRetentionRun.__table__.columns} == {"id", "created_at", "updated_at", "organization_id", "kind", "cutoff", "rows_affected", "outcome"}


def test_the_log_on_failure_never_contains_call_content(monkeypatch, caplog):
    org = _org()
    _call(org, 60)
    monkeypatch.setattr(retention, "_prune_org", lambda *a, **k: (_ for _ in ()).throw(RuntimeError("boom")))
    with caplog.at_level("INFO"):
        _run()
    assert "4111" not in caplog.text and "Jane" not in caplog.text and str(org) not in caplog.text.replace("Traceback", "")


def test_deleting_an_organization_removes_its_audit_rows():
    org = _org()
    _call(org, 60)
    _run()
    from app.db.models.tenancy import Organization

    db = SessionLocal()
    try:
        db.execute(delete(Organization).where(Organization.id == org))  # DB-level cascade, as the account-deletion path relies on
        db.commit()
        assert db.execute(select(func.count()).select_from(DataRetentionRun).where(DataRetentionRun.organization_id == org)).scalar_one() == 0
    finally:
        db.close()


@pytest.mark.parametrize("field,bad", [("TRANSCRIPT_RETENTION_DAYS", -1), ("TRANSCRIPT_RETENTION_DAYS", 99999), ("CALLER_DATA_RETENTION_DAYS", -5),
                                       ("RETENTION_BATCH_SIZE", 0), ("RETENTION_BATCH_SIZE", 10**6), ("RETELL_DATA_RETENTION_DAYS", 0),
                                       ("RETELL_DATA_RETENTION_DAYS", 731)])
def test_unsafe_retention_settings_are_refused_at_start_up(monkeypatch, field, bad):
    monkeypatch.setenv(field, str(bad))
    with pytest.raises(Exception):
        Settings()


def test_blank_retell_retention_means_unset(monkeypatch):
    monkeypatch.setenv("RETELL_DATA_RETENTION_DAYS", "")
    assert Settings().RETELL_DATA_RETENTION_DAYS is None


def test_retell_agent_payload_carries_the_retention_only_when_configured(monkeypatch):
    from app.providers.agent.agent_provider import AgentConfig
    from app.providers.agent.retell_agent_provider import RetellAgentProvider

    cfg = AgentConfig(name="A", language="en-US", voice_provider_id="v", webhook_url="https://x/y", general_prompt="p", begin_message="hi")
    monkeypatch.setattr(get_settings(), "RETELL_DATA_RETENTION_DAYS", None)
    assert "data_storage_retention_days" not in RetellAgentProvider._agent_payload(cfg, "llm")
    monkeypatch.setattr(get_settings(), "RETELL_DATA_RETENTION_DAYS", 90)
    assert RetellAgentProvider._agent_payload(cfg, "llm")["data_storage_retention_days"] == 90


def test_worker_runs_the_retention_job_isolated_from_the_others():
    import inspect

    from app.workers import run_worker

    src = inspect.getsource(run_worker.run_once)
    assert 'isolated("data_retention"' in src and "retention.prune_pass" in src


def test_caller_data_policy_reaches_old_calls_that_have_no_transcript_or_summary(monkeypatch):
    monkeypatch.setattr(get_settings(), "TRANSCRIPT_RETENTION_DAYS", 0)
    monkeypatch.setattr(get_settings(), "CALLER_DATA_RETENTION_DAYS", 90)
    org = _org()
    bare = _call(org, 200, transcript=False, summary=False, rec=False)
    _run()
    assert _state(bare)[3] is None
    assert _audit(org) == [("caller_data", 1, "ok")]


# ---- Task 12 follow-up: stuck batches, partial progress, raw webhook payloads -------------------------------------------------

def _event(call_retell_id, age_days, *, status="processed", event="call_analyzed", source=WebhookSource.retell) -> uuid.UUID:
    db = SessionLocal()
    try:
        e = WebhookEvent(source=source, external_event_id=f"{call_retell_id}:{event}", event_type=event, status=status,
                         payload={"event": event, "call": {"call_id": call_retell_id, "transcript": SECRET_TEXT, "from_number": "+15551230000",
                                                           "recording_url": "https://x/rec.wav"}})
        db.add(e)
        db.flush()
        e.created_at = NOW - timedelta(days=age_days)
        db.commit()
        return e.id
    finally:
        db.close()


def _payload(event_id):
    db = SessionLocal()
    try:
        return db.get(WebhookEvent, event_id).payload
    finally:
        db.close()


def _retell_id(call_id):
    db = SessionLocal()
    try:
        return db.get(Call, call_id).retell_call_id
    finally:
        db.close()


def test_old_processed_retell_payloads_are_reduced_to_an_envelope():
    org = _org()
    cid = _call(org, 60)
    rid = _retell_id(cid)
    old = _event(rid, 60)
    out = _run()
    assert out["webhook_payloads"] == 1
    assert _payload(old) == {"event": "call_analyzed", "call": {"call_id": rid}, "scrubbed": True}
    assert SECRET_TEXT not in str(_payload(old)) and "+1555" not in str(_payload(old))
    assert ("webhook_payloads", 1, "ok") in _audit(org)


def test_recent_events_keep_their_payload_whatever_their_status():
    org = _org()
    rid = _retell_id(_call(org, 60))
    keep = [_event(rid, 5, event="call_ended"), _event(rid, 5, status="failed", event="call_started"), _event(rid, 5, status="dead", event="call_x"),
            _event(rid, 5, status="received", event="call_y")]
    _run()
    for e in keep:
        assert _payload(e)["call"]["transcript"] == SECRET_TEXT  # inside the window: retries and operator recovery still have their data


def test_old_failed_dead_and_received_payloads_are_scrubbed_too():
    org = _org()
    rid = _retell_id(_call(org, 60))
    old = {st: _event(rid, 60, status=st, event=f"ev_{st}") for st in ("failed", "dead", "received")}
    _run()
    for e in old.values():
        assert _payload(e).get("scrubbed") is True and SECRET_TEXT not in str(_payload(e))


def test_a_scrubbed_event_cannot_be_retried_or_requeued_and_is_not_an_alert():
    from app.workers import retell_events
    org = _org()
    rid = _retell_id(_call(org, 60))
    ev = _event(rid, 60, status="failed", event="ev_scrub")
    live_dead = _event(rid, 2, status="dead", event="ev_live_dead")
    _run()
    assert retell_events.process_event(str(ev)) == "dead"  # no ingest attempt on an envelope
    db = SessionLocal()
    try:
        row = db.get(WebhookEvent, ev)
        assert row.attempts == 0 and "PayloadScrubbed" in row.last_error
        dead_alert = db.query(WebhookEvent).filter(WebhookEvent.status == "dead", ~WebhookEvent.payload.has_key("scrubbed")).count()
        assert dead_alert >= 1  # the unscrubbed dead event still alerts
    finally:
        db.close()
    assert retell_events.requeue_dead(str(ev)) == 0  # nothing left to reprocess
    assert retell_events.requeue_dead(str(live_dead)) == 1  # a dead event inside the window can still be recovered


def test_caller_number_in_a_raw_payload_follows_the_caller_window_when_transcripts_are_longer_or_off(monkeypatch):
    cfg = get_settings()
    for transcript_days in (365, 0):
        monkeypatch.setattr(cfg, "TRANSCRIPT_RETENTION_DAYS", transcript_days)
        monkeypatch.setattr(cfg, "CALLER_DATA_RETENTION_DAYS", 7)
        org = _org()
        rid = _retell_id(_call(org, 30))
        ev = _event(rid, 30)
        _run()
        p = _payload(ev)
        assert p.get("scrubbed") is True and "+1555" not in str(p) and SECRET_TEXT not in str(p), transcript_days


def test_payload_window_is_the_earlier_enabled_window(monkeypatch):
    cfg = get_settings()
    monkeypatch.setattr(cfg, "TRANSCRIPT_RETENTION_DAYS", 10)
    monkeypatch.setattr(cfg, "CALLER_DATA_RETENTION_DAYS", 90)
    assert retention._payload_days(cfg) == 10
    monkeypatch.setattr(cfg, "TRANSCRIPT_RETENTION_DAYS", 0)
    assert retention._payload_days(cfg) == 90
    monkeypatch.setattr(cfg, "CALLER_DATA_RETENTION_DAYS", 0)
    assert retention._payload_days(cfg) == 0


def test_payload_scrub_is_idempotent_and_other_sources_are_untouched():
    org = _org()
    cid = _call(org, 60)
    rid = _retell_id(cid)
    old = _event(rid, 60)
    paddle = _event(rid, 60, source=WebhookSource.paddle, event="x")
    _run()
    first = _payload(old)
    _run()
    assert _payload(old) == first
    assert _payload(paddle)["call"]["transcript"] == SECRET_TEXT


def test_orphan_processed_events_are_scrubbed_too_and_counted_without_an_org():
    old = _event(f"ret-orphan-{uuid.uuid4().hex}", 60)
    out = _run()
    assert out["orphan_webhook_payloads"] >= 1
    assert _payload(old).get("scrubbed") is True


def test_payload_scrub_is_off_when_retention_is_off(monkeypatch):
    monkeypatch.setattr(get_settings(), "TRANSCRIPT_RETENTION_DAYS", 0)
    org = _org()
    rid = _retell_id(_call(org, 400))
    old = _event(rid, 400)
    _run()
    assert _payload(old)["call"]["transcript"] == SECRET_TEXT


class _NoRows:
    def scalars(self):
        return self

    def all(self):
        return []


def _statements_change_nothing(db, monkeypatch):
    real_execute = db.execute

    def execute(stmt, *a, **k):
        if getattr(stmt, "is_update", False) or getattr(stmt, "is_delete", False):
            return _NoRows()
        return real_execute(stmt, *a, **k)
    monkeypatch.setattr(db, "execute", execute)


@pytest.mark.parametrize("kind", ["transcripts", "caller_data", "webhook_payloads"])
def test_selected_rows_that_change_nothing_are_a_failure_not_a_success(monkeypatch, kind):
    org = _org()
    cid = _call(org, 60)
    _event(_retell_id(cid), 60)
    db = SessionLocal()
    try:
        _statements_change_nothing(db, monkeypatch)
        with pytest.raises(retention.RetentionStuck):
            retention._prune_org(db, org, kind, NOW - timedelta(days=30), 500)
    finally:
        db.close()
    assert _state(cid)[0] == SECRET_TEXT and _state(cid)[3] == "+15551230000"


def test_orphan_scrub_that_changes_nothing_is_a_failure(monkeypatch):
    _event(f"ret-orphan-{uuid.uuid4().hex}", 60)
    db = SessionLocal()
    try:
        _statements_change_nothing(db, monkeypatch)
        with pytest.raises(retention.RetentionStuck):
            retention._prune_orphan_events(db, NOW - timedelta(days=30), 500)
    finally:
        db.close()


def test_only_rows_the_database_really_changed_are_counted():
    org = _org()
    real = _call(org, 60)
    already_clean = _call(org, 60, transcript=False, summary=False, rec=False)  # old, but nothing to prune
    db = SessionLocal()
    try:
        n = retention._prune_org(db, org, "transcripts", NOW - timedelta(days=30), 500)
    finally:
        db.close()
    assert n == 1 and _state(real)[0] is None and _state(already_clean)[0] is None


def test_a_row_that_stopped_matching_mid_batch_is_not_counted(monkeypatch):
    org = _org()
    _call(org, 60), _call(org, 60)
    db = SessionLocal()
    real_changed = retention._changed
    try:
        def lose_one(session, stmt):
            got = real_changed(session, stmt)
            return set(list(got)[:1]) if len(got) > 1 else got  # as if a concurrent writer had already handled one row
        monkeypatch.setattr(retention, "_changed", lose_one)
        n = retention._prune_org(db, org, "caller_data", NOW - timedelta(days=30), 500)
    finally:
        db.close()
    assert n == 1  # two rows were selected; only one is reported as confirmed


def test_prune_records_a_stuck_org_as_failed_with_its_progress(monkeypatch):
    org = _org()
    _call(org, 60)
    def stuck(db, o, kind, cutoff, batch, progress=None):
        if o == org and kind == "transcripts":
            raise retention.RetentionStuck("no progress")
        return 0
    monkeypatch.setattr(retention, "_prune_org", stuck)
    out = _run()
    assert out["failed_orgs"] >= 1
    assert ("transcripts", 0, "failed") in _audit(org)
    assert not any(o == "ok" for _, _, o in _audit(org))


def test_a_failure_after_committed_batches_reports_the_rows_already_pruned(monkeypatch):
    org = _org()
    ids = [_call(org, 60) for _ in range(5)]
    monkeypatch.setattr(get_settings(), "RETENTION_BATCH_SIZE", 2)
    state = {"commits": 0}
    class Boom(RuntimeError):
        pass
    orig_commit = retention.Session.commit
    real = retention._prune_org
    state["on"] = False
    def scoped(db, o, kind, cutoff, batch, progress=None):
        state["on"] = (o == org and kind == "transcripts")
        try:
            return real(db, o, kind, cutoff, batch, progress)
        finally:
            state["on"] = False
    monkeypatch.setattr(retention, "_prune_org", scoped)
    def commit(self):
        if not state["on"]:
            return orig_commit(self)
        state["commits"] += 1
        if state["commits"] == 3:
            raise Boom("third batch fails before it commits")  # first two batches are already durable
        orig_commit(self)
    monkeypatch.setattr(retention.Session, "commit", commit)
    out = _run()
    monkeypatch.setattr(retention.Session, "commit", orig_commit)
    assert out["failed_orgs"] >= 1
    pruned = sum(1 for i in ids if _state(i)[0] is None)
    assert pruned == 4  # two batches of two were really committed
    failed = [r for r in _audit(org) if r[2] == "failed" and r[0] == "transcripts"]
    assert failed and failed[0][1] == 4  # the audit row says what was really pruned, not a misleading 0
