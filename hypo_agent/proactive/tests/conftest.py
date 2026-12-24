from unittest.mock import AsyncMock

import pytest


@pytest.fixture(autouse=True)
def offline_thumbnails(request, monkeypatch):
    if request.path.name.startswith(("test_x_radar", "test_mp_radar")):
        lookup = AsyncMock(return_value=None)
        monkeypatch.setattr("hypo_agent.proactive.link_thumbnails.resolve_thumbnail", lookup)
        return lookup
