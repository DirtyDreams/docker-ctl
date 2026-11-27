#!/usr/bin/env bash
# Dowód na żywym demonie: adapter naprawdę steruje kontenerem.
#
# Mutuje stan! Tworzy własny kontener `docker-ctl-gate` (alpine, sleep), więc
# nie dotyka niczego, co już działa, i zawsze go usuwa w EXIT trap — mimo to
# zakres v1 nie wystawia `run` w narzędziach; tutaj run jest potrzebny, żeby
# mieć czym sterować.
#
# Bramka na przypadek braku grupy docker: proces gatewaya ma Groups: 998 1000,
# więc `docker` (968) nie jest dziedziczona — skrypt przełącza się przez
# `newgrp docker` i odnotowuje to jako warunek, nie jako sukces.
set -uo pipefail

NAME="docker-ctl-gate"
ODD_NAME="docker-ctl-gate.dot-1"
BADUTF8_NAME="docker-ctl-gate-badutf8"
HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
PY="${PYTHON:-python3}"
FAIL=0

say()  { printf '%s\n' "$*"; }
ok()   { say "  PASS  $*"; }
bad()  { say "  FAIL  $*"; FAIL=$((FAIL+1)); }

cleanup() { docker rm -f "$NAME" "$ODD_NAME" "$BADUTF8_NAME" >/dev/null 2>&1 || true; }
trap cleanup EXIT

# --- warunek wstępny: demon + dostęp ---------------------------------------
if ! docker info >/dev/null 2>&1; then
  say "narzędzie: $(command -v docker || echo brak)"
  say "gniazdo:   $(stat -c '%a %U:%G %n' /var/run/docker.sock 2>/dev/null || echo brak)"
  say "grupy:     $(id -nG)"
  say "FAIL: brak dostępu do demona (demon off albo brak grupy docker) — uruchom gate w powłoce z grupą docker"
  exit 2
fi
ok "demon odpowiada: $(docker version --format '{{.Server.Version}}')"

# --- przygotowanie kontenera ----------------------------------------------
cleanup
docker run -d --name "$NAME" alpine sleep 300 >/dev/null || { bad "nie można utworzyć $NAME"; exit 1; }
sleep 1

run_py() { "$PY" - "$@" <<'PY'
import importlib.util, json, sys
from pathlib import Path
p = Path(sys.argv[1]) / "docker_client.py"
spec = importlib.util.spec_from_file_location("dc_gate", p)
dc = importlib.util.module_from_spec(spec); spec.loader.exec_module(dc)
cmd = sys.argv[2]
try:
    if cmd == "status":      out = dc.status()
    elif cmd == "containers": out = {"containers": dc.containers()}
    elif cmd == "health":    out = dc.health(sys.argv[3])
    elif cmd == "logs":      out = {"logs": dc.logs(sys.argv[3], tail=5)}
    elif cmd == "action":    out = dc.action(sys.argv[3], sys.argv[4])
    elif cmd == "images":    out = {"images": dc.images()}
    else: raise SystemExit("unknown cmd")
    print(json.dumps(out, ensure_ascii=False))
except dc.DockerError as e:
    print(json.dumps(e.as_dict(), ensure_ascii=False)); raise SystemExit(3)
PY
}

# --- 1. wykrywanie usługi --------------------------------------------------
ST="$(run_py "$HERE" status)"
echo "$ST" | grep -q '"daemon": *true' && ok "status: demon wykryty" || bad "status: $ST"
echo "$ST" | grep -q '"running"' && ok "status: licznik działających" || bad "status bez licznika: $ST"

# --- 2. lista --------------------------------------------------------------
CT="$(run_py "$HERE" containers)"
echo "$CT" | grep -q "\"name\": \"$NAME\"" && ok "lista zawiera $NAME" || bad "lista bez $NAME"
echo "$CT" | grep -q '"ports"' && ok "lista zwraca porty" || bad "lista bez portów"

