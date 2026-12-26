# withdrawals

Withdrawal pipeline: route internal transfers off-chain, send external ones
on-chain, stay idempotent when the callback arrives twice.

## Status

Pre-alpha. The withdrawal request and its state machine, the approval gate,
the routing decision, both sends, idempotent submission and the failure paths
that return funds are in place, and `Pipeline` wires them together. What a
deployment still has to bring is the durable storage behind them.

## Installation

```bash
pip install withdrawals
```

From a checkout:

```bash
pip install -e .
```

## The pipeline end to end

A withdrawal passes through five steps, in this order:

1. **Approve.** `approve(request, who, policy)` records signatures until the
   rule matching the amount is satisfied. `ensure_approved(request, policy)`
   measures them once more immediately before the money moves.
2. **Route.** `route(request, custody)` decides whether the destination is an
   address we custody — a ledger move — or one that needs a transaction, and
   `request.routed(decision)` keeps that rail on the request itself.
3. **Hold.** `holds.place(Hold.on(request))` reserves the funds while the
   request is on its way, so a refusal has something to give back.
4. **Submit.** `submissions.submit(key, request, send)` runs the send once per
   request key, however often the client retries. `broadcast` wraps the send so
   that a rail which refuses the transaction releases the hold in the same call.
5. **Settle.** An internal route is done once the credit is booked; an external
   one settles when the chain confirms it, and `review` says what to do about a
   transaction that does not move.

Most callers wire those steps the same way. `Pipeline` is that wiring, written
once:

```python
from decimal import Decimal

from withdrawals import (
    ApprovalPolicy,
    InMemoryCustody,
    InMemoryHolds,
    InMemoryLedger,
    Pipeline,
    Rails,
)

pipeline = Pipeline(
    custody=InMemoryCustody({"0x5c69bee701ef814a2b6a3edd4b1652cb9cc5aa6f": "acct-77"}),
    rails=Rails(ledger=InMemoryLedger(), chain=chain),
    holds=InMemoryHolds(),
    policy=ApprovalPolicy.four_eyes(above=Decimal("1000"), currency="USDC"),
)

outcome = pipeline.withdraw(approved, key="client-req-9f21")
```

The hold is placed inside the submission, not in front of it: a client that
retries under the same key replays what the first call produced and reserves
nothing a second time, so funds a refused broadcast gave back stay back. A
pipeline keeps its own `Submissions` unless one is handed in;
`pipeline.submissions` is that ledger.

The steps stay usable one at a time, which is all `withdraw` does:

```python
from withdrawals import Hold, broadcast, ensure_approved, route

def withdraw(request, key, custody, holds, policy, rails, submissions):
    ensure_approved(request, policy)
    decision = route(request, custody)
    pending = request.routed(decision)
    send = rails.sender(decision)

    def attempt(reserved):
        holds.place(Hold.on(reserved))
        return broadcast(reserved, send, holds)

    return submissions.submit(key, pending, attempt)
```

Nothing in the package stores a request, holds a connection or owns a clock.
Every step takes a value and hands back a new one; where it is written down is
the caller's decision.

## The state chart

```
requested ---> approved ---> sending ---> sent ---> confirmed
    |             |             |           |
    v             v             v           v
 rejected      rejected       failed      failed
```

| From | To | Transition |
| --- | --- | --- |
| `requested` | `approved` | `approve()` |
| `requested` | `rejected` | `reject(reason)` |
| `approved` | `sending` | `start_sending()` |
| `approved` | `rejected` | `reject(reason)` |
| `approved` | `failed` | `fail(reason)` |
| `sending` | `sent` | `mark_sent(reference)` |
| `sending` | `failed` | `fail(reason)` |
| `sent` | `sent` | `bump(reference)` |
| `sent` | `confirmed` | `confirm()` |
| `sent` | `failed` | `fail(reason)` |

