# transactional-webhook-ledger

[![tests](https://github.com/laurence702/transactional-webhook-ledger/actions/workflows/tests.yml/badge.svg)](https://github.com/laurence702/transactional-webhook-ledger/actions/workflows/tests.yml)
[![quality](https://github.com/laurence702/transactional-webhook-ledger/actions/workflows/quality.yml/badge.svg)](https://github.com/laurence702/transactional-webhook-ledger/actions/workflows/quality.yml)
![Python](https://img.shields.io/badge/Python-3.12+-3776AB?logo=python&logoColor=white)
![FastAPI](https://img.shields.io/badge/FastAPI-0.165.0-009688?logo=fastapi&logoColor=white)
![PostgreSQL](https://img.shields.io/badge/PostgreSQL-16.6-4169E1?logo=postgresql&logoColor=white)
![Terraform](https://img.shields.io/badge/Terraform-AWS%206.74.0-844FBA?logo=terraform&logoColor=white)
[![license: MIT](https://img.shields.io/badge/license-MIT-green.svg)](LICENSE)

An idempotent payment webhook processor: HMAC-verified FastAPI receiver, Postgres inbox and
outbox, SQS relay with a dead-letter queue, and a worker that books each effect to a ledger once.
Delivery from the provider is at-least-once. The ledger gets one effect per event id, one credit per
payment intent, and refunds that add up to the charge's running refunded total.

It is not a payments product. It uses synthetic events, integrates no real provider, and is not
deployed to AWS (the Terraform is applied to LocalStack only, and refuses any other endpoint).

## The question it answers

> When a payment provider delivers the same webhook many times, concurrently, over a bad
> network, does money move once, and what does that cost at scale?

The local runs cover duplicate storms, a ramp to 1,200 RPS on one uvicorn worker, and recovery
after `SIGKILL` of the worker and relay, all on one 8-CPU / 16 GB host. They do not measure real AWS
SQS or multi-host throughput.

## Architecture

![Architecture of the transactional webhook ledger: receiver, Postgres inbox and outbox, relay, SQS with a dead-letter queue, worker and ledger](docs/assets/architecture.png)

```mermaid
flowchart LR
    P["Provider (synthetic)"] -->|"signed webhook"| R["Receiver (FastAPI)"]
    R -->|"200 only after commit"| P

    subgraph PG["Postgres"]
        I[("webhook_inbox")]
        O[("outbox")]
        L[("ledger_entries")]
        X[("quarantine")]
    end

    R -->|"one transaction"| I
    R -->|"same transaction"| O
    R -->|"400 malformed, 409 changed payload"| X

    RL["Relay"] -->|"claim unpublished, re-queue unapplied"| O
    RL -->|"send ids only"| Q["SQS queue"]
    Q -->|"after 5 receives"| D["Dead-letter queue"]
    Q -->|"long poll"| W["Worker"]

    W -->|"read payload, mark applied"| I
    W -->|"book once"| L
    W -->|"poison or contradiction"| X
```

Raw SQL over `psycopg` 3 (`psycopg_pool`) keeps locking and conflict behaviour explicit, with
Postgres and LocalStack each budgeted at 1 GB RAM and `max_connections=100`. See
[docs/adr/0001-stack.md](docs/adr/0001-stack.md) and
[docs/adr/0002-inbox-partitioning.md](docs/adr/0002-inbox-partitioning.md) for the sizing and
schema decisions.

## Benchmarks

Recorded runs on 8 CPUs / 16 GB RAM at commit `a94d3e6`, load tool on the same host (full table in
[docs/benchmarks.md](docs/benchmarks.md)):

| Run id | Scenario | Events | Result | Oracle |
|---|---|---|---|---|
| `s11-pgbench-on-conflict` | `pgbench` `ON CONFLICT` (50 clients, 10 s; keyspaces 1 / 1k / 10M) | N/A | 10,174 / 9,593 / 6,555 TPS; 0 failures | N/A |
| `s11-pgbench-select-insert` | `pgbench` `SELECT` then `INSERT` (same setup) | N/A | `unique_violation` aborted clients at 1 and 1k keys | Failed under contention |
| `s11-dup-10k` | `duplicates.js` 250 RPS over 100 keys (6,251 reqs) | `--events 100 --unique 100` | 0% errors, 0 dropped, p95 8.89 ms | PASS (`ledger=100`, drain `0.021 s`) |
| `s11-sat-ramp` | `ramp.js` ramping to 1,200 RPS (24,497 reqs, 1 uvicorn worker) | `--events 24497 --unique 24497` | 0% errors, 0 dropped, p95 21.10 ms | PASS (`ledger=24497`, drain `39.505 s`) |
| `s11-chaos-kill-worker-relay` | 100 RPS + `SIGKILL` of worker and relay mid-run (1,500 reqs) | `--events 1000 --unique 500 --malformed-pct 10 --conflict-pct 5` | All answered as expected; both restarted | PASS (`ledger=500`, `quarantine=150`, drain `21.335 s`) |
| `verify-load` `20261205T070225Z-a94d3e6` | 800 RPS for 130 s (103,937 reqs) | `--events 100000 --unique 1000` | 0 failed requests, p95 2.62 ms, 63 dropped | PASS (`ledger=1000`, drain `0.007 s`) |
| Automated tests | `make verify` `20261205T070225Z-a94d3e6` (`make test` + `make tf-check`) | 223 total | 221 passed (124 unit, 97 integration), 2 Terraform passed | PASS |

p95 is the time to acknowledge a delivery. "Dropped" counts requests k6 never sent. Drain is how
long the ledger took to catch up after the load stopped.

## Data flow

1. **Verify & bound**: `POST /webhooks/stripe` caps body size (`413`), verifies `Stripe-Signature`
   (`t=`, `v1=` HMAC-SHA256, `401`), and parses strict event schemas (`200` ignored for unsupported
   types, `400` + quarantine for malformed).
2. **Claim atomically**: `store.claim_event` runs `INSERT ... ON CONFLICT DO NOTHING` into
   `webhook_inbox` and inserts a row into `outbox` in the same transaction before returning `200`
   (or quarantines and returns `409` on payload-hash mismatch).
3. **Relay**: `relay.py` claims unpublished `outbox` rows with `FOR UPDATE SKIP LOCKED`, publishes
   thin messages (`{"inbox_id", "provider", "event_id"}`) to SQS in batches, and marks only
   accepted entries published.
4. **Apply once**: `worker.py` locks the inbox row `FOR UPDATE`, takes an advisory lock on the
   payment intent or charge, writes at most one signed integer minor-unit row to `ledger_entries`,
   marks the inbox row `processed`, and deletes the SQS message only after commit. A second event for
   a booked payment writes nothing; a refund writes the difference between the charge's running total
   and what is booked. Poison messages and events that contradict the ledger are quarantined and
   deleted; transient failures back off with full jitter until SQS moves them to the DLQ after
   `MAX_RECEIVE_COUNT` (5) receives.
5. **Recover**: an event sent more than `RELAY_REQUEUE_AFTER_SECONDS` (900) ago and still unapplied is
   sent again by the relay, up to `RELAY_MAX_PUBLISHES` (5) sends. After that it is counted in
   `webhook_inbox_stuck` for a person to look at.

## Run locally

Needs Docker and [uv](https://docs.astral.sh/uv/) (plus `k6` and `terraform` for `make verify`).

```bash
make bootstrap   # creates .env with generated signing secret and database password
make up          # Postgres 16.6 and LocalStack 3.8.1 (SQS)
make test        # unit and integration tests
make verify      # full end-to-end done-check -> verify-report/runs/<run-id>/
```

To run the receiver manually and send a signed synthetic event (run twice to see `duplicate`):

```bash
set -a; . ./.env; set +a
uv run uvicorn --factory webhook_processor.receiver:create_app --app-dir src --port 8000
uv run python scripts/send_webhook.py evt_1 1250
```

Metrics are served on separate loopback ports (receiver 9100, relay 9101, worker 9102), not on
the public webhook port. `make prune DAYS=90` deletes applied events and quarantine rows older than
that (minimum 30 days); the ledger is never pruned.

## Test commands

```bash
make lint        # ruff check and format check
make test-fast   # 124 unit tests (no Docker, no network)
make test        # unit + integration tests (needs make up)
make tf-check    # Terraform fmt, validate, apply/compare/destroy on LocalStack
make hygiene     # publish-safety scan over tracked files and git history
make verify      # end-to-end done-check, one record per run in verify-report/runs/
```

## Correctness guarantees

1. One `(provider, event_id)` produces at most one `webhook_inbox` row and at most one
   `ledger_entries` row (enforced by `UNIQUE` constraints, tested under 100-way contention).
2. One payment intent is credited at most once, even when two events with different ids report it,
   and the refunds booked for a charge never exceed its highest reported running total (partial
   unique indexes plus a per-object lock).
3. Same `event_id` with a different payload hash is quarantined and answered `409`.
4. Money is stored as integer minor units (`BIGINT`, non-zero, capped at `10^10`), never float.
5. The provider is acknowledged (`200`) only after `webhook_inbox` and `outbox` commit together.
6. Malformed, conflicting and poison events are recorded in quarantine; events that fail repeatedly
   reach the DLQ, are sent again, and are counted as stuck if they still cannot be applied.
7. After every load or chaos run, `load/reconcile.py` verifies ledger counts, currency sums,
   quarantine counts, and empty queues.

## Known limitations

- The T3 1-hour soak (`500 RPS x 1 h`) and 1M-event burst have not been run.
- Terraform has only been applied to LocalStack; real AWS SQS, IAM, KMS, and CloudWatch alarms
  are not provisioned.
- `ensure_queues` only creates queues; if queue attributes change, existing queues must be
  recreated (`make down && make up`, which also resets the local database).
- The ledger is a list of signed effects, not double-entry bookkeeping: no balances, and a refund
  is not linked to the payment it refunds.
- A redelivery whose bytes differ at all (even key order) is treated as a changed payload (`409`).
  No real provider's retries were checked.
- Load figures measure how fast the receiver acknowledges. Time from delivery to ledger row was not
  measured; the worker handles one message at a time.
- `pgbench` throughput on a single key is almost all no-op conflicts. The 10M-keyspace figure is the
  closer one to new inserts.
- The reconciliation oracle compares the database with a generated dataset. It is a test tool, not
  reconciliation against a provider.
- Failure testing covers process kills on one host. Database and SQS outages were not injected.
- A queue backlog older than the re-queue delay is sent twice; the ledger absorbs it. Copies left in
  the DLQ are safe to redrive.
- The relay holds its row locks while it calls SQS (bounded by connect and read timeouts).
- `make prune` is manual; nothing schedules it.
- Metrics endpoints have no authentication; keep them on loopback or a private network.
- Metrics live in each process. Running multiple uvicorn workers gives each worker its own
  counters; multi-process aggregation is not set up (ADR 0001 decision 2 proposes 1 worker default).
- The DLQ depth gauge is SQS's approximate count, refreshed every `WORKER_DLQ_CHECK_SECONDS`.
- `pyproject.toml` uses version ranges; `uv.lock` pins the exact resolved versions.
- Real Lambda concurrency limits cannot be measured on LocalStack; any such note is analysis, not
  measurement.

## Repository layout

```text
src/webhook_processor/   receiver, store, relay, worker, metrics, logs, config, schemas
migrations/              Postgres DDL (inbox, outbox, ledger_entries, quarantine)
infra/terraform/         SQS queue, DLQ (14d retention), and redrive policy
load/                    deterministic event generator, reconciliation oracle, pgbench, k6
tests/                   unit, integration, and Terraform parity tests
docs/                    architecture decision records (adr/) and benchmarks.md
scripts/                 preflight, hygiene, send_webhook, verify
```

## License

MIT. See [LICENSE](LICENSE).
