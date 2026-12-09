# sophron-data

Research data layer: sources write an append-only, provenance-stamped store; `connect()` reads it.

* To use the data or extend the layer (companies, tables, sources), follow the `sophron-data`
  skill in `.claude/skills/sophron-data/SKILL.md`. Keep it in step with the code:
  `tests/test_generic.py` fails when it documents a table, method or command that does not exist.
* Setup: `uv sync --all-extras`. Before a commit: `uv run pytest`, `uv run ruff check src tests`,
  `uv run ruff format --check src tests`, `uv run mypy`.
* `uv run pytest -m live` calls the real sources. Cloud containers block those hosts, so the live
  tests run on GitHub (`.github/workflows/smoke.yml`) for pull requests that change `src/`.
* The production store is the `data` branch, written only by the scheduled GitHub Actions. Read
  it through a worktree (see the skill); never commit or push to it.
* Never change the columns of an existing table: row hashes and stored Parquet files depend on
  them. Add a table instead.
* Company specifics belong in `sophron.yaml`, never in code. Secrets come from environment
  variables. Keep the default HTTP User-Agent generic: it names no organisation.
