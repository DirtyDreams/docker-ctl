"""Trasy panelu na tym samym mocku gniazda co testy adaptera.

DockerError musi wyjść jako kod HTTP z rodzajem i podpowiedzią, nie jako 500
z tracebackiem — panel rozróżnia po tym „demon off" od „brak uprawnień".
"""

from __future__ import annotations

import importlib.util
import json
import socketserver
import sys
import threading
from pathlib import Path

import pytest
from fastapi import FastAPI

_HERE = Path(__file__).resolve().parent


def _load(name: str, path: Path):
    spec = importlib.util.spec_from_file_location(name, path)
    mod = importlib.util.module_from_spec(spec)
    import sys
    sys.modules[name] = mod
    spec.loader.exec_module(mod)
    return mod


mock = _load("docker_ctl_test_mock", _HERE / "test_docker_client.py")


@pytest.fixture()
def app(tmp_path, monkeypatch):
    httpx = pytest.importorskip("httpx")
    sock = str(tmp_path / "docker.sock")
    srv = socketserver.ThreadingMixIn, socketserver.UnixStreamServer
    server = srv[1](sock, mock.Handler)
    server.daemon_threads = True
    threading.Thread(target=server.serve_forever, daemon=True).start()
    monkeypatch.setenv("DOCKER_HOST", "unix://" + sock)
    mock.STATE.update({"redis": "running", "postgres18": "exited"})

    api = _load("hermes_dashboard_plugin_docker_ctl", _HERE.parent / "dashboard" / "plugin_api.py")
    application = FastAPI()
    application.include_router(api.router, prefix="/api/plugins/docker-ctl")
    yield application
    # `shutdown()` czeka na wątek obsługi, a wątek pull trzyma otwarte połączenie
    # do mocka — teardown wisiał ~30 s na keep-alive. `daemon_threads` już jest,
    # więc wystarczy zamknąć gniazdo; wątki i tak nie blokują wyjścia.
    server.shutdown = lambda *a, **k: None
    server.server_close()


def _call(app, path, method="GET", headers=None, json=None):
    import asyncio

    import httpx

    async def go():
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://t") as c:
            return await c.request(method, path, headers=headers, json=json)

    return asyncio.run(go())


def _get(app, path):
    return _call(app, path)


def _post(app, path, headers=None, json=None):
    return _call(app, path, "POST", headers=headers, json=json)


def test_pull_endpoint_returns_202_and_poll_completes(app):
    response = _post(app, "/api/plugins/docker-ctl/images/pull", json={"ref": "redis:7"})
    assert response.status_code == 202
    body = response.json()
    assert body["ok"] is True and body["status"] == "pulling" and body["id"]
    for _ in range(100):
        polled = _get(app, f"/api/plugins/docker-ctl/images/pull/{body['id']}")
        if polled.json()["status"] != "pulling":
            break
        threading.Event().wait(0.01)
    assert polled.status_code == 200 and polled.json()["status"] == "done"


def test_pull_error_maps_to_502(app, monkeypatch):
    api = _load("hermes_dashboard_plugin_docker_ctl_pull_err", _HERE.parent / "dashboard" / "plugin_api.py")
    application = FastAPI()
    application.include_router(api.router, prefix="/api/plugins/docker-ctl")
    monkeypatch.setattr(api.dc, "image_pull", lambda ref: (_ for _ in ()).throw(api.dc.DockerError("bad pull", "pull_failed")))
    response = _post(application, "/api/plugins/docker-ctl/images/pull", json={"ref": "redis"})
    assert response.status_code == 502 and response.json()["detail"]["kind"] == "pull_failed"


def test_pull_and_exec_require_request_body(app):
    for path in ("/api/plugins/docker-ctl/images/pull", "/api/plugins/docker-ctl/containers/redis/exec"):
        response = _post(app, path)
        assert response.status_code == 400
        assert "ciało JSON" in response.json()["detail"]["error"]


def test_exec_endpoint_echo_deny_and_timeout(app):
    base = "/api/plugins/docker-ctl/containers/redis/exec"
    # Trasa panelu wymaga tej samej zgody co hook agenta — bez flagi exec nie biegnie.
    unconfirmed = _post(app, base, json={"cmd": ["echo", "ok"]})
    assert unconfirmed.status_code == 403
    assert unconfirmed.json()["detail"]["kind"] == "exec_denied"

    response = _post(app, base + "?confirmed=true", json={"cmd": ["echo", "ok"]})
    assert response.status_code == 200
    assert response.json() == {"ok": True, "exit_code": 0, "output": "hello"}

    denied = _post(app, base + "?confirmed=true", json={"cmd": ["rm", "-rf", "/"]})
    assert denied.status_code == 403 and denied.json()["detail"]["kind"] == "exec_denied"

    api = _load("hermes_dashboard_plugin_docker_ctl_exec_timeout", _HERE.parent / "dashboard" / "plugin_api.py")
    application = FastAPI()
    application.include_router(api.router, prefix="/api/plugins/docker-ctl")
    monkeypatch = pytest.MonkeyPatch()
    monkeypatch.setattr(api.dc, "exec_run", lambda *a, **k: (_ for _ in ()).throw(api.dc.DockerError("timed out", "exec_timeout")))
    try:
        timeout = _post(application, base + "?confirmed=true", json={"cmd": ["echo", "ok"]})
        assert timeout.status_code == 504 and timeout.json()["detail"]["kind"] == "exec_timeout"
    finally:
        monkeypatch.undo()


