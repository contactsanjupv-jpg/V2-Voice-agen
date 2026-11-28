# Live-provider verification runbook (owner-operated)

Status: **NOT RUN.** Nothing here was executed by Claude. Every result in the repository so far comes from fakes or a scratch database, never a real provider.
You run this, on a staging copy, and write the observed values next to each step. Do not run any step marked **$** without deciding the cost cap first.
Never paste API keys into chat, tickets or git. Use a throwaway Retell workspace/org and the Paddle **sandbox** only.

## 0. Cost controls (set before you start)
| Control | Value to set |
|---|---|
| Total budget for this runbook | write a number (suggested: under US$10) and stop when reached |
| Retell prepaid balance | top up only that amount; turn **auto-recharge off** |
| Calls | at most 3 test calls, each hung up within 60 s (about 18 c/min basis, so roughly 1 US$ total) |
| Phone numbers | at most **1** (about $2/month + any setup fee); release it the same day |
| Paddle | **sandbox only** (`PADDLE_ENVIRONMENT=sandbox`, sandbox API key and webhook secret); never a live key |
| Staging | separate database, separate Retell API key, `ENV=staging`; no real customer data; no production deploy |
Abort immediately if a step charges more than expected, a real customer's data appears, or any value points at production.

## 1. Preconditions (no cost)
1. Staging DB is a restored copy with test data only; `alembic heads` shows exactly one head (`d4f6b8c03e25` at time of writing).
2. `RETELL_API_KEY` (throwaway workspace), `RETELL_WEBHOOK_SECRET`, `PADDLE_*` sandbox values set in the staging environment only.
3. `TRANSCRIPT_RETENTION_DAYS=1`, `CALLER_DATA_RETENTION_DAYS=1`, `RETELL_DATA_RETENTION_DAYS=1` on **staging only**.
4. Write down the Retell workspace's current plan, balance and whether auto-recharge is off.

## 2. Retell retention (R1-R6)
| # | Action | Cost | Expected | Record |
|---|---|---|---|---|
| R1 | In the dashboard, confirm `data_storage_setting` for the test agent | 0 | note the value (what is stored at all) | ____ |
| R2 | Create a **new** agent through Atla (activate receptionist) | ~0 | dashboard shows data retention = 1 day; `GET /get-agent/{id}` returns `data_storage_retention_days: 1` | ____ |
| R3 | Edit-and-save a receptionist that existed **before** you set the env value | 0 | after the save the dashboard shows 1 day. Before the save, note what it showed (expected: forever/unset). This proves the existing-agent gap and its manual fix | ____ |
| R4 | **$** Place one test call (<=60 s) on an agent whose retention you then change from "forever" to 1 day in the dashboard | ~0.3 | Observe after Retell's daily purge whether the *older* call is deleted. Unknown from the docs, so record the real outcome. Do not assume retroactivity | ____ |
| R5 | **$** Per-call delete: `DELETE /v2/delete-call/{call_id}` on the test call (use curl with your own key, from your machine) | 0 | HTTP 204; then `GET /v2/get-call/{call_id}` returns 404 or no transcript/recording. Record exactly what "associated data" removed (transcript, recording, logs) | ____ |
| R6 | Confirm the recording URL from the deleted call no longer loads | 0 | not downloadable. If still downloadable, per-call delete does not remove recordings; update `docs/DATA_RETENTION.md` | ____ |

## 3. Atla retention pass on staging (A1-A5)
1. After a test call arrives (webhooks `call_ended`, `call_analyzed` marked `processed` in `webhook_events`), backdate **staging** rows only:
   `UPDATE calls SET started_at = now() - interval '3 days' WHERE retell_call_id = '<your test call id>';`
   `UPDATE webhook_events SET created_at = now() - interval '3 days' WHERE external_event_id LIKE '<your test call id>:%';`
   (Run only on staging; confirm the host name in the connection string first.)
2. Run the worker pass: `python -m app.workers.run_worker` for one cycle, or call `retention.prune` from a shell on staging.
3. Expected: `calls.summary`, `calls.recording_storage_key`, `calls.caller_number` NULL; the `call_transcripts` row gone; both `webhook_events.payload` values equal
   `{"event": ..., "call": {"call_id": ...}, "scrubbed": true}`; `data_retention_runs` rows with outcome `ok` and counts only.
4. Re-run: counts 0, no new rows with content (idempotent).
5. Confirm a `failed`/`dead` event on staging was **not** scrubbed.
Record the SQL output (counts, not content).

## 4. Backups (B1-B2)
B1. Take a staging backup **before** step 3 and keep it. B2. Restore it into a scratch database: the pruned content is present in it. This is expected and proves the documented limit:
backups hold pruned data until they expire. Set your backup expiry accordingly. Then drop the scratch database.

## 5. Retell number/call path (follows `docs/RETELL_VERIFICATION.md`)
Follow its sequence in order. Steps 5 and 7 there cost money: do them once, in the staging workspace, within the caps above.
Expected at each step is in that file; additionally confirm that after the purchase the agent shows the retention from step R2.

## 6. Paddle sandbox (follows `docs/PADDLE_SANDBOX_TEST.md`)
Sandbox only; no real money moves. Run its checkout, webhook-signature, renewal and cancel/refund sequence and record the sandbox transaction ids.

## 7. Cleanup (always, even if you aborted)
1. Release the test phone number in Retell the same day; confirm it is gone from `list-phone-numbers` and stops accruing.
2. Delete the test agents and LLMs in the Retell dashboard; delete any test calls (`delete-call`) that remain.
3. Revoke/rotate the throwaway Retell API key and the sandbox keys if they were exposed anywhere.
4. Turn the staging retention overrides back off or leave staging as-is; they must not be copied to production without your decision.
5. Drop the scratch restore database and delete local backup copies containing test call data.
6. Check the Retell balance and Paddle sandbox: write down what was actually spent.

## 8. What passing proves, and what it does not
Passing R2-R6 and A1-A5 shows the retention settings, per-call delete, and the Atla pass behave as recorded **for that workspace on that day**. It does not prove
retroactivity unless R4 observed it, does not cover backups at your host, and does not replace a legal review of your retention promise.
