import logging
from decimal import Decimal

import pytest

from withdrawals import (
    ApprovalPolicy,
    BroadcastRejected,
    IdempotencyConflict,
    InMemoryCustody,
    InMemoryHolds,
    InMemoryLedger,
    NotApproved,
    Pipeline,
    PolicyMismatch,
    Rail,
    Rails,
    SubmissionInFlight,
    Submissions,
    Vault,
    WithdrawalRequest,
    WithdrawalState,
    approve,
)

OURS = "0x5c69bee701ef814a2b6a3edd4b1652cb9cc5aa6f"
THEIRS = "0xab5801a7d398351b8be11c439e05c5b3259aec9b"


class Wire:
    """A chain that records what it was asked to broadcast."""

    def __init__(self, reference: str = "0xdeadbeef") -> None:
        self.calls: list[tuple] = []
        self._reference = reference

    def send(
        self, destination: str, amount: Decimal, currency: str, *, withdrawal_id: str
    ) -> str:
        self.calls.append((destination, amount, currency, withdrawal_id))
        return self._reference


class Refusing:
    """A chain that turns every transaction down."""

    def __init__(self) -> None:
        self.calls = 0

    def send(
        self, destination: str, amount: Decimal, currency: str, *, withdrawal_id: str
    ) -> str:
        self.calls += 1
        raise BroadcastRejected("insufficient gas")


class Silent:
    """A chain nobody hears back from."""

    def send(
        self, destination: str, amount: Decimal, currency: str, *, withdrawal_id: str
    ) -> str:
        raise RuntimeError("rpc timeout")


class ReleaseOnly:
    """Half a vault: it gives funds back but cannot reserve them."""

    def release(self, withdrawal_id: str) -> bool:
        return False


def make(**changes) -> WithdrawalRequest:
    fields = {
        "id": "w-1041",
        "amount": Decimal("25.00"),
        "currency": "usdc",
        "destination": THEIRS,
        "requested_by": "alice",
    }
    fields.update(changes)
    return WithdrawalRequest(**fields)


@pytest.fixture
def policy() -> ApprovalPolicy:
    return ApprovalPolicy.four_eyes(above=Decimal("1000"), currency="USDC")


@pytest.fixture
def custody() -> InMemoryCustody:
    return InMemoryCustody({OURS: "acct-77"})


@pytest.fixture
def ledger() -> InMemoryLedger:
    return InMemoryLedger()


@pytest.fixture
def chain() -> Wire:
    return Wire()


@pytest.fixture
def holds() -> InMemoryHolds:
    return InMemoryHolds()


@pytest.fixture
def pipeline(custody, ledger, chain, holds, policy) -> Pipeline:
    return Pipeline(
        custody=custody,
        rails=Rails(ledger=ledger, chain=chain),
        holds=holds,
        policy=policy,
    )


def cleared(policy: ApprovalPolicy, **changes) -> WithdrawalRequest:
    return approve(make(**changes), "bob", policy)


def test_an_external_withdrawal_is_handed_to_the_chain(pipeline, policy, chain, holds):
    outcome = pipeline.withdraw(cleared(policy), key="req-1")

    assert outcome.state is WithdrawalState.SENT
    assert outcome.reference == "0xdeadbeef"
    assert outcome.rail is Rail.EXTERNAL
    assert chain.calls == [(THEIRS, Decimal("25.00"), "USDC", "w-1041")]
    assert holds.held("w-1041") is not None


def test_an_internal_withdrawal_is_booked_and_confirms(
    pipeline, policy, ledger, chain
):
    outcome = pipeline.withdraw(cleared(policy, destination=OURS), key="req-1")

    assert outcome.state is WithdrawalState.CONFIRMED
    assert outcome.rail is Rail.INTERNAL
    assert ledger.entry_for("w-1041").account == "acct-77"
    assert chain.calls == []


def test_a_retry_under_one_key_touches_the_rail_once(pipeline, policy, chain):
    request = cleared(policy)

    first = pipeline.withdraw(request, key="req-1")
    again = pipeline.withdraw(request, key="req-1")

    assert again is first
    assert len(chain.calls) == 1


def test_a_refused_rail_fails_the_withdrawal_and_returns_the_hold(
    custody, ledger, holds, policy
):
    refusing = Refusing()
    pipeline = Pipeline(
        custody=custody,
        rails=Rails(ledger=ledger, chain=refusing),
        holds=holds,
        policy=policy,
    )

    failed = pipeline.withdraw(cleared(policy), key="req-1")

    assert failed.state is WithdrawalState.FAILED
    assert failed.reason == "insufficient gas"
    assert holds.held("w-1041") is None


def test_a_replay_after_a_refusal_reserves_nothing_again(
    custody, ledger, holds, policy
):
    refusing = Refusing()
    pipeline = Pipeline(
        custody=custody,
        rails=Rails(ledger=ledger, chain=refusing),
        holds=holds,
        policy=policy,
    )
    request = cleared(policy)

    failed = pipeline.withdraw(request, key="req-1")
    again = pipeline.withdraw(request, key="req-1")

    assert again is failed
    assert refusing.calls == 1
    assert holds.held("w-1041") is None


def test_an_unapproved_withdrawal_reaches_nothing(pipeline, chain, holds):
    with pytest.raises(NotApproved):
        pipeline.withdraw(make(), key="req-1")

    assert chain.calls == []
    assert holds.held("w-1041") is None
    assert pipeline.submissions.claimed_by("w-1041") is None


def test_a_withdrawal_in_another_currency_is_refused(pipeline, chain):
    with pytest.raises(PolicyMismatch):
        pipeline.withdraw(make(currency="BTC"), key="req-1")

    assert chain.calls == []


def test_a_second_key_for_the_same_withdrawal_is_a_conflict(pipeline, policy, chain):
    request = cleared(policy)
    pipeline.withdraw(request, key="req-1")

    with pytest.raises(IdempotencyConflict):
        pipeline.withdraw(request, key="req-2")

    assert len(chain.calls) == 1


def test_an_unknown_outcome_keeps_the_hold_and_the_key(custody, ledger, holds, policy):
    pipeline = Pipeline(
        custody=custody,
        rails=Rails(ledger=ledger, chain=Silent()),
        holds=holds,
        policy=policy,
    )
    request = cleared(policy)

    with pytest.raises(RuntimeError):
        pipeline.withdraw(request, key="req-1")

    assert holds.held("w-1041") is not None
    with pytest.raises(SubmissionInFlight):
        pipeline.withdraw(request, key="req-1")


def test_a_submissions_ledger_can_be_handed_in(custody, ledger, chain, holds, policy):
    submissions = Submissions()
    pipeline = Pipeline(
        custody=custody,
        rails=Rails(ledger=ledger, chain=chain),
        holds=holds,
        policy=policy,
        submissions=submissions,
    )

    pipeline.withdraw(cleared(policy), key="req-1")

    assert pipeline.submissions is submissions
    assert submissions.claimed_by("w-1041") == "req-1"


def test_a_vault_both_reserves_and_releases(holds):
    assert isinstance(holds, Vault)
    assert not isinstance(ReleaseOnly(), Vault)


def test_the_outcome_is_logged(pipeline, policy, caplog):
    with caplog.at_level(logging.INFO, logger="withdrawals.pipeline"):
        pipeline.withdraw(cleared(policy), key="req-1")

    assert "w-1041" in caplog.text
    assert "req-1" in caplog.text