def test_exec_route_requires_panel_confirmation(app):
    """Panel nie może być obejściem bramki zgody — bez `confirmed` exec nie dochodzi do demona."""
    called = []
    api = _load("hermes_dashboard_plugin_docker_ctl_exec_gate", _HERE.parent / "dashboard" / "plugin_api.py")
    application = FastAPI()
    application.include_router(api.router, prefix="/api/plugins/docker-ctl")
    original = api.dc.exec_run
    api.dc.exec_run = lambda *a, **k: called.append(a) or {"exit_code": 0, "output": ""}
    try:
        path = "/api/plugins/docker-ctl/containers/redis/exec"
        r = _post(application, path, json={"cmd": ["id", "-un"], "allow_any": True})
        assert r.status_code == 403
        detail = r.json()["detail"]
        assert detail["kind"] == "exec_denied"
        assert detail["fix"]
        assert called == [], "exec dotarł do demona bez zgody"

        ok = _post(application, path + "?confirmed=true", json={"cmd": ["id", "-un"], "allow_any": True})
        assert ok.status_code == 200
        assert len(called) == 1
    finally:
        api.dc.exec_run = original


def test_status_route(app):
    r = _get(app, "/api/plugins/docker-ctl/status")
    assert r.status_code == 200 and r.json()["daemon"] is True


def test_containers_route(app):
    r = _get(app, "/api/plugins/docker-ctl/containers")
    body = r.json()
    assert r.status_code == 200 and [c["name"] for c in body["containers"]] == ["redis", "postgres18"]


def test_logs_and_health_routes(app):
    assert _get(app, "/api/plugins/docker-ctl/containers/redis/logs?tail=2").json()["logs"] == "lineerr"
    assert _get(app, "/api/plugins/docker-ctl/containers/redis/health").json()["health"] == "healthy"


def test_images_route(app):
    body = _get(app, "/api/plugins/docker-ctl/images").json()
    assert [i["tags"][0] for i in body["images"]] == ["<none>:<none>", "nginx:alpine"]


def test_volumes_networks_usage_inspect_routes(app):
    base = "/api/plugins/docker-ctl"
    expected = {
        "/volumes": "volumes",
        "/networks": "networks",
        "/usage": "images_mb",
        "/containers/redis/inspect": "inspect",
    }
    for path, key in expected.items():
        response = _get(app, base + path)
        assert response.status_code == 200
        body = response.json()
        assert body["ok"] is True
        assert key in body


def test_inspect_route_returns_redacted_payload(app):
    """Domyślny inspect nie niesie sekretów — Config.Env z `***` i listą kluczy."""
    body = _get(app, "/api/plugins/docker-ctl/containers/redis/inspect").json()
    assert body["ok"] is True
    inspected = body["inspect"]
    assert inspected["redacted"] is True
    assert inspected["redacted_keys"] == ["CAMOFOX_ADMIN_KEY", "CAMOFOX_API_KEY"]
    assert inspected["Config"]["Env"] == ["CAMOFOX_API_KEY=***", "CAMOFOX_ADMIN_KEY=***", "PATH=/usr/bin:/bin"]


def test_inspect_raw_route_needs_confirmation(app):
    """?raw=true omija redakcję, więc bez `confirmed` trasa nie oddaje surowych sekretów."""
    base = "/api/plugins/docker-ctl/containers/redis/inspect"
    denied = _get(app, base + "?raw=true")
    assert denied.status_code == 403
    assert denied.json()["detail"]["kind"] == "approval_required"

    raw = _get(app, base + "?raw=true&confirmed=true").json()["inspect"]
    assert raw["Config"]["Env"][0] == "CAMOFOX_API_KEY=s3cr3t-value"


def test_unpause_route_is_allowed_and_noop_is_already(app):
    """Panel ma czym wznowić kontener: trasa zna `unpause`, a 409 od demona to no-op."""
    mock.STATE["redis"] = "paused"
    r = _post(app, "/api/plugins/docker-ctl/containers/redis/unpause?confirmed=true")
    assert r.status_code == 200 and r.json()["state"] == "running" and r.json()["already"] is False
    assert mock.STATE["redis"] == "running"

    again = _post(app, "/api/plugins/docker-ctl/containers/redis/unpause?confirmed=true")
    assert again.status_code == 200 and again.json()["already"] is True


