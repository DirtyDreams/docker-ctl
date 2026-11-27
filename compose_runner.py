"""Compose przez binarkę CLI — Engine API nie zna projektów compose.

Dlaczego subprocess, a nie HTTP: Docker Engine nie ma pojęcia „projektu" compose;
`docker compose` to osobna binarka, która czyta plik i mówi do tego samego demona.
Nowa zależność Pythona byłaby cięższa niż to wywołanie.

Bezpieczeństwo: argumenty zawsze jako lista (nigdy `shell=True`), ścieżka pliku
musi leżeć pod dozwolonym korzeniem po `realpath`, więc `../` nie wyprowadza poza niego.
"""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import time
from pathlib import Path

ALLOWED_ROOTS = (Path.home() / "Work", Path.home() / "Projects")
COMPOSE_SUFFIXES = (".yml", ".yaml")
TIMEOUT = float(os.environ.get("DOCKER_CTL_COMPOSE_TIMEOUT", "120"))


class ComposeError(RuntimeError):
    """Błąd compose z rodzajem i podpowiedzią — ten sam kształt co DockerError."""

    def __init__(self, message: str, kind: str = "compose_error", fix: str = "") -> None:
        super().__init__(message)
        self.kind = kind
        self.fix = fix

    def as_dict(self) -> dict:
        return {"ok": False, "error": str(self), "kind": self.kind, "fix": self.fix}


def binary() -> str:
    path = shutil.which("docker")
    if not path:
        raise ComposeError("nie znaleziono binarki docker", "compose_missing",
                           "zainstaluj Docker CLI z pluginem compose")
    return path


def check_project_file(path: str) -> Path:
    """Ścieżka musi istnieć, być plikiem `.yml`/`.yaml` i leżeć pod dozwolonym korzeniem."""
    raw = Path(os.path.expanduser(str(path)))
    try:
        resolved = raw.resolve(strict=True)
    except (OSError, RuntimeError):
        raise ComposeError(f"nie ma pliku compose: {path!r}", "invalid_path",
                           "podaj istniejący plik docker-compose.yml") from None
    if not resolved.is_file():
        raise ComposeError(f"to nie jest plik: {resolved}", "invalid_path",
                           "podaj plik compose, nie katalog")
    if resolved.suffix not in COMPOSE_SUFFIXES:
        raise ComposeError(f"plik musi być .yml albo .yaml: {resolved.name}", "invalid_path",
                           "dozwolone rozszerzenia: .yml, .yaml")
    roots = [r.resolve() for r in ALLOWED_ROOTS]
    if not any(resolved == r or r in resolved.parents for r in roots):
        raise ComposeError(
            f"plik poza dozwolonymi katalogami: {resolved}", "invalid_path",
            "dozwolone korzenie: " + ", ".join(str(r) for r in ALLOWED_ROOTS))
    return resolved


def _run(path: str, args: list[str]) -> str:
    project = check_project_file(path)
    cmd = [binary(), "compose", "-f", str(project), *args]
    try:
        proc = subprocess.run(cmd, capture_output=True, text=True, timeout=TIMEOUT, check=False)
    except subprocess.TimeoutExpired as exc:
        raise ComposeError(f"compose nie odpowiedział w {TIMEOUT:g}s", "compose_timeout") from exc
    except OSError as exc:
        raise ComposeError(f"nie udało się uruchomić compose: {exc}", "compose_missing",
                           "sprawdź, czy `docker compose version` działa") from exc
    if proc.returncode != 0:
        detail = (proc.stderr or proc.stdout or "").strip()[:600]
        kind = "compose_missing" if "is not a docker command" in detail else "compose_error"
        raise ComposeError(detail or f"compose zwróciło {proc.returncode}", kind,
                           "uruchom `docker compose version`, żeby sprawdzić instalację")
    return proc.stdout


def ps(path: str) -> list[dict]:
    """Lista usług projektu w formacie JSON (compose v2 potrafi `--format json`)."""
    out = _run(path, ["ps", "--all", "--format", "json"])
    rows = []
    for line in out.splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            rows.append(json.loads(line))
        except ValueError:
            # starsze compose drukuje tabelę — oddaj surowy tekst jako jedną linię
            rows.append({"raw": line})
    return rows


