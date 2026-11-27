"""Testy adaptera: prawdziwy serwer HTTP na tymczasowym gnieździe uniksowym.

Zgodność protokołu sprawdzamy bez Dockera (mock), a sterowanie naprawdę —
w ``verify/live.sh``, na żywym demonie.
"""

from __future__ import annotations

import http.server
import importlib.util
import json
import os
import socket
import socketserver
import subprocess
import threading
from pathlib import Path
from urllib.parse import unquote

import pytest

_HERE = Path(__file__).resolve().parent.parent
_spec = importlib.util.spec_from_file_location("docker_ctl_client", _HERE / "docker_client.py")
dc = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(dc)

STATE = {"redis": "running"}
CALLS: list[tuple[str, str]] = []
EXEC_CALLS: list[tuple[str, dict]] = []
CREATE_CALLS: list[tuple[str, dict]] = []
DENY_SOCKET = None  # set to 1 to make every request fail with a daemon-down error


class Handler(http.server.BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    # Domyślne zachowanie mocka, zanim jakikolwiek test je nadpisze. Bez tego
    # fixture z innego pliku (test_plugin_api) dziedziczy wartość ustawioną
    # monkeypatchem w poprzednim teście, a nie stan "wszystko działa".
    pull_status_code = 200
    exec_exit_code = 0

    def log_message(self, *a):  # cisza w testach
        return

    def _send(self, code: int, payload):
        raw = payload if isinstance(payload, bytes) else json.dumps(payload).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)

    def _route(self, method: str):
        CALLS.append((method, self.path))
        # Docker dekoduje każdy segment osobno; dekodowanie całej ścieżki
        # zamieniłoby %2F w granicę segmentu i zgubiło nazwę kontenera.
        raw = self.path.split("?")[0].split("/")
        p = "/".join(unquote(s) for s in raw)
        name_of = lambda: unquote(raw[2]) if len(raw) > 2 else ""
        if p == "/_ping":
            return self._send(200, b"OK")
        if p == "/version":
            return self._send(200, {"Version": "29.9.2", "ApiVersion": "1.47", "Os": "linux", "Arch": "amd64"})
        if p == "/info":
            return self._send(200, {"Containers": 2, "ContainersRunning": 1, "ContainersStopped": 1,
                                    "Images": 5, "Driver": "overlayfs"})
        if p == "/containers/json":
            rows = [{"Id": "a" * 64, "Names": ["/redis"], "Image": "redis:7", "State": STATE["redis"],
                     "Status": "Up 2 hours (healthy)",
                     "Ports": [{"PublicPort": 6379, "PrivatePort": 6379, "Type": "tcp"}],
                     "NetworkSettings": {"Networks": {"bridge": {}}}},
                    {"Id": "b" * 64, "Names": ["/postgres18"], "Image": "postgres:18", "State": "exited",
                     "Status": "Exited (0) 5 minutes ago", "Ports": [],
                     "NetworkSettings": {"Networks": {"bridge": {}}}}]
            if "all=0" in self.path:
                rows = [r for r in rows if r["State"] == "running"]
            return self._send(200, rows)
        if p == "/images/json":
            return self._send(200, [{"Id": "sha256:" + "c" * 64, "RepoTags": ["nginx:alpine"], "Size": 95715998},
                                    {"Id": "sha256:" + "d" * 64, "RepoTags": None, "Size": 1000}])
        if p == "/images/create":
            if Handler.pull_status_code != 200:
                return self._send(Handler.pull_status_code, {"message": "registry unavailable"})
            return self._send(200, b'{"status":"Pulling"}\n{"status":"Download complete"}\n')
        if p == "/networks":
            return self._send(200, [{"Name": "bridge", "Driver": "bridge", "Scope": "local"},
                                    {"Name": "idle", "Driver": "bridge", "Scope": "local"}])
        if p == "/containers/redis/exec":
            body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            EXEC_CALLS.append((p, body))
            return self._send(201, {"Id": "exec123"})
        if p == "/exec/exec123/start":
            body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            EXEC_CALLS.append((p, body))
            return self._send(200, bytes([1, 0, 0, 0, 0, 0, 0, 5]) + b"hello")
        if p == "/exec/exec123/json":
            return self._send(200, {"Running": False, "ExitCode": Handler.exec_exit_code})
        if p == "/system/df":
            return self._send(200, {
                "LayersSize": 1345070917,
                "Images": [{"Id": "sha256:" + "c" * 64}] * 2,
                "Containers": [{"Names": ["/redis"], "SizeRw": 4096},
                               {"Names": ["/postgres18"], "SizeRw": 4096}],
                "Volumes": [
                    {"Name": "pgdata", "Driver": "local", "Scope": "local",
                     "Mountpoint": "/var/lib/docker/volumes/pgdata/_data",
                     "UsageData": {"RefCount": 1, "Size": 41140958}},
                    {"Name": "scratch", "Driver": "local", "Scope": "local",
                     "Mountpoint": "/var/lib/docker/volumes/scratch/_data",
                     "UsageData": None},
                ],
            })
        if p == "/containers/create":
            body = json.loads(self.rfile.read(int(self.headers["Content-Length"])) or b"{}")
            CREATE_CALLS.append((self.path, body))
            return self._send(201, {"Id": "e" * 64, "Warnings": []})
        if p == "/containers/" + "e" * 64 + "/start":
            return self._send(204, b"")
        if self.command == "DELETE" and p.startswith("/containers/"):
            return self._send(204, b"")
        if p.startswith("/containers/") and p.endswith("/json"):
            name = name_of()
            if name not in STATE:
                return self._send(404, {"message": f"No such container: {name}"})
            health = {"Status": "healthy", "FailingStreak": 0,
                      "Log": [{"Output": "ready\n"}]} if name == "redis" else {}
            return self._send(200, {"Id": name, "RestartCount": 0,
                                    "Config": {"Env": ["CAMOFOX_API_KEY=s3cr3t-value",
                                                       "CAMOFOX_ADMIN_KEY=adm1n",
                                                       "PATH=/usr/bin:/bin"]},
                                    "State": {"Status": STATE[name], "StartedAt": "t", "ExitCode": 0, **({"Health": health} if health else {})}})
        if p.startswith("/containers/") and p.endswith("/logs"):
            framed = b"\x01\x00\x00\x00\x00\x00\x00\x04line" + b"\x02\x00\x00\x00\x00\x00\x00\x03err"
            return self._send(200, framed)
        if p.startswith("/containers/") and any(p.endswith("/" + a) for a in dc.ACTIONS):
            name, op = name_of(), p.rsplit("/", 1)[1]
            if name not in STATE:
                return self._send(404, {"message": f"No such container: {name}"})
            if op == "start" and STATE[name] == "paused":
                return self._send(409, {"message": "cannot start a paused container, try unpause instead"})
            if op == "unpause" and STATE[name] != "paused":
                # Prawdziwy demon odpowiada tu 500, nie 409 — adapter w ogóle nie pyta.
                return self._send(500, {"message": "Container " + name + " is not paused"})
            after = {"start": "running", "stop": "exited", "restart": "running", "unpause": "running"}[op]
            if STATE[name] == after:
                return self._send(304, b"")
            STATE[name] = after
            return self._send(204, b"")
        return self._send(404, {"message": "unhandled " + p})

    def do_GET(self):
        self._route("GET")

    def do_POST(self):
        self._route("POST")

    def do_DELETE(self):
        self._route("DELETE")


