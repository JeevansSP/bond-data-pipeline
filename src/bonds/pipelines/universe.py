"""Universe pipeline (pillar 1 + 2): upsert the securities master and track attribute changes.

For a snapshot date it streams every security from a source (BondCentral), upserts identity/​
reference fields into ``securities`` (advancing ``last_seen``), and records changed trackable
attributes (e.g. credit rating) into ``security_attribute_history`` (SCD-2).

Idempotent: re-running a date refreshes rows and records no spurious attribute changes.
"""

from __future__ import annotations

import datetime as dt
from collections.abc import Iterator
from typing import Protocol

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from bonds.logging import get_logger
from bonds.models import SecurityRecord
from bonds.pipelines.base import PipelineResult, execute_run, persist_file_metrics
from bonds.quality import QualityInspector
from bonds.sources.base import DataUnavailable, SourceUnreachable
from bonds.sources.bondcentral import BondCentralSource
from bonds.storage import Database
from bonds.storage.repositories import SecurityRepository
from bonds.storage.schema import IngestionRun

logger = get_logger(__name__)

# How old the last good snapshot may be before an upstream outage fails the run. The universe is
# reference data (ratings, status, coupon terms) that changes slowly, so a host that is down for
# a few days costs little: the run records SKIPPED and keeps the previous snapshot. BondCentral
# was down from 2026-11-03 for over a week, and failing every nightly run for it hid the other
# 13 stages' successes and froze ``last-success.txt``. Past this age the data is stale enough
# that someone must look, so the outage fails the run again.
MAX_STALE_DAYS: int = 14

# Attributes surfaced by connectors that we track over time (SCD-2). A record carrying ``None``
# for an attribute records a *withdrawal* iff the open row was set by the same source (a rating
# withdrawn, a status removed); ISINs with no history and no value record nothing, so day-1 does
# not flood the table with "unrated" rows. See ``_apply_scd2``.
TRACKED_ATTRIBUTES: tuple[str, ...] = (
    # BondCentral
    "credit_rating",
    "credit_rating_agency",
    "credit_rating_date",
    "security_status",
    "secured_unsecured",
    # CDSL (change over time / per snapshot)
    "amount_outstanding_cr",
    "amount_issued_cr",
    "payment_frequency",
    "issuance_date",
    "embedded_option",
)


class UniverseFetcher(Protocol):
    """The slice of a source connector this pipeline depends on."""

    @property
    def name(self) -> str:
        """Stable source identifier (read-only; connectors declare it ``Final``)."""
        ...

    def iter_records(
        self, as_of: dt.date, *, size: int = ..., max_pages: int | None = ...
    ) -> Iterator[SecurityRecord]:
        """Yield universe securities for a snapshot date."""
        ...


class UniversePipeline:
    """Ingest a securities-master universe into ``securities`` + attribute history."""

    def __init__(
        self,
        database: Database,
        source: UniverseFetcher | None = None,
        *,
        max_stale_days: int = MAX_STALE_DAYS,
    ) -> None:
        self._db = database
        self._source = source or BondCentralSource()
        self._max_stale_days = max_stale_days

    def run(self, as_of: dt.date, *, max_pages: int | None = None) -> PipelineResult:
        """Upsert the full universe as of ``as_of``.

        Args:
            as_of: Snapshot date.
            max_pages: Optional page cap passed through to the source (smoke runs).

        An unreachable source host records SKIPPED while the last successful snapshot is at most
        ``max_stale_days`` old, and FAILED after that (or when there was never one).
        """
        dataset = f"{self._source.name}.universe"

        def work(session: Session) -> int:
            try:
                records = list(self._source.iter_records(as_of, max_pages=max_pages))
            except SourceUnreachable as exc:
                self._tolerate_outage(session, dataset, as_of, exc)
                raise  # stale: the outage is no longer tolerable -> FAILED
            # Quality + reconciliation run first: reconciliation compares against the row a
            # *different* source last wrote, before this upsert overwrites it.
            QualityInspector(
                session, source=self._source.name, dataset=dataset, run_date=as_of
            ).inspect_universe(records)
            securities = SecurityRepository(session)
            rows = securities.upsert_many(records, seen_on=as_of)
            self._record_attributes(securities, records, effective=as_of)
            persist_file_metrics(
                session, self._source, source=self._source.name, dataset=dataset, run_date=as_of
            )
            return rows

        return execute_run(
            self._db, source=self._source.name, dataset=dataset, run_date=as_of, work=work
        )

    def _tolerate_outage(
        self, session: Session, dataset: str, as_of: dt.date, exc: SourceUnreachable
    ) -> None:
        """Raise :class:`DataUnavailable` (-> SKIPPED) if the last good snapshot is still fresh."""
        last_ok = session.execute(
            select(func.max(IngestionRun.run_date)).where(
                IngestionRun.source == self._source.name,
                IngestionRun.dataset == dataset,
                IngestionRun.status == "success",
                IngestionRun.run_date <= as_of,
            )
        ).scalar_one_or_none()
        age = (as_of - last_ok).days if last_ok is not None else None
        logger.warning(
            "universe.source_unreachable",
            dataset=dataset,
            last_success=last_ok.isoformat() if last_ok else None,
            age_days=age,
            max_stale_days=self._max_stale_days,
        )
        if age is not None and age <= self._max_stale_days:
            raise DataUnavailable(
                f"{exc}; keeping the {last_ok} snapshot ({age} of {self._max_stale_days} "
                "days allowed)"
            ) from exc

    def _record_attributes(
        self, repo: SecurityRepository, records: list[SecurityRecord], *, effective: dt.date
    ) -> int:
        total = 0
        for attribute in TRACKED_ATTRIBUTES:
            # None values are included: they close a same-source open row (withdrawal) and are
            # otherwise no-ops, so an absent-from-this-source attribute is never clobbered.
            values = {r.isin: r.attributes.get(attribute) for r in records}
            total += repo.record_attribute_bulk(
                attribute, values, effective=effective, source=self._source.name
            )
        return total
