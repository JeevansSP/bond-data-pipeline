"""Command-line interface for the bonds pipeline (``uv run bonds ...``)."""

from __future__ import annotations

import datetime as dt
from collections import Counter
from enum import StrEnum
from itertools import pairwise
from typing import Annotated
from zoneinfo import ZoneInfo

import typer
from rich.console import Console
from rich.progress import (
    BarColumn,
    MofNCompleteColumn,
    Progress,
    SpinnerColumn,
    TextColumn,
    TimeElapsedColumn,
)
from rich.table import Table

from bonds import __version__
from bonds.calendar import business_days
from bonds.config import get_settings
from bonds.logging import configure_logging, get_logger
from bonds.pipelines import (
    BseCorporateTradePipeline,
    LiquidityPipeline,
    NseBondReportPipeline,
    NseCorporateTradePipeline,
    PipelineResult,
    PublicIssuePipeline,
    RbiAuctionPipeline,
    RbiAuctionResultPipeline,
    RunStatus,
    SovereignValuationPipeline,
    SpreadMatrixPipeline,
    TradePipeline,
    UniversePipeline,
    YieldCurvePipeline,
)
from bonds.pipelines.catchup import DEFAULT_MAX_GAP_DAYS, catch_up
from bonds.pipelines.enrichment import EnrichmentPipeline
from bonds.pipelines.spread_matrix import DEFAULT_LOOKBACK_DAYS
from bonds.pipelines.suite import StepOutcome, default_suite, summarize
from bonds.pipelines.universe import UniverseFetcher
from bonds.quality.assessment import AssessmentReport, run_assessment
from bonds.quality.checks import Level
from bonds.sources.bondcentral import BondCentralSource
from bonds.sources.ccil_historical import CcilHistoricalTradesSource, derive_securities
from bonds.sources.cdsl import CdslSource
from bonds.sources.nse import NseSource
from bonds.sources.nse import derive_securities as derive_nse_securities
from bonds.sources.nse_cbm import NseCbmDailySource
from bonds.storage import Database
from bonds.storage.bondcentral_pages import compact_snapshot, snapshot_dirs

app = typer.Typer(add_completion=False, help="Indian bond market data pipelines.")
db_app = typer.Typer(help="Database bootstrap/maintenance.")
lake_app = typer.Typer(help="Raw data lake maintenance.")
ingest_app = typer.Typer(help="Run ingestion pipelines.")
dq_app = typer.Typer(help="Data-quality assessment.")
app.add_typer(db_app, name="db")
app.add_typer(lake_app, name="lake")
app.add_typer(ingest_app, name="ingest")
app.add_typer(dq_app, name="dq")

logger = get_logger("bonds.cli")

_IST = ZoneInfo("Asia/Kolkata")


def _today() -> dt.date:
    """Today on the Indian market clock.

    NOT UTC, which is still *yesterday* between 00:00 and 05:30 IST (e.g. a machine booting
    at 01:00 IST triggering RunAtLoad).
    """
    return dt.datetime.now(_IST).date()


def _day(as_of: dt.datetime | None) -> dt.date:
    """Resolve an optional ``--as-of`` option to a date, defaulting to IST-today."""
    return as_of.date() if as_of else _today()


def _date_range(start: dt.datetime, end: dt.datetime) -> tuple[dt.date, dt.date]:
    """Validate a backfill range, failing with a clean CLI error instead of a traceback."""
    if start.date() > end.date():
        raise typer.BadParameter(f"--start {start.date()} is after --end {end.date()}")
    return start.date(), end.date()


def _init_logging() -> None:
    settings = get_settings()
    configure_logging(level=settings.log_level, json=settings.log_json)


@app.command()
def version() -> None:
    """Print the package version."""
    typer.echo(__version__)


@lake_app.command("compact-bondcentral")
def compact_bondcentral(
    apply: Annotated[
        bool, typer.Option("--apply", help="Share byte-identical pages on disk.")
    ] = False,
    before: Annotated[
        dt.datetime | None,
        typer.Option(formats=["%Y-%m-%d"], help="Exclusive snapshot cutoff (default today, IST)."),
    ] = None,
) -> None:
    """Preview or apply lossless hard-link compaction to older BondCentral snapshots."""
    root = get_settings().data_dir / "raw" / BondCentralSource.name
    total_pages = total_bytes = 0
    for old, current in pairwise(snapshot_dirs(root, before=_day(before))):
        pages, size = compact_snapshot(old, current, apply=apply)
        total_pages += pages
        total_bytes += size
    action = "Shared" if apply else "Can share"
    typer.echo(f"{action} {total_pages:,} duplicate pages ({total_bytes / 2**30:.2f} GiB).")


