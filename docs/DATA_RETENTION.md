# Data retention (what Atla deletes, what it cannot, and what you must decide)

This describes engineering behavior. It is **not** legal advice and makes **no compliance claim**.

## What Atla stores about a call
| Data | Where | Pruned by |
|---|---|---|
| Transcript | `call_transcripts` (own table) | `TRANSCRIPT_RETENTION_DAYS` |
| Summary | `calls.summary` | `TRANSCRIPT_RETENTION_DAYS` |
| Recording | **Not stored by Atla.** `calls.recording_storage_key` exists but nothing writes it; audio, if any, lives at Retell | key cleared by `TRANSCRIPT_RETENTION_DAYS` |
| Caller phone number | `calls.caller_number` | `CALLER_DATA_RETENTION_DAYS` |
| **Raw Retell webhook payloads** (full transcript, caller number, recording URL) | `webhook_events.payload` | The **earlier** of `TRANSCRIPT_RETENTION_DAYS` and `CALLER_DATA_RETENTION_DAYS` that is enabled (the payload holds both, so neither window can be bypassed through it). Every Retell event older than that, in **any status** (processed, failed, dead, received), is reduced to `{event, call:{call_id}, scrubbed:true}`. Retries finish within about an hour of arrival (8 attempts, backoff capped at 1 h) and the minimum window is 1 day, so legitimate retries are never affected. A `dead` event can be re-queued by the operator **only inside the window**; afterwards it is permanently dead (marked `PayloadScrubbed`, not an alert, never reprocessed, never re-queued). Events whose call row is gone are scrubbed too (counted, not attributable to an organization) |
| Paddle and calendar-OAuth webhook payloads | `webhook_events.payload` | **not pruned**: billing/idempotency records; they hold no call content (check against your provider payloads before relying on this) |
| Database backups and snapshots | your host | **not pruned by Atla**: a backup keeps whatever existed when it was taken until the backup itself expires. Set backup expiry no longer than your longest retention promise, and say so in the privacy policy |
| Call facts (time, duration, status, cost) | `calls` | kept: usage, credits and billing reconcile against them |
| Leads (name, phone, notes) | `leads` | **not pruned**: they are the customer's business records; the customer or account deletion removes them |

## Settings (all default to "keep", so nothing is deleted until you decide)
`TRANSCRIPT_RETENTION_DAYS`, `CALLER_DATA_RETENTION_DAYS` (0 = keep, else 1-3650), `RETENTION_BATCH_SIZE`, `RETELL_DATA_RETENTION_DAYS` (1-730 or unset).
Age is measured from the call start. The worker runs the pass at most once an hour (`data_retention` job). It is idempotent, batched,
scoped by `organization_id` on every statement, and **commits per batch** (not per organization): a failure rolls back only the batch in flight,
batches already committed stay pruned, and the audit row for the failure records how many rows were really pruned before it (not 0). A batch that
matches rows but cannot change them raises a stuck-batch error and is recorded as **failed**, never as a successful pass. A failing organization is
retried next pass without stopping the others or any billing job. Raw webhook payload scrubbing follows the earlier enabled window. **Counts mean confirmed changes:** each prune statement returns the keys it really changed and only those are counted and audited; a batch that selects rows but changes none is a failure, not a success.

## Audit trail
`data_retention_runs`: organization, kind, cutoff, rows affected, ok/failed. **Counts only**, never content, numbers or names. Removed with the organization.

## Retell (the part Atla cannot guarantee)
Rechecked against Retell's current documentation (data-retention page, `update-agent`, `delete-call`):
* Retell keeps recordings, transcripts and logs **forever by default**; retention is a per-agent field `data_storage_retention_days` (documented as an integer 1-730, or null). Retell says expired data is deleted daily and cannot be recovered. The dashboard offers preset values; the API documents the 1-730 range.
* `data_storage_setting` is a separate agent field (what is stored at all); Atla does not set it. Check it in the dashboard.
* **`DELETE /v2/delete-call/{call_id}` exists** (204 on success; documented as deleting "a specific call and its associated data"). The docs do not define "associated data" or state whether the deletion is irreversible. An earlier version of this document wrongly said no such API exists. **Atla does not call it**: per-call deletion at Retell is not wired in, and has not been tested live.
* The docs do not say whether a newly set `data_storage_retention_days` applies to calls recorded before the change. Treat it as unknown until you observe it (runbook step R4).
Setting `RETELL_DATA_RETENTION_DAYS` makes Atla send that field when it creates or updates an agent. It is sent only when set: unsetting it never sends null, so it cannot
reset an agent back to "forever". **Existing agents are not changed when you change the environment value.** They get it the next time the receptionist is
edited through Atla (including the closed-hours agent); until then they keep their previous Retell retention, which is "forever" for an agent never configured. After
setting the value, edit-and-save each receptionist or set the field in the Retell dashboard, then confirm in the dashboard. **Not verified live.**
Whether recording is enabled for your account is a Retell account setting Atla does not read: check it.

## Decisions that are yours (and your lawyer's)
1. How long to keep transcripts/summaries, and caller numbers (the code is ready; the numbers are not mine to choose).
2. Whether to record audio at all, and the consent wording per state (two-party-consent states) and the AI disclosure text.
3. What your privacy policy promises customers about retention and deletion, and the processor terms with Retell and Paddle.
4. Whether leads need their own retention window.

## Verify after you set the values
Run a pass against a copy of production data, read `data_retention_runs`, and confirm the counts match what you expected before enabling in production.
