"""Adapter Docker Engine — jedno wejście: HTTP po gnieździe AF_UNIX, tylko stdlib.

Dlaczego nie docker-py ani CLI: brak nowej zależności, brak fork/exec na każde
żądanie, a Engine API jest tym samym kontraktem, którego używa `docker`. Wersja
ścieżki nie jest pinowana — demon odpowiada na niepikowane `/containers/json`
(200 zmierzone), więc negocjacja wersji API nic tu nie wnosi.
"""

from __future__ import annotations

import http.client
import json
import logging
import math
import os
import re
import shutil
import socket
import sys
import threading
import time
from pathlib import Path
from urllib.parse import quote

log = logging.getLogger("docker_ctl")

LOG_DIR = Path.home() / ".hermes" / "logs"
LOG_FILE = LOG_DIR / "docker-ctl.log"
LOG_MAX_BYTES = 1_000_000
LOG_BACKUPS = 3


def configure_logging() -> None:
    """Jeden plik na wszystkie moduły wtyczki; bez tego `log.info` ginął.

    W trybie `isolation: host` proces-dziecko ustawia root na stderr z poziomem
    WARNING — logi pluginu nie trafiały nigdzie czytelnie. Handler jest
    idempotentny i `delay=True`: brak prawa zapisu nie wywraca importu.
    """
    import logging.handlers

    if any(getattr(h, "_docker_ctl", False) for h in log.handlers):
        return
    level = os.environ.get("HERMES_DOCKER_CTL_LOG_LEVEL", "INFO").upper()
    log.setLevel(getattr(logging, level, logging.INFO))
    try:
        LOG_DIR.mkdir(parents=True, exist_ok=True)
        handler = logging.handlers.RotatingFileHandler(
            LOG_FILE, maxBytes=LOG_MAX_BYTES, backupCount=LOG_BACKUPS,
            encoding="utf-8", delay=True)
    except OSError:
        handler = logging.StreamHandler()      # brak zapisu: zostaje stderr, nie wyjątek
    handler._docker_ctl = True                 # type: ignore[attr-defined]
    handler.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(name)s: %(message)s"))
    log.addHandler(handler)


configure_logging()
SLOW_REQUEST_S = 1.0

SOCKET_CANDIDATES = ("/var/run/docker.sock", str(Path.home() / ".docker/run/docker.sock"))
WINDOWS_PIPE = r"\\.\pipe\docker_engine"
LOG_TAIL_DEFAULT = 100
LOG_TAIL_MAX = 5000
# Demon przyjmuje dokładnie to (`docker run --name` odrzuca resztę), plus skrócone ID.
_NAME_RE = re.compile(r"^[a-zA-Z0-9][a-zA-Z0-9_.-]{0,254}$")
_ID_RE = re.compile(r"^[0-9a-f]{12,64}$")
FIX_NAME = "nazwa musi pasować do [a-zA-Z0-9][a-zA-Z0-9_.-] (do 255 znaków) albo być skróconym ID"
_NEWGRP = shutil.which("newgrp") or ""
_NEWGRP_LOCK = threading.Lock()
_NEWGRP_PROC = None      # jeden trwały worker newgrp na proces
_DIRECT_DEAD = False     # ścieżka bezpośrednia dowiodła braku uprawnień — nie próbuj jej w kółko
FIX_DAEMON = ("uruchom demona: 'sudo systemctl start docker' (Linux), "
              "Docker Desktop (macOS/Windows)")
FIX_PERM = ("dodaj użytkownika do grupy docker (sudo usermod -aG docker $USER) "
            "i zaloguj się ponownie — proces odziedziczy grupę tylko po nowym logowaniu")


class DockerError(RuntimeError):
    """Błąd z rodzajem i podpowiedzią — panel i agent pokazują to, nie traceback."""

    def __init__(self, message: str, kind: str = "engine_error", fix: str = "") -> None:
        super().__init__(message)
        self.kind = kind
        self.fix = fix

    def as_dict(self) -> dict:
        return {"ok": False, "error": str(self), "kind": self.kind, "fix": self.fix}


class _UnixHTTP(http.client.HTTPConnection):
    def __init__(self, path: str, timeout: float = 5.0) -> None:
        super().__init__("localhost", timeout=timeout)
        self._path = path

    def connect(self) -> None:
        s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        s.settimeout(self.timeout)
        s.connect(self._path)
        self.sock = s


class _PipeFile:
    """Nazwany pipe udający socket: ``HTTPResponse`` woła tylko ``makefile``/``read``."""

    def __init__(self, raw) -> None:
        self._raw = raw

    def makefile(self, _mode: str = "rb") -> "_PipeFile":
        return self

    def read(self, size: int = -1) -> bytes:
        return self._raw.read(size)

    def readline(self, limit: int = -1) -> bytes:
        return self._raw.readline(limit)

    def readinto(self, buffer) -> int:
        return self._raw.readinto(buffer)

    def close(self) -> None:
        self._raw.close()