@db_app.command("init")
def db_init() -> None:
    """Create all tables (local bootstrap; Alembic migrations are the source of truth)."""
    _init_logging()
    Database().create_all()
    typer.echo("✔ schema created")


_VERDICT = {
    (Level.ERROR, False): "[bold red]✗ ERROR[/]",
    (Level.WARN, False): "[yellow]⚠ WARN[/]",
    # INFO rows are observations, not enforced checks — render dim either way (a failed INFO
    # must not fall through to a green "✓ pass").
    (Level.INFO, True): "[dim]· info[/]",
    (Level.INFO, False): "[dim]· info[/]",
}


def _render_assessment(console: Console, report: AssessmentReport) -> None:
    for dimension, checks in report.groups.items():
        table = Table(title=dimension, title_style="bold", title_justify="left")
        table.add_column("Check")
        table.add_column("Verdict")
        table.add_column("Observed", justify="right")
        table.add_column("Detail", style="dim")
        for c in checks:
            verdict = _VERDICT.get((c.level, c.passed), "[green]✓ pass[/]")
            obs = "" if c.observed is None else f"{c.observed:,.4g}"
            table.add_row(c.name, verdict, obs, c.detail or "")
        console.print(table)


@dq_app.command("assess")
def dq_assess() -> None:
    """Run the full database-wide data-quality assessment (exit 1 on any ERROR)."""
    _init_logging()
    console = Console()
    report = run_assessment(Database())
    _render_assessment(console, report)
    errors = sum(1 for c in report.checks if c.level is Level.ERROR and not c.passed)
    warns = sum(1 for c in report.checks if c.level is Level.WARN and not c.passed)
    style = "bold red" if errors else ("yellow" if warns else "bold green")
    console.print(f"[{style}]{errors} error(s), {warns} warning(s)[/]")
    if errors:
        raise typer.Exit(code=1)


def _summarise(results: list[PipelineResult], *, label: str) -> None:
    counts = Counter(r.status for r in results)
    total_rows = sum(r.rows for r in results)
    typer.echo(
        f"{label}: {counts.get(RunStatus.SUCCESS, 0)} ok, "
        f"{counts.get(RunStatus.SKIPPED, 0)} skipped, "
        f"{counts.get(RunStatus.FAILED, 0)} failed, {total_rows} rows"
    )
    if counts.get(RunStatus.FAILED, 0):
        raise typer.Exit(code=1)


def _status_text(o: StepOutcome) -> str:
    if o.has_failure:
        return f"[bold red]✗ {o.failed} failed[/] · {o.rows} rows"
    if o.skipped and not o.ok:
        return f"[yellow]⊘ skipped[/] · {o.rows} rows"
    return f"[bold green]✓ {o.ok} ok[/] · {o.rows} rows"


def _print_summary(console: Console, day: dt.date, outcomes: dict[str, StepOutcome]) -> None:
    table = Table(title=f"Ingest summary · {day.isoformat()}", title_style="bold")
    table.add_column("Stage")
    table.add_column("Result")
    table.add_column("Rows", justify="right")
    for label, o in outcomes.items():
        table.add_row(label, _status_text(o), f"{o.rows:,}")
    total_rows = sum(o.rows for o in outcomes.values())
    failed = sum(o.failed for o in outcomes.values())
    table.add_section()
    verdict = "[bold red]FAILURES[/]" if failed else "[bold green]all clean[/]"
    table.add_row("[bold]Total", verdict, f"[bold]{total_rows:,}")
    console.print(table)