`confirmed`, `rejected` and `failed` are terminal: `is_terminal` is True and no
transition leads out of them. Rejection is only possible while the money has
not moved — past `sending`, the way out is `failed`. Approvals are only
recorded in `requested`; after that the request carries the ones it left with.
The rail travels the same way: once `routed` has kept it, every transition
hands it on.

A request is an immutable value: a transition returns a new request and leaves
the one it was called on untouched.

```python
from decimal import Decimal

from withdrawals import WithdrawalRequest, WithdrawalState

request = WithdrawalRequest(
    id="w-1041",
    amount=Decimal("25.00"),
    currency="USDC",
    destination="0x5c69bee701ef814a2b6a3edd4b1652cb9cc5aa6f",
    requested_by="alice",
)

sent = request.approve().start_sending().mark_sent("0xdeadbeef")
confirmed = sent.confirm()

assert confirmed.state is WithdrawalState.CONFIRMED
assert confirmed.is_terminal
```

Replaying a transition that already happened returns the same value, so a
callback delivered twice costs nothing:

```python
assert sent.mark_sent("0xdeadbeef") is sent
```

A replay carrying different data is a conflict, not a silent overwrite, and
raises `PayloadConflict`. Any step the state machine does not allow raises
`InvalidTransition`; `PayloadConflict` is one of those, so catching
`InvalidTransition` still catches both:

```python
from withdrawals import PayloadConflict

try:
    sent.mark_sent("0xfeedface")
except PayloadConflict:
    pass
```

## The internal/external decision

A withdrawal to an address we custody never reaches a chain: crediting it is a
ledger move — no fee, instant, nothing to confirm. `route` takes that decision,
returns it as a value with the reason behind it, and logs it, so the two paths
are never mistaken for one another after the fact.

```python
from withdrawals import InMemoryCustody, Rail, route

custody = InMemoryCustody({"0x5c69bee701ef814a2b6a3edd4b1652cb9cc5aa6f": "acct-77"})

decision = route(request, custody)

assert decision.rail is Rail.INTERNAL
assert decision.account == "acct-77"
assert not decision.needs_confirmations
```

Any destination custody does not recognise routes `EXTERNAL`. The state chart
is the same on both rails; what differs is what the reference means and when
the request may confirm:

| | `INTERNAL` | `EXTERNAL` |
| --- | --- | --- |
| What moves | a ledger entry against `decision.account` | a transaction on the chain the currency lives on |
| `mark_sent(reference)` carries | the ledger entry | the transaction hash |
| `needs_confirmations` | False — confirm once the credit is booked | True — confirm when the chain says so |
| Stuck transactions | cannot happen — `review`, `bump` and `cancel` refuse | `review`, `bump`, `cancel` |

The decision does not have to be carried beside the request:
`request.routed(decision)` puts the rail on the request itself, and every later
transition hands it on, so the steps after routing never ask custody again.

```python
booked = request.routed(decision).approve().start_sending().mark_sent("ledger-7")

assert booked.rail is Rail.INTERNAL
assert booked.confirm().state is WithdrawalState.CONFIRMED
```

That is what makes the "cannot happen" above a rule rather than a remark: a
request routed `INTERNAL` has no transaction to replace, so `review`, `bump`
and `cancel` raise `InvalidTransition` on it. Routing a request that already
travels one rail the other way raises `PayloadConflict`, naming both rails,
instead of quietly rewriting it; routing it the same way again changes nothing.

Supply your own custody lookup by implementing
`account_for(destination) -> str | None`. Lookups ignore case and surrounding
space, so the same address written two ways lands on the same account.

## What the caller must provide