class _NamedPipeHTTP(http.client.HTTPConnection):
    """Ten sam kontrakt HTTP po nazwanym pipe Windows — request sklejony ręcznie.

    ``http.client`` umie tylko gniazda; pipe jest plikiem, więc nagłówek i ciało
    idą jednym ``write``, a ``HTTPResponse`` parsuje odpowiedź przez ``_PipeFile``.
    """

    def __init__(self, path: str, timeout: float = 5.0) -> None:
        super().__init__("localhost", timeout=timeout)
        self._path = path

    def connect(self) -> None:
        self.sock = open(self._path, "r+b", buffering=0)  # type: ignore[assignment]

    def request(self, method: str, url: str, body=None, headers=None, **kwargs) -> None:  # type: ignore[override]
        self._method, self._url, self._body = method, url, body
        self._headers = dict(headers or {})
        if body is not None:
            self._headers["Content-Length"] = str(len(body))

    def getresponse(self) -> http.client.HTTPResponse:
        if self.sock is None:
            self.connect()
        head = [f"{self._method} {self._url} HTTP/1.1", "Host: localhost"]
        head += [f"{k}: {v}" for k, v in self._headers.items()]
        raw = ("\r\n".join(head) + "\r\n\r\n").encode() + (self._body or b"")
        self.sock.write(raw)  # type: ignore[union-attr]
        resp = http.client.HTTPResponse(_PipeFile(self.sock), method=self._method)
        resp.begin()
        return resp

    def close(self) -> None:
        try:
            if self.sock is not None:
                self.sock.close()
        finally:
            self.sock = None


def socket_path() -> str:
    host = os.environ.get("DOCKER_HOST", "")
    if host.startswith("unix://"):
        return host[len("unix://"):]
    if host.startswith("npipe://"):
        # npipe:////./pipe/docker_engine → \\.\pipe\docker_engine
        # Po prefiksie zostaje "\\/./pipe/docker_engine"; jeden wiodący backslash
        # pochodzi z prefiksu, reszta z zamiany separatorów.
        return host[len("npipe://"):].replace("/", "\\")
    if host:
        raise DockerError(f"nieobsługiwany DOCKER_HOST: {host}", "unsupported",
                          "v1 obsługuje lokalne gniazdo unix:// i pipe npipe://")
    if sys.platform.startswith("win"):
        return WINDOWS_PIPE
    for candidate in SOCKET_CANDIDATES:
        if Path(candidate).exists():
            return candidate
    raise DockerError("nie znaleziono gniazda Dockera", "daemon_down", FIX_DAEMON)


def request(method: str, path: str, body: dict | None = None, timeout: float = 5.0) -> tuple[int, bytes]:
    """Jedno żądanie do demona; każdy błąd transportu staje się DockerError z rodzajem."""
    global _DIRECT_DEAD
    started = time.monotonic()
    try:
        if _DIRECT_DEAD:
            return _request_via_newgrp(method, path, body, timeout)
        try:
            return _request_direct(method, path, body, timeout)
        except DockerError as exc:
            # Demon działa i gniazdo jest, ale ten proces nie ma grupy docker (np.
            # gateway wystartował przed `usermod -aG docker`): GID-u nie da się
            # dodać bez CAP_SETGID, a `newgrp` jest setuid. Po pierwszej odmowie
            # ścieżka bezpośrednia jest martwa do końca życia procesu, a żądania
            # idą do jednego trwałego workera — nie do nowego procesu na żądanie.
            if exc.kind != "permission_denied" or not _NEWGRP:
                raise
            _DIRECT_DEAD = True
            return _request_via_newgrp(method, path, body, timeout)
    finally:
        # Tylko metoda i ścieżka — ciało niesie Config.Env przy tworzeniu kontenera.
        elapsed = time.monotonic() - started
        if elapsed >= SLOW_REQUEST_S:
            log.info("slow request %s %s %.2fs", method, path.split("?")[0], elapsed)


def _request_direct(method: str, path: str, body: dict | None, timeout: float) -> tuple[int, bytes]:
    target = socket_path()
    is_pipe = target.startswith("\\\\.\\pipe\\") or target.startswith("npipe:")
    try:
        conn = _NamedPipeHTTP(target, timeout) if is_pipe else _UnixHTTP(target, timeout)
        payload = json.dumps(body).encode() if body is not None else None
        conn.request(method, path, body=payload, headers={"Content-Type": "application/json"})
        resp = conn.getresponse()
        raw = resp.read()
        status = resp.status
    except PermissionError as exc:
        raise DockerError("brak uprawnień do gniazda Dockera", "permission_denied", FIX_PERM) from exc
    except (FileNotFoundError, ConnectionRefusedError) as exc:
        raise DockerError(f"demon Dockera nie odpowiada ({target})", "daemon_down", FIX_DAEMON) from exc
    except socket.timeout as exc:
        raise DockerError(f"demon nie odpowiedział w {timeout:g}s", "timeout") from exc
    except OSError as exc:
        raise DockerError(f"błąd transportu: {exc}", "transport") from exc
    _raise_for_status(status, raw)
    return status, raw


