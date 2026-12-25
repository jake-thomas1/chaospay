# Two-minute demo

One failure, shown twice: a shop that charges a customer three times, then the same faults against a shop
that gets it right. Words in quote blocks are spoken. Everything else is what you do.

## Before you start

1. Run the full demo once, a few minutes ahead. It takes about two and a half minutes, so do not do it live.
   On Windows, run every command here inside WSL.

   ```bash
   ./scripts/demo.sh
   ```

2. Open <http://127.0.0.1:8000> and sign in with `CHAOSPAY_ADMIN_TOKEN` from `.env`. Stay on **Test runs**, and
   keep `.env` off the screen.
3. Open [`shops/buggy.py`](../shops/buggy.py) and [`shops/correct.py`](../shops/correct.py) in your editor, scrolled to
   [`# BUG 1: every retry starts a new payment`](../shops/buggy.py#L49) and
   [`# FIX 1: each key comes from the order`](../shops/correct.py#L51).
4. Open two terminals in the project folder with a large font. Type one command in each, but do not press Enter.

   ```bash
   docker compose run --rm runner test --shop-url http://shop-buggy:8001 --name buggy-shop --seed 7 --scenario timeout_after_success
   ```

   ```bash
   docker compose run --rm runner test --shop-url http://shop-correct:8002 --name correct-shop --seed 7 --scenario timeout_after_success
   ```

## The script

### 0:00 The problem

Show the **Test runs** page.

> Imagine you pay online. The gateway takes your money, but its reply gets lost. The shop thinks the payment
> failed, so it tries again, and you pay twice. Test gateways rarely do this, so the bug ships. ChaosPay does it on
> purpose.

### 0:20 The buggy shop

Press Enter in the first terminal. It takes about 20 seconds, so talk while it runs.

> This shop looks fine, and it passes when nothing goes wrong. Now ChaosPay places ten orders. For many requests it
> does the work, then never answers in time. The seed is seven, so I can repeat the same faults. At the end it
> compares the shop's orders with its own ledger.

Point at `order-001` when the result appears.

> And there it is. Order one was charged three times.

### 0:45 The evidence

Reload **Test runs**, open the newest `buggy-shop` run, then click the first payment of `order-001`.

> Here is one of those payments. The timeline shows each lost reply. The order has five payments: three took money,
> and two only reserved it. On the right is the double-entry ledger. The database itself refuses entries that don't
> balance, so I can trust it over the shop.

### 1:10 The fix

Press Enter in the second terminal, then show `BUG 1` and `FIX 1` in the editor.

> Now the correct shop, with the same seed. The difference is small. The buggy shop makes a new idempotency key for
> every retry. This one builds the key from the order, so a retry gets the saved answer instead of a second charge.

Go back to the terminal.

> It passes: ten orders, and nobody was charged twice.

### 1:35 The proof

Stay on the terminal.

> There are nine scenarios, including duplicate, late and forged webhooks. The buggy shop fails eight, and the
> correct one passes all nine. The tests also send a hundred requests at once with one key, and get one payment. They
> kill the webhook worker four times, and lose no events. And a failed run can block a release in CI.

## If something goes wrong

- **A command fails or hangs:** open the runs that `demo.sh` made earlier. They hold the same result under
  **Timeout after success**.
- **An extra problem appears, such as `order-004: unrecorded_payment`:** it is real. The buggy shop drops a payment
  that is confirmed after its cart expires, and that depends on timing.
- **You are running long:** skip the ledger sentences, not the fix.

## Likely questions

| Question | Short answer |
|---|---|
| Why not use a real sandbox? | Sandboxes are built to work. This one is built to fail, in a way you can repeat. |
| What does the seed guarantee? | The same requests get the same faults. If the shop behaves differently, it meets different ones. |
| How do 100 requests make one payment? | The first inserts the key, the rest wait on that row, then read the saved response. |
| How fast is it? | See [the load test](LOADTEST.md), and mention that it ran on one laptop. |
| What is missing? | Partial captures, voids and disputes. See the README's limitations. |

[LEARN.md](LEARN.md) has 30 more questions with answers.

## How this script was checked

On 25 December 2026 the buggy step was run four times and the correct step four times with seed 7. Every buggy run
reported the same four double charges in 20 to 22 seconds, and every correct run passed in 13 to 14 seconds, on the laptop
described in the load test. Read aloud by a computer voice, the spoken parts take 108 seconds, which leaves the rest of
the two minutes for clicking.
