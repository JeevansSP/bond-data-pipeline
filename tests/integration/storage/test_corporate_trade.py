"""Exercise window replacement and rollback on the psycopg COPY path."""

import datetime as dt

import pytest
from psycopg.errors import CheckViolation
from sqlalchemy import delete, select

from bonds.models import CorporateTradeRecord
from bonds.storage import CorporateTrade, Database
from bonds.storage.repositories import CorporateTradeRepository

pytestmark = pytest.mark.integration


def test_copy_preserves_rows_and_rolls_back_failed_replacement() -> None:
    db = Database()
    db.create_all()
    day = dt.date(2026, 11, 19)
    source = "test-copy"
    row = CorporateTradeRecord(
        isin="INE229U07186",
        trade_date=day,
        source=source,
        trade_time=dt.datetime(2026, 11, 19, 11, 0),
        price=101.5,
        remarks="line\nwith\ttab, slash\\ and ₹",
    )
    outside = row.model_copy(update={"trade_date": day - dt.timedelta(days=1)})
    try:
        with db.session() as session:
            repo = CorporateTradeRepository(session)
            assert repo.replace_window(source, day, day, [row, row, outside]) == 2
        with pytest.raises(ValueError, match="received"), db.session() as session:
            CorporateTradeRepository(session).replace_window(
                source, day, day, [row, row.model_copy(update={"source": "other"})]
            )
        # This fails at the final INSERT after the changed day's DELETE.
        with pytest.raises(CheckViolation), db.session() as session:
            CorporateTradeRepository(session).replace_window(
                source, day, day, [row.model_copy(update={"price": -1.0})]
            )
        with db.session() as session:
            rows = list(
                session.scalars(select(CorporateTrade).where(CorporateTrade.source == source))
            )
            assert len(rows) == 2
            for stored in rows:
                assert {k: getattr(stored, k) for k in row.model_dump()} == row.model_dump()
            assert CorporateTradeRepository(session).replace_window(source, day, day, [row]) == 1
    finally:
        with db.session() as session:
            session.execute(delete(CorporateTrade).where(CorporateTrade.source == source))


def test_reordered_and_corrected_window_keeps_only_unchanged_day_ids() -> None:
    db = Database()
    db.create_all()
    start = dt.date(2026, 11, 16)
    middle = start + dt.timedelta(days=1)
    end = middle + dt.timedelta(days=1)
    source = "test-copy-delta"
    first = CorporateTradeRecord(isin="INE229U07186", source=source, trade_date=start, price=100.0)
    another = first.model_copy(update={"price": 101.0})
    second = first.model_copy(update={"trade_date": middle})
    last = first.model_copy(update={"trade_date": end})

    def stored() -> list[tuple[int, dt.date, float | None]]:
        with db.session() as s:
            return [
                tuple(r)
                for r in s.execute(
                    select(CorporateTrade.id, CorporateTrade.trade_date, CorporateTrade.price)
                    .where(CorporateTrade.source == source)
                    .order_by(CorporateTrade.id)
                )
            ]

    try:
        with db.session() as session:
            assert (
                CorporateTradeRepository(session).replace_window(
                    source, start, end, [first, another, second, second, last]
                )
                == 5
            )
        original = stored()
        with db.session() as session:
            repo = CorporateTradeRepository(session)
            assert repo.replace_window(source, start, end, [another, first, second]) == 3
            assert repo.replace_window(source, start, end, [first, another, second]) == 3
        resulting = stored()
        assert resulting[:2] == original[:2]
        assert len(resulting) == 3
        assert resulting[2][0] > original[-1][0]
        assert resulting[2][1:] == (middle, 100.0)
    finally:
        with db.session() as session:
            session.execute(delete(CorporateTrade).where(CorporateTrade.source == source))