def _request_via_newgrp(method: str, path: str, body: dict | None, timeout: float) -> tuple[int, bytes]:
    """Żądanie przez jeden trwały worker `newgrp docker` (JSON-lines po rurze).

    Worker startuje raz na proces; po zerwaniu jest jednorazowo odtwarzany.
    """
    import subprocess
    import sys

    line = json.dumps({"method": method, "path": path, "body": body, "timeout": timeout}) + "\n"
    with _NEWGRP_LOCK:
        for attempt in (0, 1):
            try:
                proc = _newgrp_worker()
                proc.stdin.write(line)
                proc.stdin.flush()
                raw_reply = proc.stdout.readline()
                if not raw_reply:
                    # EOF = worker padł (koniec sesji newgrp); bez tego pusty
                    # JSON udawał sukces ze statusem 0 i pustym body.
                    raise OSError("worker newgrp zakończył pracę")
                reply = json.loads(raw_reply)
                break
            except (OSError, ValueError) as exc:
                log.warning("newgrp worker lost, restarting: %s", type(exc).__name__)
                _reset_newgrp_worker()
                if attempt:
                    raise DockerError(f"nie udało się przejść przez newgrp: {exc}",
                                      "permission_denied", FIX_PERM) from exc
    if "error" in reply:
        raise DockerError(reply["error"], "permission_denied", FIX_PERM)
    status = int(reply.get("status", 0))
    raw = reply.get("body", "").encode()
    _raise_for_status(status, raw)
    return status, raw


def _newgrp_worker():
    import subprocess
    import sys

    global _NEWGRP_PROC
    if _NEWGRP_PROC is not None and _NEWGRP_PROC.poll() is None:
        return _NEWGRP_PROC
    _NEWGRP_PROC = subprocess.Popen(
        [_NEWGRP, "docker", "-c", f"{sys.executable} {Path(__file__).resolve()} --serve"],
        stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
        text=True, bufsize=1,
    )
    log.info("newgrp worker started pid=%s", getattr(_NEWGRP_PROC, "pid", "?"))
    return _NEWGRP_PROC


def _reset_newgrp_worker() -> None:
    global _NEWGRP_PROC
    proc, _NEWGRP_PROC = _NEWGRP_PROC, None
    if proc is not None and proc.poll() is None:
        try:
            proc.kill()
        except OSError:
            pass



def _raise_for_status(status: int, raw: bytes) -> None:
    if status < 400:
        return
    message = raw.decode("utf-8", "replace").strip()
    try:
        message = json.loads(message).get("message", message)
    except ValueError:
        pass
    kind = {404: "not_found", 409: "conflict"}.get(status, "engine_error")
    raise DockerError(message or f"HTTP {status}", kind)


def _json(method: str, path: str, timeout: float = 5.0) -> object:
    return json.loads(request(method, path, timeout=timeout)[1] or b"null")


def _demux(raw: bytes) -> str:
    """Logi niettykowe są ramkowane 8-bajtowym nagłówkiem; tryb TTY to czysty tekst.

    Bajt typu spoza 0/1/2 albo ramka dłuższa niż bufor znaczy „to nie jest
    ramkowany strumień" — wtedy całość jest tekstem. Zgadywanie rozmiaru
    z bajtów treści ucinało output i wstawiało nagłówki do logów.
    """
    chunks, i = [], 0
    while i + 8 <= len(raw):
        size = int.from_bytes(raw[i + 4:i + 8], "big")
        if raw[i] not in (0, 1, 2) or raw[i + 1:i + 4] != b"\x00\x00\x00" or i + 8 + size > len(raw):
            return raw.decode("utf-8", "replace")
        chunks.append(raw[i + 8:i + 8 + size])
        i += 8 + size
    if i == 0:
        return raw.decode("utf-8", "replace")
    return b"".join(chunks + [raw[i:]]).decode("utf-8", "replace")


def ping() -> bool:
    return request("GET", "/_ping")[1].strip() == b"OK"


def version() -> dict:
    data = _json("GET", "/version")
    return {"version": data.get("Version"), "api": data.get("ApiVersion"),
            "os": data.get("Os"), "arch": data.get("Arch")}


def status() -> dict:
    """Wykrywanie obecności i stanu usługi — jedno miejsce dla panelu i agenta."""
    try:
        info = _json("GET", "/info")
        ver = version()
    except DockerError as exc:
        return {**exc.as_dict(), "socket": _socket_hint(), "daemon": False}
    return {
        "ok": True, "daemon": True, "socket": socket_path(),
        "version": ver["version"], "api": ver["api"],
        "containers": info.get("Containers"), "running": info.get("ContainersRunning"),
        "stopped": info.get("ContainersStopped"), "images": info.get("Images"),
        "driver": info.get("Driver"),
    }


def _socket_hint() -> dict:
    for candidate in SOCKET_CANDIDATES:
        if Path(candidate).exists():
            mode = oct(Path(candidate).stat().st_mode & 0o777)
            return {"path": candidate, "mode": mode, "exists": True}
    return {"exists": False}


def _status_health(text: str | None) -> str | None:
    """Health z tekstu Status — `/containers/json` nie ma go w żadnym innym polu.

    Kolejność ma znaczenie: „(unhealthy)" zawiera „healthy" jako podciąg.
    """
    text = text or ""
    if "(unhealthy)" in text:
        return "unhealthy"
    if "(health: starting)" in text:
        return "starting"
    if "(healthy)" in text:
        return "healthy"
    return None


def _container_row(item: dict) -> dict:
    ports = item.get("Ports") or []
    published = sorted({f"{p.get('PublicPort')}->{p.get('PrivatePort')}/{p.get('Type')}"
                        for p in ports if p.get("PublicPort")})
    return {
        "id": item["Id"][:12],
        "name": (item.get("Names") or ["?"])[0].lstrip("/"),
        "image": item.get("Image"),
        "state": item.get("State"),
        "status": item.get("Status"),
        "health": _status_health(item.get("Status")),
        "ports": published,
    }