| Piece | Shape | Used by |
| --- | --- | --- |
| Storage | read a request, write the request a transition returns | every step |
| Custody lookup | `account_for(destination)` returning an account or `None` | `route` |
| Hold vault | `place(hold)` and `release(withdrawal_id) -> bool` | `Pipeline`, `broadcast`, `cancel`, `return_funds` |
| Ledger | `credit(account, amount, currency, withdrawal_id=...) -> str` | `send_internal` |
| Chain | `send(destination, amount, currency, withdrawal_id=...) -> str` | `send_external` |
| The send | a callable taking a request and returning the request it produced | `broadcast`, `Submissions.submit` |
| Request key | a string the client chooses and repeats on retries | `Submissions` |
| Approval policy | `ApprovalPolicy`, in the currency of the withdrawals it measures | `approve`, `ensure_approved` |
| Stuck policy | `StuckPolicy` | `review` |
| `sent_at` | timezone-aware `datetime` of the broadcast | `review` |

`InMemoryCustody`, `InMemoryHolds`, `InMemoryLedger` and `Submissions` are the
in-process implementations that come with the package: enough for tests and a
single worker, not a substitute for the durable ones a deployment owns. Amounts
are `Decimal` — a `float` is refused rather than rounded — and every moment
handed in has to carry a timezone.

## Approval

The amount decides how many people it takes. A policy is a set of rules, each
with the amount it starts at and the number of distinct approvers it asks for;
the rule with the highest threshold the amount clears is the one that applies.

```python
from withdrawals import ApprovalPolicy, approve, ensure_approved

policy = ApprovalPolicy.four_eyes(above=Decimal("1000"), currency="USDC")

large = WithdrawalRequest(
    id="w-1042",
    amount=Decimal("5000.00"),
    currency="USDC",
    destination="0xab5801a7d398351b8be11c439e05c5b3259aec9b",
    requested_by="alice",
)

waiting = approve(large, "bob", policy)
assert waiting.state is WithdrawalState.REQUESTED

approved = approve(waiting, "carol", policy)
assert approved.state is WithdrawalState.APPROVED
assert approved.approvers == ("bob", "carol")
assert approved.approvals[0].policy == "four-eyes"
```

Thresholds are amounts of a currency, not bare numbers. A policy names the one
its rules are written in, and both `approve` and `ensure_approved` refuse a
withdrawal in another currency with `PolicyMismatch` before a single signature
is kept — so a four-eyes rule set at 1000 of a stablecoin never lets 999 of a
dearer coin out on one signature:

```python
from withdrawals import PolicyMismatch

dearer = WithdrawalRequest(
    id="w-1043",
    amount=Decimal("999"),
    currency="BTC",
    destination="0xab5801a7d398351b8be11c439e05c5b3259aec9b",
    requested_by="alice",
)

try:
    approve(dearer, "bob", policy)
except PolicyMismatch:
    assert dearer.approvals == ()
```

Every approval names who gave it, when they gave it (timezone-aware) and the
rule that was in force at the time, and it travels with the request all the way
to `confirmed`. The person who asked for the money cannot be one of the
approvers (`SelfApproval`), and the same approver recorded twice counts once,
so a click that arrives twice never becomes a second pair of eyes.

`request.approve()` is the bare state move; `approve(request, who, policy)` is
the one that asks the policy first. Build your own rules with `ApprovalRule`
when two tiers are not enough — a policy needs a currency and one rule starting
at zero, so that every amount in that currency matches exactly one rule.

Before handing a request to a rail, `ensure_approved(request, policy)` measures
it against the policy again and raises `NotApproved` when the signatures behind
it no longer suffice: thresholds change, and a request approved yesterday under
a looser rule should not slip out today.

## The two sends

Routing decides the rail; these are the two sends that travel it. `Rails` holds
the ledger and the chain and hands back the one a decision asks for, so the
caller never picks between them itself.

```python
from withdrawals import InMemoryLedger, Rails

rails = Rails(ledger=InMemoryLedger(), chain=chain)
booked = rails.sender(decision)(approved)
```

`send_internal` credits the account the decision names and confirms in the same
call: the entry is booked the moment the ledger takes it, so there is nothing
to wait for. `send_external` hands the transfer to the chain, keeps the
transaction it gives back and leaves the request `sent` until the
confirmations arrive. Each send keeps its own rail on the request, so neither
can move money the other way, and a ledger that refuses a credit says so with
`BroadcastRejected` like any other rail.