class Server(socketserver.ThreadingMixIn, socketserver.UnixStreamServer):
    daemon_threads = True


@pytest.fixture()
def engine(tmp_path, monkeypatch):
    sock = str(tmp_path / "docker.sock")
    monkeypatch.setattr(Handler, "pull_status_code", 200, raising=False)
    server = Server(sock, Handler)
    server.pull_status_code = 200
    srv = server
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    monkeypatch.setenv("DOCKER_HOST", "unix://" + sock)
    monkeypatch.setattr(dc, "_DIRECT_DEAD", False)
    monkeypatch.setattr(dc, "_DF_CACHE", (0.0, {}))
    CALLS.clear()
    EXEC_CALLS.clear()
    monkeypatch.setattr(Handler, "exec_exit_code", 0, raising=False)
    STATE.update({"redis": "running", "postgres18": "exited"})
    yield sock
    srv.shutdown()
    srv.server_close()


def test_status_reports_daemon_and_counts(engine):
    st = dc.status()
    assert st["ok"] and st["daemon"] is True
    assert st["version"] == "29.9.2" and st["running"] == 1 and st["images"] == 5


def test_containers_lists_all_and_parses_ports(engine):
    rows = dc.containers()
    assert [r["name"] for r in rows] == ["redis", "postgres18"]
    assert rows[0]["ports"] == ["6379->6379/tcp"]
    assert rows[1]["state"] == "exited"


def test_containers_running_only(engine):
    assert [r["name"] for r in dc.containers(all_=False)] == ["redis"]


def test_images_normalizes_missing_tags(engine):
    rows = dc.images()
    assert rows[0]["tags"] == ["<none>:<none>"]  # sortowane: '<' przed 'n'
    nginx = [r for r in rows if r["tags"] == ["nginx:alpine"]][0]
    assert nginx["size_mb"] == 95.7 and nginx["id"] == "c" * 12


def test_health_reads_docker_health_block(engine):
    h = dc.health("redis")
    assert h["health"] == "healthy" and h["state"] == "running" and h["last_log"] == "ready"
    assert dc.health("postgres18")["health"] is None


def test_logs_demuxes_framing(engine):
    assert dc.logs("redis", tail=2) == "lineerr"


def test_action_start_stop_and_idempotent_304(engine):
    assert dc.action("postgres18", "start")["state"] == "running"
    assert STATE["postgres18"] == "running"
    again = dc.action("postgres18", "start")
    assert again["ok"] and again["already"] is True
    assert dc.action("postgres18", "stop")["state"] == "exited"


def test_name_is_url_encoded(engine):
    """Nazwa z kropką i myślnikiem — jedyne znaki specjalne, które demon dopuszcza."""
    name = "redis.v2-cache"
    STATE[name] = "running"
    assert dc.health(name)["state"] == "running"
    assert ("GET", "/containers/redis.v2-cache/json") in CALLS

    for call, expected in (
        (lambda: dc.logs(name), ("GET", "/containers/redis.v2-cache/logs?stdout=1&stderr=1&tail=100")),
        (lambda: dc.action(name, "start"), ("POST", "/containers/redis.v2-cache/start")),
    ):
        call()
        assert expected in CALLS


@pytest.mark.parametrize("bad", [
    "", "Upper", "repo tag", "repo:bad/tag", "repo?x=y", "a" * 256,
])
def test_invalid_image_refs(bad):
    with pytest.raises(dc.DockerError) as err:
        dc.check_image_ref(bad)
    assert err.value.kind == "invalid_image_ref"