def containers(all_: bool = True) -> list[dict]:
    data = _json("GET", f"/containers/json?all={1 if all_ else 0}")
    return [_container_row(item) for item in data]


def images() -> list[dict]:
    rows = []
    for item in _json("GET", "/images/json"):
        tags = item.get("RepoTags") or ["<none>:<none>"]
        rows.append({"tags": tags, "id": item["Id"].replace("sha256:", "")[:12],
                     "size_mb": round((item.get("Size") or 0) / 1e6, 1)})
    return sorted(rows, key=lambda r: r["tags"][0])


_SECRET_RE = re.compile(r"PASS|SECRET|TOKEN|KEY|CREDENTIAL|AUTH", re.I)
# Wpis `NAZWA=wartość` — tak Docker trzyma Config.Env; sekret siedzi w wartości,
# nie w kluczu, więc samo maskowanie kluczy dict by go nie złapało.
_ENV_RE = re.compile(r"^([A-Za-z_][A-Za-z0-9_.-]*)=(.*)$", re.S)
REDACTED = "***"

# Sekret pod nieszkodliwą nazwą (`FOO=abc123...`) nie pasuje do _SECRET_RE, więc
# patrzymy też na samą wartość: długa i entropijna to prawie zawsze token/klucz.
# Ścieżki (`/a/b/c`) i wersje (`1.2.3-beta`) mają niską entropię i zostają.
_VALUE_MIN_LEN = 20
_VALUE_MIN_ENTROPY = 3.5
# Zmienne, które MUSZĄ zostać czytelne — bez nich `inspect` traci sens dla człowieka.
_REDACT_EXEMPT = re.compile(r"^(PATH|HOME|PWD|SHELL|TERM|LANG|LANGUAGE|TZ|USER|HOSTNAME"
                            r"|JAVA_OPTS|JAVA_TOOL_OPTIONS|NODE_OPTIONS|PYTHONPATH|LD_LIBRARY_PATH"
                            r"|LC_[A-Z]+)$")


def _entropy(text: str) -> float:
    """Entropia Shannona w bitach na znak — miara „to wygląda na losowy token"."""
    if not text:
        return 0.0
    counts = {ch: text.count(ch) for ch in set(text)}
    total = len(text)
    return -sum((n / total) * math.log2(n / total) for n in counts.values())


def _looks_secret(value: str) -> bool:
    """Wartość długa i entropijna, a nie ścieżka/lista flag — kandydat na sekret.

    Kształt tokenu, nie tylko entropia: hash obrazu (`49f8e02f…`) i znacznik czasu
    (`2026-11-14T05:39:22Z`) są długie i entropijne, a sekretami nie są. Tokeny
    mają mieszaną wielkość liter ORAZ cyfry; hexy i ISO tego nie mają.
    """
    if len(value) < _VALUE_MIN_LEN:
        return False
    # ścieżka, lista argumentów, znacznik czasu (ma `:`), MIME (ma `/`)
    if value.count("/") > 2 or " " in value.strip() or ":" in value:
        return False
    if re.fullmatch(r"[0-9a-fA-F]+", value):        # czysty hex: hash albo ID
        return False
    if re.fullmatch(r"[\d.]+(-[\w.]+)?", value):    # wersja: 1.2.3, 2.0.0-rc1
        return False
    has_lower = any(ch.islower() for ch in value)
    has_upper = any(ch.isupper() for ch in value)
    has_digit = any(ch.isdigit() for ch in value)
    if not (has_lower and has_upper and has_digit):
        return False
    return _entropy(value) >= _VALUE_MIN_ENTROPY


def _redact(data: dict) -> tuple[dict, list[str]]:
    """Maskuje WARTOŚCI pól-sekretów, zostawia nazwy — kształt JSON się nie zmienia.

    Dwa tory: nazwa pasuje do `_SECRET_RE` **albo** wartość wygląda na sekret
    (`_looks_secret`). Drugi tor łapie `FOO=<token>`, którego nazwa nic nie zdradza.
    """
    keys: list[str] = []

    def hide(name: str, value) -> bool:
        text = value if isinstance(value, str) else str(value)
        if _REDACT_EXEMPT.match(name):
            return False
        return bool(_SECRET_RE.search(name)) or _looks_secret(text)

    def walk(node):
        if isinstance(node, dict):
            out = {}
            for name, value in node.items():
                if isinstance(value, (str, int, float)) and hide(name, value):
                    keys.append(name)
                    out[name] = REDACTED
                else:
                    out[name] = walk(value)
            return out
        if isinstance(node, list):
            out = []
            for item in node:
                match = _ENV_RE.match(item) if isinstance(item, str) else None
                if match and hide(match.group(1), match.group(2)):
                    keys.append(match.group(1))
                    out.append(f"{match.group(1)}={REDACTED}")
                else:
                    out.append(walk(item))
            return out
        return node

    # Całe drzewo przez `walk`, nie per wartość: iterowanie po `data.items()`
    # omijało gałąź dict i klucze najwyższego poziomu nigdy nie były maskowane.
    return walk(data), sorted(set(keys))


def inspect_raw(name: str, raw: bool = False) -> dict:
    """JSON demona bez normalizacji. Domyślnie zredagowany — surowy tylko z `raw`.

    `raw=True` niesie sekrety (Config.Env), więc wołający musi mieć na to zgodę.
    """
    data = _json("GET", f"/containers/{quote(check_ref(name), safe='')}/json")
    return data if raw else _redact(data)[0]