@ingest_app.command("all")
def ingest_all(
    as_of: Annotated[
        dt.datetime | None,
        typer.Option(formats=["%Y-%m-%d"], help="Business date (default: today)."),
    ] = None,
    max_universe_pages: Annotated[
        int | None,
        typer.Option(help="Cap BondCentral universe pages (smoke run; omit for full)."),
    ] = None,
) -> None:
    """Run the full daily ingest suite (all sources) with a live progress TUI."""
    # Quiet logs so structlog output doesn't garble the live display.
    configure_logging(level="WARNING", json=get_settings().log_json)
    day = _day(as_of)
    console = Console()
    steps = default_suite(Database(), day, max_universe_pages=max_universe_pages)
    outcomes: dict[str, StepOutcome] = {}

    console.rule(f"[bold]Indian bond pipeline · {day.isoformat()}")
    with Progress(
        SpinnerColumn(),
        TextColumn("[bold]{task.description}"),
        BarColumn(bar_width=None),
        MofNCompleteColumn(),
        TextColumn("{task.fields[status]}"),
        TimeElapsedColumn(),
        console=console,
    ) as progress:
        task_ids = {
            s.label: progress.add_task(s.label, total=1, start=False, status="[dim]pending")
            for s in steps
        }
        for step in steps:
            tid = task_ids[step.label]
            progress.start_task(tid)
            progress.update(tid, status="[yellow]running…")
            outcome = summarize(step.run())
            outcomes[step.label] = outcome
            progress.update(tid, completed=1, status=_status_text(outcome))

    _print_summary(console, day, outcomes)
    if any(o.has_failure for o in outcomes.values()):
        raise typer.Exit(code=1)


@ingest_app.command("catch-up")
def ingest_catch_up(
    as_of: Annotated[
        dt.datetime | None,
        typer.Option(formats=["%Y-%m-%d"], help="Target date (default: today)."),
    ] = None,
    max_gap_days: Annotated[
        int,
        typer.Option(
            min=0, help="Cap how many days back a gap-fill reaches (runaway-backfill guard)."
        ),
    ] = DEFAULT_MAX_GAP_DAYS,
) -> None:
    """Self-healing daily run for schedulers: gap-fill missed date-series days + refresh snapshots.

    Idempotent — safe to run twice a day or after the machine was offline for several days.
    """
    _init_logging()
    day = _day(as_of)
    report = catch_up(Database(), as_of=day, max_gap_days=max_gap_days)
    outcomes = {label: summarize(results) for label, results in report.groups.items()}
    _print_summary(Console(), day, outcomes)
    if any(o.has_failure for o in outcomes.values()):
        raise typer.Exit(code=1)


class UniverseSource(StrEnum):
    """Selectable universe source connectors."""

    bondcentral = "bondcentral"
    cdsl = "cdsl"


@ingest_app.command("universe")
def ingest_universe(
    source: Annotated[
        UniverseSource,
        typer.Option(help="Universe source connector."),
    ] = UniverseSource.bondcentral,
    as_of: Annotated[
        dt.datetime | None,
        typer.Option(
            formats=["%Y-%m-%d"],
            help="Snapshot date. BondCentral: default today. CDSL: a 31-Mar/30-Sep report date.",
        ),
    ] = None,
    max_pages: Annotated[
        int | None,
        typer.Option(help="Cap pages fetched (BondCentral smoke run; ignored for CDSL)."),
    ] = None,
) -> None:
    """Upsert a securities-master universe + attribute history (BondCentral or CDSL)."""
    _init_logging()
    day = _day(as_of)
    connector: UniverseFetcher = (
        CdslSource() if source is UniverseSource.cdsl else BondCentralSource()
    )
    result = UniversePipeline(Database(), source=connector).run(day, max_pages=max_pages)
    _summarise([result], label=f"universe[{source.value}] {day.isoformat()}")


@ingest_app.command("public-issues")
def ingest_public_issues(
    as_of: Annotated[
        dt.datetime | None,
        typer.Option(formats=["%Y-%m-%d"], help="Snapshot date (default: today)."),
    ] = None,
) -> None:
    """Ingest the SEBI corporate-bond public-issue calendar."""
    _init_logging()
    day = _day(as_of)
    result = PublicIssuePipeline(Database()).run(day)
    _summarise([result], label=f"public-issues {day.isoformat()}")


@ingest_app.command("nse-trades")
def ingest_nse_trades(
    as_of: Annotated[
        dt.datetime | None,
        typer.Option(formats=["%Y-%m-%d"], help="Snapshot date (default: today)."),
    ] = None,
) -> None:
    """Ingest NSE corporate-bond trades (latest session; forward capture)."""
    _init_logging()
    day = _day(as_of)
    result = TradePipeline(
        Database(),
        source=NseSource(),
        derive_securities=derive_nse_securities,
    ).run(day)
    _summarise([result], label=f"nse-trades {day.isoformat()}")