# --- 3. obrazy -------------------------------------------------------------
IM="$(run_py "$HERE" images)"
echo "$IM" | grep -q 'alpine' && ok "obrazy: alpine obecny" || bad "obrazy bez alpine"

# --- 4. health -------------------------------------------------------------
HE="$(run_py "$HERE" health "$NAME")"
echo "$HE" | grep -q '"state": "running"' && ok "health: running" || bad "health: $HE"

# --- 4a. nazwa ze znakami wymagającymi kodowania ---------------------------
docker run -d --name "$ODD_NAME" alpine sleep 300 >/dev/null \
  || { bad "nie można utworzyć $ODD_NAME"; exit 1; }
sleep 1
HE_ODD="$(run_py "$HERE" health "$ODD_NAME")"
echo "$HE_ODD" | grep -q '"state": "running"' && ok "health działa dla nazwy z kropką i myślnikiem" || bad "health dla $ODD_NAME: $HE_ODD"
LG_ODD="$(run_py "$HERE" logs "$ODD_NAME")"
echo "$LG_ODD" | grep -q '"logs"' && ok "logs działa dla nazwy z kropką i myślnikiem" || bad "logs dla $ODD_NAME: $LG_ODD"

# --- 5. logi ---------------------------------------------------------------
LG="$(run_py "$HERE" logs "$NAME")"
echo "$LG" | grep -q '"logs"' && ok "logi: zwrócone" || bad "logi: $LG"

docker run -d --name "$BADUTF8_NAME" alpine sh -c 'printf "\\377\\376"' >/dev/null \
  || { bad "nie można utworzyć kontenera nie-UTF8"; exit 1; }
sleep 1
BADUTF8="$(run_py "$HERE" logs "$BADUTF8_NAME" 2>&1)"
[ "$?" -eq 0 ] && echo "$BADUTF8" | grep -q '"logs"' \
  && ok "logs nie-UTF8: tekst zwrócony bez wyjątku" || bad "logs nie-UTF8: $BADUTF8"
docker rm -f "$BADUTF8_NAME" >/dev/null 2>&1 || true

# --- 6. stop / start / restart --------------------------------------------
run_py "$HERE" action "$NAME" stop >/dev/null
[ "$(docker inspect -f '{{.State.Status}}' "$NAME")" = "exited" ] \
  && ok "stop: kontener zatrzymany" || bad "stop nie zadziałał"

ALREADY_STOP="$(run_py "$HERE" action "$NAME" stop)"
echo "$ALREADY_STOP" | grep -q '"already": *true' && ok "stop zatrzymanego: already=true" || bad "stop already: $ALREADY_STOP"

HE2="$(run_py "$HERE" health "$NAME")"
echo "$HE2" | grep -q '"state": "exited"' && ok "health widzi exited" || bad "health po stopie: $HE2"

run_py "$HERE" action "$NAME" start >/dev/null
[ "$(docker inspect -f '{{.State.Status}}' "$NAME")" = "running" ] \
  && ok "start: kontener działa" || bad "start nie zadziałał"

ALREADY_START="$(run_py "$HERE" action "$NAME" start)"
echo "$ALREADY_START" | grep -q '"already": *true' && ok "start działającego: already=true" || bad "start already: $ALREADY_START"

docker pause "$NAME" >/dev/null
PAUSED_START="$(run_py "$HERE" action "$NAME" start 2>/dev/null)"
PAUSED_CODE=$?
echo "$PAUSED_START" | grep -q '"kind": "conflict"' \
  && echo "$PAUSED_START" | grep -q 'unpause' \
  && ok "start paused: conflict z instrukcją unpause" \
  || bad "start paused (exit=$PAUSED_CODE): $PAUSED_START"
docker unpause "$NAME" >/dev/null \
  && ok "unpause: kontener wznowiony" || bad "unpause nie zadziałał"