_DF_TTL = 30.0
_DF_CACHE: tuple[float, dict] = (0.0, {})   # (moment pobrania, wynik) — modułowy, jeden na proces
_DF_LOCK = threading.Lock()


def _df() -> dict:
    """`/system/df` liczy rozmiary wolumenów (113–124 ms, ~17 KB) — cache 30 s.

    Przełączalny: `_DF_TTL = 0` wyłącza cache (każde wywołanie idzie do demona).
    """
    global _DF_CACHE
    now = time.monotonic()
    with _DF_LOCK:
        stamp, data = _DF_CACHE
        if _DF_TTL and data and now - stamp < _DF_TTL:
            return data
    data = _json("GET", "/system/df", timeout=30.0)
    with _DF_LOCK:
        _DF_CACHE = (now, data)
    return data


def volumes() -> list[dict]:
    return [{"name": v.get("Name"), "driver": v.get("Driver"), "mountpoint": v.get("Mountpoint"),
             "size_mb": round(((v.get("UsageData") or {}).get("Size") or 0) / 1e6, 1)}
            for v in _df().get("Volumes") or []]


def networks() -> list[dict]:
    """Lista `/networks` nie ma kontenerów (tylko `?verbose` je daje), więc liczymy je z kontenerów."""
    members: dict[str, int] = {}
    for net_name in (n for c in _json("GET", "/containers/json?all=1")
                     for n in ((c.get("NetworkSettings") or {}).get("Networks") or {})):
        members[net_name] = members.get(net_name, 0) + 1
    return [{"name": n.get("Name"), "driver": n.get("Driver"), "scope": n.get("Scope"),
             "containers": members.get(n.get("Name"), 0)}
            for n in _json("GET", "/networks")]


def disk_usage() -> dict:
    df = _df()
    return {
        "images_mb": round((df.get("LayersSize") or 0) / 1e6, 1),
        "containers_mb": round(sum(c.get("SizeRw") or 0 for c in df.get("Containers") or []) / 1e6, 1),
        "volumes_mb": round(sum((v.get("UsageData") or {}).get("Size") or 0
                                for v in df.get("Volumes") or []) / 1e6, 1),
        "counts": {"images": len(df.get("Images") or []),
                   "containers": len(df.get("Containers") or []),
                   "volumes": len(df.get("Volumes") or [])},
    }


# Repozytorium może zawierać port rejestru (`registry:5000/team/img`), a tag jest po
# OSTATNIM dwukropku i tylko po ostatnim slashe. Docker przyjmuje np.
# `registry:5000/sub/img:tag` — wąski wzorzec odrzucał poprawny ref (zmierzone).
_IMAGE_REF_RE = re.compile(
    r"^(?:[a-z0-9][a-z0-9._-]*(?::[0-9]+)?/)?(?:[a-z0-9][a-z0-9._-]*/)*[a-z0-9][a-z0-9._-]*"
    r"(?::[\w][\w.-]{0,127})?$"
)


def split_image_ref(ref: str) -> tuple[str, str]:
    """(repozytorium, tag) — tag po ostatnim dwukropku, ale tylko po ostatnim slashe."""
    head, sep, tail = ref.rpartition("/")
    repo, colon, tag = tail.partition(":")
    if not colon:
        return ref, "latest"
    return (f"{head}{sep}{repo}" if sep else repo), tag
_IMAGE_PULLS: dict[str, dict] = {}
_IMAGE_PULLS_LOCK = threading.Lock()
PULL_TTL_S = 600  # po tym czasie wpis znika i pull_status zwraca not_found


def _store_pull(pull_id: str, state: dict) -> None:
    """Zapis stanu pulla z ewizacją wygasłych — dykt nie rośnie bez końca."""
    now = time.time()
    with _IMAGE_PULLS_LOCK:
        expired = [k for k, v in _IMAGE_PULLS.items() if now - v.get("ts", now) >= PULL_TTL_S]
        for key in expired:
            del _IMAGE_PULLS[key]
        _IMAGE_PULLS[pull_id] = {**state, "ts": now}


def check_image_ref(ref: str) -> str:
    """Waliduj repozytorium obrazu i opcjonalny tag, do 255 znaków."""
    if not isinstance(ref, str) or len(ref) > 255 or not _IMAGE_REF_RE.fullmatch(ref):
        raise DockerError(f"niepoprawny ref obrazu: {ref!r}", "invalid_image_ref",
                          "format: [a-z0-9][a-z0-9._/-]*[:tag], do 255 znaków")
    return ref


def image_pull(ref: str) -> dict:
    """Uruchom pull asynchronicznie; wynik postępu czyta się przez pull_status."""
    ref = check_image_ref(ref)
    repo, tag = split_image_ref(ref)
    path = f"/images/create?fromImage={quote(repo, safe='')}&tag={quote(tag, safe='')}"
    pull_id = os.urandom(16).hex()
    _store_pull(pull_id, {"status": "pulling", "progress": None})

    def run() -> None:
        try:
            _, raw = request("POST", path, timeout=300.0)
            progress = None
            for line in raw.splitlines():
                if not line:
                    continue
                event = json.loads(line)
                if event.get("error"):
                    raise DockerError(event["error"], "pull_failed")
                progress = event
            result = {"status": "done", "progress": progress}
        except DockerError as exc:
            result = {"status": "pull_failed", "progress": None, "error": str(exc)}
        except (ValueError, UnicodeDecodeError) as exc:
            result = {"status": "pull_failed", "progress": None, "error": str(exc)}
        if result["status"] == "pull_failed":
            log.warning("pull failed ref=%s kind=pull_failed error=%s", repo, result["error"])
        _store_pull(pull_id, result)

    threading.Thread(target=run, daemon=True).start()
    return {"id": pull_id, "status": "pulling"}


