"""Session claims are shared between processes through a file under HERMES_HOME.

The ``/session-claim`` route runs in the dashboard process. The hooks that read
the claim run wherever the turn runs: the gateway process on hermes v1.0.0, and
on 0.x the dashboard process but under a second import of this package
(``hermes_plugins.<slug>.hermes_mobile``). Neither can see the other's memory.
"""

from __future__ import annotations

import errno
import json
import os
import stat
import subprocess
import sys
from pathlib import Path

import pytest

from hermes_mobile.device_store import DeviceStore
from hermes_mobile.session_notify import SessionClaimRegistry, SessionNotifier

REPO_ROOT = Path(__file__).resolve().parent.parent

# The dashboard process: the real route, behind a stand-in for the auth middleware.
_DASHBOARD = """
import sys
from fastapi import FastAPI
from fastapi.testclient import TestClient
from hermes_cli.dashboard_auth import Session
from hermes_mobile import plugin_api

device_id = sys.argv[1]
app = FastAPI()

@app.middleware("http")
async def attach_session(request, call_next):
    request.state.session = Session(
        user_id="mobile:" + device_id, email="d", display_name="d", org_id="",
        provider="mobile-device", expires_at=2**31, access_token="a",
        refresh_token="r",
    )
    return await call_next(request)

app.include_router(plugin_api.router, prefix="/api/plugins/mobile")
resp = TestClient(app).post(
    "/api/plugins/mobile/session-claim",
    json={"session_id": "SID", "session_key": "SKEY"},
)
assert resp.status_code == 200, resp.text
"""

_WRITER = """
import sys
from hermes_mobile.session_notify import get_registry

for i in range(40):
    get_registry().claim("dev-" + sys.argv[1], f"{sys.argv[1]}-{i}")
"""


def _child_env(home: Path) -> dict:
    path = os.pathsep.join([str(REPO_ROOT), *(p for p in sys.path if p)])
    return {**os.environ, "HERMES_HOME": str(home), "PYTHONPATH": path}


class RecordingPush:
    def __init__(self):
        self.sent = []

    def send(self, token, title="Hermes", body=None, data=None):
        self.sent.append({"token": token, "body": body, "data": data})
        return True


@pytest.fixture
def home(tmp_path, monkeypatch) -> Path:
    path = tmp_path / "hermes-home"
    monkeypatch.setenv("HERMES_HOME", str(path))
    return path


def _paired(store: DeviceStore) -> str:
    device_id, _ = store.create_device("phone")
    store.set_push_token(device_id, "ExponentPushToken[abc]")
    return device_id


def test_claim_made_in_another_process_reaches_the_hooks(home):
    store = DeviceStore()
    device_id = _paired(store)
    push = RecordingPush()
    # Built before the claim exists, like the gateway's notifier at startup.
    notifier = SessionNotifier(store=store, push=push, background=lambda fn: fn())

    subprocess.run(
        [sys.executable, "-c", _DASHBOARD, device_id],
        env=_child_env(home),
        check=True,
        timeout=60,
    )

    notifier.on_session_end(session_id="SID", task_id="SID")
    notifier.on_pre_approval_request(session_key="SKEY", surface="gateway")
    notifier.on_pre_tool_call(tool_name="clarify", session_id="SID")
    assert [p["data"] for p in push.sent] == [
        {"type": "session_end", "session_id": "SKEY"},
        {"type": "approval_request", "session_id": "SKEY"},
        {"type": "clarify_request", "session_id": "SKEY"},
    ]


def test_concurrent_writer_processes_lose_no_claims(home):
    writers = [
        subprocess.Popen([sys.executable, "-c", _WRITER, name], env=_child_env(home))
        for name in ("a", "b", "c")
    ]
    assert [w.wait(timeout=60) for w in writers] == [0, 0, 0]

    registry = SessionClaimRegistry()
    for name in ("a", "b", "c"):
        for i in range(40):
            sid = f"{name}-{i}"
            assert registry.resolve(sid) == (f"dev-{name}", sid)


