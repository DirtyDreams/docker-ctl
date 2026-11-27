"""docker-ctl — integracja Dockera z Hermes Desktop.

Jedna warstwa: ``docker_client`` (HTTP po gnieździe AF_UNIX, tylko stdlib).
Dwie powierzchnie na tym samym adapterze:

* agent — narzędzia ``docker_*`` w toolsecie ``docker``; odczyt swobodny,
  każda mutacja eskaluje do bramki zgody przez hook ``pre_tool_call``;
* panel — ``desktop/plugin.js`` czyta ``/api/plugins/docker-ctl/*``,
  które woła ten sam moduł.

Zakres v1 (brief): lista, logi, health, obrazy, start/stop/restart.
``run``/``create``/``exec``/``rm``/``prune`` świadomie nie istnieją —
gniazdo Dockera to root na hoście, więc tworzenia kontenerów nie wystawiamy.
"""

from __future__ import annotations

import importlib.util
import json
import logging
import sys
from pathlib import Path
from typing import Any

log = logging.getLogger("docker_ctl")

_MODULE = "hermes_plugin_docker_ctl_client"
_HERE = Path(__file__).resolve().parent

if _MODULE in sys.modules:
    dc = sys.modules[_MODULE]
else:
    _spec = importlib.util.spec_from_file_location(_MODULE, _HERE / "docker_client.py")
    if _spec is None or _spec.loader is None:  # pragma: no cover
        raise ImportError(f"nie można załadować {_HERE / 'docker_client.py'}")
    dc = importlib.util.module_from_spec(_spec)
    sys.modules[_MODULE] = dc
    _spec.loader.exec_module(dc)

dc.configure_logging()   # po załadowaniu klienta: jeden plik logu na całą wtyczkę

TOOLSET = "docker"
MUTATING_TOOLS = ("docker_action", "docker_exec", "docker_run", "docker_create",
                  "docker_rm", "docker_prune", "docker_pull",
                  "docker_compose_up", "docker_compose_down")

# Compose to osobna binarka CLI, nie Engine API — własny moduł, ten sam kształt błędu.
_MODULE_COMPOSE = "hermes_plugin_docker_ctl_compose"
if _MODULE_COMPOSE in sys.modules:
    _compose = sys.modules[_MODULE_COMPOSE]
else:
    _spec_c = importlib.util.spec_from_file_location(_MODULE_COMPOSE, _HERE / "compose_runner.py")
    if _spec_c is None or _spec_c.loader is None:  # pragma: no cover
        raise ImportError(f"nie można załadować {_HERE / 'compose_runner.py'}")
    _compose = importlib.util.module_from_spec(_spec_c)
    sys.modules[_MODULE_COMPOSE] = _compose
    _spec_c.loader.exec_module(_compose)


def _err(exc: Exception) -> str:
    if isinstance(exc, dc.DockerError):
        return json.dumps(exc.as_dict(), ensure_ascii=False)
    return json.dumps({"ok": False, "error": str(exc), "kind": "unexpected"}, ensure_ascii=False)


def _dump(data: Any) -> str:
    return json.dumps(data, ensure_ascii=False, indent=None)


# ------------------------------------------------------------------ narzędzia

def docker_status() -> str:
    """Obecność i stan demona: wersja, liczniki, ścieżka gniazda, podpowiedź naprawy."""
    return _dump(dc.status())


def docker_containers(all: bool = True) -> str:
    try:
        return _dump({"ok": True, "containers": dc.containers(all_=all)})
    except Exception as exc:
        return _err(exc)


def docker_logs(container: str, tail: int = 100) -> str:
    try:
        return _dump({"ok": True, "container": container, "tail": tail,
                      "logs": dc.logs(container, tail=tail)})
    except Exception as exc:
        return _err(exc)


def docker_health(container: str) -> str:
    try:
        return _dump({"ok": True, **dc.health(container)})
    except Exception as exc:
        return _err(exc)


def docker_images() -> str:
    try:
        return _dump({"ok": True, "images": dc.images()})
    except Exception as exc:
        return _err(exc)


def docker_action(container: str, action: str) -> str:
    """Mutacja — dochodzi tu tylko po zgodzie człowieka (hook niżej)."""
    try:
        return _dump(dc.action(container, action))
    except Exception as exc:
        return _err(exc)


