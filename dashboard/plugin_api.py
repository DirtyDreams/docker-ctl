"""Warstwa HTTP panelu — ``/api/plugins/docker-ctl``.

Cienka: trasy wołają ``docker_client`` (ten sam moduł, którego używają narzędzia
agenta). Żadnej logiki Dockera tutaj, żeby panel i agent nie rozjechały się
w zachowaniu. Mutacje to POST; odczyt to GET.

Importowany przez ścieżkę jako ``hermes_dashboard_plugin_docker_ctl`` — płaski
``import docker_client`` trafiłby w ``sys.modules`` do modułu innej wtyczki.
"""

from __future__ import annotations

import importlib.util
import logging
import sys
from pathlib import Path
from typing import Any

log = logging.getLogger("docker_ctl")

_HERE = Path(__file__).resolve().parent
_CLIENT = _HERE.parent / "docker_client.py"
_PLUGIN = _HERE.parent / "__init__.py"
_MODULE = "hermes_dashboard_plugin_docker_ctl_client"
_GATE_MODULE = "hermes_dashboard_plugin_docker_ctl_plugin"

if _GATE_MODULE in sys.modules:
    plugin = sys.modules[_GATE_MODULE]
else:
    _spec = importlib.util.spec_from_file_location(_GATE_MODULE, _PLUGIN)
    if _spec is None or _spec.loader is None:  # pragma: no cover
        raise ImportError(f"nie można załadować {_PLUGIN}")
    plugin = importlib.util.module_from_spec(_spec)
    sys.modules[_GATE_MODULE] = plugin
    _spec.loader.exec_module(plugin)

if _MODULE in sys.modules:
    dc = sys.modules[_MODULE]
else:
    _spec = importlib.util.spec_from_file_location(_MODULE, _CLIENT)
    if _spec is None or _spec.loader is None:  # pragma: no cover
        raise ImportError(f"nie można załadować {_CLIENT}")
    dc = importlib.util.module_from_spec(_spec)
    sys.modules[_MODULE] = dc
    _spec.loader.exec_module(dc)

dc.configure_logging()   # po załadowaniu klienta: jeden plik logu na całą wtyczkę

# Compose to osobna binarka CLI — ten sam moduł co narzędzia agenta.
_MODULE_COMPOSE = "hermes_dashboard_plugin_docker_ctl_compose"
if _MODULE_COMPOSE in sys.modules:
    _compose = sys.modules[_MODULE_COMPOSE]
else:
    _spec_c = importlib.util.spec_from_file_location(_MODULE_COMPOSE, _HERE.parent / "compose_runner.py")
    if _spec_c is None or _spec_c.loader is None:  # pragma: no cover
        raise ImportError("nie można załadować compose_runner.py")
    _compose = importlib.util.module_from_spec(_spec_c)
    sys.modules[_MODULE_COMPOSE] = _compose
    _spec_c.loader.exec_module(_compose)

try:
    from fastapi import APIRouter, Header, HTTPException
    from fastapi.concurrency import run_in_threadpool
except ImportError:  # testy logiki nie potrzebują FastAPI
    APIRouter = None  # type: ignore[assignment]
    Header = None  # type: ignore[assignment]
    HTTPException = None  # type: ignore[assignment]
    run_in_threadpool = None  # type: ignore[assignment]

router = APIRouter() if APIRouter is not None else None

try:
    from pydantic import BaseModel, Field
except ImportError:  # testy logiki bez FastAPI
    class BaseModel:  # type: ignore[no-redef]
        def __init__(self, **kw: Any) -> None:
            for key, value in kw.items():
                setattr(self, key, value)

    def Field(default: Any = None, **_: Any) -> Any:  # type: ignore[no-redef]
        return default


class PullBody(BaseModel):
    """Ciało POST /images/pull — `ref` wymagane, walidacja formatu po stronie klienta."""
    ref: str | None = Field(default=None, description="repozytorium obrazu, np. alpine:3.20")


class ExecBody(BaseModel):
    """Ciało POST /containers/{name}/exec."""
    cmd: list[str] | None = Field(default=None, description="polecenie jako tablica argumentów")
    allow_any: bool = Field(default=False, description="zezwól na polecenie spoza allowlisty")

_STATUS_CODES = {"permission_denied": 403, "daemon_down": 503, "not_found": 404,
                 "unsupported": 400, "conflict": 409, "timeout": 504,
                 "invalid_name": 422, "invalid_image": 422, "invalid_image_ref": 422,
                 "pull_failed": 502, "exec_denied": 403, "exec_timeout": 504,
                 # compose_runner ma własne rodzaje — ten sam kontrakt błędu
                 "invalid_path": 422, "invalid_port": 422, "invalid_env": 422,
                 "invalid_cmd": 422, "invalid_mount": 422,
                 "compose_missing": 503, "compose_error": 502, "compose_timeout": 504}

