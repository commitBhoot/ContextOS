import pytest

from contextos.meko import tool


@pytest.fixture(autouse=True)
def _no_shared_cache():
    tool._conversations.clear()
    tool._caches.clear()
    tool._too_large.clear()