@pytest.mark.parametrize("good", [
    "redis",
    "docker.io/library/redis:7",
    "a/b_c.d-e",
    "x" * 255,
    # port rejestru: Docker to przyjmuje (zmierzone), więc walidacja nie może odrzucać
    "registry:5000/sub/img:tag",
    "registry:5000/team/img",
    "localhost:5000/app:1.0",
])
def test_valid_image_refs(good):
    assert dc.check_image_ref(good) == good


@pytest.mark.parametrize("ref, expected", [
    ("alpine:3.20", ("alpine", "3.20")),
    ("nginx", ("nginx", "latest")),
    # tag jest po OSTATNIM dwukropku, nie po pierwszym — inaczej port rejestru
    # stałby się częścią tagu i pull poszedłby w złe miejsce
    ("registry:5000/sub/img:tag", ("registry:5000/sub/img", "tag")),
    ("registry:5000/sub/img", ("registry:5000/sub/img", "latest")),
    ("ghcr.io/foo/bar:v1.2", ("ghcr.io/foo/bar", "v1.2")),
])
def test_split_image_ref(ref, expected):
    assert dc.split_image_ref(ref) == expected


def test_pull_uses_registry_port_correctly(engine):
    """Ref z portem rejestru musi trafić do demona z poprawnym repo i tagiem."""
    dc.image_pull("registry:5000/sub/img:tag")
    # pull leci w wątku — czekamy na żądanie, nie zgadujemy czasu
    for _ in range(200):
        if CALLS:
            break
        threading.Event().wait(0.01)
    assert ("POST", "/images/create?fromImage=registry%3A5000%2Fsub%2Fimg&tag=tag") in CALLS


def test_image_pull_completes_and_parses_stream(engine):
    result = dc.image_pull("redis:7")
    assert result["status"] == "pulling"
    for _ in range(100):
        state = dc.pull_status(result["id"])
        if state["status"] != "pulling":
            break
        threading.Event().wait(0.01)
    assert state == {"status": "done", "progress": {"status": "Download complete"}}
    assert ("POST", "/images/create?fromImage=redis&tag=7") in CALLS


def test_image_pull_upstream_404_is_pull_failed(engine, monkeypatch):
    monkeypatch.setattr(Handler, "pull_status_code", 404)
    result = dc.image_pull("redis")
    for _ in range(100):
        state = dc.pull_status(result["id"])
        if state["status"] != "pulling":
            break
        threading.Event().wait(0.01)
    assert state["status"] == "pull_failed" and "registry unavailable" in state["error"]


def test_pull_status_expires_after_ttl(engine):
    """Po PULL_TTL_S wpis jest nieaktualny: stary id to not_found, dykt nie rośnie."""
    dc._IMAGE_PULLS.clear()
    first = dc.image_pull("redis")["id"]
    for _ in range(100):
        if dc.pull_status(first)["status"] != "pulling":
            break
        threading.Event().wait(0.01)
    assert "ts" not in dc.pull_status(first)
    # postarzenie wpisu zamiast czekania 10 minut
    dc._IMAGE_PULLS[first]["ts"] -= dc.PULL_TTL_S
    with pytest.raises(dc.DockerError) as exc:
        dc.pull_status(first)
    assert exc.value.kind == "not_found"
    # ewizacja przy zapisie: nowy pull usuwa wygasły wpis
    dc._IMAGE_PULLS["stale"] = {"status": "done", "ts": 0}
    fresh = dc.image_pull("redis")["id"]
    assert "stale" not in dc._IMAGE_PULLS and fresh in dc._IMAGE_PULLS


def test_demux_unknown_frame_type_returns_plain_text():
    """Bajt typu spoza 0/1/2 to nie ramka — treść bez nagłówka, nie surowe bajty."""
    assert dc._demux(b"ready\nlistening on 6379\n") == "ready\nlistening on 6379\n"
    assert dc._demux(b"\x07\x00\x00\x00\x00\x00\x00\x05hello") == "\x07\x00\x00\x00\x00\x00\x00\x05hello"
    # poprawna ramka nadal jest rozkodowana
    assert dc._demux(b"\x01\x00\x00\x00\x00\x00\x00\x03abc") == "abc"


@pytest.mark.parametrize("bad", [
    "a/b",          # slash rozciąłby ścieżkę
    "a#b",          # fragment obciąłby ścieżkę
    "a b",          # spacja
    "a?b",          # query w środku nazwy
    "redis?tail=1&stdout=1",
    "",             # pusto
    "a" * 256,      # dłuższe niż demon przyjmuje
])
def test_invalid_name_rejected_before_daemon(engine, bad):
    """Demon i tak odrzuca te nazwy (`only [a-zA-Z0-9][a-zA-Z0-9_.-]`), więc walidujemy lokalnie."""
    CALLS.clear()
    with pytest.raises(dc.DockerError) as err:
        dc.health(bad)
    assert err.value.kind == "invalid_name"
    assert "a-zA-Z0-9" in err.value.fix
    assert CALLS == []          # nic nie poszło do gniazda


@pytest.mark.parametrize("good", [
    "redis",
    "redis.v2-cache",
    "0start",
    "a" * 255,
    "0123456789ab",                       # skrócone ID
    "a" * 64,                             # pełne ID (hex)
])
def test_valid_names_pass(engine, good):
    """To, co demon przyjmuje, musi przejść walidację."""
    assert dc.check_ref(good) == good


def test_already_true_for_noop_stop(engine):
    STATE["postgres18"] = "exited"
    assert dc.action("postgres18", "stop")["already"] is True