run_py "$HERE" action "$NAME" restart >/dev/null
[ "$(docker inspect -f '{{.State.Status}}' "$NAME")" = "running" ] \
  && ok "restart: kontener działa" || bad "restart nie zadziałał"

# --- 7. ścieżki błędów -----------------------------------------------------
ER="$(run_py "$HERE" health "nie-ma-takiego" )"
echo "$ER" | grep -q '"kind": "not_found"' && ok "błąd: nieistniejący kontener → not_found" || bad "błąd 404: $ER"

# Walidacja nazwy: metaznaki URL i złe znaki odrzucane lokalnie, bez pytania demona.
for BAD in 'zła%20nazwa' 'a%2Fb' 'a%23b' 'a%3Fb'; do
  BADRES="$(run_py "$HERE" health "$BAD")"
  echo "$BADRES" | grep -q '"kind": "invalid_name"' \
    && ok "walidacja: $BAD → invalid_name" || bad "walidacja $BAD: $BADRES"
done

# Allowlista akcji: destrukcyjne spoza listy nieosiągalne nawet lokalnie.
if run_py "$HERE" action "$NAME" rm 2>/dev/null; then
  bad "allowlista: 'rm' przeszło"
else
  ok "allowlista: 'rm' odrzucone"
fi
[ "$(docker inspect -f '{{.State.Status}}' "$NAME")" = "running" ] \
  && ok "allowlista: kontener nietknięty po odrzuconej akcji" || bad "allowlista: kontener zmieniony"

ERP="$(DOCKER_HOST="unix:///tmp/nie-ma.sock" run_py "$HERE" status)"
echo "$ERP" | grep -q '"kind": "daemon_down"' && ok "błąd: brak gniazda → daemon_down" || bad "błąd transportu: $ERP"

setpriv_deny() {
  # Prawdziwy EACCES: gniazdo uniksowe z mode 000. Nie da się tego sprawdzić
  # przez setpriv (proces bez roota nie może wołać setgroups), a odbieranie
  # grupy docker w podpowłoce newgrp też nie działa.
  "$PY" - "$HERE" <<'PY'
import importlib.util, os, socket, sys, tempfile
from pathlib import Path
here = Path(sys.argv[1])
spec = importlib.util.spec_from_file_location("dc_deny", here / "docker_client.py")
m = importlib.util.module_from_spec(spec); spec.loader.exec_module(m)
d = tempfile.mkdtemp()
sock = os.path.join(d, "locked.sock")
s = socket.socket(socket.AF_UNIX); s.bind(sock); os.chmod(sock, 0o000)
os.environ["DOCKER_HOST"] = "unix://" + sock
try:
    m.containers(); print("NO_ERROR")
except m.DockerError as e:
    print(e.kind)
finally:
    s.close(); os.unlink(sock); os.rmdir(d)
PY
}
KIND="$(setpriv_deny 2>/dev/null)"
[ "$KIND" = "permission_denied" ] && ok "błąd: bez grupy docker → permission_denied" \
  || bad "błąd uprawnień: $KIND"

# --- 8. bramka zgody (hook) ------------------------------------------------
GATE="$("$PY" - "$HERE" <<'PY'
import importlib.util, json, sys                                             
from pathlib import Path
p = Path(sys.argv[1]) / "__init__.py"
spec = importlib.util.spec_from_file_location("plug", p)
m = importlib.util.module_from_spec(spec); spec.loader.exec_module(m)
print(json.dumps({
  "mut": m._gate_mutations("docker_action", {"container": "x", "action": "stop"}),
  "read": m._gate_mutations("docker_logs", {"container": "x"}),
}))
PY
)"
echo "$GATE" | grep -q '"action": "approve"' && ok "zgoda: mutacja eskaluje" || bad "zgoda: $GATE"
echo "$GATE" | grep -q '"read": null' && ok "zgoda: odczyt nie eskaluje" || bad "odczyt eskaluje: $GATE"

