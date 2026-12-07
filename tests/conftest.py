"""Shared test settings.

The public-dashboard evidence tests need the 18 Grafana community dashboards in fixtures/real/.
They are not stored in this repository (each belongs to its author on grafana.com); fetch them with
`python scripts/fetch_real_dashboards.py`. Until then, those tests are skipped with a clear reason.
"""
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from dtmigrate.rosetta import Rosetta  # noqa: E402


@pytest.fixture(scope="session")
def rosetta():
    return Rosetta(ROOT / "rosetta")


NEEDS_REAL = (
    "tests/test_evidence_grafana.py::",
    "tests/test_otel_catalogue.py::test_otel_mode_against_matching_catalogue",
    "tests/test_otel_mode.py::test_oneagent_corpus_unchanged",
)


def real_dashboards_present() -> bool:
    """True only when every dashboard in the manifest has been fetched (a partial fetch counts as absent)."""
    import json
    manifest = ROOT / "fixtures" / "real" / "MANIFEST.json"
    return all((ROOT / e["file"]).is_file() for e in json.loads(manifest.read_text(encoding="utf-8")))


def pytest_collection_modifyitems(config, items):
    if real_dashboards_present():
        return
    skip = pytest.mark.skip(reason="public Grafana dashboards not fetched: run python scripts/fetch_real_dashboards.py")
    for item in items:
        nodeid = item.nodeid.replace("\\", "/")
        if nodeid.startswith(NEEDS_REAL):
            item.add_marker(skip)
