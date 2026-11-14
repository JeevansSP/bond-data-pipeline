"""Base types shared by all source connectors."""

from __future__ import annotations

from typing import Protocol, runtime_checkable


class SourceError(Exception):
    """Base class for all source-connector errors."""


class DataUnavailable(SourceError):  # noqa: N818 — deliberate name; it is a control-flow signal
    """Raised when a source has no data for a requested date (e.g. a market holiday).

    This is an expected, non-fatal condition: backfill loops catch it and skip the day
    rather than aborting.
    """


class SourceUnreachable(SourceError):  # noqa: N818 — parallels DataUnavailable
    """Raised when a source's host refuses or times out every connection (an upstream outage).

    Distinct from a plain :class:`SourceError` so a pipeline can tell "the provider is down"
    (nothing we can fix; tolerate while the last good snapshot is fresh) from "the provider
    answered with something we cannot parse" (a bug or a layout change; always fail).
    """


@runtime_checkable
class Source(Protocol):
    """Minimal interface every connector implements for identification/auditing."""

    name: str
    """Short stable identifier used in storage (``source`` columns) and the data-lake path."""