def docker_volumes() -> str:
    try:
        return _dump({"ok": True, "volumes": dc.volumes()})
    except Exception as exc:
        return _err(exc)


def docker_networks() -> str:
    try:
        return _dump({"ok": True, "networks": dc.networks()})
    except Exception as exc:
        return _err(exc)


def docker_usage() -> str:
    try:
        return _dump({"ok": True, **dc.disk_usage()})
    except Exception as exc:
        return _err(exc)


def docker_inspect(container: str, raw: bool = False) -> str:
    """Zredagowany JSON: wartości pól-sekretów to `***`, nazwy zostają.

    `raw=True` oddaje surowe wartości — hook zgody eskaluje to jak mutację.
    """
    try:
        return _dump({"ok": True, "container": container, "inspect": dc.inspect(container, raw=raw)})
    except Exception as exc:
        return _err(exc)


def docker_exec(container: str, cmd: list[str], allow_any: bool = False) -> str:
    """Mutacja — polecenie w kontenerze; domyślnie allowlista, reszta po zgodzie."""
    try:
        return _dump({"ok": True, **dc.exec_run(container, cmd, allow_any=allow_any)})
    except Exception as exc:
        return _err(exc)


def docker_run(image: str, cmd: list[str] | None = None, name: str | None = None,
               detach: bool = True, env: list[str] | None = None,
               ports: list[str] | None = None, volumes: list[str] | None = None) -> str:
    """Mutacja — tworzy i uruchamia kontener. Host-path mounts są odrzucane."""
    try:
        return _dump({"ok": True, **dc.run_container(image, cmd=cmd, name=name, detach=detach,
                                                     env=env, ports=ports, volumes=volumes)})
    except Exception as exc:
        return _err(exc)


def docker_create(image: str, cmd: list[str] | None = None, name: str | None = None,
                  env: list[str] | None = None, ports: list[str] | None = None,
                  volumes: list[str] | None = None) -> str:
    """Mutacja — tworzy kontener bez startu."""
    try:
        return _dump({"ok": True, **dc.create_container(image, cmd=cmd, name=name, env=env,
                                                        ports=ports, volumes=volumes)})
    except Exception as exc:
        return _err(exc)


def docker_rm(container: str, force: bool = False) -> str:
    """Mutacja — usuwa kontener; działający wymaga `force`."""
    try:
        return _dump(dc.remove_container(container, force=force))
    except Exception as exc:
        return _err(exc)


def docker_prune(target: str = "containers") -> str:
    """Mutacja — czyści zasoby; komunikat zgody zawiera policzoną liczbę i rozmiar."""
    try:
        return _dump(dc.prune(target))
    except Exception as exc:
        return _err(exc)


def docker_pull(ref: str) -> str:
    """Mutacja — pobiera obraz; postęp przez docker_pull_status."""
    try:
        return _dump({"ok": True, **dc.image_pull(ref)})
    except Exception as exc:
        return _err(exc)


def docker_pull_status(pull_id: str) -> str:
    """Odczyt — stan pulla uruchomionego przez docker_pull."""
    try:
        return _dump({"ok": True, "pull_id": pull_id, **dc.pull_status(pull_id)})
    except Exception as exc:
        return _err(exc)


def docker_compose_ps(path: str) -> str:
    """Odczyt — lista usług projektu compose."""
    try:
        return _dump({"ok": True, "project": path, "services": _compose.ps(path)})
    except Exception as exc:
        return _err(exc)


def docker_compose_logs(path: str, service: str | None = None, tail: int = 100) -> str:
    """Odczyt — logi usług projektu compose."""
    try:
        return _dump({"ok": True, "project": path, "logs": _compose.logs(path, service=service, tail=tail)})
    except Exception as exc:
        return _err(exc)


def docker_compose_config(path: str) -> str:
    """Odczyt — rozwiązany plik compose."""
    try:
        return _dump({"ok": True, "project": path, "config": _compose.config(path)})
    except Exception as exc:
        return _err(exc)


def docker_compose_up(path: str, detach: bool = True) -> str:
    """Mutacja — podnosi projekt compose."""
    try:
        return _dump({"ok": True, "project": path, "up": _compose.up(path, detach=detach)})
    except Exception as exc:
        return _err(exc)


