"""v2/approval_channels.py — delivery of approval requests.

The approval gate (v2/approval_gate.py) doesn't know about chat platforms.
It calls `send_to_approver(approver, message)`; v2/approver_delivery.deliver
reaches the approver through every installed chat add-on that can reach a
person (ChannelAdapter.send_to_person), then the web outbox (admin UI and
`squad chat`). Returns the Delivery (where the approver was reached).
"""
from __future__ import annotations

import logging

from identity.approvers import Approver

_log = logging.getLogger(__name__)


async def send_to_approver(approver: Approver, message: str, *, request=None,
                           reminder: bool = False):
    """Route an approval-request message to one approver. Raises
    (ApproverUnreachable) when the approver could not be reached so the
    caller can log + try the next approver."""
    from v2 import approver_delivery as _ad
    if request is not None:
        return await _ad.deliver(approver, request=request, reminder=reminder)
    return await _ad.deliver(approver, text=message)


# open_gate passes request= and records the returned Delivery.
send_to_approver.returns_delivery = True  # type: ignore[attr-defined]