def pull_status(pull_id: str) -> dict:
    """Stan pulla; po PULL_TTL_S wpis jest nieaktualny — kind not_found."""
    with _IMAGE_PULLS_LOCK:
        state = _IMAGE_PULLS.get(pull_id)
        if state is None or time.time() - state.get("ts", 0) >= PULL_TTL_S:
            _IMAGE_PULLS.pop(pull_id, None)
            raise DockerError(f"nieznany pull id: {pull_id}", "not_found")
        return {k: v for k, v in state.items() if k != "ts"}


_SHELL_META = (";", "|", "&", "`", "$(", ">", "<", "\n")


def exec_run(name: str, cmd: list[str], timeout: float | None = None,
             allow_any: bool = False) -> dict:
    """Uruchom polecenie w kontenerze; domyślnie dopuszczaj tylko bezpieczną allowlistę.

    Bez `sh` na liście: `sh`/`bash` przyjmują dowolne polecenie argumentem, więc
    obecność interpretera znosiła całą allowlistę (`sh -c "..."` przechodziło).
    Metaznaki powłoki odrzucane także dla programów z listy — inaczej `echo a;id`
    wykonuje dwa polecenia.
    """
    allowed = {"ls", "cat", "ps", "env", "echo", "nginx", "pg_isready", "redis-cli"}
    if (not isinstance(cmd, list) or not cmd or
            any(not isinstance(part, str) or len(part) > 4096 for part in cmd)):
        raise DockerError("polecenie niedozwolone lub niepoprawne", "exec_denied")
    if not allow_any:
        if cmd[0] not in allowed:
            raise DockerError(
                f"polecenie {cmd[0]!r} nie jest na allowliście", "exec_denied",
                "dozwolone: " + ", ".join(sorted(allowed)) + "; resztę uruchom z allow_any=true po zgodzie")
        if any(meta in part for part in cmd for meta in _SHELL_META):
            raise DockerError("argument zawiera metaznaki powłoki", "exec_denied",
                              "usuń ; | & ` $( > < i znaki nowej linii z argumentów")
    timeout = float(os.environ.get("DOCKER_CTL_EXEC_TIMEOUT", "60")) if timeout is None else timeout
    container = quote(check_ref(name), safe="")

    def call(method: str, path: str, body: dict | None = None) -> bytes:
        try:
            return request(method, path, body, timeout=timeout)[1]
        except DockerError as exc:
            if exc.kind == "timeout":
                raise DockerError(str(exc), "exec_timeout") from exc
            raise

    created = json.loads(call("POST", f"/containers/{container}/exec", {
        "Cmd": cmd, "AttachStdout": True, "AttachStderr": True,
    }))
    exec_id = created["Id"]
    output = _demux(call("POST", f"/exec/{quote(exec_id, safe='')}/start", {
        "Detach": False, "Tty": False,
    }))
    result = json.loads(call("GET", f"/exec/{quote(exec_id, safe='')}/json"))
    return {"exit_code": result.get("ExitCode"), "output": output}


def check_ref(name: str) -> str:
    """Nazwa kontenera albo skrócone ID — odrzuca wszystko inne zanim trafi do demona.

    Metaznaki URL i tak są kodowane, ale walidacja daje czytelny błąd za darmo
    zamiast `page not found` z demona, i zamyka ścieżkę na wstrzyknięcia w path.
    """
    if not isinstance(name, str) or not (_NAME_RE.match(name) or _ID_RE.match(name)):
        raise DockerError(f"niepoprawna nazwa kontenera: {name!r}", "invalid_name", FIX_NAME)
    return name


def inspect(name: str, raw: bool = False) -> dict:
    """Zredagowany JSON plus lista zamaskowanych kluczy — domyślna odpowiedź panelu."""
    data = inspect_raw(name, raw=True)
    if raw:
        return data
    clean, keys = _redact(data)
    return {**clean, "redacted": True, "redacted_keys": keys}


def health(name: str) -> dict:
    data = inspect(name)
    state = data.get("State") or {}
    hc = state.get("Health") or {}
    return {
        "name": name, "state": state.get("Status"),
        "health": hc.get("Status"), "failing_streak": hc.get("FailingStreak"),
        "restarts": data.get("RestartCount"),
        "started_at": state.get("StartedAt"), "exit_code": state.get("ExitCode"),
        "last_log": ((hc.get("Log") or [{}])[-1]).get("Output", "").strip()[:400],
    }


def logs(name: str, tail: int = LOG_TAIL_DEFAULT) -> str:
    tail = max(1, min(int(tail), LOG_TAIL_MAX))
    ref = quote(check_ref(name), safe='')
    _, raw = request("GET", f"/containers/{ref}/logs?stdout=1&stderr=1&tail={tail}", timeout=10.0)
    return _demux(raw)


