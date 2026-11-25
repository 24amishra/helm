import pytest

from helm.config import Config
from helm.db import connect


@pytest.fixture
def home(tmp_path, monkeypatch):
    monkeypatch.setenv("HELM_HOME", str(tmp_path))
    monkeypatch.delenv("HELM_CONFIG", raising=False)
    return tmp_path


@pytest.fixture
def cfg(home):
    return Config()


@pytest.fixture
def conn(cfg):
    with connect(cfg.db_path) as c:
        yield c


@pytest.fixture(autouse=True)
def no_memory_service(monkeypatch):
    """Tests never touch mem0 (network/model); memory behavior is tested with fakes."""
    from helm import memory
    monkeypatch.setattr(memory, "get_backend", lambda cfg: memory.NoBackend())
    memory._backend_cache.clear()
