# Learn ChaosPay

A guide to understanding this code well enough to change it and explain it.

1. [Concepts you need first](#1-concepts-you-need-first)
2. [The order to read the files](#2-the-order-to-read-the-files)
3. [One request, line by line](#3-one-request-line-by-line)
4. [Ten small changes to try](#4-ten-small-changes-to-try)
5. [Thirty interview questions](#5-thirty-interview-questions)

Links such as [`async def capture`](../src/chaospay/payments.py#L142) open the exact line. A test
([`test_docs.py`](../tests/unit/test_docs.py)) fails if a link stops matching the code.

Before you start, run `./scripts/demo.sh` and look at the buggy shop's report. The rest makes more
sense once you have seen a double charge.

## 1. Concepts you need first

### Integer money

Amounts are whole numbers of the smallest unit, so 11.25 EUR is `1125`. Floats cannot hold most
decimal fractions exactly (`0.1 + 0.2` is not `0.3`), and the errors add up.
See [`type Amount`](../src/chaospay/api/schemas.py#L47).

### Database transactions

Statements between `BEGIN` and `COMMIT` all take effect or none do. If the process dies halfway,
Postgres discards the lot. Nearly everything here relies on putting related writes in one transaction.

A **savepoint** is a mark inside a transaction. You can undo back to it and carry on.

### Isolation and row locks

Postgres runs at `READ COMMITTED` by default: each statement sees what was committed when that
statement began. So two requests can both read "authorised" and both decide to capture.
`SELECT ... FOR UPDATE` prevents this. The second request waits at that line until the first commits,
then reads the new status. See [`FOR UPDATE`](../src/chaospay/payments.py#L206).

### Idempotency

An operation is idempotent if doing it twice has the same effect as doing it once. A client that gets
no answer cannot tell "it failed" from "it worked and the reply was lost", so it has to retry. An
**idempotency key** is a name the client gives to one intention. The server does the work once per key
and afterwards returns the saved answer.

### State machine

A list of states and the moves allowed between them. A payment can go from `authorised` to `captured`
but never back. See [`_ALLOWED_FROM: dict`](../src/chaospay/state_machine.py#L30).

- **Authorise:** the bank reserves the money.
- **Capture:** the money is actually taken.
- **Refund:** some or all of it goes back.

### Double-entry bookkeeping

Every movement of money is written at least twice: once as a debit and once as a credit, with equal
totals. If they ever differ, something is wrong, and you know at once. Entries are never edited. A
mistake is corrected by adding new entries, so the history stays true.
See [`POSTING_RULES: dict`](../src/chaospay/ledger.py#L30).

### Webhooks and at-least-once delivery

A webhook is an HTTP request the gateway sends to the shop when something happens. If the shop does the
work but its `200` gets lost, the gateway must send again. So a webhook can arrive twice, and the shop
has to cope. Exactly-once delivery over a network is not possible. At-least-once delivery combined with
an idempotent receiver gives the same result.

### Transactional outbox

You want to update a payment *and* tell the shop. If you send first, the update may fail. If you update
first, you may crash before sending. The outbox avoids the choice: write the event to a table in the
same transaction as the update, and let a separate worker send it.
See [`async def emit`](../src/chaospay/outbox.py#L49).

### Leases and fencing tokens

A worker marks a delivery as its own *for a limited time*. That is a lease. If the worker dies, the lease
runs out and another worker takes over. If the first was only slow and comes back, its old token no
longer matches, so its late result is ignored. That is fencing.

### Backoff and jitter

After a failure, wait longer each time (1 s, 2 s, 4 s...) so a struggling receiver can recover. Jitter
adds some randomness, so a thousand failed deliveries do not all retry at the same instant.
See [`def backoff_s`](../src/chaospay/worker.py#L52).

### HMAC signatures

An HMAC is a hash that can only be computed by someone who knows a secret. The gateway signs the
timestamp and body. The shop recomputes the signature and compares. This proves who sent the message
and that nobody changed it. The timestamp stops someone from recording a request and sending it again later.
See [`def verify`](../src/chaospay/signing.py#L27).

### SSRF

Server-side request forgery means tricking a server into making a request for you, often to something
only it can reach, such as a cloud metadata service. Any feature where a user supplies a URL is at risk.
See [`def check_url`](../src/chaospay/egress.py#L43).

### Percentiles

A p99 of 40 ms means 99% of requests took 40 ms or less. An average hides the slow ones, and the slow
ones are where payments time out. See [`def percentile`](../src/chaospay/loadtest.py#L80).

## 2. The order to read the files

Follow the order, because each step uses the one before. Run the tests named beside a step while you read it.

| Step | Read | Look for | Test |
|---:|---|---|---|
| 1 | [`shops/buggy.py`](../shops/buggy.py) and [`shops/correct.py`](../shops/correct.py) | Each `BUG` and its `FIX`. This is *why* the project exists. | [`test_correct_shop.py`](../tests/unit/test_correct_shop.py) |
| 2 | [`state_machine.py`](../src/chaospay/state_machine.py) | Pure rules, with no database | [`test_state_machine.py`](../tests/unit/test_state_machine.py) |
| 3 | [`0001_payments.sql`](../src/chaospay/migrations/0001_payments.sql), [`0002_ledger.sql`](../src/chaospay/migrations/0002_ledger.sql) | The same rules again, enforced by Postgres | [`test_database_rules.py`](../tests/integration/test_database_rules.py) |
| 4 | [`ledger.py`](../src/chaospay/ledger.py), [`payments.py`](../src/chaospay/payments.py) | Lock, check, post, update, emit | [`test_payments.py`](../tests/integration/test_payments.py) |
| 5 | [`idempotency.py`](../src/chaospay/idempotency.py) | The insert that blocks, and the savepoint | [`test_api.py`](../tests/integration/test_api.py) |
| 6 | [`api/payments.py`](../src/chaospay/api/payments.py), [`api/deps.py`](../src/chaospay/api/deps.py), [`api/app.py`](../src/chaospay/api/app.py) | Every command goes through one function | [`test_api.py`](../tests/integration/test_api.py) |
| 7 | [`outbox.py`](../src/chaospay/outbox.py), [`worker.py`](../src/chaospay/worker.py) | Dispatch, claim, send, record. The `claim` query is the hardest code here. | [`test_webhooks.py`](../tests/integration/test_webhooks.py) |
| 8 | [`signing.py`](../src/chaospay/signing.py), [`egress.py`](../src/chaospay/egress.py) | What is checked, and in what order | [`test_signing.py`](../tests/unit/test_signing.py), [`test_egress.py`](../tests/unit/test_egress.py) |
| 9 | [`chaos.py`](../src/chaospay/chaos.py) | Why a hash is used and not `random` | [`test_chaos.py`](../tests/unit/test_chaos.py) |
| 10 | [`reconcile.py`](../src/chaospay/reconcile.py), [`runner/suite.py`](../src/chaospay/runner/suite.py) | How a shop is judged | [`test_reconcile.py`](../tests/unit/test_reconcile.py), [`test_runner.py`](../tests/e2e/test_runner.py) |
| 11 | [`db.py`](../src/chaospay/db.py), [`config.py`](../src/chaospay/config.py), [`compose.yaml`](../compose.yaml) | How it is set up and run | |
| 12 | [`web/routes.py`](../src/chaospay/web/routes.py), [`loadtest.py`](../src/chaospay/loadtest.py) | The dashboard and the measurements | [`test_dashboard.py`](../tests/integration/test_dashboard.py) |

Then read [DESIGN.md](DESIGN.md). It will read as a summary of things you have already seen.

## 3. One request, line by line

The correct shop captures `order-001`, worth 11.25 EUR. The payment is already `authorised` at version 2.
Chaos is off. On the wire:

```http
POST /v1/payments/d7065432-0d08-4373-83a5-3406c186d0e5/capture HTTP/1.1
Authorization: Bearer cp_test_...
Idempotency-Key: order-001:capture

{}
```

### In the shop

1. [`f"{path}/capture", f"{key}:capture"`](../shops/correct.py#L60): the key is built from the order, so every
   retry of this capture sends the same key.
2. [`for attempt in range(MAX_TRIES)`](../shops/correct.py#L81): a timeout or a 5xx is retried. A 4xx is not, because
   asking again will not change the answer.

### Into the API

3. [`class RequestContextMiddleware`](../src/chaospay/api/middleware.py#L19) runs early
   ([`app.add_middleware(RequestContextMiddleware)`](../src/chaospay/api/app.py#L98)). It picks a request id, which
   every log line written during this request will carry, and turns any unexpected error into a plain 500. Only the
   security headers wrap around it, because the middleware added last runs first.
4. [`class BodyLimitMiddleware`](../src/chaospay/api/middleware.py#L65) reads the body and stops at 3 MB, before
   anything tries to parse it.
5. FastAPI matches [`async def capture_payment`](../src/chaospay/api/payments.py#L140). Its parameter types make FastAPI
   do three things first:
   - `payment_id: UUID` rejects anything that is not a UUID.
   - `CurrentMerchant` calls [`async def current_merchant`](../src/chaospay/api/deps.py#L31), which hashes the API key and
     looks up the hash ([`WHERE api_key_hash = $1`](../src/chaospay/merchants.py#L67)). The key itself is never stored.
   - `IdempotencyKey` calls [`def idempotency_key`](../src/chaospay/api/deps.py#L47), which insists on a sensible header.
6. [`return (await payments.capture(conn, merchant.id, payment_id)).to_json()`](../src/chaospay/api/payments.py#L148) is wrapped in
   a function named `operation`. It is only *defined* here. Something else decides whether to run it.
7. [`async def _run_command`](../src/chaospay/api/payments.py#L22) asks for a fault first.
   [`if not merchant.chaos.affects_api`](../src/chaospay/api/payments.py#L71) is true for this merchant, so there is none
   and no query is made.

### Claiming the key

8. [`def fingerprint`](../src/chaospay/idempotency.py#L24) hashes the method, path and body. JSON keys are sorted, so
   formatting differences do not matter.
9. [`async with pool.acquire() as conn, conn.transaction():`](../src/chaospay/idempotency.py#L46) borrows a connection and
   sends `BEGIN`. **Everything up to step 19 is this one transaction.**
10. [`ON CONFLICT DO NOTHING RETURNING true`](../src/chaospay/idempotency.py#L49) inserts the key. Three things can happen:
    - The key is new. The row is inserted and `claimed` is true. This is our case.
    - The key was used before. Nothing is inserted, and [`async def _replay`](../src/chaospay/idempotency.py#L75) returns the
      saved answer, or an error if the hash differs.
    - Another request with this key is running *right now*. Postgres makes this insert **wait** until that
      transaction ends. If it commits, we replay its answer. If it rolls back, the key is ours.
11. [`async with conn.transaction():  # a savepoint`](../src/chaospay/idempotency.py#L58) opens a savepoint, then the next
    line finally runs `operation`.

### Moving the money

12. [`payment = await _lock(conn, merchant_id, payment_id)`](../src/chaospay/payments.py#L143) runs
    `SELECT ... FOR UPDATE`. Other requests for this payment, with any key, now queue here. The query also
    filters by merchant, so another shop's payment looks exactly like one that does not exist.
13. [`check_action(payment.status, Action.CAPTURE)`](../src/chaospay/payments.py#L144): `authorised` allows it. If it did not,
    this would raise a `DomainError`, the savepoint would undo the work, and
    [`except DomainError as error`](../src/chaospay/idempotency.py#L61) would save the 409 as the answer for this key.
14. [`kind="capture"`](../src/chaospay/payments.py#L147) posts to the ledger: one `ledger_transactions` row and four entries.

    | Account | Debit | Credit | Meaning |
    |---|---:|---:|---|
    | `pending_capture` | 1125 | | The hold is over... |
    | `customer_hold` | | 1125 | ...on both sides |
    | `gateway_cash` | 1125 | | We now have the money... |
    | `merchant_payable` | | 1125 | ...and owe it to the shop |

    The trigger [`CREATE TRIGGER ledger_entries_same_transaction`](../src/chaospay/migrations/0002_ledger.sql#L69) checks each
    entry as it goes in. The balance check waits for the commit.
15. [`captured = await _update(conn, payment, status=Status.CAPTURED`](../src/chaospay/payments.py#L153) changes the row and moves
    it to version 3. The trigger [`CREATE FUNCTION enforce_payment_transition`](../src/chaospay/migrations/0001_payments.sql#L60)
    checks the move again, trusting nothing from Python.
16. [`await _emit(conn, captured, "payment.captured")`](../src/chaospay/payments.py#L154) writes the event to `outbox_events`.
    Nothing is sent yet.

### Committing

17. The savepoint is released, and [`UPDATE idempotency_keys SET status_code`](../src/chaospay/idempotency.py#L65) saves the exact
    response text.
18. Leaving the `async with` block sends `COMMIT`. Only now does
    [`CREATE FUNCTION check_ledger_balanced`](../src/chaospay/migrations/0002_ledger.sql#L73) run. If debits and credits differed,
    the commit would fail and nothing would have happened: no capture, no event, no saved key.
19. The transaction is over. It took eleven statements, counting `BEGIN`, the savepoint and `COMMIT`.
20. [`content=stored.body`](../src/chaospay/api/payments.py#L57) returns the saved text. A replay sends the same bytes plus an
    `Idempotent-Replayed` header.

**The dangerous moment is between steps 18 and 20.** The money has moved, but the shop does not know. If the
connection drops here, the shop must retry, and only the key prevents a second charge. The
`timeout_after_success` scenario recreates this moment at
[`if fault is Fault.TIMEOUT_AFTER_SUCCESS`](../src/chaospay/api/payments.py#L53).

### Telling the shop

This happens in another process, usually within a quarter of a second.

21. [`async def run(self, stop`](../src/chaospay/worker.py#L81) loops: recover, dispatch, claim, deliver.
22. [`async def dispatch`](../src/chaospay/outbox.py#L79) finds the event and creates a `webhook_deliveries` row. This is where
    webhook chaos would add a duplicate or a delay ([`def plan_deliveries`](../src/chaospay/outbox.py#L32)).
23. [`async def claim`](../src/chaospay/worker.py#L169) takes the delivery. `FOR UPDATE ... SKIP LOCKED` passes over rows that
    other workers hold, so workers never wait for each other. It sets a lease and **commits before sending**, so no
    transaction stays open during the HTTP call.
24. [`async def _send`](../src/chaospay/worker.py#L249) signs the body, checks the URL against the allowlist, resolves the name,
    and connects to that exact address.
25. The shop receives it in [`def handle_webhook`](../shops/correct.py#L109): check the signature, remember the event id, and
    apply the change only if the version is newer.
26. [`WHERE id = $1 AND lease_token = $2 RETURNING true`](../src/chaospay/worker.py#L322) records the result, but only if this worker
    still holds the lease.

If the worker dies between steps 24 and 26, the lease runs out,
[`async def recover_expired_leases`](../src/chaospay/worker.py#L137) puts the delivery back, and the shop hears the event
again. That is at-least-once delivery.

## 4. Ten small changes to try

They go from easy to hard. Work on a branch, and start the test database first:

```bash
git switch -c exercises
docker compose -f compose.test.yaml up --detach --wait
uv sync
```

Undo an experiment with `git restore .`, plus `git clean -i` if you added files. Editing code moves lines, so
`test_docs.py` may start failing. `uv run python scripts/update_doc_links.py` repairs the links.

**1. Remove the lock.** Delete [`FOR UPDATE`](../src/chaospay/payments.py#L206) from the query in `_lock`. Predict what breaks, then run
`uv run pytest tests/integration/test_payments.py`.
*Look for:* two tests fail. Which layer catches the double capture, now that Python cannot? Then think harder about two
refunds of 300 at the same moment. Both read "nothing refunded yet" and both write 300. The customer gets 600 back, the
payment row says 300, and **no trigger objects**. Only [`async def check`](../src/chaospay/ledger.py#L108) notices afterwards. The
lock is doing work that nothing else here does.

**2. Unbalance the books.** Delete the last line of the `"refund"` rule in [`"refund": (`](../src/chaospay/ledger.py#L41). Run the
same tests.
*Look for:* the error comes from Postgres. At which step of section 3 is it raised?

**3. Fix BUG 3.** Make [`# BUG 3: the signature`](../shops/buggy.py#L90) verify signatures, borrowing `_verify` from the correct shop. Run
`uv run pytest tests/e2e -k "buggy_shop_fails and forged"`.
*Look for:* that test now fails, because it expects the shop to be buggy. That is your proof.

**4. Fix BUG 1.** Replace the `uuid4()` keys at [`# BUG 1: every retry`](../shops/buggy.py#L49) with keys made from the order reference. Do the
same for the refund. Then run the scenario in Docker and read the report:

```bash
docker compose up --build --detach --wait
docker compose run --rm runner test --shop-url http://shop-buggy:8001 --name buggy --seed 7 --scenario timeout_after_success
```

*Look for:* the double charges are gone. An order may still fail. Which of the other bugs explains it? One question to think
about: with a refund key made only from the order reference, what happens to a second partial refund?

**5. Add a dashboard filter.** Add an "In progress" tab for the `in_flight` status in
[`webhooks.html`](../src/chaospay/web/templates/webhooks.html).
*Look for:* the route already accepts that status. Which line decides the allowed values?

**6. Invent a scenario.** Add `errors_after_commit` to [`SCENARIOS: dict`](../src/chaospay/chaos.py#L72) with
`server_error_after=1.0`. Run `uv run pytest tests/e2e -k errors_after_commit`.
*Look for:* the command line and the tests pick it up without other changes. Why can the correct shop still
finish when the rate is 100%?

**7. Filter payments by status.** Support `GET /v1/payments?status=captured`. Change
[`async def list_for_merchant`](../src/chaospay/payments.py#L108) and [`async def list_payments`](../src/chaospay/api/payments.py#L189). Use
the `Status` enum as the parameter type, so bad values get a 422. Write a test.

**8. Change the jitter.** Make [`def backoff_s`](../src/chaospay/worker.py#L52) use *full* jitter: anywhere from 0 to the ceiling.
Run `uv run pytest tests/unit/test_backoff.py`, read why it fails, and correct the test.
*Look for:* what is gained and lost when a retry may happen almost immediately?

**9. Add a description to payments.** Accept an optional `description` of up to 200 characters. You need a new migration
`0007_description.sql`, plus changes to the request schema, the insert, the `Payment` class and `to_json`. Guard it
against card numbers as well.
*Look for:* why must you add a new migration instead of editing `0001`?

**10. Add void.** Let a shop cancel an `authorised` payment, releasing the hold without taking money. You will touch the
state machine, both SQL rule sets (in a new migration), the posting rules, an endpoint and an event. Write the tests first.
The table of legal moves in [`test_state_machine.py`](../tests/unit/test_state_machine.py) needs a new row too.
*Look for:* the index [`CREATE UNIQUE INDEX ledger_one_auth_and_capture`](../src/chaospay/migrations/0002_ledger.sql#L21). Should a
payment be voidable twice?

## 5. Thirty interview questions

Cover the answer and say yours out loud first. The answers are short on purpose. Follow the links until you could
defend each one.

### The basics

**1. What does ChaosPay do, in one breath?**
It is a fake payment gateway that fails on purpose. It runs a shop through repeatable failures, then compares the shop's
orders with a double-entry ledger to find double charges and lost payments.

**2. Why is a timeout harder than an error?**
An error tells you what happened. After a timeout, the payment may or may not have gone through. Giving up can lose a
payment, and blindly retrying can charge twice. The only safe move is to retry with the same idempotency key.

**3. Why integers for money?**
Floats cannot represent most decimal amounts exactly. Integers in minor units are exact, compare exactly, and fit in a
`bigint`. The API also rejects `10.0`, not only `10.5`.

**4. Why does the shop need both webhooks and polling?**
Webhooks are fast but can be lost. Polling is slow but reliable. The correct shop reacts to webhooks and asks the gateway
about any order that stays unpaid too long.

### Idempotency and concurrency

**5. Walk me through 100 concurrent requests with the same key.**
All of them try to insert the same primary key. One succeeds. The others wait inside Postgres until it commits, then find
the row and return its saved response. The connection pool holds 20, so most are queued there first. The result is one
payment and 100 identical answers.

**6. What if the first request crashes halfway?**
Its transaction rolls back, including the key. A waiting request then inserts the key itself and does the work. No
"in progress" marker is left behind to clean up.

**7. Why store a hash of the request?**
To catch a client that reuses a key for something different. Returning the old answer would silently ignore the new
request, so it gets a 422 instead.

**8. Which errors do you save under the key, and why?**
Business errors such as "already captured", because they are real answers and a retry should see the same one. Unexpected
errors are not saved, because the work did not happen and a retry should get a real attempt.

**9. Why `SELECT ... FOR UPDATE` and not optimistic locking?**
Contention on one payment is exactly what is being tested. With a lock, requests simply queue. Optimistic locking would
make the losers retry, and that needs a retry loop around every operation. It is the better choice when conflicts are rare.

**10. Idempotency keys already stop duplicates. Why lock as well?**
They solve different problems. The key stops the *same* request from running twice. The lock stops two *different*
requests, such as two refunds with different keys, from both reading the old balance. Exercise 1 shows what goes wrong.

**11. Could this deadlock?**
Each request takes its locks in the same order: first its key, then one payment. Two requests can wait for each other only
if each holds something the other wants, and a request never locks two payments. If a deadlock did occur, Postgres would
end one transaction, and the client could retry safely.

**12. Why is the saved response text and not `jsonb`?**
`jsonb` does not keep key order or spacing. Text makes a replay byte-for-byte identical to the first answer.

### Ledger and database

**13. Why double entry, when the payment row already has the amounts?**
It is an independent record that checks itself. A bug that sets a wrong amount on the payment no longer matches the ledger,
so it can be found. Reconciliation reads only ledger entries for that reason.

**14. How does the database enforce balance?**
With a deferred constraint trigger. The check cannot run after each row, because the first entry is always unbalanced on
its own. Deferred means it runs at commit, once all the entries are there.

**15. Can someone add entries to an old transaction?**
No, not even a balanced pair. Each ledger transaction stores the id of the database transaction that created it, and
entries are accepted only from that same one.

**16. Is the ledger tamper-proof?**
Not against the database owner, who can drop triggers. The application role has no permission to update or delete entries,
which covers bugs and a compromised API. Stronger guarantees would need something outside this database, such as
hash-chained entries published elsewhere.

**17. Why have the state rules in both Python and SQL?**
Python gives clear error messages. SQL protects the data from any code path, script or manual fix that skips Python. The
cost is keeping two copies in step, and the tests cover both.

**18. Why does the application use a different database role from the migrations?**
Least privilege. If the API is compromised, the attacker cannot drop triggers or rewrite the ledger. Only the short-lived
migration container holds the owner password.

### Webhooks and the worker

**19. Why not send the webhook inside the request?**
The request would depend on the shop's server being up and fast. There is also no safe order: if you send before
committing, you may announce something that never happened, and if you send after, you may crash first. The outbox makes the
event part of the commit.

**20. A worker is killed after the shop answers but before the result is saved. What happens?**
The lease runs out and the event is sent again. The shop sees it twice and must ignore the repeat by its event id. A test
kills the worker four times mid-delivery and checks that all 30 events still arrive.

**21. Why not hold a database transaction open while sending?**
It would tie up a connection for as long as the receiver takes. A few slow shops could use up the pool. A lease gives the
same protection without holding anything open.

**22. What does `SKIP LOCKED` do for you?**
It turns a table into a queue. Each worker takes rows that nobody else holds instead of waiting, so you can add workers.

**23. When would you replace this with Kafka or RabbitMQ?**
When polling Postgres becomes the bottleneck, or when several systems need the same events. You would still need the outbox
to get events into the broker safely.

**24. How do you keep events in order, and what does it cost?**
A delivery waits until every earlier event for the same payment has been tried once. The query is more complex and a
payment's events go out one at a time. Failed retries do not block later events, so receivers must still handle disorder.
The version number in each payload lets them.

### Security

**25. How do you prevent SSRF?**
With an allowlist of hosts, checked at registration and before every send. The name is resolved once and the connection goes to
that address, which defeats DNS rebinding. Redirects are off, link-local and known cloud metadata addresses are always
refused, and the time and response size are limited. Connections are not reused, because the HTTP client pools them by
address: a certificate checked for one host would otherwise vouch for another host on the same address.

**26. Why is the timestamp part of the signature?**
Without it, anyone who captures one valid webhook can send it again forever. The receiver rejects old timestamps, and
because the timestamp is signed, it cannot be changed.

**27. Why use `hmac.compare_digest` and not `==`?**
`==` stops at the first different character, so its timing can reveal how much of a guess was right. `compare_digest` takes
the same time wherever the difference is.

### Chaos, testing and performance

**28. How is the chaos repeatable when requests run concurrently?**
Each decision is a hash of the seed, the operation, the order reference and the attempt number. A shared random generator would
hand out numbers in arrival order, which changes every run. The limit is that a shop that behaves differently will reach
different decisions.

**29. What are your performance numbers, and what do they not tell you?**
At 8 clients, a capture had a p50 of 14 ms and a p99 of 29 ms, at about 629 payment requests per second from one process. That
was on a laptop on mains power, with the load generator on the same machine. It is a closed-loop test, so it does not
predict latency at a fixed arrival rate. [LOADTEST.md](LOADTEST.md) has the method.

**30. What bug did your testing find, and what would you improve next?**
The load test got two unexpected 422 errors. The guard against card numbers was refusing about 1 in 900 references made
from random UUIDs, because digits inside them looked like a card. It was fixed with a regression test. Next steps could be
per-user dashboard logins, encrypting webhook secrets at rest, and an open-loop load test.