@ingest_app.command("ccil-trades")
def ingest_ccil_trades(
    as_of: Annotated[
        dt.datetime | None,
        typer.Option(formats=["%Y-%m-%d"], help="Trade date (default: today)."),
    ] = None,
) -> None:
    """Ingest CCIL NDS-OM historical trades (G-Sec/SDL/T-Bill) for a date."""
    _init_logging()
    day = _day(as_of)
    result = TradePipeline(
        Database(), source=CcilHistoricalTradesSource(), derive_securities=derive_securities
    ).run(day)
    _summarise([result], label=f"ccil-trades {day.isoformat()}")


@ingest_app.command("ccil-trades-backfill")
def ingest_ccil_trades_backfill(
    start: Annotated[dt.datetime, typer.Option(formats=["%Y-%m-%d"], help="Start (inclusive).")],
    end: Annotated[dt.datetime, typer.Option(formats=["%Y-%m-%d"], help="End (inclusive).")],
) -> None:
    """Backfill CCIL NDS-OM trades across a date range (Mon-Sat; holidays return 0 rows)."""
    _init_logging()
    first, last = _date_range(start, end)
    db = Database()
    source = CcilHistoricalTradesSource()
    pipeline = TradePipeline(db, source=source, derive_securities=derive_securities)
    results = [pipeline.run(day) for day in business_days(first, last)]
    if not results:
        typer.echo(f"ccil-backfill {first}..{last}: no business days in range — nothing to do")
        return
    _summarise(results, label=f"ccil-backfill {first}..{last}")


@ingest_app.command("enrich-securities")
def ingest_enrich_securities(
    limit: Annotated[
        int | None,
        typer.Option(help="Max securities to enrich this run (omit for all missing coupons)."),
    ] = None,
) -> None:
    """Fill missing coupon/maturity/issuer on securities from BondCentral (coalesce, gap-fill)."""
    _init_logging()
    day = _today()
    result = EnrichmentPipeline(Database()).run(day, limit=limit)
    _summarise([result], label=f"enrich-securities {day.isoformat()}")


@ingest_app.command("rbi-auctions")
def ingest_rbi_auctions(
    as_of: Annotated[
        dt.datetime | None,
        typer.Option(formats=["%Y-%m-%d"], help="Snapshot date (default: today)."),
    ] = None,
) -> None:
    """Ingest the RBI sovereign auction calendar (recent auctions + dates + links)."""
    _init_logging()
    day = _day(as_of)
    result = RbiAuctionPipeline(Database()).run(day)
    _summarise([result], label=f"rbi-auctions {day.isoformat()}")


@ingest_app.command("sovereign-valuation")
def ingest_sovereign_valuation(
    date: Annotated[
        dt.datetime | None,
        typer.Option(formats=["%Y-%m-%d"], help="Business date (default: today)."),
    ] = None,
) -> None:
    """Ingest FBIL G-Sec/SDL price & YTM for a single date."""
    _init_logging()
    day = _day(date)
    results = SovereignValuationPipeline(Database()).run_date(day)
    _summarise(results, label=f"sovereign-valuation {day.isoformat()}")


@ingest_app.command("sovereign-valuation-backfill")
def backfill_sovereign_valuation(
    start: Annotated[
        dt.datetime, typer.Option(formats=["%Y-%m-%d"], help="Start date (inclusive).")
    ],
    end: Annotated[dt.datetime, typer.Option(formats=["%Y-%m-%d"], help="End date (inclusive).")],
) -> None:
    """Backfill FBIL sovereign valuations across a date range (Mon-Sat; holidays auto-skip)."""
    _init_logging()
    first, last = _date_range(start, end)
    results = SovereignValuationPipeline(Database()).backfill(first, last)
    if not results:
        typer.echo(f"backfill {first}..{last}: no business days in range — nothing to do")
        return
    _summarise(results, label=f"backfill {first}..{last}")