def docker_compose_down(path: str, volumes: bool = False) -> str:
    """Mutacja — zatrzymuje projekt; `volumes` usuwa też wolumeny."""
    try:
        return _dump({"ok": True, "project": path, "down": _compose.down(path, volumes=volumes)})
    except Exception as exc:
        return _err(exc)


SCHEMAS = {
    "docker_status": {
        "name": "docker_status",
        "description": "Check whether the Docker daemon is reachable on this machine: version, container/image counts, socket path, and a fix hint when it is down or access is denied.",
        "parameters": {"type": "object", "properties": {}},
    },
    "docker_containers": {
        "name": "docker_containers",
        "description": "List Docker containers with id, name, image, state, status text and published ports.",
        "parameters": {"type": "object", "properties": {
            "all": {"type": "boolean", "description": "Include stopped containers (default true)"},
        }},
    },
    "docker_logs": {
        "name": "docker_logs",
        "description": "Read the tail of a container's stdout/stderr logs (demuxed). Read-only.",
        "parameters": {"type": "object", "properties": {
            "container": {"type": "string", "description": "Container name or id"},
            "tail": {"type": "integer", "description": "Lines from the end, 1-5000 (default 100)"},
        }, "required": ["container"]},
    },
    "docker_health": {
        "name": "docker_health",
        "description": "Container health: state, Docker healthcheck status, restart count, start time, exit code, last healthcheck output.",
        "parameters": {"type": "object", "properties": {
            "container": {"type": "string", "description": "Container name or id"},
        }, "required": ["container"]},
    },
    "docker_images": {
        "name": "docker_images",
        "description": "List local Docker images with tags, short id and size in MB.",
        "parameters": {"type": "object", "properties": {}},
    },
    "docker_volumes": {
        "name": "docker_volumes",
        "description": "List Docker volumes with name, driver, mountpoint and size in MB. Read-only.",
        "parameters": {"type": "object", "properties": {}},
    },
    "docker_networks": {
        "name": "docker_networks",
        "description": "List Docker networks with name, driver, scope and container count. Read-only.",
        "parameters": {"type": "object", "properties": {}},
    },
    "docker_usage": {
        "name": "docker_usage",
        "description": "Disk usage summary from docker system/df: images, containers and volumes in MB with counts. Read-only.",
        "parameters": {"type": "object", "properties": {}},
    },
    "docker_inspect": {
        "name": "docker_inspect",
        "description": "Container inspection JSON (State, Config, Mounts, NetworkSettings). Secret-looking values (PASS/SECRET/TOKEN/KEY/CREDENTIAL/AUTH) are masked as *** and listed in redacted_keys. Read-only.",
        "parameters": {"type": "object", "properties": {
            "container": {"type": "string", "description": "Container name or id"},
            "raw": {"type": "boolean", "description": "Return unmasked values; requires approval"},
        }, "required": ["container"]},
    },
    "docker_exec": {
        "name": "docker_exec",
        "description": "Run one command inside a container and return exit code and output. Requires approval. Default allowlist: sh, ls, cat, ps, env, echo, nginx, pg_isready, redis-cli.",
        "parameters": {"type": "object", "properties": {
            "container": {"type": "string", "description": "Container name or id"},
            "cmd": {"type": "array", "items": {"type": "string"},
                    "description": "Command as argument array, e.g. [\"ls\", \"-la\", \"/app\"]"},
            "allow_any": {"type": "boolean", "description": "Allow a command outside the default allowlist"},
        }, "required": ["container", "cmd"]},
    },
    "docker_action": {
        "name": "docker_action",
        "description": "Start, stop, restart or unpause a container. This mutates the host state and ALWAYS requires explicit human approval, which Hermes requests for you.",
        "parameters": {"type": "object", "properties": {
            "container": {"type": "string", "description": "Container name or id"},
            "action": {"type": "string", "enum": ["start", "stop", "restart", "unpause"]},
        }, "required": ["container", "action"]},
    },
    "docker_run": {
        "name": "docker_run",
        "description": "Create AND start a container. Requires approval. Named volumes only (name:/path) — mounting a host path is rejected as invalid_mount because the Docker socket equals host root.",
        "parameters": {"type": "object", "properties": {
            "image": {"type": "string", "description": "Image reference, e.g. alpine:3.20"},
            "cmd": {"type": "array", "items": {"type": "string"}, "description": "Command as argument array"},
            "name": {"type": "string", "description": "Container name"},
            "detach": {"type": "boolean", "description": "Start immediately (default true)"},
            "env": {"type": "array", "items": {"type": "string"}, "description": "Entries KEY=value"},
            "ports": {"type": "array", "items": {"type": "string"}, "description": "[host:]container[/tcp|udp]"},
            "volumes": {"type": "array", "items": {"type": "string"}, "description": "Named volumes only: name:/path"},
        }, "required": ["image"]},
    },
    "docker_create": {
        "name": "docker_create",
        "description": "Create a container without starting it. Same validation as docker_run. Requires approval.",
        "parameters": {"type": "object", "properties": {
            "image": {"type": "string", "description": "Image reference"},
            "cmd": {"type": "array", "items": {"type": "string"}, "description": "Command as argument array"},
            "name": {"type": "string", "description": "Container name"},
            "env": {"type": "array", "items": {"type": "string"}, "description": "Entries KEY=value"},
            "ports": {"type": "array", "items": {"type": "string"}, "description": "[host:]container[/tcp|udp]"},
            "volumes": {"type": "array", "items": {"type": "string"}, "description": "Named volumes only: name:/path"},
        }, "required": ["image"]},
    },
    "docker_rm": {
        "name": "docker_rm",
        "description": "Remove a container. A running container requires force=true. Requires approval.",
        "parameters": {"type": "object", "properties": {
            "container": {"type": "string", "description": "Container name or id"},
            "force": {"type": "boolean", "description": "Remove even if running (default false)"},
        }, "required": ["container"]},
    },
    "docker_prune": {
        "name": "docker_prune",
        "description": "Remove unused containers, images, volumes or networks. Requires approval; the approval message states how many items and how much space will go.",
        "parameters": {"type": "object", "properties": {
            "target": {"type": "string", "enum": ["containers", "images", "volumes", "networks"]},
        }, "required": ["target"]},
    },
    "docker_compose_ps": {
        "name": "docker_compose_ps",
        "description": "List services of a compose project. Read-only. The file must live under ~/Work or ~/Projects.",
        "parameters": {"type": "object", "properties": {
            "path": {"type": "string", "description": "Path to docker-compose.yml"},
        }, "required": ["path"]},
    },
    "docker_compose_logs": {
        "name": "docker_compose_logs",
        "description": "Read compose project logs. Read-only.",
        "parameters": {"type": "object", "properties": {
            "path": {"type": "string", "description": "Path to the compose file"},
            "service": {"type": "string", "description": "One service, or all when omitted"},
            "tail": {"type": "integer", "description": "Lines from the end, 1-5000"},
        }, "required": ["path"]},
    },
    "docker_compose_config": {
        "name": "docker_compose_config",
        "description": "Print the resolved compose file. Read-only.",
        "parameters": {"type": "object", "properties": {
            "path": {"type": "string", "description": "Path to the compose file"},
        }, "required": ["path"]},
    },
    "docker_compose_up": {
        "name": "docker_compose_up",
        "description": "Bring a compose project up. Requires approval.",
        "parameters": {"type": "object", "properties": {
            "path": {"type": "string", "description": "Path to the compose file"},
            "detach": {"type": "boolean", "description": "Run detached (default true)"},
        }, "required": ["path"]},
    },
    "docker_compose_down": {
        "name": "docker_compose_down",
        "description": "Stop a compose project. Requires approval. volumes=true also removes its volumes.",
        "parameters": {"type": "object", "properties": {
            "path": {"type": "string", "description": "Path to the compose file"},
            "volumes": {"type": "boolean", "description": "Also remove volumes (default false)"},
        }, "required": ["path"]},
    },
    "docker_pull": {
        "name": "docker_pull",
        "description": "Pull an image from its registry. Requires approval; poll the returned id with docker_pull_status.",
        "parameters": {"type": "object", "properties": {
            "ref": {"type": "string", "description": "Image reference, e.g. alpine:3.20"},
        }, "required": ["ref"]},
    },
    "docker_pull_status": {
        "name": "docker_pull_status",
        "description": "Check the progress of a pull started by docker_pull. Read-only.",
        "parameters": {"type": "object", "properties": {
            "pull_id": {"type": "string", "description": "id returned by docker_pull"},
        }, "required": ["pull_id"]},
    },
}