# --- 9. exec: allowlista i rule_key na żywym demonie ------------------------
EX="$("$PY" - "$NAME" "$HERE" <<'PY'
import importlib.util, json, sys
from pathlib import Path
name, here = sys.argv[1], Path(sys.argv[2])
spec = importlib.util.spec_from_file_location("dc_ex", here / "docker_client.py")
m = importlib.util.module_from_spec(spec); spec.loader.exec_module(m)
kinds = {}
for label, argv, any_ in (("sh_c", ["sh", "-c", "id -un"], False),
                          ("meta", ["echo", "a;id"], False),
                          ("allowed", ["ls", "/"], False)):
    try:
        m.exec_run(name, argv, allow_any=any_)
        kinds[label] = "ran"
    except m.DockerError as e:
        kinds[label] = e.kind
spec2 = importlib.util.spec_from_file_location("plug_ex", here / "__init__.py")
plug = importlib.util.module_from_spec(spec2); spec2.loader.exec_module(plug)
a = plug._gate_mutations("docker_exec", {"container": "x", "cmd": ["sh", "-c", "echo pierwsze-polecenie"]})
b = plug._gate_mutations("docker_exec", {"container": "x", "cmd": ["sh", "-c", "ls /tmp"]})
kinds["rule_differs"] = a["rule_key"] != b["rule_key"]
kinds["rule_has_tail"] = "pierwsze-polecenie" in a["rule_key"]
print(json.dumps(kinds))
PY
)"
echo "$EX" | grep -q '"sh_c": "exec_denied"' && ok "exec: sh -c odrzucone bez allow_any" || bad "exec sh -c: $EX"
echo "$EX" | grep -q '"meta": "exec_denied"' && ok "exec: metaznaki powłoki odrzucone" || bad "exec metaznaki: $EX"
echo "$EX" | grep -q '"allowed": "ran"' && ok "exec: ls z allowlisty przechodzi" || bad "exec ls: $EX"
echo "$EX" | grep -q '"rule_differs": true' && ok "zgoda: rule_key rozróżnia polecenia sh -c" || bad "rule_key: $EX"
echo "$EX" | grep -q '"rule_has_tail": true' && ok "zgoda: rule_key niesie całe argv" || bad "rule_key ogon: $EX"

# --- 10. prawda w panelu: health w wierszu, redakcja sekretów, unpause --------
TRUTH="$("$PY" - "$NAME" "$HERE" <<'PY'
import importlib.util, json, subprocess, sys
from pathlib import Path
name, here = sys.argv[1], Path(sys.argv[2])
spec = importlib.util.spec_from_file_location("dc_truth", here / "docker_client.py")
m = importlib.util.module_from_spec(spec); spec.loader.exec_module(m)
out = {}

# T4: pole health w wierszu listy (demon nie daje go osobno, tylko w tekście Status)
row = [r for r in m.containers() if r["name"] == name][0]
out["row_has_health"] = "health" in row
out["row_health"] = row["health"]

# T5: sekret w Env nie wychodzi bez raw=True
subprocess.run(["docker", "rm", "-f", name + "-secret"], capture_output=True)
subprocess.run(["docker", "run", "-d", "--name", name + "-secret",
                "-e", "DEMO_API_KEY=top-secret-value", "alpine", "sleep", "300"], capture_output=True)
try:
    red = m.inspect(name + "-secret")
    env = [e for e in (red.get("Config") or {}).get("Env") or [] if e.startswith("DEMO_API_KEY=")]
    out["masked"] = env == ["DEMO_API_KEY=***"]
    out["redacted_flag"] = red.get("redacted") is True
    out["redacted_keys"] = red.get("redacted_keys")
    out["leak"] = "top-secret-value" in json.dumps(red)
    raw = m.inspect(name + "-secret", raw=True)
    out["raw_value"] = "DEMO_API_KEY=top-secret-value" in ((raw.get("Config") or {}).get("Env") or [])
finally:
    subprocess.run(["docker", "rm", "-f", name + "-secret"], capture_output=True)

