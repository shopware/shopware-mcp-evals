"""Failures we already know about, and what each one is waiting for.

A functional check that fails for a reason somebody has already filed should
say so where the reader sees it, in the annotation on the job. Before this
registry the second-order failure showed up as GitHub's bare "Process completed
with exit code 1" on a green job, and nothing told the reader whether it was
new, known or being fixed.

An entry matches a failure by its check label and by a fragment of its error,
so the same check failing for a different reason is reported as unexpected. A
matched failure is still recorded and still shown. It only stops counting
towards the exit code, because the build has nothing new to say about it.

When a known check passes again, the reporter says so, and the entry should be
deleted. An entry that nothing fails any more is how a registry like this goes
stale.
"""

from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True)
class KnownFailure:
    """One failure that is understood, filed and waiting for a fix.

    `label` is the check's label as the Reporter records it, matched as a
    prefix, because a passing check may append detail (the order ids, say).
    `error` is a fragment the failure's error must contain. `waiting_for` says
    who has to move, in words a reader can act on.
    """

    label: str
    error: str
    issue: str
    url: str
    waiting_for: str
    why: str

    def matches_label(self, label: str) -> bool:
        return label.startswith(self.label)

    def matches(self, label: str, error: str) -> bool:
        return self.matches_label(label) and self.error in error

    def describe(self) -> str:
        return f"Known: {self.issue} ({self.url}), waiting for {self.waiting_for}. {self.why}"


KNOWN_FAILURES: tuple[KnownFailure, ...] = (
    KnownFailure(
        # functional/journeys.py SECOND_ORDER_CHECK. Spelled out rather than
        # imported, because journeys imports the reporter that imports this;
        # tests/test_known_failures.py holds the two together.
        label="a signed-in buyer can place a second order",
        error="Completed checkout sessions cannot be updated",
        issue="shopware/agentic-commerce#163",
        url="https://github.com/shopware/agentic-commerce/issues/163",
        waiting_for="a fix in agentic-commerce",
        why=(
            "Shopware retires the checkout id at completion and the plugin never hands out "
            "its successor, so a returning buyer only holds a dead id. It fails on every "
            "lane and every protocol revision."
        ),
    ),
    KnownFailure(
        # functional/search_ranking.py, the "count products" row.
        label='tool-search "count products": ranks shopware-entity-aggregate in the top 3',
        error="not in the top 3",
        issue="shopware/shopware#22040",
        url="https://github.com/shopware/shopware/issues/22040",
        waiting_for="the next MCP iteration",
        why=(
            "Generic entity tools are not ranked for entity names; planned for the next iteration. "
            "The bestseller report and entity-search take the slots, so a model asked to count never "
            "sees entity-aggregate (docs/plans/mcp-iteration-5-gaps.md, open issue 3)."
        ),
    ),
    KnownFailure(
        # functional/writes.py UNKNOWN_ENTITIES, the tax_rate case.
        label='unknown entity "tax_rate": every entity tool suggests tax',
        error='suggests "tax_rule"',
        issue="shopware/shopware#23700",
        url="https://github.com/shopware/shopware/pull/23700",
        waiting_for="feat/mcp-reject-unknown-fields to be deployed on the lane",
        why=(
            "Fixed upstream on feat/mcp-reject-unknown-fields, not deployed yet. The typo rule picks "
            "tax_rule, a country-specific override, where a merchant's tax rate is the taxRate of tax."
        ),
    ),
    KnownFailure(
        # functional/writes.py RATE_FIELD.
        label='entity-upsert suggests taxRate for field "rate" on tax',
        error='suggests "name"',
        issue="shopware/shopware#23700",
        url="https://github.com/shopware/shopware/pull/23700",
        waiting_for="feat/mcp-reject-unknown-fields to be deployed on the lane",
        why=(
            "Fixed upstream on feat/mcp-reject-unknown-fields, not deployed yet. The field suggester "
            'answers "name", a field the same record already sets.'
        ),
    ),
)


def match(label: str, error: str, known: tuple[KnownFailure, ...] = KNOWN_FAILURES) -> KnownFailure | None:
    """The entry that explains this failure, or None when it is new."""
    return next((entry for entry in known if entry.matches(label, error)), None)


def match_label(label: str, known: tuple[KnownFailure, ...] = KNOWN_FAILURES) -> KnownFailure | None:
    """The entry for this check regardless of its error: a pass that may mean a fix."""
    return next((entry for entry in known if entry.matches_label(label)), None)
