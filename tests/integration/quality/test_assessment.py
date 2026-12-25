"""Integration tests for the DB-wide assessment (needs Postgres)."""

from __future__ import annotations

import datetime as dt
from collections.abc import Iterator

import pytest
from sqlalchemy import Connection, delete, insert

from bonds.models import TradeRecord
from bonds.quality.assessment import check_referential_integrity, run_assessment
from bonds.quality.checks import Level
from bonds.storage import Database
from bonds.storage.repositories import TradeRepository
from bonds.storage.schema import CorporateTrade, EtlFileMetric, Trade, Valuation, YieldCurve

pytestmark = pytest.mark.integration

ORPHAN_ISIN = "INASSESS0001"  # sentinel corp trade with no securities row


@pytest.fixture
def db() -> Iterator[Database]:
    database = Database()
    database.create_all()

    def _clean() -> None:
        with database.session() as s:
            s.execute(delete(Trade).where(Trade.isin == ORPHAN_ISIN))

    _clean()
    yield database
    _clean()


def test_run_assessment_returns_all_dimensions_no_error(db: Database) -> None:
    report = run_assessment(db)
    assert set(report.groups) == {
        "Uniqueness",
        "Referential integrity",
        "Completeness",
        "Consistency",
        "Cross-source reconciliation",
        "Freshness",
        "Derived products",
    }
    assert not report.has_error  # the loaded warehouse is clean


def test_referential_check_catches_orphan_corp_trade(db: Database) -> None:
    with db.session() as s:
        TradeRepository(s).upsert_many(
            [
                TradeRecord(
                    isin=ORPHAN_ISIN,
                    trade_date=dt.date(2026, 7, 17),
                    source="nse",
                    segment="otctrades_listed",
                    ltp=101.0,
                )
            ]
        )
    with db.engine.connect() as conn:
        checks = {c.name: c for c in check_referential_integrity(conn)}
    orphan = checks["orphan_corp_trades"]
    assert orphan.observed is not None and orphan.observed >= 1
    assert orphan.level is Level.WARN and not orphan.passed
    # a corporate orphan must NOT trip the sovereign ERROR check
    assert checks["orphan_sovereign_trades"].passed


def test_consistency_checks_report(db: Database) -> None:
    from bonds.quality.assessment import check_consistency

    with db.engine.connect() as conn:
        checks = {c.name: c for c in check_consistency(conn)}
    assert set(checks) == {
        "zero_coupon_contradiction",
        "strips_with_nonzero_coupon",
        "interest_type_noncanonical",
        "implausible_trade_yields",
        "matured_but_status_active",
        "coupon_above_25pct",
        "curve_sparse_days",
        "corp_trade_price_scale_outliers",
        "corp_trade_extreme_yields",
        "sdl_issuer_noncanonical",
        "sovereign_instrument_isin_mismatch",
    }
    # INFO rows are observations and always pass.
    assert checks["matured_but_status_active"].passed
    assert checks["coupon_above_25pct"].passed
    assert checks["corp_trade_price_scale_outliers"].passed
    assert checks["corp_trade_extreme_yields"].passed
    # Regression guards for the interest_type/coupon normalization: presence + level only —
    # their passed status depends on whether the repair migration has been applied.
    assert checks["strips_with_nonzero_coupon"].level is Level.ERROR
    assert checks["interest_type_noncanonical"].level is Level.ERROR


def test_completeness_checks_include_sovereign_face_value(db: Database) -> None:
    from bonds.quality.assessment import check_completeness

    with db.engine.connect() as conn:
        checks = {c.name: c for c in check_completeness(conn)}
    assert "sovereign_missing_face_value" in checks
    assert checks["sovereign_missing_face_value"].level is Level.WARN


@pytest.fixture
def dated_series(db: Database) -> Iterator[Connection]:
    """Give freshness checks all six series and one lagging source, rolled back on close."""
    day = dt.date(2099, 6, 1)
    with db.engine.connect() as conn:
        conn.execute(
            insert(Valuation).values(
                isin=ORPHAN_ISIN, quote_date=day, source="test", instrument_type="GSEC"
            )
        )
        conn.execute(
            insert(YieldCurve).values(curve="test", quote_date=day, tenor_years=1, source="test")
        )
        for source in ("ccil", "nse_cbm"):
            conn.execute(
                insert(Trade).values(
                    isin=ORPHAN_ISIN, trade_date=day, source=source, segment="test"
                )
            )
        for source in ("bse", "nse"):
            trade_day = day - dt.timedelta(days=14) if source == "bse" else day
            conn.execute(
                insert(CorporateTrade).values(isin=ORPHAN_ISIN, trade_date=trade_day, source=source)
            )
        yield conn


def test_freshness_catches_a_series_that_falls_behind(dated_series: Connection) -> None:
    from bonds.quality.assessment import check_freshness

    checks = {c.name: c for c in check_freshness(dated_series)}
    assert not checks["stale_series_corp_trades_bse"].passed
    assert checks["stale_series_corp_trades_bse"].observed == 14
    # One check per daily series, plus the high-water mark and the empty-successful-day checks.
    assert "warehouse_high_water_mark" in checks
    assert {
        "stale_series_valuations",
        "stale_series_yield_curves",
        "stale_series_trades_ccil",
        "stale_series_trades_nse_cbm",
        "stale_series_corp_trades_nse",
        "stale_series_corp_trades_bse",
    } <= set(checks)
    # The lag is measured against the newest date anywhere in the warehouse, so a machine that
    # was off for a week does not light up every series — only one that fell behind its siblings.
    assert all(c.observed is not None and c.observed >= 0 for c in checks.values())


def test_empty_successful_day_check_is_defined_per_date_series(dated_series: Connection) -> None:
    from bonds.quality.assessment import check_freshness

    names = {c.name for c in check_freshness(dated_series)}
    assert {
        "empty_successful_days_ccil_trades",
        "empty_successful_days_nse_cbm_trades",
        "empty_successful_days_bse_corp_trades",
    } <= names


@pytest.mark.parametrize(
    ("pulls", "age", "passed"),
    [
        # Unchanged for 8 days: one past the limit.
        ([(1, 900), (5, 900), (9, 900)], 8, False),
        # Exactly at the limit.
        ([(1, 900), (8, 900)], 7, True),
        # A pull that lost pages and then reverted is not new data.
        ([(1, 900), (8, 850), (9, 900)], 8, False),
        # New content resets the age.
        ([(1, 900), (9, 950)], 0, True),
    ],
)
def test_freshness_catches_an_unchanged_bondcentral_snapshot(
    dated_series: Connection, pulls: list[tuple[int, int]], age: int, passed: bool
) -> None:
    from bonds.quality.assessment import check_freshness

    for day, size in pulls:
        dated_series.execute(
            insert(EtlFileMetric).values(
                source="bondcentral",
                dataset="bondcentral.universe",
                run_date=dt.date(2099, 6, day),
                artifact="universe",
                bytes_downloaded=size,
                rows_extracted=size // 10,
            )
        )
    check = {c.name: c for c in check_freshness(dated_series)}["unchanged_snapshot_bondcentral"]
    assert check.level is Level.WARN
    assert check.observed == age
    assert check.passed is passed
