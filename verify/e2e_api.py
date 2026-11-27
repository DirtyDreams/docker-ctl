"""End-to-end: prawdziwy HTTP po TCP, prawdziwy Docker, prawdziwy router panelu.

Nie mock: ładuje `dashboard/plugin_api.py` na żywym module klienta, podnosi
uvicorn na 127.0.0.1:<wolny port> i woła endpointy jak panel.
"""
import importlib.util
import json
import socket
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request
from pathlib import Path

PLUGIN = Path(__file__).resolve().parents[1]
NAME = "docker-ctl-e2e"

def load(name, path):
    spec = importlib.util.spec_from_file_location(name, path)
    mod = importlib.util.module_from_spec(spec)
    sys.modules[name] = mod
    spec.loader.exec_module(mod)
    return mod

api = load("hermes_dashboard_plugin_docker_ctl_e2e", PLUGIN / "dashboard" / "plugin_api.py")
from fastapi import FastAPI
import uvicorn

app = FastAPI()
app.include_router(api.router, prefix="/api/plugins/docker-ctl")

s = socket.socket(); s.bind(("127.0.0.1", 0)); PORT = s.getsockname()[1]; s.close()
server = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=PORT, log_level="error"))
threading.Thread(target=server.run, daemon=True).start()
for _ in range(100):
    try:
        urllib.request.urlopen(f"http://127.0.0.1:{PORT}/api/plugins/docker-ctl/status", timeout=1)
        break
    except Exception:
        time.sleep(0.05)

BASE = f"http://127.0.0.1:{PORT}/api/plugins/docker-ctl"

def call(path, method="GET"):
    req = urllib.request.Request(BASE + path, method=method)
    try:
        with urllib.request.urlopen(req, timeout=45) as r:
            return r.status, json.loads(r.read() or b"{}")
    except urllib.error.HTTPError as e:
        return e.code, json.loads(e.read() or b"{}")

results = []
def ok(label, cond, extra=""):
    results.append((label, bool(cond), extra))
    print(("PASS  " if cond else "FAIL  ") + label + (f"  [{extra}]" if extra and not cond else ""))

def sh(*a):
    return subprocess.run(a, capture_output=True, text=True)

sh("docker", "rm", "-f", NAME)
sh("docker", "run", "-d", "--name", NAME, "alpine", "sh", "-c", "echo hello-e2e; sleep 300")

try:
    # start/stop/restart/status/logi — przez HTTP
    code, body = call("/status")
    ok("status: 200 + demon", code == 200 and body.get("daemon") is True, str(body)[:120])

    code, body = call("/containers")
    names = [c["name"] for c in body.get("containers", [])]
    ok("containers: nasz kontener na liście", code == 200 and NAME in names, str(names)[:120])

    code, body = call(f"/containers/{NAME}/health")
    ok("status kontenera: running", code == 200 and body.get("state") == "running", str(body)[:140])

    code, body = call(f"/containers/{NAME}/logs?tail=50")
    ok("logi: treść z kontenera", code == 200 and "hello-e2e" in body.get("logs", ""), str(body)[:140])
    ok("logi: tail w odpowiedzi", body.get("tail") == 50, str(body.get("tail")))

    code, body = call(f"/containers/{NAME}/stop", "POST")
    ok("stop: 200 + exited", code == 200 and body.get("state") == "exited", str(body)[:140])
    ok("stop: already=false (stan się zmienił)", body.get("already") is False, str(body.get("already")))

    code, body = call(f"/containers/{NAME}/stop", "POST")
    ok("stop na zatrzymanym: already=true", code == 200 and body.get("already") is True, str(body)[:140])

    code, body = call(f"/containers/{NAME}/start", "POST")
    ok("start: 200 + running", code == 200 and body.get("state") == "running", str(body)[:140])

    code, body = call(f"/containers/{NAME}/restart", "POST")
    ok("restart: 200 + running + already=false",
       code == 200 and body.get("state") == "running" and body.get("already") is False, str(body)[:140])

    # scenariusze błędów
    code, body = call("/containers/nie-ma-takiego/health")
    d = body.get("detail", {})
    ok("błąd: brak kontenera → 404 not_found", code == 404 and d.get("kind") == "not_found", str(body)[:140])

    code, body = call("/containers/z%C5%82a%20nazwa/health")
    d = body.get("detail", {})
    ok("błąd: zła nazwa → 422 invalid_name", code == 422 and d.get("kind") == "invalid_name", str(body)[:140])
    ok("błąd: fix mówi o dozwolonym formacie", "a-zA-Z0-9" in d.get("fix", ""), d.get("fix", "")[:80])

    code, body = call(f"/containers/{NAME}/rm", "POST")
    d = body.get("detail", {})
    ok("błąd: akcja spoza allowlisty → 400", code == 400 and d.get("kind") == "unsupported", str(body)[:140])

    code, _ = call(f"/containers/{NAME}/health")
    still = sh("docker", "inspect", "-f", "{{.State.Status}}", NAME).stdout.strip()
    ok("po odrzuconej akcji kontener nietknięty", still == "running", still)

    sh("docker", "pause", NAME)
    code, body = call(f"/containers/{NAME}/start", "POST")
    d = body.get("detail", {})
    ok("błąd: paused → 409 conflict", code == 409 and d.get("kind") == "conflict", str(body)[:140])
    ok("błąd: fix wskazuje unpause", "unpause" in d.get("fix", ""), d.get("fix", "")[:80])
    sh("docker", "unpause", NAME)
finally:
    sh("docker", "rm", "-f", NAME)
    server.should_exit = True

passed = sum(1 for _, c, _ in results if c)
print(f"\nE2E {'OK' if passed == len(results) else 'FAIL'}  {passed}/{len(results)}")
sys.exit(0 if passed == len(results) else 1)
