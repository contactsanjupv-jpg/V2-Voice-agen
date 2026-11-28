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

## 2. Test data: three independent calls, three throwaway agents
Each question below gets its own call (and, where noted, its own agent), so one test can never change the evidence of another. This is the whole call budget (3 calls, 60 s each).
| Call | Agent | Question it answers | Touched by |
|---|---|---|---|
| **A** | AG1: retention left unset (Retell keeps forever) | Does Atla's automatic retention pass remove what it promises from Atla's own database? | Atla pass only (section 4). Retell must NOT be set to expire it, or Retell and Atla results mix |
| **B** | AG2: starts as "forever", then set to 1 day | Does a retention change at Retell apply to calls recorded **before** the change (retroactivity)? | Retell's own daily purge only. Never deleted by hand, never used for Atla's pass |
| **C** | AG3 (or AG1): any | Does explicit `delete-call` remove the call's data at Retell, and what exactly? | `delete-call` only, on this one call. Never used for A or B |
Never reuse a call id between rows. Write each call id in the table before you start.

## 3. Retell retention and deletion (R1-R6)
| # | Action | Cost | Expected | Record |
|---|---|---|---|---|
| R1 | Dashboard: note `data_storage_setting` for AG1-AG3 | 0 | what is stored at all | ____ |
| R2 | Create a **new** agent through Atla with `RETELL_DATA_RETENTION_DAYS=1`; `GET /get-agent/{id}` | ~0 | `data_storage_retention_days: 1` | ____ |
| R3 | Edit-and-save a receptionist created **before** you set the env value; compare the dashboard before and after | 0 | before: forever/unset; after: 1 day. Proves the existing-agent gap and its manual fix | ____ |
| R4a | **$** Place call B on AG2 (retention still "forever"), <=60 s. Note time and that it exists in the dashboard | ~0.3 | call B visible | ____ |
| R4b | Immediately after call B, set AG2 retention to 1 day (dashboard or API) | 0 | field reads 1 | ____ |
| R4c | Wait at least 48 hours, then look for call B (dashboard / `get-call`). Retell's purge is daily, so check again after 72 h before concluding | 0 | **unknown from the docs.** Gone = applies retroactively. Still present after 72 h = does not. Record which. This step alone decides what you may promise | ____ |
| R5 | **$** Place call C, <=60 s. `DELETE /v2/delete-call/{C}` with your own key from your machine | ~0.3 | HTTP 204; then `get-call` shows 404 or no transcript/recording. Record exactly what disappeared | ____ |
| R6 | Try the recording URL of call C | 0 | not downloadable. If it still loads, per-call delete does not remove recordings: fix `docs/DATA_RETENTION.md` | ____ |
Call C's rows in Atla's database are unaffected by `delete-call` (Atla is not told). That is expected; they are removed only by the Atla pass or by account deletion.

## 4. Atla retention pass on staging (A1-A7), using call A and synthetic rows only
1. Place call A (**$**, <=60 s) on AG1. Wait until its `call_ended` and `call_analyzed` events show `processed` in `webhook_events`. Never use call B or C here.
2. Confirm the host name in your connection string is **staging**, then backdate only call A's rows:
   `UPDATE calls SET started_at = now() - interval '3 days' WHERE retell_call_id = '<A>';`
   `UPDATE webhook_events SET created_at = now() - interval '3 days' WHERE external_event_id LIKE '<A>:%';`
3. Run one retention pass (worker cycle or `retention.prune` from a staging shell) with `TRANSCRIPT_RETENTION_DAYS=1`, `CALLER_DATA_RETENTION_DAYS=1`.
   Expected: `summary`, `recording_storage_key`, `caller_number` NULL; the `call_transcripts` row gone; both event payloads equal `{"event": ..., "call": {"call_id": ...}, "scrubbed": true}`;
   `data_retention_runs` rows `ok` whose counts equal the rows you can count as changed (not "selected").
4. Run it again: counts 0, nothing new. (Idempotent.)
5. **Failed/dead payloads (synthetic, no provider call):** insert on staging one `failed` and one `dead` Retell `webhook_events` row for call A's id with a fake payload containing a fake phone number, one dated 3 days ago and one dated now.
   Run the pass. Expected: the 3-day-old rows are scrubbed (`scrubbed: true`); the new rows keep their payload (they are still retryable). Then run the operator requeue for the scrubbed dead row: expected 0 requeued; requeue of the new dead row: 1. The monitoring page must not list the scrubbed dead row as an alert.
6. **Caller-window bypass:** set `TRANSCRIPT_RETENTION_DAYS=0` (transcripts kept) and `CALLER_DATA_RETENTION_DAYS=1`; insert a synthetic processed event 3 days old with a fake caller number in its payload. After a pass the payload must be scrubbed (the raw payload holds the caller number, so the caller window applies). Restore your settings.
7. Delete the synthetic rows you inserted (staging only).

## 5. Backups (B1-B2)
B1. Take a staging backup **before** step A3 and keep it. B2. Restore it into a scratch database: the pruned content is present in it. This is expected and proves the documented limit:
backups hold pruned data until they expire. Set your backup expiry accordingly. Then drop the scratch database.

## 6. Retell number/call path (follows `docs/RETELL_VERIFICATION.md`)
Follow its sequence in order. Its steps 3, 5 and 7 cost money. Any call there counts against the 3-call cap above (it may serve as call A, B or C only if it satisfies section 2; otherwise stop at your cap).
Expected at each step is in that file; additionally confirm that after the purchase the agent shows the retention from step R2.

## 7. Paddle sandbox (follows `docs/PADDLE_SANDBOX_TEST.md`)
Sandbox only; no real money moves. Run its checkout, webhook-signature, renewal and cancel/refund sequence and record the sandbox transaction ids.

## 8. Cleanup (always, even if you aborted)
1. Release the test phone number in Retell the same day; confirm it is gone from `list-phone-numbers` and stops accruing.
2. Delete the test agents and LLMs in the Retell dashboard (AG1-AG3); delete any test calls still present, including call B if the purge has not removed it.
3. Revoke/rotate the throwaway Retell API key and the sandbox keys if they were exposed anywhere.
4. Turn the staging retention overrides back off or leave staging as-is; they must not be copied to production without your decision.
5. Drop the scratch restore database and delete local backup copies containing test call data.
6. Check the Retell balance and Paddle sandbox: write down what was actually spent.

## 9. What passing proves, and what it does not
Passing R2-R6 and A1-A7 shows the retention settings, per-call delete, and the Atla pass behave as recorded **for that workspace on that day**. It does not prove
retroactivity unless R4c observed it, does not cover backups at your host, and does not replace a legal review of your retention promise.
