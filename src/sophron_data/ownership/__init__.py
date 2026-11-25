"""Holding-company ownership and NAV: the parent's stake in each listed investee.

* :mod:`~sophron_data.ownership.nav_page` - the daily Prosus NAV page (archived every day);
* :mod:`~sophron_data.ownership.quarterly` - the quarterly NAV workbook (history from 2021);
* :mod:`~sophron_data.ownership.wayback` - Internet Archive captures of the NAV page (backfill);
* :mod:`~sophron_data.ownership.manual` - hand-entered figures from reports (backfill);
* :mod:`~sophron_data.ownership.stakes` - the daily stake value and % owned computed from them.
"""

from sophron_data.ownership.report import NavLine, NavReport, ReportLine, build_report

__all__ = ["NavLine", "NavReport", "ReportLine", "build_report"]