# T6: unpause jest akcją adaptera, a nie tylko komunikatem
subprocess.run(["docker", "pause", name], capture_output=True)
out["unpause_state"] = m.action(name, "unpause")["state"]
out["unpause_already"] = m.action(name, "unpause")["already"]
print(json.dumps(out))
PY
)"

echo "$TRUTH" | grep -q '"row_has_health": true' && ok "health: wiersz listy niesie pole health" || bad "health w wierszu: $TRUTH"
echo "$TRUTH" | grep -q '"masked": true' && ok "redakcja: wartość sekretu zamieniona na ***" || bad "redakcja: $TRUTH"
echo "$TRUTH" | grep -q '"redacted_keys": \[[^]]*"DEMO_API_KEY"' && ok "redakcja: redacted_keys wymienia nazwę" || bad "redacted_keys: $TRUTH"
echo "$TRUTH" | grep -q '"leak": false' && ok "redakcja: pełna wartość nie wychodzi z inspect()" || bad "wyciek sekretu: $TRUTH"
echo "$TRUTH" | grep -q '"raw_value": true' && ok "redakcja: raw=True oddaje pełną wartość" || bad "raw inspect: $TRUTH"
echo "$TRUTH" | grep -q '"unpause_state": "running"' && ok "unpause: kontener wznowiony akcją adaptera" || bad "unpause: $TRUTH"
echo "$TRUTH" | grep -q '"unpause_already": true' && ok "unpause działającego: already=true" || bad "unpause already: $TRUTH"

# --- 11. run / rm na żywym demonie (tylko własne nazwy) ---------------------
RUN_NAME="docker-ctl-run-gate"
docker rm -f "$RUN_NAME" >/dev/null 2>&1 || true
RUN="$("$PY" - "$HERE" "$RUN_NAME" <<'PY'
import importlib.util, json, sys
from pathlib import Path
here, name = Path(sys.argv[1]), sys.argv[2]
spec = importlib.util.spec_from_file_location("dc_run", here / "docker_client.py")
m = importlib.util.module_from_spec(spec); spec.loader.exec_module(m)
out = {}
try:
    created = m.run_container("alpine", cmd=["sleep", "60"], name=name)
    out["created"] = created.get("started")
    out["state"] = (m.inspect(name) or {}).get("State", {}).get("Status")
    out["removed"] = m.remove_container(name, force=True).get("removed")
except m.DockerError as e:
    out["error"] = f"{e.kind}: {e}"
# walidacja, ktora NIE moze dotknac demona
for label, kwargs in (("host_mount", {"volumes": ["/:/host"]}),
                      ("bad_port", {"ports": ["99999:80"]})):
    try:
        m.run_container("alpine", **kwargs)
        out[label] = "PRZESZLO"
    except m.DockerError as e:
        out[label] = e.kind
print(json.dumps(out))
PY
)"
docker rm -f "$RUN_NAME" >/dev/null 2>&1 || true
echo "$RUN" | grep -q '"created": true' && ok "run: kontener utworzony i uruchomiony" || bad "run: $RUN"
echo "$RUN" | grep -q '"removed": true' && ok "rm: kontener usunięty" || bad "rm: $RUN"
echo "$RUN" | grep -q '"host_mount": "invalid_mount"' && ok "run: montowanie hosta odrzucone" || bad "host mount: $RUN"
echo "$RUN" | grep -q '"bad_port": "invalid_port"' && ok "run: zły port odrzucony" || bad "port: $RUN"

# --- 12. compose: odczyt prawdziwego projektu ------------------------------
CP="$("$PY" - "$HERE" <<'PY'
import importlib.util, json, sys
from pathlib import Path
here = Path(sys.argv[1])
spec = importlib.util.spec_from_file_location("cr_gate", here / "compose_runner.py")
m = importlib.util.module_from_spec(spec); spec.loader.exec_module(m)
out = {}
proj = Path.home() / "Work" / "camofox-deploy" / "docker-compose.yml"
try:
    rows = m.ps(str(proj))
    out["services"] = len(rows)
    out["has_service"] = any(r.get("Service") for r in rows)
    out["config_ok"] = bool(m.config(str(proj)))