def test_already_true_for_noop_start(engine):
    STATE["redis"] = "running"
    assert dc.action("redis", "start")["already"] is True


def test_restart_never_already(engine):
    assert dc.action("redis", "restart")["already"] is False


def test_start_on_paused_is_conflict_with_unpause_fix(engine):
    STATE["redis"] = "paused"
    with pytest.raises(dc.DockerError) as err:
        dc.action("redis", "start")
    assert err.value.kind == "conflict"
    assert "unpause" in err.value.fix


def test_action_rejects_unknown_op(engine):
    with pytest.raises(dc.DockerError) as err:
        dc.action("redis", "rm")
    assert err.value.kind == "unsupported" and "start" in err.value.fix


def test_missing_container_is_not_found(engine):
    with pytest.raises(dc.DockerError) as err:
        dc.health("nope")
    assert err.value.kind == "not_found" and "No such container" in str(err.value)


def test_daemon_down_is_classified(tmp_path, monkeypatch):
    monkeypatch.setenv("DOCKER_HOST", "unix://" + str(tmp_path / "absent.sock"))
    st = dc.status()
    assert st["ok"] is False and st["daemon"] is False
    assert st["kind"] in ("daemon_down",) and "systemctl start docker" in st["fix"]


def test_permission_denied_is_classified(engine, monkeypatch):
    def boom(*a, **k):
        raise PermissionError(13, "Permission denied")
    monkeypatch.setattr(dc, "_UnixHTTP", boom)
    # Bez tego fallback `newgrp` przejmie żądanie i zamaskuje wstrzyknięty błąd.
    monkeypatch.setattr(dc, "_NEWGRP", "")
    with pytest.raises(dc.DockerError) as err:
        dc.containers()
    assert err.value.kind == "permission_denied" and "usermod" in err.value.fix


def test_unsupported_docker_host(tmp_path, monkeypatch):
    monkeypatch.setenv("DOCKER_HOST", "tcp://127.0.0.1:2375")
    with pytest.raises(dc.DockerError) as err:
        dc.socket_path()
    assert err.value.kind == "unsupported"


def test_permission_denied_falls_back_to_newgrp(engine, monkeypatch):
    """Ten proces nie ma grupy docker → żądanie idzie przez setuid `newgrp`."""
    seen = {}

    def deny(*a, **k):
        raise dc.DockerError("brak uprawnień", "permission_denied", "fix")

    def via_newgrp(method, path, body, timeout):
        seen["call"] = (method, path)
        row = [{"Id": "e" * 64, "Names": ["/via-newgrp"], "Image": "x", "State": "running",
                "Status": "Up", "Ports": []}]
        return 200, json.dumps(row).encode()

    monkeypatch.setattr(dc, "_NEWGRP", "/usr/bin/newgrp")
    monkeypatch.setattr(dc, "_request_direct", deny)
    monkeypatch.setattr(dc, "_request_via_newgrp", via_newgrp)
    rows = dc.containers()
    assert rows[0]["name"] == "via-newgrp"
    assert seen["call"] == ("GET", "/containers/json?all=1")


def test_no_fork_per_request(engine, monkeypatch):
    """Po pierwszej odmowie kolejne żądania nadal działają, a worker startuje raz."""
    calls = 0

    def deny(*a, **k):
        raise dc.DockerError("brak uprawnień", "permission_denied", "fix")

    def via_newgrp(*a, **k):
        nonlocal calls
        calls += 1
        return 200, b"OK"

    monkeypatch.setattr(dc, "_NEWGRP", "/usr/bin/newgrp")
    monkeypatch.setattr(dc, "_DIRECT_DEAD", False)
    monkeypatch.setattr(dc, "_request_direct", deny)
    monkeypatch.setattr(dc, "_request_via_newgrp", via_newgrp)
    for _ in range(8):
        assert dc.request("GET", "/_ping") == (200, b"OK")
    assert calls == 8


def test_newgrp_worker_started_once(monkeypatch):
    """Osiem żądań po odmowie uprawnień tworzy jeden proces workera i wszystkie zwracają wynik."""
    started = []
    sent = []
    denied = {"n": 0}

    class FakeStdin:
        def write(self, line):
            sent.append(line)

        def flush(self):
            pass

    class FakeStdout:
        def readline(self):
            return '{"status": 200, "body": "OK"}\n'

    class FakeProc:
        stdin, stdout = FakeStdin(), FakeStdout()

        def poll(self):
            return None

    def fake_popen(argv, **kwargs):
        started.append(argv)
        return FakeProc()

    def deny(*a, **k):
        denied["n"] += 1
        raise dc.DockerError("brak uprawnień", "permission_denied", "fix")

    monkeypatch.setattr(dc, "_NEWGRP", "/usr/bin/newgrp")
    monkeypatch.setattr(dc, "_NEWGRP_PROC", None)
    monkeypatch.setattr(dc, "_DIRECT_DEAD", False)
    monkeypatch.setattr(dc, "_request_direct", deny)
    monkeypatch.setattr("subprocess.Popen", fake_popen)

    results = [dc.request("GET", "/_ping") for _ in range(8)]
    assert results == [(200, b"OK")] * 8
    assert denied["n"] == 1                      # ścieżka bezpośrednia sprawdzona raz
    assert len(started) == 1                     # jeden worker na proces
    assert started[0][-1].endswith("--serve")
    assert len(sent) == 8                        # każde żądanie obsłużone


