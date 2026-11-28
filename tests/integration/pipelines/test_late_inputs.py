"""A late tape must refresh already computed dates within the catch-up horizon."""

import datetime as dt

import pytest
from sqlalchemy import delete, update

from bonds.curves import GSEC_PAR
from bonds.pipelines.catchup import derived_days
from bonds.storage import Database, IngestionRun, YieldCurve

pytestmark = pytest.mark.integration


def test_late_inputs_revisit_only_overlapping_products() -> None:
    db = Database()
    db.create_all()
    monday = dt.date(2099, 6, 1)
    assert monday.weekday() == 0
    prior, tuesday, friday = (monday + dt.timedelta(days=n) for n in (-1, 1, 4))
    built = dt.datetime.now(dt.UTC) + dt.timedelta(days=36500)
    audit: list[IngestionRun] = []

    def add(dataset: str, day: dt.date, *, later: bool, status: str = "success") -> None:
        when = built + dt.timedelta(hours=1 if later else 0)
        audit.append(
            IngestionRun(
                source=dataset.split(".")[0],
                dataset=dataset,
                run_date=day,
                started_at=when,
                finished_at=when,
                status=status,
                rows_ingested=1,
            )
        )

    for day in (prior, monday, tuesday, friday):
        for ds in ("derived.liquidity", "derived.spread_matrix"):
            add(ds, day, later=False)
    add("nse.corp_trades_ts", friday, later=True)  # window starts on Monday
    add("ccil.trades", prior, later=True)  # Sunday's liquidity only
    add("fbil.curve.gsec", prior, later=False)  # present before computation
    add("bse.corp_trades", prior, later=True, status="skipped")
    par = YieldCurve(curve=GSEC_PAR, quote_date=prior, tenor_years=1, source="test-late-input")
    try:
        with db.session() as session:
            session.add_all(audit)
            session.add(par)
        assert derived_days(db, "derived.spread_matrix", as_of=friday, max_gap_days=8) == [
            monday,
            tuesday,
            friday,
        ]
        assert derived_days(db, "derived.liquidity", as_of=friday, max_gap_days=8) == [
            prior,
            monday,
            tuesday,
            friday,
        ]
        assert derived_days(db, "derived.liquidity", as_of=friday, max_gap_days=1) == [friday]
        # A late base curve also invalidates Sunday's grid. Rebuilding it clears the flag.
        curve = next(row for row in audit if row.dataset == "fbil.curve.gsec")
        sunday_grid = next(
            row for row in audit if row.dataset == "derived.spread_matrix" and row.run_date == prior
        )
        with db.session() as session:
            session.execute(
                update(IngestionRun)
                .where(IngestionRun.id == curve.id)
                .values(finished_at=built + dt.timedelta(hours=2))
            )
        assert prior in derived_days(db, "derived.spread_matrix", as_of=friday, max_gap_days=8)
        with db.session() as session:
            rebuilt = built + dt.timedelta(hours=3)
            session.execute(
                update(IngestionRun)
                .where(IngestionRun.id == sunday_grid.id)
                .values(started_at=rebuilt, finished_at=rebuilt)
            )
        assert prior not in derived_days(db, "derived.spread_matrix", as_of=friday, max_gap_days=8)
    finally:
        with db.session() as session:
            session.execute(delete(YieldCurve).where(YieldCurve.id == par.id))
            session.execute(
                delete(IngestionRun).where(IngestionRun.id.in_([r.id for r in audit if r.id]))
            )