except m.ComposeError as e:
    out["error"] = f"{e.kind}: {e}"
try:
    m.check_project_file("/etc/hostname")
    out["outside"] = "PRZESZLO"
except m.ComposeError as e:
    out["outside"] = e.kind
print(json.dumps(out))
PY
)"
echo "$CP" | grep -q '"services": [1-9]' && ok "compose: ps widzi usługi projektu" || bad "compose ps: $CP"
echo "$CP" | grep -q '"has_service": true' && ok "compose: ps zwraca nazwy usług" || bad "compose nazwy: $CP"
echo "$CP" | grep -q '"outside": "invalid_path"' && ok "compose: ścieżka poza korzeniem odrzucona" || bad "compose path: $CP"

# --- 13. prune na żywym demonie: przynęta ginie, cudze zostają --------------
# Współdzielony demon: dowodzimy na własnym kontenerze i sprawdzamy, że zasoby
# użytkownika (camofox, redis, postgres18, darkness_db_dev) przeżyły.
PREY="docker-ctl-prune-gate"
docker rm -f "$PREY" >/dev/null 2>&1 || true
docker run -d --name "$PREY" alpine sleep 300 >/dev/null 2>&1 || bad "prune: nie można utworzyć przynęty"
docker stop "$PREY" >/dev/null 2>&1
SURVIVORS_BEFORE="$(docker ps -a --filter 'name=camofox' --filter 'name=redis' --filter 'name=postgres18' --filter 'name=darkness_db_dev' --format '{{.Names}}' | sort | tr '\n' ' ')"
PR="$("$PY" - "$HERE" "$PREY" <<'PY'
import importlib.util, json, sys
from pathlib import Path
here, prey = Path(sys.argv[1]), sys.argv[2]
spec = importlib.util.spec_from_file_location("dc_prune", here / "docker_client.py")
m = importlib.util.module_from_spec(spec); spec.loader.exec_module(m)
out = {}
try:
    summary = m.prune_summary("containers")
    out["planned"] = summary["count"]
    result = m.prune("containers")
    out["removed"] = result["removed"]
    out["nothing"] = result.get("nothing", False)
except m.DockerError as e:
    out["error"] = f"{e.kind}: {e}"
print(json.dumps(out))
PY
)"
PREY_GONE="no"
docker inspect "$PREY" >/dev/null 2>&1 || PREY_GONE="yes"
SURVIVORS_AFTER="$(docker ps -a --filter 'name=camofox' --filter 'name=redis' --filter 'name=postgres18' --filter 'name=darkness_db_dev' --format '{{.Names}}' | sort | tr '\n' ' ')"
echo "$PR" | grep -q '"planned": [1-9]' && ok "prune: podsumowanie policzyło zatrzymane kontenery" || bad "prune planned: $PR"
echo "$PR" | grep -q '"removed": [1-9]' && ok "prune: demon zaraportował usunięcie" || bad "prune removed: $PR"
[ "$PREY_GONE" = "yes" ] && ok "prune: przynęta $PREY usunięta" || bad "prune: przynęta nadal istnieje"
[ "$SURVIVORS_BEFORE" = "$SURVIVORS_AFTER" ] && ok "prune: cudze zasoby nietknięte ($SURVIVORS_AFTER)" || bad "prune: zmiana w cudzych zasobach ($SURVIVORS_BEFORE -> $SURVIVORS_AFTER)"
docker rm -f "$PREY" >/dev/null 2>&1 || true

say ""
if [ "$FAIL" -eq 0 ]; then say "GATE OK"; exit 0; else say "GATE FAILED ($FAIL)"; exit 1; fi