@ingest_app.command("yield-curves")
def ingest_yield_curves(
    date: Annotated[
        dt.datetime | None,
        typer.Option(formats=["%Y-%m-%d"], help="Business date (default: today)."),
    ] = None,
) -> None:
    """Ingest FBIL yield curves (G-Sec Par Yield, GOI ZCYC, SDL ZCYC) for a single date."""
    _init_logging()
    day = _day(date)
    results = YieldCurvePipeline(Database()).run_date(day)
    _summarise(results, label=f"yield-curves {day.isoformat()}")


@ingest_app.command("yield-curves-backfill")
def backfill_yield_curves(
    start: Annotated[
        dt.datetime, typer.Option(formats=["%Y-%m-%d"], help="Start date (inclusive).")
    ],
    end: Annotated[dt.datetime, typer.Option(formats=["%Y-%m-%d"], help="End date (inclusive).")],
) -> None:
    """Backfill FBIL yield curves across a date range (lake-first; holidays auto-skip)."""
    _init_logging()
    first, last = _date_range(start, end)
    results = YieldCurvePipeline(Database()).backfill(first, last)
    if not results:
        typer.echo(f"backfill {first}..{last}: no business days in range — nothing to do")
        return
    _summarise(results, label=f"yield-curves backfill {first}..{last}")


@ingest_app.command("nse-bond-report")
def ingest_nse_bond_report(
    date: Annotated[
        dt.datetime | None,
        typer.Option(formats=["%Y-%m-%d"], help="Business date (default: today)."),
    ] = None,
) -> None:
    """Ingest the NSE corporate bond report (day count, coupon dates, rating) for one date."""
    _init_logging()
    day = _day(date)
    result = NseBondReportPipeline(Database()).run_date(day)
    _summarise([result], label=f"nse-bond-report {day.isoformat()}")


@ingest_app.command("nse-bond-report-backfill")
def backfill_nse_bond_report(
    start: Annotated[
        dt.datetime, typer.Option(formats=["%Y-%m-%d"], help="Start date (inclusive).")
    ],
    end: Annotated[dt.datetime, typer.Option(formats=["%Y-%m-%d"], help="End date (inclusive).")],
) -> None:
    """Backfill the NSE bond report chronologically (SCD-2 needs date order; lake-first)."""
    _init_logging()
    first, last = _date_range(start, end)
    results = NseBondReportPipeline(Database()).backfill(first, last)
    if not results:
        typer.echo(f"backfill {first}..{last}: no business days in range — nothing to do")
        return
    _summarise(results, label=f"nse-bond-report backfill {first}..{last}")


@ingest_app.command("cbm-trades-backfill")
def backfill_cbm_trades(
    start: Annotated[
        dt.datetime, typer.Option(formats=["%Y-%m-%d"], help="Start date (inclusive).")
    ],
    end: Annotated[dt.datetime, typer.Option(formats=["%Y-%m-%d"], help="End date (inclusive).")],
) -> None:
    """Backfill NSE CBM daily trade summaries (per-ISIN, back to ~2008; lake-first)."""
    _init_logging()
    first, last = _date_range(start, end)
    pipeline = TradePipeline(Database(), source=NseCbmDailySource())
    results = [pipeline.run(day) for day in business_days(first, last)]
    if not results:
        typer.echo(f"backfill {first}..{last}: no business days in range — nothing to do")
        return
    _summarise(results, label=f"cbm-trades backfill {first}..{last}")


@ingest_app.command("corporate-trades")
def ingest_corporate_trades(
    date: Annotated[
        dt.datetime | None,
        typer.Option(formats=["%Y-%m-%d"], help="Business date (default: today)."),
    ] = None,
) -> None:
    """Ingest trade-level corporate trades (BSE day + NSE window) for a single date."""
    _init_logging()
    day = _day(date)
    database = Database()
    results = [
        BseCorporateTradePipeline(database).run_date(day),
        NseCorporateTradePipeline(database).run_date(day),
    ]
    _summarise(results, label=f"corporate-trades {day.isoformat()}")


