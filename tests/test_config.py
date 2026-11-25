import pytest
from pydantic import ValidationError

from helm.config import Config, load_config


def test_defaults(home):
    c = load_config()
    assert c.retention_hours == 24 and c.session_minutes == 15
    assert c.data_dir == home / "data" and c.db_path == home / "data" / "helm.db"


def test_example_config_is_valid(home, monkeypatch):
    from pathlib import Path
    ex = Path(__file__).parents[1] / "config.example.yaml"
    monkeypatch.setenv("HELM_CONFIG", str(ex))
    load_config()


def test_rejects_unknown_keys_and_bad_values():
    with pytest.raises(ValidationError):
        Config(data_dir="/tmp/elsewhere")
    with pytest.raises(ValidationError):
        Config(retention_hours=0)