def test_newgrp_fallback_not_used_for_other_errors(engine, monkeypatch):
    """Tylko EACCES idzie przez newgrp; awaria demona zostaje awarią demona."""
    def down(*a, **k):
        raise dc.DockerError("demon nie odpowiada", "daemon_down", "fix")

    monkeypatch.setattr(dc, "_NEWGRP", "/usr/bin/newgrp")
    monkeypatch.setattr(dc, "_request_direct", down)
    monkeypatch.setattr(dc, "_request_via_newgrp", lambda *a, **k: pytest.fail("nie powinno delegować"))
    with pytest.raises(dc.DockerError) as err:
        dc.containers()
    assert err.value.kind == "daemon_down"

def test_volumes_join_system_df_sizes(engine):
    """Rozmiar wolumenu jest tylko w `/system/df` (`/volumes` go nie ma)."""
    rows = {v["name"]: v for v in dc.volumes()}
    assert rows["pgdata"]["size_mb"] == 41.1 and rows["pgdata"]["driver"] == "local"
    assert rows["pgdata"]["mountpoint"].endswith("/volumes/pgdata/_data")
    assert rows["scratch"]["size_mb"] == 0.0          # UsageData: null liczy się jako zero


def test_networks_count_containers_from_container_list(engine):
    """`/networks` nie zwraca członków — liczba kontenerów pochodzi z listy kontenerów."""
    rows = {n["name"]: n for n in dc.networks()}
    assert rows["bridge"] == {"name": "bridge", "driver": "bridge", "scope": "local", "containers": 2}
    assert rows["idle"]["containers"] == 0


def test_disk_usage_sums_system_df(engine):
    du = dc.disk_usage()
    assert du["images_mb"] == 1345.1 and du["volumes_mb"] == 41.1
    assert du["containers_mb"] == 0.0
    assert du["counts"] == {"images": 2, "containers": 2, "volumes": 2}


def test_system_df_cached_30s(engine):
    """Dwa wywołania to jedno żądanie — licznik, nie zegar."""
    for _ in range(3):
        dc.volumes()
        dc.disk_usage()
    assert len([c for c in CALLS if c == ("GET", "/system/df")]) == 1


def test_df_cache_switchable(engine, monkeypatch):
    monkeypatch.setattr(dc, "_DF_TTL", 0)
    dc.volumes(), dc.disk_usage()
    assert len([c for c in CALLS if c == ("GET", "/system/df")]) == 2


def test_df_cache_expires(engine, monkeypatch):
    dc.volumes()
    stamp, data = dc._DF_CACHE
    monkeypatch.setattr(dc, "_DF_CACHE", (stamp - dc._DF_TTL, data))   # postarza wpis
    dc.volumes()
    assert len([c for c in CALLS if c == ("GET", "/system/df")]) == 2


def test_exec_run_echo_allowlisted_and_demuxes_output(engine):
    assert dc.exec_run("redis", ["echo", "hello"]) == {"exit_code": 0, "output": "hello"}
    assert ("POST", "/containers/redis/exec") in CALLS
    assert EXEC_CALLS == [
        ("/containers/redis/exec", {"Cmd": ["echo", "hello"], "AttachStdout": True, "AttachStderr": True}),
        ("/exec/exec123/start", {"Detach": False, "Tty": False}),
    ]
    assert ("GET", "/exec/exec123/json") in CALLS


def test_exec_run_denies_rm_without_allow_any(engine):
    with pytest.raises(dc.DockerError) as err:
        dc.exec_run("redis", ["rm", "-rf", "/"], allow_any=False)
    assert err.value.kind == "exec_denied"
    assert CALLS == []


def test_exec_run_denies_shell_interpreter(engine):
    """`sh -c` znosił allowlistę: sh przyjmuje dowolne polecenie argumentem."""
    for argv in (["sh", "-c", "id -un"], ["bash", "-c", "cat /etc/shadow"]):
        with pytest.raises(dc.DockerError) as err:
            dc.exec_run("redis", argv, allow_any=False)
        assert err.value.kind == "exec_denied", argv
    assert CALLS == []


def test_exec_run_denies_shell_metacharacters(engine):
    """`echo a;id` wykonuje dwa polecenia mimo dozwolonego programu."""
    for argv in (["echo", "a;id"], ["ls", "|", "sh"], ["cat", "$(id)"], ["echo", "a&&id"]):
        with pytest.raises(dc.DockerError) as err:
            dc.exec_run("redis", argv, allow_any=False)
        assert err.value.kind == "exec_denied", argv
    assert CALLS == []


def test_exec_run_allow_any_still_reaches_engine(engine):
    """allow_any=true to świadoma furtka (za zgodą bramki) i nadal ma działać."""
    assert dc.exec_run("redis", ["sh", "-c", "id -un"], allow_any=True) == {
        "exit_code": 0, "output": "hello"}


def test_exec_run_timeout_is_classified(monkeypatch):
    def timeout(method, path, body=None, timeout=5.0):
        raise dc.DockerError("timed out", "timeout")

    monkeypatch.setattr(dc, "request", timeout)
    with pytest.raises(dc.DockerError) as err:
        dc.exec_run("redis", ["echo", "hello"])
    assert err.value.kind == "exec_timeout"


def test_exec_run_returns_nonzero_exit_code(engine, monkeypatch):
    monkeypatch.setattr(Handler, "exec_exit_code", 7)
    assert dc.exec_run("redis", ["echo", "failure"]) == {"exit_code": 7, "output": "hello"}


