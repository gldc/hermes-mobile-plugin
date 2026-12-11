"""Root conftest — ensures the repo root is importable as ``hermes_mobile``'s
parent regardless of pytest invocation directory."""

import sys
from pathlib import Path

import pytest

_ROOT = str(Path(__file__).resolve().parent)
if _ROOT not in sys.path:
    sys.path.insert(0, _ROOT)


@pytest.fixture(autouse=True)
def _isolated_session_claims(tmp_path, monkeypatch):
    """Session claims live in a file under HERMES_HOME: give each test its own,
    never the developer's real ~/.hermes."""
    from hermes_mobile import session_notify

    monkeypatch.setenv("HERMES_HOME", str(tmp_path / "hermes-home"))
    monkeypatch.setattr(session_notify, "_registry", None, raising=False)