ACTIONS = ("start", "stop", "restart", "unpause")


# ------------------------------------------------------------ run / create

PORT_RE = re.compile(r"^(?:(?P<host>\d{1,5}):)?(?P<cont>\d{1,5})(?:/(?P<proto>tcp|udp))?$")
# Wolumen nazwany: `nazwa:/ścieżka`. Ścieżka hosta (`/x`, `.`, `~`, `C:\`) po lewej
# stronie to montowanie hosta = eskalacja do roota — świadomie poza zakresem.
MOUNT_RE = re.compile(r"^(?P<name>[a-zA-Z0-9][a-zA-Z0-9_.-]*):(?P<dest>/[^\s:]*)$")
ENV_RE = re.compile(r"^(?P<key>[A-Za-z_][A-Za-z0-9_.]*)=(?P<val>.*)$", re.S)
_CONTAINER_NAME_RE = _NAME_RE


def _check_port(spec: str) -> dict:
    m = PORT_RE.match(str(spec))
    if not m:
        raise DockerError(f"niepoprawne mapowanie portu: {spec!r}", "invalid_port",
                          "format: [host:]kontener[/tcp|udp], numery 1-65535")
    for part in (m.group("host"), m.group("cont")):
        if part is None:
            continue
        if not 1 <= int(part) <= 65535:
            raise DockerError(f"port poza zakresem: {part}", "invalid_port", "numery 1-65535")
    out = {"PrivatePort": int(m.group("cont")), "Type": m.group("proto") or "tcp"}
    if m.group("host"):
        out["PublicPort"] = int(m.group("host"))
    return out


def _check_mount(spec: str) -> tuple[str, str]:
    m = MOUNT_RE.match(str(spec))
    if not m:
        left = str(spec).split(":", 1)[0]
        if left.startswith(("/", ".", "~")) or re.match(r"^[A-Za-z]:[\\/]", left):
            raise DockerError(
                f"montowanie ścieżki hosta nie jest dozwolone: {spec!r}", "invalid_mount",
                "tylko wolumeny nazwane w formacie nazwa:/ścieżka — montowanie hosta daje root na maszynie")
        raise DockerError(f"niepoprawny wolumen: {spec!r}", "invalid_mount",
                          "format: nazwa:/ścieżka-w-kontenerze")
    return m.group("name"), m.group("dest")


def _check_env(spec: str) -> str:
    if not ENV_RE.match(str(spec)):
        raise DockerError(f"niepoprawny wpis env: {spec!r}", "invalid_env", "format KLUCZ=wartość")
    return str(spec)


def run_container(image: str, cmd: list[str] | None = None, name: str | None = None,
                  detach: bool = True, env: list[str] | None = None,
                  ports: list[str] | None = None, volumes: list[str] | None = None) -> dict:
    """Utwórz i uruchom kontener — jedyna ścieżka tworzenia, jaką plugin wystawia.

    Każde pole jest walidowane przed dotknięciem demona: obraz i nazwa regexem,
    porty zakresem, wolumeny wyłącznie nazwane, env formatem KLUCZ=wartość.
    """
    image = check_image_ref(image)
    if name is not None:
        if not isinstance(name, str) or not _CONTAINER_NAME_RE.match(name):
            raise DockerError(f"niepoprawna nazwa kontenera: {name!r}", "invalid_name", FIX_NAME)
    if cmd is not None and (not isinstance(cmd, list) or
                            any(not isinstance(p, str) or len(p) > 4096 for p in cmd)):
        raise DockerError("cmd musi być tablicą stringów", "invalid_cmd")
    body: dict = {
        "Image": image,
        "HostConfig": {
            "PortBindings": {f"{p['PrivatePort']}/{p['Type']}": [{"HostPort": str(p["PublicPort"])}]
                             for p in (_check_port(s) for s in (ports or [])) if "PublicPort" in p},
            "Binds": [f"{n}:{d}" for n, d in (_check_mount(s) for s in (volumes or []))],
            "AutoRemove": False,
        },
    }
    if cmd:
        body["Cmd"] = cmd
    if env:
        body["Env"] = [_check_env(e) for e in env]
    if name:
        query = f"?name={quote(name, safe='')}"
    else:
        query = ""
    created = json.loads(request("POST", f"/containers/create{query}", body)[1])
    cid = created["Id"]
    if detach:
        request("POST", f"/containers/{quote(cid, safe='')}/start", timeout=60.0)
    return {"id": cid[:12], "name": created.get("Id", "")[:12], "image": image,
            "started": detach}


def create_container(image: str, cmd: list[str] | None = None, name: str | None = None,
                     env: list[str] | None = None, ports: list[str] | None = None,
                     volumes: list[str] | None = None) -> dict:
    """To samo co run_container, ale bez startu — kontener zostaje w stanie `created`."""
    return run_container(image, cmd=cmd, name=name, detach=False,
                         env=env, ports=ports, volumes=volumes)


REMOVABLE = ("containers", "images", "volumes", "networks")