def test_inspect_raw_is_untouched_engine_json(engine):
    raw = dc.inspect_raw("redis", raw=True)
    assert raw["Id"] == "redis" and "State" in raw and "RestartCount" in raw
    assert raw["Config"]["Env"][0] == "CAMOFOX_API_KEY=s3cr3t-value"


def test_inspect_raw_default_is_redacted(engine):
    """Bez `raw=True` sekrety nie wychodzą z adaptera — także dla wołających spoza panelu."""
    raw = dc.inspect_raw("redis")
    assert raw["Config"]["Env"] == ["CAMOFOX_API_KEY=***", "CAMOFOX_ADMIN_KEY=***", "PATH=/usr/bin:/bin"]


def test_container_row_parses_health_from_status(engine):
    """`/containers/json` nie ma pola health — jedynym źródłem jest tekst Status."""
    row = dc.containers()[0]
    assert row["health"] == "healthy" and row["status"] == "Up 2 hours (healthy)"
    assert dc.containers()[1]["health"] is None


@pytest.mark.parametrize("status, expected", [
    ("Up 2 hours (healthy)", "healthy"),
    ("Up 2 hours (unhealthy)", "unhealthy"),
    ("Up 3 seconds (health: starting)", "starting"),
    ("Up 2 hours", None),
    ("Exited (0) 5 minutes ago", None),
    ("", None),
    (None, None),
])
def test_container_row_health_shapes(status, expected):
    """Trzy kształty z demona plus brak — „(unhealthy)" zawiera „healthy" jako podciąg."""
    assert dc._container_row({"Id": "a" * 64, "Names": ["/x"], "Status": status})["health"] == expected


def test_inspect_redact_masks_values_keeps_shape(engine):
    data = dc.inspect("redis")
    assert data["redacted"] is True
    assert data["redacted_keys"] == ["CAMOFOX_ADMIN_KEY", "CAMOFOX_API_KEY"]
    # kształt JSON bez zmian: klucze i nie-sekrety zostają, maskowana jest wartość
    assert data["Config"]["Env"] == ["CAMOFOX_API_KEY=***", "CAMOFOX_ADMIN_KEY=***", "PATH=/usr/bin:/bin"]
    assert data["Id"] == "redis" and "State" in data


def test_inspect_redact_masks_secret_named_dict_keys():
    """Sekret w kluczu dict (np. Config.Labels) też musi zniknąć, nie tylko w Env."""
    clean, keys = dc._redact({"Config": {"Env": ["PLAIN=1"], "Labels": {"api_token": "abc", "tier": "web"}},
                              "State": {"Running": True}})
    assert clean["Config"]["Labels"] == {"api_token": "***", "tier": "web"}
    assert clean["Config"]["Env"] == ["PLAIN=1"]
    assert keys == ["api_token"]


def test_inspect_raw_true_skips_redaction(engine):
    data = dc.inspect("redis", raw=True)
    assert "redacted" not in data
    assert data["Config"]["Env"][0] == "CAMOFOX_API_KEY=s3cr3t-value"


def test_unpause_resumes_paused_container(engine):
    STATE["redis"] = "paused"
    result = dc.action("redis", "unpause")
    assert result["state"] == "running" and result["already"] is False
    assert STATE["redis"] == "running"
    assert ("POST", "/containers/redis/unpause") in CALLS


def test_unpause_already_when_not_paused(engine):
    """`already` dla unpause: true, gdy stan nie jest 'paused' — nic do wznowienia."""
    assert dc.action("redis", "unpause")["already"] is True


def test_unpause_conflict_is_noop_not_error(engine):
    """Demon odpowiada 500 na unpause działającego kontenera — adapter nie pyta go wcale."""
    result = dc.action("redis", "unpause")
    assert result["ok"] is True and result["already"] is True and result["state"] == "running"
    assert ("POST", "/containers/redis/unpause") not in CALLS


def test_inspect_raw_validates_name(engine):
    CALLS.clear()
    with pytest.raises(dc.DockerError) as err:
        dc.inspect_raw("a/b")
    assert err.value.kind == "invalid_name" and CALLS == []


# --------------------------------------------------- run / create / rm / prune

def test_run_container_creates_and_starts(engine):
    CALLS.clear()
    result = dc.run_container("alpine:3.20", cmd=["echo", "x"], name="dctl-run")
    assert result["started"] is True and result["image"] == "alpine:3.20"
    assert ("POST", "/containers/create?name=dctl-run") in CALLS
    assert any(p.startswith("/containers/") and p.endswith("/start") for _, p in CALLS)


def test_run_container_create_only_does_not_start(engine):
    CALLS.clear()
    result = dc.create_container("alpine:3.20", name="dctl-created")
    assert result["started"] is False
    assert not any(p.endswith("/start") for _, p in CALLS)


def test_run_container_rejects_host_path_mount(engine):
    """Montowanie ścieżki hosta to eskalacja do roota — musi paść lokalnie, bez demona."""
    for bad in ("/:/host", "/etc:/etc", "./data:/data", "~/x:/x"):
        CALLS.clear()
        with pytest.raises(dc.DockerError) as err:
            dc.run_container("alpine", volumes=[bad])
        assert err.value.kind == "invalid_mount", bad
        assert CALLS == [], f"{bad} dotarło do demona"


def test_run_container_accepts_named_volume(engine):
    CALLS.clear()
    dc.run_container("alpine", volumes=["dctl-data:/data"])
    bind = [b for _, p in CALLS for b in [p]]
    assert ("POST", "/containers/create") in CALLS