def logs(path: str, service: str | None = None, tail: int = 100) -> str:
    args = ["logs", "--no-color", "--tail", str(max(1, min(int(tail), 5000)))]
    if service:
        args.append(service)
    return _run(path, args)


def config(path: str) -> str:
    return _run(path, ["config"])


def up(path: str, detach: bool = True) -> str:
    args = ["up"]
    if detach:
        args.append("--detach")
    return _run(path, args)


def down(path: str, volumes: bool = False) -> str:
    args = ["down"]
    if volumes:
        args.append("--volumes")
    return _run(path, args)


# ------------------------------------------------------------- wykrywanie projektów

DISCOVERY_DEPTH = 2          # korzeń + jeden podkatalog (project/docker-compose.yml)
DISCOVERY_TTL = 30.0         # skan dysku co poll (8 s) byłby marnotrawstwem
_DISCOVERY_CACHE: tuple[float, list[dict]] = (0.0, [])
_COMPOSE_NAMES = ("compose.yml", "compose.yaml", "docker-compose.yml", "docker-compose.yaml")
# Warianty środowiskowe (`docker-compose.dev.yml`, `compose.prod.yaml`) to ten sam
# projekt, a użytkownik ma taki plik w inToTheDarkness — bez tego wzorca go nie widać.
_COMPOSE_RE = re.compile(r"^(docker-)?compose(\.[\w-]+)?\.ya?ml$")


def _project_name(path: Path) -> str:
    """Nazwa projektu z wariantem środowiskowym: `inToTheDarkness (dev)`.

    Bez wariantu dwa pliki tego samego projektu (`docker-compose.yml` i
    `docker-compose.dev.yml`) dawały identyczną etykietę w panelu.
    """
    variant = re.match(r"^(?:docker-)?compose\.([\w-]+)\.ya?ml$", path.name)
    if variant:
        return f"{path.parent.name} ({variant.group(1)})"
    return path.parent.name      # compose.yml / docker-compose.yml → nazwa katalogu


def discover_projects(roots: tuple[Path, ...] | None = None, depth: int = DISCOVERY_DEPTH) -> list[dict]:
    """Znajdź pliki compose pod dozwolonymi korzeniami — bez wywoływania Dockera.

    Katalog nieczytelny jest pomijany, nie wywraca całej listy (RF2): użytkownik
    z jednym `chmod 000` w `~/Projects` nie może stracić widoku wszystkich projektów.
    """
    found: list[dict] = []
    seen: set[str] = set()
    for root in (roots or ALLOWED_ROOTS):
        if not root.is_dir():
            continue
        for current, dirs, files in os.walk(root, onerror=lambda _e: None):
            level = len(Path(current).relative_to(root).parts)
            if level >= depth:
                dirs[:] = []
            dirs[:] = [d for d in dirs if not d.startswith(".") and d != "node_modules"]
            for name in files:
                if not _COMPOSE_RE.match(name):
                    continue
                candidate = Path(current) / name
                try:
                    resolved = candidate.resolve(strict=True)
                except OSError:
                    continue          # plik zniknął albo brak prawa odczytu — pomiń
                if not resolved.is_file():
                    continue
                key = str(resolved)
                if key in seen:
                    continue
                seen.add(key)
                found.append({"path": key, "name": _project_name(resolved),
                              "dir": str(resolved.parent)})
    return sorted(found, key=lambda p: p["name"])


def projects(roots: tuple[Path, ...] | None = None) -> list[dict]:
    """`discover_projects` z cache 30 s — panel odpytuje to co poll."""
    global _DISCOVERY_CACHE
    now = time.monotonic()
    stamp, cached = _DISCOVERY_CACHE
    if cached and now - stamp < DISCOVERY_TTL:
        return cached
    rows = discover_projects(roots)
    _DISCOVERY_CACHE = (now, rows)
    return rows
