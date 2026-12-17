from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from app.modules.plugin.application.services import modrinth_enrichment


@pytest.fixture
def offline_addon_catalog(monkeypatch: pytest.MonkeyPatch) -> None:
    # Live reconciliation scans synthetic JARs that do not exist in the public catalog.
    catalog = SimpleNamespace(
        lookup_version_files_by_hashes=AsyncMock(return_value={}),
        get_projects_by_ids=AsyncMock(return_value={}),
    )
    monkeypatch.setattr(modrinth_enrichment, "ModrinthProvider", lambda: catalog)
