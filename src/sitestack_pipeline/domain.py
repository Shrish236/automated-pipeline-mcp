"""Stages, the status-to-stage mapping, ticket key validation and the skip rules."""

import re
from dataclasses import dataclass
from enum import StrEnum

TICKET_KEY_PATTERN = re.compile(r"SS-[0-9]+")

# What the poller asks Jira for. The mapping below must cover exactly these statuses.
JQL = (
    "project = SS AND sprint in openSprints() AND status in "
    '("In Progress","Code Review","Verification","Ready For Merge")'
)


class Stage(StrEnum):
    """One value per routine. The value is what the MCP tool and the env var names use."""

    IMPLEMENT = "implement"
    CODE_REVIEW = "code_review"
    VERIFICATION = "verification"
    MERGE_CHECK = "merge_check"

    @property
    def routine_name(self) -> str:
        return ROUTINE_NAMES[self]


ROUTINE_NAMES = {
    Stage.IMPLEMENT: "Implement Ticket",
    Stage.CODE_REVIEW: "Code Review",
    Stage.VERIFICATION: "Verification",
    Stage.MERGE_CHECK: "Merge Check",
}

_STATUS_TO_STAGE = {
    "in progress": Stage.IMPLEMENT,
    "code review": Stage.CODE_REVIEW,
    "verification": Stage.VERIFICATION,
    "ready for merge": Stage.MERGE_CHECK,
}


def stage_for_status(status: str) -> Stage | None:
    """The routine for a Jira status, or None for a status that fires nothing."""
    return _STATUS_TO_STAGE.get(status.strip().casefold())


def is_valid_ticket_key(key: object) -> bool:
    # fullmatch, not match with "$": "$" accepts a trailing newline.
    return isinstance(key, str) and TICKET_KEY_PATTERN.fullmatch(key) is not None


@dataclass(frozen=True)
class Ticket:
    key: str
    status: str
    issue_type: str
    labels: tuple[str, ...]
    created: str


def skip_reason(
    ticket: Ticket, skip_labels: frozenset[str], skip_types: frozenset[str]
) -> str | None:
    """Why automation must leave this ticket alone, or None when it may fire."""
    for label in ticket.labels:
        if label.casefold() in skip_labels:
            return f"label:{label.casefold()}"
    if ticket.issue_type.casefold() in skip_types:
        return f"type:{ticket.issue_type.casefold()}"
    return None
