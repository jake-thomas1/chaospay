# Design decisions

Each section gives the decision, what else was possible, and what it costs.

## 1. One database transaction per request

A state-changing request does five things: claims its idempotency key, locks and updates the
payment, posts to the ledger, records an outbox event, and saves its response. All five
commit together in Postgres ([`idempotency.py`](../src/chaospay/idempotency.py),
[`payments.py`](../src/chaospay/payments.py)).

**Alternatives.** Keep idempotency keys in Redis, or publish events straight to a message
broker. Both create moments when one system has the change and the other does not, which is
the very bug this project looks for.

**Cost.** Throughput is limited by one Postgres primary, and a request holds a connection
while it works.

## 2. Idempotency through a unique key, with no "in progress" state

The first request inserts the key. A concurrent request with the same key blocks on the
primary key until the first commits, then reads the saved response.

**Alternatives.** Save an `in_progress` marker first and answer `409` to concurrent repeats,
as some gateways do. That needs a rule for markers left behind by crashed requests. Here a
crash rolls the key back with everything else, so there is nothing to clean up.

**Cost.** Waiting requests occupy pool connections. The statement timeout bounds the wait.

**Details.**

- The saved body is text, not `jsonb`, so a replay is byte-for-byte identical.
- Business errors such as an illegal transition are saved. The work runs in a savepoint, so
  it is undone while the key is kept. Unexpected errors are not saved, so a retry really retries.
- The request hash covers the method, path and body, so a key cannot be reused elsewhere.

## 3. The state machine is enforced twice

Python checks each transition while holding a row lock (`SELECT ... FOR UPDATE`). A trigger
and `CHECK` constraints in Postgres enforce the same rules again.

**Alternatives.** Optimistic locking with a version column needs a retry loop and suits
workloads with little contention. Here, concurrent requests for one payment are the thing
being tested. Serializable isolation would also work, but every caller would need retries.

**Cost.** The rules exist in two places. A test tries every status and action pair in
Python, and others attack the database directly.

## 4. The database guarantees the ledger

- A deferred constraint trigger checks at commit that debits equal credits.
- Triggers refuse `UPDATE`, `DELETE` and `TRUNCATE`, and the application role is not granted them.
- Entries may only be added by the database transaction that created their ledger transaction.
  Without this rule, someone could add a balanced pair of entries to old history.
- A partial unique index allows one authorisation and one capture per payment.

**Alternative.** Check in application code. That protects nothing from a new code path, a
script or a manual fix.

**Cost.** Extra work per insert. A database owner can still drop the triggers, so
`chaospay` also re-verifies the ledger from its raw entries in `ledger.check`.

## 5. Outbox and leases instead of a message broker

Events are rows. Workers claim them with `FOR UPDATE SKIP LOCKED`, take a lease, commit, and
only then send. If a worker dies, the lease expires and another worker sends again. Each lease
has a token, so a worker that wakes up late cannot overwrite its successor's result.

**Alternatives.** Holding a transaction open during the HTTP call is simpler but ties up a
connection for as long as the receiver likes. Kafka or RabbitMQ would scale further, but
would still need an outbox and would add a service to operate.

**Cost.** Delivery is at least once, not exactly once. Exactly once is impossible over HTTP: if
the worker dies after the receiver has done its work, nobody can tell. Receivers must
ignore event ids they have seen. Polling also adds a small delay.

## 6. Events go out in order unless chaos says otherwise

Real gateways do not promise order. ChaosPay waits for the first attempt of each earlier event
for the same payment, so any reordering is a fault that it chose and logged. Without this,
the same seed could give different results. Later retries do not hold up newer events, so one
failing event cannot block a payment forever.

## 7. Faults come from a hash, not a random number generator

`roll(seed, operation, order reference, attempt)` hashes its arguments into a number between 0
and 1. A shared generator would hand out numbers in the order requests happen to arrive, which
changes from run to run. Attempts are counted per order in the database for the same reason.

After two faulty attempts an operation works, so a shop with sensible retries can always finish.

## 8. Reconciliation reads ledger entries

It ignores the `payments` table, which makes it an independent check. A payment refunded in
full does not count as a double charge, because the customer lost nothing.

## 9. The runner treats the shop as a black box

It uses only HTTP, so a shop can be written in any language. A scenario that injects no
faults reports an error rather than a pass, because it proved nothing. So does a run in which
no money was collected: empty books always agree with an empty ledger. The runner also
refuses shop timeouts longer than the delays they are meant to be tested against.

## 10. Webhook requests cannot be used for SSRF

A merchant chooses the URL and our server fetches it, so this is a classic SSRF risk.

- Only hosts on the operator's allowlist are used, checked at registration and at every send.
- The name is resolved once, all its addresses are checked, and the connection goes to that
  address. A DNS answer that changes in between has no effect.
- Link-local addresses and the other known cloud metadata addresses are always refused, also
  when they are written as translated IPv6 addresses.
- Each webhook uses a new connection. The HTTP client pools connections by address, so reuse
  could send one host's webhook over a connection whose certificate was checked for another.
  The cost is one more handshake per webhook.
- Redirects and proxy settings from the environment are ignored.
- The whole exchange has one deadline, and only the first 500 bytes of a response are read.

Private addresses are allowed when listed, because a shop on a local network is the normal case.

## 11. Server-rendered dashboard

Jinja templates with one stylesheet and no JavaScript. The Content Security Policy can then
forbid scripts from anywhere else, and there is no build step.

**Cost.** Pages do not update by themselves.
