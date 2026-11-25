"""Command line: ``sophron-data --help``."""

from __future__ import annotations

import json
import logging
import sys
from dataclasses import asdict
from datetime import UTC, date, datetime
from pathlib import Path
from typing import Annotated

import typer
import yaml

from sophron_data import __version__
from sophron_data.api import DataLayer
from sophron_data.checks import run_checks
from sophron_data.config import ConfigError, Settings
from sophron_data.ownership.manual import pdf_candidates
from sophron_data.ownership.wayback import WaybackNavCollector
from sophron_data.runner import COLLECTORS, JOBS, run
from sophron_data.schemas import TABLES, get_table
from sophron_data.storage import Store

app = typer.Typer(
    help="Sophron research data layer: collect, check and query.",
    no_args_is_help=True,
    pretty_exceptions_show_locals=False,
)
nav_app = typer.Typer(help="Holding-company NAV backfill tools.", no_args_is_help=True)
app.add_typer(nav_app, name="nav")

ConfigOption = Annotated[
    Path | None,
    typer.Option(
        "--config", "-c", help="Config file (default: $SOPHRON_CONFIG or ./sophron.yaml)."
    ),
]


class _State:
    config: Path | None = None


state = _State()


def _settings() -> Settings:
    try:
        return Settings.load(state.config)
    except (ConfigError, ValueError) as exc:
        typer.secho(f"configuration error: {exc}", fg=typer.colors.RED, err=True)
        raise typer.Exit(2) from exc


def _data() -> DataLayer:
    return DataLayer(_settings())


@app.callback()
def main(
    config: ConfigOption = None,
    verbose: Annotated[bool, typer.Option("--verbose", "-v", help="Debug logging.")] = False,
) -> None:
    state.config = config
    logging.basicConfig(
        level=logging.DEBUG if verbose else logging.INFO,
        format="%(asctime)s %(levelname)-7s %(name)s: %(message)s",
    )
    for noisy in ("httpx", "httpcore", "yfinance", "urllib3", "peewee"):
        logging.getLogger(noisy).setLevel(logging.WARNING)


@app.command("run")
def run_command(
    jobs: Annotated[
        list[str],
        typer.Argument(help=f"Jobs ({', '.join(JOBS)}) or collectors ({', '.join(COLLECTORS)})."),
    ],
    full: Annotated[bool, typer.Option(help="Re-fetch full history instead of updating.")] = False,
) -> None:
    """Run scheduled jobs or individual collectors and record the run in the store."""
    report = run(_settings(), jobs, full=full, job="+".join(jobs))
    for result in report.results:
        written = ", ".join(f"{t} +{n}" for t, n in result.written.items() if n) or "nothing new"
        status = "ok" if result.ok else "ERROR"
        typer.echo(f"{result.collector:<20} {status:<6} {written}")
        for warning in result.warnings:
            typer.echo(f"{'':<20} warning: {warning}")
        for error in result.errors:
            typer.secho(f"{'':<20} error: {error}", fg=typer.colors.RED)
    typer.echo(f"run {report.run_id}: {report.written} rows written")
    if not report.ok:
        raise typer.Exit(1)


@app.command()
def check(
    strict: Annotated[bool, typer.Option(help="Exit non-zero on warnings too.")] = False,
    today: Annotated[str | None, typer.Option(help="Pretend today is this date.")] = None,
    output: Annotated[Path | None, typer.Option(help="Also write the results as JSON.")] = None,
) -> None:
    """Data-quality checks: freshness, gaps, jumps, stake reconciliation, look-ahead guard."""
    day = date.fromisoformat(today) if today else datetime.now(UTC).date()
    results = run_checks(_data(), day)
    colors = {"ok": typer.colors.GREEN, "warn": typer.colors.YELLOW, "fail": typer.colors.RED}
    for result in results:
        typer.secho(
            f"{result.status.upper():<5} {result.check:<22} {result.message}",
            fg=colors[result.status],
        )
    if output:
        output.write_text(json.dumps([asdict(r) for r in results], indent=2))
    failed = any(r.status == "fail" for r in results)
    warned = any(r.status == "warn" for r in results)
    if failed or (strict and warned):
        raise typer.Exit(1)