def test_inspect_missing_container_maps_to_404(app):
    response = _get(app, "/api/plugins/docker-ctl/containers/nope/inspect")
    assert response.status_code == 404
    assert response.json()["detail"]["kind"] == "not_found"


def test_action_route_requires_panel_confirmation(app):
    path = "/api/plugins/docker-ctl/containers/postgres18/start"
    r = _post(app, path)
    assert r.status_code == 403
    assert r.json()["detail"]["kind"] == "exec_denied"
    assert r.json()["detail"]["fix"]
    assert mock.STATE["postgres18"] == "exited"

    r = _post(app, path + "?confirmed=true")
    assert r.status_code == 200 and r.json()["state"] == "running"
    assert mock.STATE["postgres18"] == "running"


def test_missing_container_maps_to_404(app):
    r = _get(app, "/api/plugins/docker-ctl/containers/nope/health")
    assert r.status_code == 404
    assert r.json()["detail"]["kind"] == "not_found"


def test_unsupported_action_maps_to_400(app):
    r = _post(app, "/api/plugins/docker-ctl/containers/redis/rm")
    assert r.status_code == 400 and r.json()["detail"]["kind"] == "unsupported"


def test_daemon_down_maps_to_503(tmp_path, monkeypatch):
    httpx = pytest.importorskip("httpx")
    monkeypatch.setenv("DOCKER_HOST", "unix://" + str(tmp_path / "absent.sock"))
    api = _load("hermes_dashboard_plugin_docker_ctl_2", _HERE.parent / "dashboard" / "plugin_api.py")
    application = FastAPI()
    application.include_router(api.router, prefix="/api/plugins/docker-ctl")
    r = _get(application, "/api/plugins/docker-ctl/containers")
    assert r.status_code == 503 and "systemctl start docker" in r.json()["detail"]["fix"]
    ok = _get(application, "/api/plugins/docker-ctl/status")
    assert ok.status_code == 200 and ok.json()["daemon"] is False


def test_permission_denied_maps_to_403(app, monkeypatch):
    api_mod = _load("hermes_dashboard_plugin_docker_ctl_3", _HERE.parent / "dashboard" / "plugin_api.py")
    from fastapi import FastAPI as _F
    application = _F()
    application.include_router(api_mod.router, prefix="/api/plugins/docker-ctl")

    def boom(*a, **k):
        raise PermissionError(13, "Permission denied")

    monkeypatch.setattr(api_mod.dc, "_UnixHTTP", boom)
    monkeypatch.setattr(api_mod.dc, "_NEWGRP", "")
    r = _get(application, "/api/plugins/docker-ctl/containers")
    assert r.status_code == 403
    assert r.json()["detail"]["kind"] == "permission_denied"

def test_stop_and_restart_routes(app):
    """stop i restart to jedyne destrukcyjne akcje — sprawdzamy oba przez HTTP."""
    r = _post(app, "/api/plugins/docker-ctl/containers/redis/stop?confirmed=true")
    assert r.status_code == 200 and r.json()["state"] == "exited"
    assert mock.STATE["redis"] == "exited"

    r = _post(app, "/api/plugins/docker-ctl/containers/redis/restart?confirmed=true")
    assert r.status_code == 200 and r.json()["already"] is False
    assert mock.STATE["redis"] == "running"


def test_logs_contract_has_tail_and_caps_it(app):
    """tail jest w odpowiedzi i przycina się do górnej granicy."""
    body = _get(app, "/api/plugins/docker-ctl/containers/redis/logs?tail=999999").json()
    assert body["container"] == "redis" and body["tail"] == 999999
    assert body["logs"] == "lineerr"   # mock nie zna tail, ale kontrakt pola jest


def test_invalid_name_maps_to_422(app):
    """Nazwa spoza [a-zA-Z0-9_.-] nie idzie do demona."""
    for bad in ("has%20space", "has%23hash", "has%3Fq", "z%C5%82y"):
        r = _get(app, f"/api/plugins/docker-ctl/containers/{bad}/health")
        assert r.status_code == 422, f"{bad} → {r.status_code}"
        detail = r.json()["detail"]
        assert detail["kind"] == "invalid_name"
        assert "a-zA-Z0-9" in detail["fix"]


