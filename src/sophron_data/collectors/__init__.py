"""Collectors: one per source, each writing rows with full provenance into the store."""

from sophron_data.collectors.base import Collector, CollectorResult, RunContext

__all__ = ["Collector", "CollectorResult", "RunContext"]