`InMemoryLedger` books one entry per withdrawal: asking for the same credit
again gives back the reference the first one got, and asking for a different
credit under the same withdrawal raises `IdempotencyConflict`.

## Idempotent submission

A client that does not hear back retries. Every submission carries a request
key the client chooses: the first call under a key runs the send, every later
call returns what that first one produced, and the rail is touched once.

```python
from withdrawals import Submissions

submissions = Submissions()

def send(pending):
    return pending.approve().start_sending().mark_sent("0xdeadbeef")

first = submissions.submit("client-req-9f21", request, send)
again = submissions.submit("client-req-9f21", request, send)

assert again is first
```

The same key carrying a different withdrawal raises `IdempotencyConflict`
instead of paying twice.

One withdrawal id, one request key. A key protects a retry, not against a
second client sending the same withdrawal, so the ledger also indexes the
withdrawal id to the key that claimed it: submitting or resolving an id under a
second key raises `IdempotencyConflict` naming the first one, and
`claimed_by(withdrawal_id)` says which key holds it.

```python
assert submissions.claimed_by(request.id) == "client-req-9f21"

try:
    submissions.submit("client-req-4c08", request, send)
except IdempotencyConflict as conflict:
    assert "client-req-9f21" in str(conflict)
```

When the send itself raises, the key stays claimed and a retry raises
`SubmissionInFlight`, because nobody knows yet whether the rail saw it: close it
with `resolve(key, outcome)` once it has been reconciled, or `release(key)` when
it is certain nothing moved, which gives the withdrawal id back as well. The
ledger lives in the process that owns it.

## Failure paths

Money that does not leave has to come back. A rail that refuses a transaction
says so by raising `BroadcastRejected`; `broadcast` fails the request and
releases its hold in the same call.

```python
from withdrawals import BroadcastRejected, Hold, InMemoryHolds, broadcast

holds = InMemoryHolds()
holds.place(Hold.on(request))

def refused(pending):
    raise BroadcastRejected("insufficient gas")

failed = broadcast(request.approve(), refused, holds)

assert failed.state is WithdrawalState.FAILED
assert failed.reason == "insufficient gas"
assert holds.held(request.id) is None
```

Any other exception means nobody knows whether the transaction made it, so the
hold stays and the error travels on: releasing funds that may still be moving
is worse than holding them one reconciliation longer. Bring your own vault by
implementing `place(hold)` and `release(withdrawal_id) -> bool`.

A transaction that does not confirm is not forgotten either. `review` measures
how long it has been waiting against a policy and hands back the decision, with
its reason, as a value:

```python
from datetime import datetime, timedelta, timezone

from withdrawals import Action, StuckPolicy, bump, cancel, review

policy = StuckPolicy(bump_after=timedelta(minutes=10), cancel_after=timedelta(hours=2))
sent_at = datetime.now(timezone.utc)

decision = review(sent, sent_at=sent_at, policy=policy)

if decision.action is Action.BUMP:
    sent = bump(sent, "0xfeedface")
elif decision.action is Action.CANCEL:
    sent = cancel(sent, "0xcafebabe", holds, reason=decision.reason)
```

A bump keeps the transaction it replaced in `replaced`, so the attempts behind
a send stay readable; a cancel records the replacement, fails the request and
returns the hold. Both are free to repeat: bumping to the reference a request
already carries returns the same request, and cancelling a cancelled one
releases nothing a second time. A transaction that has been bumped as often as
the policy allows is cancelled instead of bumped again, and an old reference
that comes back after being replaced raises `PayloadConflict`: it is a bump
carrying data the request has already left behind. None of the three touches a
request that travels `INTERNAL`: a ledger move has nothing to replace, and a
refused cancel leaves its hold where it was.

## Tests

```bash
python -m pytest
```

## License

MIT, see [LICENSE](LICENSE).

---

Maintained by [polycratia](https://polycratia.com).