@ingest_app.command("corporate-trades-backfill")
def backfill_corporate_trades(
    start: Annotated[
        dt.datetime, typer.Option(formats=["%Y-%m-%d"], help="Start date (inclusive).")
    ],
    end: Annotated[dt.datetime, typer.Option(formats=["%Y-%m-%d"], help="End date (inclusive).")],
    exchange: Annotated[
        str, typer.Option(help="Which feed to backfill: bse, nse, or both.")
    ] = "both",
) -> None:
    """Backfill trade-level corporate trades (lake-first; holidays auto-skip)."""
    _init_logging()
    first, last = _date_range(start, end)
    database = Database()
    results: list[PipelineResult] = []
    if exchange in ("bse", "both"):
        results.extend(BseCorporateTradePipeline(database).backfill(first, last))
    if exchange in ("nse", "both"):
        results.extend(NseCorporateTradePipeline(database).backfill(first, last))
    if not results:
        typer.echo(f"backfill {first}..{last}: nothing to do (check --exchange)")
        return
    _summarise(results, label=f"corporate-trades backfill {first}..{last}")


@ingest_app.command("liquidity")
def ingest_liquidity(
    as_of: Annotated[
        dt.datetime | None,
        typer.Option(formats=["%Y-%m-%d"], help="As-of business date (default: today)."),
    ] = None,
) -> None:
    """Recompute per-ISIN traded-liquidity metrics (15-day cap + active-market verdicts)."""
    _init_logging()
    day = _day(as_of)
    result = LiquidityPipeline(Database()).run(day)
    _summarise([result], label=f"liquidity {day.isoformat()}")


@ingest_app.command("liquidity-backfill")
def backfill_liquidity(
    start: Annotated[
        dt.datetime, typer.Option(formats=["%Y-%m-%d"], help="Start date (inclusive).")
    ],
    end: Annotated[dt.datetime, typer.Option(formats=["%Y-%m-%d"], help="End date (inclusive).")],
) -> None:
    """Recompute liquidity metrics for every business day in a range (point-in-time history)."""
    _init_logging()
    first, last = _date_range(start, end)
    pipeline = LiquidityPipeline(Database())
    results = [pipeline.run(day) for day in business_days(first, last)]
    if not results:
        typer.echo(f"backfill {first}..{last}: no business days in range — nothing to do")
        return
    _summarise(results, label=f"liquidity backfill {first}..{last}")


@ingest_app.command("spread-matrix")
def ingest_spread_matrix(
    quote_date: Annotated[
        dt.datetime | None,
        typer.Option(formats=["%Y-%m-%d"], help="Quote date (default: today)."),
    ] = None,
    lookback_days: Annotated[
        int, typer.Option(help="Trailing window of prints per cell.")
    ] = DEFAULT_LOOKBACK_DAYS,
) -> None:
    """Recompute the trade-derived corporate spread matrix (rating x tenor)."""
    _init_logging()
    day = _day(quote_date)
    result = SpreadMatrixPipeline(Database(), lookback_days=lookback_days).run(day)
    _summarise([result], label=f"spread-matrix {day.isoformat()}")


@ingest_app.command("spread-matrix-backfill")
def backfill_spread_matrix(
    start: Annotated[
        dt.datetime, typer.Option(formats=["%Y-%m-%d"], help="Start date (inclusive).")
    ],
    end: Annotated[dt.datetime, typer.Option(formats=["%Y-%m-%d"], help="End date (inclusive).")],
    lookback_days: Annotated[
        int, typer.Option(help="Trailing window of prints per cell.")
    ] = DEFAULT_LOOKBACK_DAYS,
) -> None:
    """Recompute the spread matrix for every business day in a range."""
    _init_logging()
    first, last = _date_range(start, end)
    pipeline = SpreadMatrixPipeline(Database(), lookback_days=lookback_days)
    results = [pipeline.run(day) for day in business_days(first, last)]
    if not results:
        typer.echo(f"backfill {first}..{last}: no business days in range — nothing to do")
        return
    _summarise(results, label=f"spread-matrix backfill {first}..{last}")


@ingest_app.command("rbi-auction-results")
def ingest_rbi_auction_results(
    as_of: Annotated[
        dt.datetime | None,
        typer.Option(formats=["%Y-%m-%d"], help="Snapshot date (default: today)."),
    ] = None,
) -> None:
    """Ingest per-security RBI auction outcomes (notified/accepted amounts, cut-off yields)."""
    _init_logging()
    day = _day(as_of)
    result = RbiAuctionResultPipeline(Database()).run(day)
    _summarise([result], label=f"rbi-auction-results {day.isoformat()}")


if __name__ == "__main__":
    app()