def test_approval_resolves_by_session_id_when_the_key_is_a_gateway_route(home):
    # v1.0.0 runs app sessions under a routing key ("agent:main:local:dm:<id>")
    # that the app never sees; the hook also carries the session id.
    store = DeviceStore()
    device_id = _paired(store)
    SessionClaimRegistry().claim(device_id, "SID", route_id="SID")
    push = RecordingPush()

    SessionNotifier(
        store=store, push=push, background=lambda fn: fn()
    ).on_pre_approval_request(
        session_key="agent:main:local:dm:SID", session_id="SID", surface="gateway"
    )

    assert [p["data"] for p in push.sent] == [
        {"type": "approval_request", "session_id": "SID"}
    ]


def test_claims_file_is_owner_only(home):
    SessionClaimRegistry().claim("dev", "SID")
    mobile = home / "mobile"
    assert stat.S_IMODE((mobile / "session_claims.json").stat().st_mode) == 0o600
    assert stat.S_IMODE((mobile / "session_claims.json.lock").stat().st_mode) == 0o600
    assert stat.S_IMODE(mobile.stat().st_mode) == 0o700


def _ids_on_disk(home: Path) -> set:
    raw = (home / "mobile" / "session_claims.json").read_text(encoding="utf-8")
    return set(json.loads(raw)["claims"])


def test_expired_claims_are_dropped_from_the_file(home):
    clock = {"t": 1000.0}
    registry = SessionClaimRegistry(ttl_seconds=100, clock=lambda: clock["t"])
    registry.claim("dev", "OLD")
    clock["t"] += 101
    registry.claim("dev", "NEW")
    assert _ids_on_disk(home) == {"NEW"}


def test_the_file_is_bounded_and_keeps_the_newest_claims(home):
    clock = {"t": 1000.0}
    registry = SessionClaimRegistry(max_entries=3, clock=lambda: clock["t"])
    for i in range(6):
        clock["t"] += 1
        registry.claim("dev", f"S{i}")
    assert _ids_on_disk(home) == {"S3", "S4", "S5"}


def test_oversized_ids_are_not_stored(home):
    SessionClaimRegistry().claim("dev", "x" * 10_000, "SID", route_id="SID")
    assert _ids_on_disk(home) == {"SID"}


@pytest.mark.parametrize(
    "content",
    ["", "not json", "[]", '{"claims": []}', '{"claims": {"SID": 5}}'],
)
def test_a_malformed_file_never_raises_and_is_replaced(home, content):
    (home / "mobile").mkdir(parents=True)
    (home / "mobile" / "session_claims.json").write_text(content, encoding="utf-8")
    registry = SessionClaimRegistry()
    assert registry.resolve("SID") is None
    registry.claim("dev", "SID")
    assert registry.resolve("SID") == ("dev", "SID")


def _fail_reads_of_the_claims_file(monkeypatch, error: OSError) -> None:
    real_read_text = Path.read_text

    def read_text(self, *args, **kwargs):
        if self.name == "session_claims.json":
            raise error
        return real_read_text(self, *args, **kwargs)

    monkeypatch.setattr(Path, "read_text", read_text)


def test_a_transient_read_error_does_not_wipe_the_claims(home, monkeypatch):
    registry = SessionClaimRegistry()
    registry.claim("dev", "KEPT")

    with monkeypatch.context() as patch:
        _fail_reads_of_the_claims_file(patch, OSError(errno.EIO, "I/O error"))
        assert registry.resolve("KEPT") is None  # the hooks never see it raise
        with pytest.raises(OSError):
            registry.claim("dev", "NEW")

    assert _ids_on_disk(home) == {"KEPT"}


def test_a_file_we_may_not_read_is_replaced(home, monkeypatch):
    registry = SessionClaimRegistry()
    registry.claim("dev", "LOST")

    with monkeypatch.context() as patch:
        _fail_reads_of_the_claims_file(patch, PermissionError(errno.EACCES, "denied"))
        assert registry.resolve("LOST") is None
        registry.claim("dev", "NEW")

    assert _ids_on_disk(home) == {"NEW"}
