"""Unit tests for the ``/docsis/bootfiles`` agent routes."""

from __future__ import annotations

import os
from pathlib import Path
from typing import TYPE_CHECKING

import pytest
from boardfarm3.api.holds import Holds
from boardfarm3.api.modes import INTERACT
from boardfarm3.api.session import SessionState
from fastapi import APIRouter, FastAPI
from fastapi.testclient import TestClient

from boardfarm3_docsis.api import bootfiles, bootfiles_plugin
from boardfarm3_docsis.api.bootfiles import ITC_MESSAGE

from ._bootfiles_fakes import (
    FakeCpe,
    FakeDM,
    FakeSW,
    FakeWan,
    ITCProvisioner,
    LocalShell,
)

if TYPE_CHECKING:
    from collections.abc import Iterator


class _FakeRuntime:
    def __init__(self, device_manager: FakeDM) -> None:
        self.device_manager = device_manager


class _FakeSession:
    """What ``require_device_manager`` and the routes read from the session."""

    def __init__(self, device_manager: FakeDM) -> None:
        self.runtime = _FakeRuntime(device_manager)
        self.state = SessionState.READY
        self.mode = INTERACT
        self.holds = Holds()


class _Env:
    def __init__(self, client: TestClient, tftp: Path, dm: FakeDM) -> None:
        self.client = client
        self.tftp = tftp
        self.dm = dm

    @property
    def session(self) -> _FakeSession:
        return self.client.app.state.session  # type: ignore[attr-defined]


def _app_from_plugin() -> FastAPI:
    """Mount the plugin's bundles the way the agent does: under ``/{namespace}``."""
    app = FastAPI()
    for bundle in bootfiles_plugin.boardfarm_add_api_routers():
        wrapper = APIRouter(prefix=f"/{bundle.namespace}")
        for router in bundle.routers:
            wrapper.include_router(router)
        app.include_router(wrapper)
    return app