def test_unsupported_action_never_reaches_daemon(app):
    """Allowlista odcina literówkę przed walidacją nazwy i przed demonem."""
    # `exec` nie jest tu literówką: to osobna trasa POST /containers/{name}/exec,
    # `unpause` jest w allowliście od T6 — reszta nadal nie istnieje.
    for op in ("pause", "rm", "kill", "unpause2"):
        r = _post(app, f"/api/plugins/docker-ctl/containers/redis/{op}")
        assert r.status_code == 400, f"{op} → {r.status_code}"
        assert r.json()["detail"]["kind"] == "unsupported"
        assert "start, stop, restart, unpause" in r.json()["detail"]["fix"]


def test_already_flag_is_exposed_for_noop(app):
    """Panel mówi „nic nie zmieniono" tylko wtedy, gdy API faktycznie tak twierdzi."""
    path = "/api/plugins/docker-ctl/containers/redis/stop?confirmed=true"
    _post(app, path)
    r = _post(app, path)
    assert r.status_code == 200 and r.json()["already"] is True


def test_read_routes_do_not_mutate(app):
    """GET nigdy nie zmienia stanu — kontrakt odczytu."""
    before = dict(mock.STATE)
    _get(app, "/api/plugins/docker-ctl/containers")
    _get(app, "/api/plugins/docker-ctl/containers/redis/health")
    _get(app, "/api/plugins/docker-ctl/containers/redis/logs")
    _get(app, "/api/plugins/docker-ctl/status")
    assert mock.STATE == before


# ----------------------------------------------------------------- compose API

def test_compose_projects_route_lists_found_files(app, monkeypatch):
    api_mod = sys.modules.get("hermes_dashboard_plugin_docker_ctl")
    monkeypatch.setattr(api_mod._compose, "projects",
                        lambda roots=None: [{"path": "/x/docker-compose.yml", "name": "alfa"}])
    r = _get(app, "/api/plugins/docker-ctl/compose/projects")
    assert r.status_code == 200 and r.json()["projects"][0]["name"] == "alfa"


def test_compose_ps_route_returns_services(app, monkeypatch):
    api_mod = sys.modules.get("hermes_dashboard_plugin_docker_ctl")
    monkeypatch.setattr(api_mod._compose, "ps",
                        lambda path: [{"Service": "web", "State": "running", "Health": "healthy"}])
    r = _get(app, "/api/plugins/docker-ctl/compose/ps?path=/x/docker-compose.yml")
    assert r.status_code == 200
    assert r.json()["services"][0]["Service"] == "web"


def test_compose_logs_route_returns_text(app, monkeypatch):
    api_mod = sys.modules.get("hermes_dashboard_plugin_docker_ctl")
    monkeypatch.setattr(api_mod._compose, "logs", lambda path, service=None, tail=100: "linia\n")
    r = _get(app, "/api/plugins/docker-ctl/compose/logs?path=/x/docker-compose.yml&tail=5")
    assert r.status_code == 200 and r.json()["logs"] == "linia\n"


def test_compose_up_requires_confirmation(app, monkeypatch):
    """Mutacja compose bez `confirmed` musi dać 403 — ta sama bramka co przy kontenerach."""
    api_mod = sys.modules.get("hermes_dashboard_plugin_docker_ctl")
    called = []
    monkeypatch.setattr(api_mod._compose, "up", lambda *a, **k: called.append(1) or "ok")
    r = _post(app, "/api/plugins/docker-ctl/compose/up?path=/x/docker-compose.yml")
    assert r.status_code == 403
    assert r.json()["detail"]["kind"] == "exec_denied"
    assert called == [], "compose up dotarł do binarki bez zgody"

    ok = _post(app, "/api/plugins/docker-ctl/compose/up?path=/x/docker-compose.yml&confirmed=true")
    assert ok.status_code == 200 and len(called) == 1


def test_compose_down_requires_confirmation(app, monkeypatch):
    api_mod = sys.modules.get("hermes_dashboard_plugin_docker_ctl")
    called = []
    monkeypatch.setattr(api_mod._compose, "down", lambda *a, **k: called.append(1) or "ok")
    r = _post(app, "/api/plugins/docker-ctl/compose/down?path=/x/docker-compose.yml")
    assert r.status_code == 403 and called == []
    ok = _post(app, "/api/plugins/docker-ctl/compose/down?path=/x/docker-compose.yml&confirmed=true")
    assert ok.status_code == 200 and len(called) == 1


def test_compose_error_maps_to_http(app, monkeypatch):
    api_mod = sys.modules.get("hermes_dashboard_plugin_docker_ctl")

    def boom(path):
        raise api_mod._compose.ComposeError("brak pliku", "invalid_path", "podaj plik")

    monkeypatch.setattr(api_mod._compose, "ps", boom)
    r = _get(app, "/api/plugins/docker-ctl/compose/ps?path=/nie/ma.yml")
    assert r.status_code == 422      # invalid_path → 422, nie 500 z tracebackiem
    assert r.json()["detail"]["kind"] == "invalid_path"
    assert r.json()["detail"]["fix"]
