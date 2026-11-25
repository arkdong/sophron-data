"""Sophron research data layer: collectors, a provenance-tracking store and a query API."""

from __future__ import annotations

from typing import TYPE_CHECKING

__version__ = "0.1.0"

if TYPE_CHECKING:
    from pathlib import Path

    from sophron_data.api import DataLayer


def connect(config: str | Path | None = None, *, root: str | None = None) -> DataLayer:
    """Open the data layer for research (see :mod:`sophron_data.api`)."""
    from sophron_data.api import connect as _connect

    return _connect(config, root=root)


__all__ = ["__version__", "connect"]
