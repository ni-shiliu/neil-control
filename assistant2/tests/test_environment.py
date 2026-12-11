import os
from pathlib import Path

import pytest


def test_shell_access_defaults_to_off_when_not_set():
    from agents.environment import ShellAccess, parse_shell_access

    assert parse_shell_access(None) is ShellAccess.OFF
    assert parse_shell_access("   ") is ShellAccess.OFF


@pytest.mark.parametrize("value", ["off", "confirm", "auto", " AUTO "])
def test_shell_access_reads_the_configured_value(value):
    from agents.environment import ShellAccess, parse_shell_access

    assert parse_shell_access(value) is ShellAccess(value.strip().lower())


def test_invalid_shell_access_names_the_allowed_values():
    from agents.environment import parse_shell_access

    with pytest.raises(ValueError, match="SHELL_ACCESS.*off.*confirm.*auto"):
        parse_shell_access("yes")


def test_load_environment_reads_the_env_file(tmp_path, monkeypatch):
    from agents.environment import load_environment

    env_file = tmp_path / ".env"
    env_file.write_text("PROBE_FROM_ENV_FILE=loaded\n", encoding="utf-8")
    monkeypatch.delenv("PROBE_FROM_ENV_FILE", raising=False)

    load_environment(env_file)

    assert os.environ["PROBE_FROM_ENV_FILE"] == "loaded"


def test_load_environment_ignores_a_missing_env_file(tmp_path):
    from agents.environment import load_environment

    load_environment(tmp_path / ".env")