def test_run_container_validates_ports(engine):
    CALLS.clear()
    with pytest.raises(dc.DockerError) as err:
        dc.run_container("alpine", ports=["99999:80"])
    assert err.value.kind == "invalid_port" and CALLS == []
    with pytest.raises(dc.DockerError) as err2:
        dc.run_container("alpine", ports=["abc"])
    assert err2.value.kind == "invalid_port"


def test_run_container_validates_image_ref(engine):
    CALLS.clear()
    with pytest.raises(dc.DockerError) as err:
        dc.run_container("ZŁY OBRAZ!")
    assert err.value.kind == "invalid_image_ref" and CALLS == []


def test_run_container_validates_env(engine):
    with pytest.raises(dc.DockerError) as err:
        dc.run_container("alpine", env=["BEZ_ROWNASIA"])
    assert err.value.kind == "invalid_env"


def test_remove_container_refuses_running_without_force(engine, monkeypatch):
    monkeypatch.setattr(dc, "inspect_raw", lambda name, raw=False: {"State": {"Status": "running"}})
    CALLS.clear()
    with pytest.raises(dc.DockerError) as err:
        dc.remove_container("redis", force=False)
    assert err.value.kind == "conflict" and CALLS == []


def test_remove_container_force_deletes(engine, monkeypatch):
    monkeypatch.setattr(dc, "inspect_raw", lambda name, raw=False: {"State": {"Status": "exited"}})
    CALLS.clear()
    out = dc.remove_container("redis", force=True)
    assert out["removed"] is True and out["was"] == "exited"
    assert any(m == "DELETE" for m, _ in CALLS)


def test_prune_rejects_unknown_target(engine):
    with pytest.raises(dc.DockerError) as err:
        dc.prune("wszystko")
    assert err.value.kind == "unsupported"


def test_prune_summary_counts_without_mutating(engine):
    CALLS.clear()
    summary = dc.prune_summary("containers")
    assert summary["target"] == "containers" and "count" in summary
    assert not any(m == "POST" for m, _ in CALLS), "podsumowanie nie może mutować"


# ------------------------------------------------- redakcja po wartości + log

def test_redact_masks_secret_by_value_not_only_name():
    """Sekret pod nieszkodliwą nazwą (`FOO=<token>`) musi zniknąć tak samo."""
    token = "ghp_9fK2mQ7pLxV4nR8sT1wY6zA3bC5dE0fG7hJ"
    clean, keys = dc._redact({"FOO": token, "Blisko": "x"})
    assert clean["FOO"] == dc.REDACTED
    assert "FOO" in keys


def test_redact_keeps_benign_long_values():
    """Ścieżki, wersje i flagi JVM nie są sekretami — maskowanie ich psuje inspect."""
    cases = {
        "PATH": "/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin",
        "JAVA_OPTS": "-Xms512m -Xmx1024m -XX:+UseG1GC -Dfile.encoding=UTF-8",
        "CAMOFOX_PROFILE_DIR": "/home/camofox/.camofox/profiles",
        "VERSION": "2.0.0-rc1",
        "SHORT": "abc",
    }
    clean, keys = dc._redact(dict(cases))
    for name, value in cases.items():
        assert clean[name] == value, f"{name} zostało zamaskowane bez powodu"
    assert keys == []


def test_redact_still_masks_by_name_regardless_of_value():
    """Krótki sekret pod mówiącą nazwą nadal musi zniknąć."""
    clean, keys = dc._redact({"DB_PASSWORD": "abc"})
    assert clean["DB_PASSWORD"] == dc.REDACTED and keys == ["DB_PASSWORD"]


def test_redact_env_list_uses_value_heuristic():
    env = ["PATH=/usr/bin:/bin", "FOO=Zx8Qm2Lp7Rt4Vn9Ws3Yb6Kc1Hd5Jf0Ga"]
    clean, keys = dc._redact({"Config": {"Env": env}})
    assert clean["Config"]["Env"][0] == env[0], "PATH nie może być maskowany"
    assert clean["Config"]["Env"][1] == f"FOO={dc.REDACTED}"
    assert "FOO" in keys


def test_entropy_separates_token_from_path():
    token = "Zx8Qm2Lp7Rt4Vn9Ws3Yb6Kc1Hd5Jf0Ga"
    path = "/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin"
    assert dc._entropy(token) > dc._VALUE_MIN_ENTROPY
    assert dc._entropy(path) < dc._VALUE_MIN_ENTROPY


def test_value_heuristic_ignores_hashes_timestamps_and_ids():
    """Hash obrazu, ID i znacznik czasu są długie i entropijne, a sekretami nie są.

    Zmierzone na `inspect camofox`: 16 z 19 „trafień" to były hashe, ID i daty.
    """
    not_secrets = [
        "49f8e02f9fb0e191b406845482745efc72f835db06789e3a34e77a6ff1497046",  # digest
        "eca3025f1cb53eae75c24f2a078aaa14c310be83b0cb45eebb0aa0eed276b6c1",  # ID
        "2026-11-14T05:39:22.123456789Z",                                     # timestamp
        "com.docker.compose.config-hash=663f1a2b",                             # label
        "text/plain; charset=utf-8",                                          # MIME
    ]
    for value in not_secrets:
        assert not dc._looks_secret(value), value


def test_value_heuristic_catches_real_token_shapes():
    for token in ("ghp_9fK2mQ7pLxV4nR8sT1wY6zA3bC5dE0fG7hJ",
                  "Zx8Qm2Lp7Rt4Vn9Ws3Yb6Kc1Hd5Jf0GaPpLlKk",
                  "AKIA2Xy7QmK9Lp3Rt6Vn"):
        assert dc._looks_secret(token), token


