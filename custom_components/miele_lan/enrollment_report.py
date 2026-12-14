"""Pure formatting/aggregation for enrollment results.

No aiohttp, no asyncmiele, no Home Assistant imports here — kept separate
from enrollment.py so the summary-line and repair-issue formatting can be
unit-tested without pulling in any of those.
"""

from __future__ import annotations

import hashlib
from dataclasses import dataclass


@dataclass(frozen=True)
class FailedDevice:
    """An appliance the cloud knows about that enrollment could not reach."""

    fab: str
    reason: str
    # True when the failure says nothing about the appliance's setup: it did
    # not answer, or answered that it was busy. Nothing for the user to fix
    # while it is set up in Home Assistant and merely unavailable.
    transient: bool = False


def summary_line(enrolled_count: int, failed: list[FailedDevice]) -> str:
    """One-line summary for the setup log.

    All succeeded:   "enrolled 3 of 3 appliances"
    Some missing:     "enrolled 2 of 3 appliances — missing 000000000000
                        (signed verify failed — wrong key, appliance offline,
                        or not paired into this household)"
    """
    total = enrolled_count + len(failed)
    if not failed:
        return f"enrolled {enrolled_count} of {total} appliances"
    missing = "; ".join(f"{f.fab} ({f.reason})" for f in failed)
    return f"enrolled {enrolled_count} of {total} appliances — missing {missing}"


def appliance_label(fab: str, name: str | None) -> str:
    """How the repair issue names an appliance: "Dishwasher (000100000002)".

    The fab number alone tells a user nothing about which appliance it is;
    it stays in brackets because it is what the logs and the Miele app use.
    """
    return f"{name} ({fab})" if name else fab


def issue_id(entry_id: str, fab: str) -> str:
    """One repair issue per appliance, so ignoring one sticks, and so an
    issue is only deleted once that appliance is really set up.

    The fab number goes in hashed: issue ids are listed in the diagnostics
    file people attach to bug reports.
    """
    digest = hashlib.sha256(f"{entry_id}_{fab}".encode()).hexdigest()[:16]
    return f"{ISSUE_ID_PREFIX}{entry_id}_{digest}"


def issue_ids(entry_id: str, fab: str) -> tuple[str, str]:
    """The appliance's issue id and the earlier one that held its fab number."""
    return issue_id(entry_id, fab), f"{ISSUE_ID_PREFIX}{entry_id}_{fab}"


ISSUE_ID_PREFIX = "unenrolled_"
LEGACY_ISSUE_ID_PREFIX = "unenrolled_devices_"  # one issue listing every appliance


def issue_translation_placeholders(failed: FailedDevice, name: str | None) -> dict[str, str]:
    """Translation placeholders for one appliance's repair issue.

    `name` is the name Home Assistant shows for the appliance, or its type
    when it has never been set up.
    """
    return {
        "name": name or failed.fab,
        "appliance": appliance_label(failed.fab, name),
        "reason": failed.reason,
    }