@pytest.fixture(name="env")
def env_fixture(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Iterator[_Env]:
    tftp = tmp_path / "tftpboot"
    tftp.mkdir()
    (tftp / "c.cfg").write_bytes(b"ORIGINAL")
    (tftp / "m.bin").write_bytes(b"BIN")
    (tftp / "notes.txt").write_bytes(b"x")

    monkeypatch.setattr(bootfiles, "wan_shell_factory", lambda _wan: LocalShell())
    dm = FakeDM({"wan": FakeWan(str(tftp)), "board": FakeCpe(FakeSW())})
    application = _app_from_plugin()
    application.state.session = _FakeSession(dm)
    with TestClient(application) as client:
        yield _Env(client, tftp, dm)


def test_plugin_contributes_the_docsis_bundle() -> None:
    bundles = bootfiles_plugin.boardfarm_add_api_routers()
    assert [b.namespace for b in bundles] == ["docsis"]
    assert bundles[0].routers == [bootfiles.bootfiles_router]


def test_list_ok(env: _Env) -> None:
    response = env.client.get("/docsis/bootfiles")
    assert response.status_code == 200
    body = response.json()
    assert body["device"] == "wan"
    assert body["directory"] == str(env.tftp)
    assert {f["name"]: f["kind"] for f in body["files"]} == {
        "c.cfg": "cm",
        "m.bin": "mta",
        "notes.txt": None,
    }
    assert set(body["files"][0]) == {"name", "size", "mtime", "kind", "latest"}


def test_list_empty_directory(env: _Env) -> None:
    for path in env.tftp.iterdir():
        path.unlink()
    assert env.client.get("/docsis/bootfiles").json()["files"] == []


def test_list_missing_directory(env: _Env) -> None:
    for path in env.tftp.iterdir():
        path.unlink()
    env.tftp.rmdir()
    response = env.client.get("/docsis/bootfiles")
    assert response.status_code == 404
    assert response.json()["detail"].endswith("not found on wan")


def test_not_booted_is_409(env: _Env) -> None:
    env.session.state = SessionState.CREATED
    assert env.client.get("/docsis/bootfiles").status_code == 409


def test_itc_is_409(env: _Env) -> None:
    env.dm.devices["provisioner"] = ITCProvisioner()
    response = env.client.get("/docsis/bootfiles")
    assert (response.status_code, response.json()["detail"]) == (409, ITC_MESSAGE)


def test_decode_and_push_round(env: _Env, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(bootfiles, "run_docsis", lambda *_a, **_k: (0, "TEXT", ""))
    decoded = env.client.post("/docsis/bootfiles/c.cfg/decode")
    assert decoded.status_code == 200
    assert decoded.json() == {"name": "c.cfg", "kind": "cm", "text": "TEXT"}
    pushed = env.client.put("/docsis/bootfiles/c.cfg", json={"text": "NEW"})
    assert pushed.status_code == 200
    assert pushed.json() == {"name": "c.cfg", "backup": "c.cfg.old", "size": 7}
    assert (env.tftp / "c.cfg").read_bytes() == b"ENC:NEW"


def test_push_compile_error_body(env: _Env, monkeypatch: pytest.MonkeyPatch) -> None:
    env.dm.devices["board"].sw.fail = True
    monkeypatch.setattr(
        bootfiles, "run_docsis", lambda *_a, **_k: (255, "", "Unrecognized symbol X")
    )
    response = env.client.put("/docsis/bootfiles/c.cfg", json={"text": "BAD"})
    assert response.status_code == 422
    assert response.json() == {
        "detail": "compilation failed",
        "output": "Unrecognized symbol X",
    }


def test_push_rejects_unknown_fields(env: _Env) -> None:
    response = env.client.put(
        "/docsis/bootfiles/c.cfg", json={"text": "X", "path": "/etc"}
    )
    assert response.status_code == 422


def test_works_while_wan_console_held(env: _Env) -> None:
    env.session.holds.hold("wan", "terminal held by alice")
    assert env.client.get("/docsis/bootfiles").status_code == 200


def test_source_cm(env: _Env) -> None:
    response = env.client.post("/docsis/bootfiles/source/cm")
    assert response.status_code == 200
    assert response.json() == {"kind": "cm", "text": "CM TEXT", "target": "c.cfg"}


def test_source_target_is_newest(env: _Env) -> None:
    newer = env.tftp / "newer.cfg"
    newer.write_bytes(b"N")
    stamp = (env.tftp / "c.cfg").stat().st_mtime + 100
    os.utime(newer, (stamp, stamp))
    assert (
        env.client.post("/docsis/bootfiles/source/cm").json()["target"] == "newer.cfg"
    )


def test_source_without_target(env: _Env) -> None:
    (env.tftp / "m.bin").unlink()
    assert env.client.post("/docsis/bootfiles/source/mta").json() == {
        "kind": "mta",
        "text": "MTA TEXT",
        "target": None,
    }


def test_source_mta_empty_is_404(env: _Env) -> None:
    env.dm.devices["board"].sw.mta_boot_file = ""
    response = env.client.post("/docsis/bootfiles/source/mta")
    assert (response.status_code, response.json()["detail"]) == (
        404,
        "no MTA boot file in this environment",
    )


def test_source_without_cpe_is_404(env: _Env, monkeypatch: pytest.MonkeyPatch) -> None:
    del env.dm.devices["board"]
    monkeypatch.setattr(
        bootfiles, "_default_encoding", lambda: (["/m"], lambda text, _kind: Path(text))
    )
    response = env.client.post("/docsis/bootfiles/source/cm")
    assert (response.status_code, response.json()["detail"]) == (
        404,
        "no CM boot file in this environment",
    )


def test_source_unknown_kind_is_422(env: _Env) -> None:
    assert env.client.post("/docsis/bootfiles/source/foo").status_code == 422


def test_source_is_not_a_get(env: _Env) -> None:
    # Boot-file text (MTA files carry SIP credentials) stays creator/admin-only:
    # the portal lets any logged-in user GET a session's routes.
    assert env.client.get("/docsis/bootfiles/source/cm").status_code == 405


def test_source_cpe_without_getters_is_404(env: _Env) -> None:
    class _SwWithoutGetters(FakeSW):
        get_boot_file = None  # type: ignore[assignment]
        get_mta_boot_file = None  # type: ignore[assignment]

    env.dm.devices["board"] = FakeCpe(_SwWithoutGetters())
    response = env.client.post("/docsis/bootfiles/source/cm")
    assert (response.status_code, response.json()["detail"]) == (
        404,
        "no CM boot file in this environment",
    )


def test_source_itc_is_409(env: _Env) -> None:
    env.dm.devices["provisioner"] = ITCProvisioner()
    response = env.client.post("/docsis/bootfiles/source/cm")
    assert (response.status_code, response.json()["detail"]) == (409, ITC_MESSAGE)


class _NoWanShell(LocalShell):
    def run(self, command: str) -> tuple[int, str]:
        msg = f"the WAN must not be contacted: {command}"
        raise AssertionError(msg)


def test_sources_both(env: _Env, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(bootfiles, "wan_shell_factory", lambda _wan: _NoWanShell())
    response = env.client.post("/docsis/bootfiles/sources")
    assert response.status_code == 200
    assert response.json() == {"cm": True, "mta": True, "cnr": False}


def test_sources_mta_empty(env: _Env) -> None:
    env.dm.devices["board"].sw.mta_boot_file = "  \n"
    assert env.client.post("/docsis/bootfiles/sources").json() == {
        "cm": True,
        "mta": False,
        "cnr": False,
    }


def test_sources_without_cpe(env: _Env, monkeypatch: pytest.MonkeyPatch) -> None:
    del env.dm.devices["board"]
    monkeypatch.setattr(
        bootfiles, "_default_encoding", lambda: (["/m"], lambda text, _kind: Path(text))
    )
    assert env.client.post("/docsis/bootfiles/sources").json() == {
        "cm": False,
        "mta": False,
        "cnr": False,
    }


def test_sources_on_cnr_bed(env: _Env, monkeypatch: pytest.MonkeyPatch) -> None:
    # CNR (ITC) beds still answer here, so the page can show the button and send
    # the tester to the CPE tools site; the WAN is never contacted.
    monkeypatch.setattr(bootfiles, "wan_shell_factory", lambda _wan: _NoWanShell())
    env.dm.devices["provisioner"] = ITCProvisioner()
    response = env.client.post("/docsis/bootfiles/sources")
    assert response.status_code == 200
    assert response.json() == {"cm": True, "mta": True, "cnr": True}