def test_inspect_does_not_mask_hashes_or_timestamps():
    """`inspect` nie może oznaczać hashy i dat jako sekretów — inaczej widok raw traci sens."""
    payload = {"Image": "sha256:49f8e02f9fb0e191b406845482745efc72f835db06789e3a34e77a6ff1497046",
               "Id": "eca3025f1cb53eae75c24f2a078aaa14c310be83b0cb45eebb0aa0eed276b6c1",
               "StartedAt": "2026-11-14T05:39:22.123456789Z"}
    clean, keys = dc._redact(payload)
    assert keys == [], f"fałszywe alarmy: {keys}"
    assert clean == payload


def test_configure_logging_is_idempotent_and_writes(tmp_path, monkeypatch):
    """Handler jest jeden, a wpis naprawdę ląduje w pliku."""
    log_file = tmp_path / "docker-ctl.log"
    monkeypatch.setattr(dc, "LOG_FILE", log_file)
    monkeypatch.setattr(dc, "LOG_DIR", tmp_path)
    for h in list(dc.log.handlers):
        if getattr(h, "_docker_ctl", False):
            dc.log.removeHandler(h)
    dc.configure_logging()
    dc.configure_logging()                      # drugi raz nie dokłada handlera
    own = [h for h in dc.log.handlers if getattr(h, "_docker_ctl", False)]
    assert len(own) == 1
    dc.log.info("testowy wpis")
    for h in own:
        h.flush()
    assert log_file.exists() and "testowy wpis" in log_file.read_text(encoding="utf-8")


# --------------------------------------------------------------------------- #
# Transport: wybór gniazda per-OS (best-effort dla Windows/macOS)
# --------------------------------------------------------------------------- #


def test_socket_path_uses_npipe_on_windows(monkeypatch):
    monkeypatch.delenv("DOCKER_HOST", raising=False)
    monkeypatch.setattr(dc.sys, "platform", "win32")
    assert dc.socket_path() == dc.WINDOWS_PIPE


def test_socket_path_parses_npipe_docker_host(monkeypatch):
    monkeypatch.setenv("DOCKER_HOST", "npipe:////./pipe/docker_engine")
    assert dc.socket_path() == r"\\.\pipe\docker_engine"


def test_named_pipe_http_speaks_http11_over_a_file(monkeypatch, tmp_path):
    """Pipe jest plikiem: request idzie jednym write, odpowiedź parsuje HTTPResponse."""
    import io

    class FakePipe(io.BytesIO):
        def write(self, data):
            self.sent = data
            return len(data)

    body = b'{"ok":true}'
    wire = b"HTTP/1.1 200 OK\r\nContent-Length: " + str(len(body)).encode() + b"\r\n\r\n" + body
    pipe = FakePipe()
    monkeypatch.setattr(dc, "open", lambda *a, **k: pipe, raising=False)
    monkeypatch.setattr("builtins.open", lambda *a, **k: pipe)

    class OneShot(FakePipe):
        def __init__(self):
            super().__init__(wire)

    conn = dc._NamedPipeHTTP(r"\\.\pipe\docker_engine")
    conn.sock = OneShot()
    conn.request("GET", "/containers/json", body=None, headers={"Content-Type": "application/json"})
    resp = conn.getresponse()
    assert resp.status == 200
    assert resp.read() == body
    assert conn.sock.sent.startswith(b"GET /containers/json HTTP/1.1\r\n")


def test_named_pipe_connects_lazily(monkeypatch, tmp_path):
    """Bez tego getresponse() sięgał po self.sock == None — wykryte w CI na Windows."""
    import io

    body = b'{"ok":true}'
    wire = b"HTTP/1.1 200 OK\r\nContent-Length: " + str(len(body)).encode() + b"\r\n\r\n" + body
    opened = []

    class Pipe:
        """Write idzie w próżnię, read czyta odpowiedź — pipe nie jest buforem echo."""

        def __init__(self):
            self.sent = b""
            self._in = io.BytesIO(wire)

        def write(self, data):
            self.sent += data
            return len(data)

        def read(self, size=-1):
            return self._in.read(size)

        def readline(self, limit=-1):
            return self._in.readline(limit)

        def readinto(self, buffer):
            return self._in.readinto(buffer)

        def close(self):
            pass

    def fake_open(path, mode="r+b", buffering=0):
        opened.append(path)
        return Pipe()

    monkeypatch.setattr("builtins.open", fake_open)
    conn = dc._NamedPipeHTTP(r"\\.\pipe\docker_engine")
    conn.request("GET", "/_ping", body=None, headers={})
    assert conn.sock is None          # request() sam nie łączy
    resp = conn.getresponse()
    assert resp.status == 200 and opened
    assert resp.read() == body
    assert conn.sock.sent.startswith(b"GET /_ping HTTP/1.1\r\n")


def test_missing_pipe_is_a_daemon_down_error(monkeypatch):
    """Brak Dockera na Windows to daemon_down, nie AttributeError."""
    monkeypatch.setenv("DOCKER_HOST", "npipe:////./pipe/docker_engine")

    def boom(*a, **k):
        raise FileNotFoundError("pipe")

    monkeypatch.setattr("builtins.open", boom)
    with pytest.raises(dc.DockerError) as exc:
        dc._request_direct("GET", "/_ping", None, 1.0)
    assert exc.value.kind == "daemon_down"