def _prune_targets(target: str) -> tuple[str, dict]:
    """Policz, co prune usunie, ZANIM to zrobi — liczba idzie do zgody człowieka."""
    if target == "containers":
        rows = _json("GET", "/containers/json?all=1")
        stopped = [c for c in rows if c.get("State") != "running"]
        return ("containers", {"count": len(stopped),
                               "size_mb": round(sum((c.get("SizeRw") or 0) for c in stopped) / 1e6, 1)})
    if target == "images":
        df = _df()
        dangling = [i for i in df.get("Images") or [] if not i.get("RepoTags")]
        return ("images", {"count": len(dangling), "size_mb": 0.0})
    if target == "volumes":
        df = _df()
        unused = [v for v in df.get("Volumes") or []
                  if not ((v.get("UsageData") or {}).get("RefCount"))]
        return ("volumes", {"count": len(unused),
                            "size_mb": round(sum(((v.get("UsageData") or {}).get("Size") or 0) for v in unused) / 1e6, 1)})
    if target == "networks":
        rows = _json("GET", "/networks")
        used = {n for c in _json("GET", "/containers/json?all=1")
                for n in ((c.get("NetworkSettings") or {}).get("Networks") or {})}
        unused = [n for n in rows if n.get("Name") not in used and n.get("Name") != "bridge"]
        return ("networks", {"count": len(unused), "size_mb": 0.0})
    raise DockerError(f"nieobsługiwany prune: {target}", "unsupported",
                      f"dozwolone: {', '.join(REMOVABLE)}")


def prune_summary(target: str) -> dict:
    """Podsumowanie bez mutacji — bramka zgody pokazuje je człowiekowi."""
    kind, stats = _prune_targets(target)
    return {"target": kind, **stats}


def prune(target: str) -> dict:
    kind, stats = _prune_targets(target)
    if stats["count"] == 0:
        return {"ok": True, "target": kind, "removed": 0, "size_mb": 0.0, "nothing": True}
    _, raw = request("POST", f"/{kind}/prune" if kind != "volumes" else "/volumes/prune",
                     timeout=120.0)
    try:
        data = json.loads(raw or b"{}")
    except ValueError:
        data = {}
    removed = (len(data.get("ImagesDeleted") or []) if kind == "images"
               else len(data.get("VolumesDeleted") or []) if kind == "volumes"
               else len(data.get("NetworksDeleted") or []) if kind == "networks"
               else len(data.get("ContainersDeleted") or []))
    return {"ok": True, "target": kind, "removed": removed, "size_mb": stats["size_mb"],
            "planned": stats["count"]}


def remove_container(name: str, force: bool = False) -> dict:
    """Usuń kontener; działający bez `force` odrzucamy sami, zanim zapyta demon."""
    ref = quote(check_ref(name), safe="")
    before = (inspect_raw(name, raw=True).get("State") or {}).get("Status")
    if before == "running" and not force:
        raise DockerError(
            f"kontener {name} działa", "conflict",
            "zatrzymaj go (docker_action stop) albo wymuś usunięcie flagą force")
    request("DELETE", f"/containers/{ref}?force={1 if force else 0}&v=1", timeout=60.0)
    return {"ok": True, "container": name, "removed": True, "was": before}


def action(name: str, op: str) -> dict:
    """start/stop/restart/unpause. 304 = kontener już jest w tym stanie — to sukces, nie błąd."""
    if op not in ACTIONS:
        raise DockerError(f"nieobsługiwana akcja: {op}", "unsupported",
                          f"dozwolone: {', '.join(ACTIONS)}")
    ref = quote(check_ref(name), safe='')
    before = (inspect(name).get("State") or {}).get("Status")
    already = (op == "unpause" and before != "paused"
               or op == "start" and before == "running"
               or op == "stop" and before in ("exited", "dead"))
    if already and op == "unpause":
        # Demon odpowiada 500 (nie 409) na unpause kontenera, który nie jest
        # wstrzymany — cel „ma działać" jest już spełniony, więc nie pytamy go wcale.
        return {"ok": True, "container": name, "action": op, "already": True, "state": before}
    try:
        request("POST", f"/containers/{ref}/{op}", timeout=30.0)
    except DockerError as exc:
        if op == "start" and exc.kind == "conflict":
            raise DockerError(str(exc), exc.kind, "kontener jest wstrzymany; użyj unpause zamiast start") from exc
        raise
    return {"ok": True, "container": name, "action": op,
            "already": already,
            "state": (inspect(name).get("State") or {}).get("Status")}


if __name__ == "__main__":
    # Re-entry dla gałęzi `newgrp`: `--serve` czyta żądania JSON-lines ze stdin.
    # Bez `--serve` wykonuje jedno żądanie z argumentów (diagnostyka).
    import sys

    if sys.argv[1:2] == ["--serve"]:
        for line in sys.stdin:
            try:
                req = json.loads(line)
                status, body = _request_direct(
                    req["method"], req["path"], req.get("body"),
                    float(req.get("timeout", 5)),
                )
                out = {"status": status, "body": body.decode("utf-8", "replace")}
            except DockerError as exc:
                out = {"error": str(exc)}
            sys.stdout.write(json.dumps(out) + "\n")
            sys.stdout.flush()
    else:
        _method, _path = sys.argv[1], sys.argv[2]
        _raw = os.environ.get("DOCKER_CTL_BODY")
        _payload = json.loads(_raw) if _raw else None
        _status, _body = _request_direct(_method, _path, _payload,
                                         float(os.environ.get("DOCKER_CTL_TIMEOUT", "5")))
        sys.stdout.write(json.dumps({"status": _status, "body": _body.decode("utf-8", "replace")}))