# ---------------------------------------------------------------- zgoda

def _gate_mutations(tool_name: str = "", args: dict | None = None, **_: Any):
    """Każda mutacja idzie przez tę samą bramkę zgody, co groźne komendy powłoki.

    ``rule_key`` per (narzędzie, akcja) — zgoda na ``start`` nie pozwala na ``stop``.
    """
    if tool_name == "docker_inspect":
        # Surowy inspect niesie Config.Env z sekretami — zredagowany odczyt nie eskaluje.
        if not (isinstance(args, dict) and args.get("raw")):
            return None
    elif tool_name not in MUTATING_TOOLS:
        return None
    payload = args if isinstance(args, dict) else {}
    container = payload.get("container") or payload.get("path") or payload.get("ref") or "?"
    # `docker_action` niesie `action`; `docker_exec` niesie `cmd`. rule_key musi
    # obejmować CAŁE argv: przy `cmd[:2]` zgoda „always" na `sh -c` przepuszczała
    # każde późniejsze `sh -c ...`, a człowiek widział „sh -c" bez treści.
    action = "raw inspect" if tool_name == "docker_inspect" else payload.get("action")
    if not action:
        cmd = payload.get("cmd") or []
        if isinstance(cmd, list) and cmd:
            action = " ".join(str(part) for part in cmd)
        elif tool_name == "docker_run" or tool_name == "docker_create":
            action = f"{payload.get('image') or '?'}" + (" --detach" if payload.get("detach") else "")
        elif tool_name == "docker_rm":
            action = "rm --force" if payload.get("force") else "rm"
        elif tool_name == "docker_prune":
            target = payload.get("target") or "containers"
            # Policzone PRZED akcją — człowiek zatwierdza liczbę, nie słowo „prune".
            try:
                summary = dc.prune_summary(target)
                plan = f"{summary['count']} szt., {summary['size_mb']} MB"
            except Exception:
                plan = "nie udało się policzyć"
            action = f"prune {target} (usunie: {plan})"
        elif tool_name.startswith("docker_compose_"):
            verb = tool_name[len("docker_compose_"):]
            action = f"compose {verb} {payload.get('path') or '?'}"
        elif tool_name == "docker_pull":
            action = f"pull {payload.get('ref') or '?'}"
        else:
            action = "?"
    shown = action if len(action) <= 300 else action[:297] + "…"
    # Tylko argv[0] — pełne argv bywa nośnikiem sekretów (`env TOKEN=...`).
    log.info("gate approve tool=%s argv0=%s", tool_name, action.split(" ", 1)[0][:64])
    return {
        "action": "approve",
        "message": f"Docker: {shown} w kontenerze {container}",
        "rule_key": f"{tool_name}:{action}",
    }


def register(ctx) -> None:
    for name, fn in (("docker_status", docker_status), ("docker_containers", docker_containers),
                     ("docker_logs", docker_logs), ("docker_health", docker_health),
                     ("docker_images", docker_images), ("docker_action", docker_action),
                     ("docker_volumes", docker_volumes), ("docker_networks", docker_networks),
                     ("docker_usage", docker_usage), ("docker_inspect", docker_inspect),
                     ("docker_exec", docker_exec), ("docker_run", docker_run),
                     ("docker_create", docker_create), ("docker_rm", docker_rm),
                     ("docker_prune", docker_prune), ("docker_compose_ps", docker_compose_ps),
                     ("docker_compose_logs", docker_compose_logs),
                     ("docker_compose_config", docker_compose_config),
                     ("docker_compose_up", docker_compose_up),
                     ("docker_compose_down", docker_compose_down),
                     ("docker_pull", docker_pull), ("docker_pull_status", docker_pull_status)):
        schema = SCHEMAS[name]
        ctx.register_tool(name=name, toolset=TOOLSET, schema=schema, handler=fn,
                          emoji="🐳", description=schema["description"])
    ctx.register_hook("pre_tool_call", _gate_mutations)
