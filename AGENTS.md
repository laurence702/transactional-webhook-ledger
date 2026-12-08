# Agent rules: payment-webhook-processor

## What this repo is
An idempotent payment webhook processor: HMAC-verified receiver (FastAPI), Postgres inbox and
outbox, SQS relay, and a worker that applies each event to a ledger once. Synthetic
events only; no real payment provider is integrated.

## Invariants (every change must keep these true, and a test must prove it)
1. One `(provider, event_id)` produces at most one inbox row and at most one ledger row.
   One payment intent is credited at most once, and a charge's booked refunds never exceed its
   highest reported running total.
2. Same `event_id` with a different payload hash is quarantined and answered 409.
3. Money is integer minor units, never float.
4. The provider is acknowledged only after the inbox and outbox rows commit together.
5. A refused signed delivery (400 malformed, 409 conflict) is recorded in quarantine before the
   answer. An accepted event is applied, quarantined, or re-sent by the relay and counted in
   `webhook_inbox_stuck` when retries run out. Unsupported event types (200), bad signatures
   (401) and oversized bodies (413) are not stored.
6. After any run, the reconciliation oracle (`load/reconcile.py`) passes.

## Definition of done
`make verify` exits 0 and writes `verify-report/summary.md`. A change to `src/` ships with a test.

## Rules
- Raw SQL, no ORM. Unique constraints, not application-level checks, carry idempotency.
- Pin every version; no `latest` image tags.
- Every public number comes from a recorded run in `docs/benchmarks.md` (run id, events, CPUs,
  memory). Use the unit the code uses (`--events`). Name the component that was measured.
- No secrets, hosts or account ids in tracked files; use `.env.example` placeholders.
- Work on `agent/<topic>` branches; commit by layer.
