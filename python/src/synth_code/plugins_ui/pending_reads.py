"""Extension reads waiting on the owner's approval, for the blast-radius preview (10B qsb43).

A `/plugins revoke` preview said `Active jobs (0): none` while `invoice-reconcile · read ·
invoices.csv` waited on that access. Core's pending approvals are the source: each queued
extension read becomes an `ActiveJob` in the `pending_approval` state, named by its file.
"""

from __future__ import annotations

from ..approvals import ApprovalQueue, ApprovalsUnavailable
from .models import PENDING_APPROVAL, ActiveJob


def pending_plugin_reads(client) -> tuple[ActiveJob, ...]:
    queue = ApprovalQueue()
    try:
        queue.sync(client)
    except ApprovalsUnavailable:
        return ()
    return tuple(
        ActiveJob(
            job_id=card.effect,
            plugin_id=card.read_plugin,
            operation="read",
            state=PENDING_APPROVAL,
            subject=card.read_target or "",
        )
        for card in queue.cards
        if card.read_plugin
    )