@app.command()
def tables() -> None:
    """List the tables with their number of stored rows."""
    typer.echo(_data().tables().to_string(index=False))


@app.command()
def describe(table: str) -> None:
    """Show the columns of a table."""
    get_table(table)
    typer.echo(_data().describe(table).to_string(index=False))


@app.command()
def sql(
    query: str,
    output_format: Annotated[str, typer.Option("--format", help="table, csv or json")] = "table",
) -> None:
    """Run a DuckDB query (tables, *_history, *_as_of(day), *_known_at(ts))."""
    frame = _data().sql(query)
    if output_format == "csv":
        frame.to_csv(sys.stdout, index=False)
    elif output_format == "json":
        typer.echo(frame.to_json(orient="records", date_format="iso", indent=2))
    else:
        typer.echo(frame.to_string(index=False, max_rows=200))


@app.command()
def export(
    table: str,
    path: Path,
    as_of: Annotated[str | None, typer.Option(help="Only what was published by this date.")] = None,
    history: Annotated[bool, typer.Option(help="Every stored version.")] = False,
) -> None:
    """Export a table to Parquet or CSV (by file extension)."""
    frame = _data().table(table, as_of=as_of, history=history)
    if path.suffix.lower() == ".csv":
        frame.to_csv(path, index=False)
    else:
        frame.to_parquet(path, index=False)
    typer.echo(f"{len(frame)} rows written to {path}")


@app.command("export-duckdb")
def export_duckdb(
    path: Path,
    history: Annotated[bool, typer.Option(help="Include every version and the PIT macros.")] = True,
) -> None:
    """Write every table into one DuckDB file for use in other tools."""
    target = _data().catalog.export_duckdb(path, history=history)
    typer.echo(f"wrote {target}")


@app.command()
def compact(
    table_names: Annotated[list[str] | None, typer.Argument(help="Tables (default: all).")] = None,
) -> None:
    """Merge each table's small Parquet files into one file."""
    store = Store.from_settings(_settings())
    for name in table_names or list(TABLES):
        replaced = store.compact(get_table(name))
        if replaced:
            typer.echo(f"{name}: {replaced} files merged")


@app.command("config")
def show_config() -> None:
    """Print the effective configuration (file plus environment overrides)."""
    settings = _settings()
    typer.echo(yaml.safe_dump(settings.model_dump(mode="json"), sort_keys=False))


@app.command()
def version() -> None:
    typer.echo(__version__)


@nav_app.command("wayback")
def nav_wayback(
    start: Annotated[
        str | None, typer.Option("--from", help="First capture date (YYYY-MM-DD).")
    ] = None,
    end: Annotated[str | None, typer.Option("--to", help="Last capture date (YYYY-MM-DD).")] = None,
    limit: Annotated[int | None, typer.Option(help="Process at most this many captures.")] = None,
    full: Annotated[bool, typer.Option(help="Also re-process captures already loaded.")] = False,
) -> None:
    """Backfill NAV page snapshots from the Internet Archive."""
    collector = WaybackNavCollector(
        start=date.fromisoformat(start) if start else None,
        end=date.fromisoformat(end) if end else None,
        limit=limit,
    )
    report = run(
        _settings(),
        ["nav_wayback"],
        full=full,
        collectors={"nav_wayback": collector},
        job="nav_wayback",
    )
    for result in report.results:
        typer.echo(f"written: {result.written}")
        for warning in result.warnings:
            typer.echo(f"warning: {warning}")


@nav_app.command("pdf-candidates")
def nav_pdf_candidates(
    pdf: Path,
    term: Annotated[list[str], typer.Option("--term", "-t", help="Holding name to look for.")],
) -> None:
    """List lines of a report PDF that mention a holding next to a figure (backfill aid)."""
    found = 0
    for candidate in pdf_candidates(pdf, term):
        typer.echo(f"p.{candidate.page:<4} {candidate.text}")
        found += 1
    if not found:
        typer.echo("no candidate lines found")


if __name__ == "__main__":  # pragma: no cover
    app()