# Kontrakt akcji: tylko te trzy, tylko POST. Cokolwiek innego to 400 z allowlistą.
ALLOWED_ACTIONS = ("start", "stop", "restart", "unpause")


def _raise(exc: Exception) -> None:
    """DockerError/ComposeError → czytelny kod HTTP z rodzajem i podpowiedzią w detalu."""
    if isinstance(exc, (dc.DockerError, _compose.ComposeError)):
        code = _STATUS_CODES.get(exc.kind, 502)
        raise HTTPException(status_code=code, detail={"error": str(exc), "kind": exc.kind, "fix": exc.fix})
    raise HTTPException(status_code=500, detail={"error": str(exc), "kind": "unexpected"})


if router is not None:

    @router.get("/status")
    def status() -> dict[str, Any]:
        # Status nigdy nie rzuca: awaria demona jest częścią payloadu (ok:false).
        return dc.status()

    @router.get("/containers")
    def containers(all: bool = True) -> dict[str, Any]:
        try:
            return {"ok": True, "containers": dc.containers(all_=all)}
        except Exception as exc:
            _raise(exc)

    @router.get("/containers/{name}/logs")
    def logs(name: str, tail: int = dc.LOG_TAIL_DEFAULT) -> dict[str, Any]:
        try:
            return {"ok": True, "container": name, "tail": tail, "logs": dc.logs(name, tail=tail)}
        except Exception as exc:
            _raise(exc)

    @router.get("/containers/{name}/health")
    def health(name: str) -> dict[str, Any]:
        try:
            return {"ok": True, **dc.health(name)}
        except Exception as exc:
            _raise(exc)

    @router.get("/images")
    def images() -> dict[str, Any]:
        try:
            return {"ok": True, "images": dc.images()}
        except Exception as exc:
            _raise(exc)

    @router.get("/volumes")
    def volumes() -> dict[str, Any]:
        try:
            return {"ok": True, "volumes": dc.volumes()}
        except Exception as exc:
            _raise(exc)

    @router.get("/networks")
    def networks() -> dict[str, Any]:
        try:
            return {"ok": True, "networks": dc.networks()}
        except Exception as exc:
            _raise(exc)

    @router.get("/usage")
    def usage() -> dict[str, Any]:
        try:
            return {"ok": True, **dc.disk_usage()}
        except Exception as exc:
            _raise(exc)

    @router.get("/containers/{name}/inspect")
    def inspect(name: str, raw: bool = False, confirmed: bool = False) -> dict[str, Any]:
        # `raw=true` niesie Config.Env z sekretami — ta sama zgoda co przy mutacjach.
        if raw and not confirmed:
            denied = plugin._gate_mutations("docker_inspect", {"container": name, "raw": True})
            if isinstance(denied, dict):
                raise HTTPException(status_code=403,
                                    detail={"error": denied.get("message", "Wymagana zgoda"),
                                            "kind": "approval_required",
                                            "fix": "Surowy inspect zawiera sekrety; dodaj ?raw=true&confirmed=true."})
        try:
            return {"ok": True, "container": name, "inspect": dc.inspect(name, raw=raw)}
        except Exception as exc:
            _raise(exc)

    @router.post("/images/pull", status_code=202)
    async def image_pull(payload: PullBody | None = None) -> dict[str, Any]:
        if payload is None or not isinstance(payload.ref, str) or not payload.ref.strip():
            raise HTTPException(status_code=400,
                                detail={"error": "Wymagane ciało JSON z niepustym polem 'ref'.",
                                        "kind": "invalid_body",
                                        "fix": 'wyślij {"ref": "repo:tag"}'})
        # Ciało jako model Pydantic: FastAPI samo je sparsuje i odrzuci brak `ref`
        # kodem 422, zamiast czytać `Request` ręcznie (poprzednia wersja odnosiła
        # się do niezdefiniowanego `_current_request` i wywracała każdy POST).
        try:
            result = await run_in_threadpool(dc.image_pull, payload.ref)
            return {"ok": True, **result}
        except Exception as exc:
            _raise(exc)

    @router.get("/images/pull/{pull_id}")
    async def image_pull_status(pull_id: str) -> dict[str, Any]:
        try:
            return {"ok": True, **await run_in_threadpool(dc.pull_status, pull_id)}
        except Exception as exc:
            _raise(exc)

    @router.post("/containers/{name}/exec")
    async def exec_container(name: str, payload: ExecBody | None = None,
                             confirmed: bool = False) -> dict[str, Any]:
        if payload is None or not isinstance(payload.cmd, list) or not payload.cmd:
            raise HTTPException(status_code=400,
                                detail={"error": "Wymagane ciało JSON z tablicą 'cmd'.",
                                        "kind": "invalid_body",
                                        "fix": 'wyślij {"cmd": ["sh", "-c", "..."]}'})
        # `confirmed` to ta sama zgoda, którą agent dostaje od hooka pre_tool_call —
        # trasa panelu nie może być obejściem bramki (bez niej exec biegł jako root).
        if not confirmed:
            denied = plugin._gate_mutations("docker_exec",
                                            {"container": name, "cmd": payload.cmd})
            if isinstance(denied, dict):
                log.warning("exec denied container=%s argv0=%s", name, payload.cmd[0][:64])
                raise HTTPException(status_code=403,
                                    detail={"error": denied.get("message", "Wymagana zgoda na mutację"),
                                            "kind": "exec_denied",
                                            "fix": "Potwierdź tę operację w panelu i spróbuj ponownie."})
        try:
            result = await run_in_threadpool(dc.exec_run, name, payload.cmd, allow_any=payload.allow_any)
            return {"ok": True, **result}
        except Exception as exc:
            _raise(exc)

    @router.post("/containers/{name}/{action}")
    async def action(name: str, action: str, confirmed: bool = False) -> dict[str, Any]:
        # Allowlista przed walidacją nazwy: literówka w op nie ma szans dojść do demona.
        if action not in ALLOWED_ACTIONS:
            raise HTTPException(status_code=400,
                                detail={"error": f"nieobsługiwana akcja: {action}",
                                        "kind": "unsupported",
                                        "fix": f"dozwolone: {', '.join(ALLOWED_ACTIONS)}"})
        # `confirmed` to zgoda użytkownika z okna potwierdzenia w panelu. Panel nie może
        # wysłać nagłówka (PluginRestOptions nie ma pola headers), a mostek ctx.rest
        # przenosi tylko ciało żądania — dlatego flaga jedzie w ciele, nie w nagłówku.
        if not confirmed:
            denied = plugin._gate_mutations("docker_action", {"container": name, "action": action})
            if isinstance(denied, dict):
                raise HTTPException(status_code=403,
                                    detail={"error": denied.get("message", "Wymagana zgoda na mutację"),
                                            "kind": "exec_denied",
                                            "fix": "Potwierdź tę operację w panelu i spróbuj ponownie."})
        try:
            return await run_in_threadpool(dc.action, name, action)
        except Exception as exc:
            _raise(exc)

    # ------------------------------------------------------------ compose
    # API nie miało ANI JEDNEJ trasy compose, choć agent miał narzędzia — panel
    # był ślepy na coś, co agent potrafi (sprostowanie do wcześniejszego raportu).

    def _compose_guard(kind: str, payload: dict[str, Any], confirmed: bool) -> None:
        """Ta sama bramka co przy mutacjach kontenerów: bez `confirmed` nie ma zgody."""
        if confirmed:
            return
        denied = plugin._gate_mutations(f"docker_compose_{kind}", payload)
        if isinstance(denied, dict):
            raise HTTPException(status_code=403,
                                detail={"error": denied.get("message", "Wymagana zgoda"),
                                        "kind": "exec_denied",
                                        "fix": "Potwierdź tę operację w panelu i spróbuj ponownie."})

    @router.get("/compose/projects")
    async def compose_projects() -> dict[str, Any]:
        try:
            rows = await run_in_threadpool(_compose.projects)
            return {"ok": True, "projects": rows}
        except Exception as exc:
            _raise(exc)

    @router.get("/compose/ps")
    async def compose_ps(path: str) -> dict[str, Any]:
        try:
            return {"ok": True, "project": path,
                    "services": await run_in_threadpool(_compose.ps, path)}
        except Exception as exc:
            _raise(exc)

    @router.get("/compose/logs")
    async def compose_logs(path: str, service: str | None = None,
                           tail: int = 100) -> dict[str, Any]:
        try:
            return {"ok": True, "project": path, "service": service,
                    "logs": await run_in_threadpool(_compose.logs, path, service, tail)}
        except Exception as exc:
            _raise(exc)

    @router.get("/compose/config")
    async def compose_config(path: str) -> dict[str, Any]:
        try:
            return {"ok": True, "project": path,
                    "config": await run_in_threadpool(_compose.config, path)}
        except Exception as exc:
            _raise(exc)

    @router.post("/compose/up")
    async def compose_up(path: str, detach: bool = True,
                         confirmed: bool = False) -> dict[str, Any]:
        _compose_guard("up", {"path": path}, confirmed)
        try:
            return {"ok": True, "project": path,
                    "up": await run_in_threadpool(_compose.up, path, detach)}
        except Exception as exc:
            _raise(exc)

    @router.post("/compose/down")
    async def compose_down(path: str, volumes: bool = False,
                           confirmed: bool = False) -> dict[str, Any]:
        _compose_guard("down", {"path": path}, confirmed)
        try:
            return {"ok": True, "project": path,
                    "down": await run_in_threadpool(_compose.down, path, volumes)}
        except Exception as exc:
            _raise(exc)
