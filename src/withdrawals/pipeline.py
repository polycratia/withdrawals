"""Approve, route, hold and submit, wired the way most callers wire them.

Every step of the pipeline is a value and a function, and a caller is free to
put them together itself. Most put them together the same way: measure the
approvals one last time, let the destination decide the rail, reserve the
funds, and run the send behind a request key, so a client that retries pays
once. That wiring is what a pipeline holds.

The hold is placed inside the submission rather than in front of it. A retry
under a key that already produced an outcome replays it without touching the
vault, so funds a refused broadcast gave back are not reserved a second time.
"""

from __future__ import annotations

import logging
from typing import Protocol, runtime_checkable

from withdrawals.approval import ApprovalPolicy, ensure_approved
from withdrawals.models import WithdrawalRequest
from withdrawals.recovery import Hold, Holds, broadcast
from withdrawals.routing import Custody, route
from withdrawals.senders import Rails
from withdrawals.submission import Submissions

__all__ = [
    "Pipeline",
    "Vault",
]

logger = logging.getLogger(__name__)


@runtime_checkable
class Vault(Holds, Protocol):
    """A hold vault: somewhere to reserve funds, and to give them back."""

    def place(self, hold: Hold) -> Hold:
        """Reserve the funds for one withdrawal; placing it twice is free."""


class Pipeline:
    """The approval gate, the routing decision, the hold and the send, in one call."""

    __slots__ = ("_custody", "_holds", "_policy", "_rails", "_submissions")

    def __init__(
        self,
        *,
        custody: Custody,
        rails: Rails,
        holds: Vault,
        policy: ApprovalPolicy,
        submissions: Submissions | None = None,
    ) -> None:
        self._custody = custody
        self._rails = rails
        self._holds = holds
        self._policy = policy
        self._submissions = Submissions() if submissions is None else submissions

    @property
    def submissions(self) -> Submissions:
        """The ledger of request keys this pipeline sends under."""
        return self._submissions

    def withdraw(self, request: WithdrawalRequest, *, key: str) -> WithdrawalRequest:
        """Move `request`, or replay what `key` moved the first time round."""
        ensure_approved(request, self._policy)
        decision = route(request, self._custody)
        pending = request.routed(decision)
        send = self._rails.sender(decision)

        def attempt(reserved: WithdrawalRequest) -> WithdrawalRequest:
            self._holds.place(Hold.on(reserved))
            return broadcast(reserved, send, self._holds)

        outcome = self._submissions.submit(key, pending, attempt)
        logger.info(
            "withdrawal %s left the pipeline %s under request key %s",
            outcome.id,
            outcome.state,
            key,
        )
        return outcome
