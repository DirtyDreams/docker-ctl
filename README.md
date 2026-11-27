# docker-ctl

Jeden adapter do Docker Engine dla narzędzi agenta i panelu Hermes Desktop. Klient używa HTTP po lokalnym gnieździe AF_UNIX (`http.client`, tylko stdlib), bez `docker-py`. Wyjątek: projekty compose, które Engine API nie zna i które idą przez binarkę `docker compose` (patrz niżej).

Fallback `newgrp`: gdy proces nie ma grupy `docker`, żądania mogą przechodzić przez worker `newgrp docker` po odmowie dostępu do gniazda.

## Narzędzia agenta

Komplet **22 narzędzi** zadeklarowanych w `plugin.yaml`:

| Narzędzie | Działanie | Mutujące? |
|---|---|---|
| `docker_status` | Stan demona, wersja, liczniki, gniazdo | Nie |
| `docker_containers` | Lista kontenerów, domyślnie także zatrzymanych | Nie |
| `docker_logs` | Końcówka logów (domyślnie 100, zakres 1–5000) | Nie |
| `docker_health` | Stan, healthcheck, restarty i ostatni wynik | Nie |
| `docker_images` | Lokalne obrazy, tagi i rozmiary | Nie |
| `docker_action` | `start`, `stop`, `restart`, `unpause` | **Tak — wymaga zgody** |
| `docker_volumes` | Wolumeny, driver, mountpoint i rozmiar | Nie |
| `docker_networks` | Sieci, driver, zakres i liczba kontenerów | Nie |
| `docker_usage` | Zużycie miejsca i liczniki | Nie |
| `docker_inspect` | JSON inspekcji; `raw=true` tylko po zgodzie | Nie (raw: **Tak**) |
| `docker_exec` | Uruchamia polecenie w kontenerze | **Tak — wymaga zgody** |
| `docker_run` | Tworzy i uruchamia kontener | **Tak — wymaga zgody** |
| `docker_create` | Tworzy kontener bez startu | **Tak — wymaga zgody** |
| `docker_rm` | Usuwa kontener (`force` dla działającego) | **Tak — wymaga zgody** |
| `docker_prune` | Czyści kontenery/obrazy/wolumeny/sieci | **Tak — wymaga zgody** |
| `docker_pull` | Pull obrazu, asynchronicznie | **Tak — wymaga zgody** |
| `docker_pull_status` | Postęp pulla; po 600 s wpis wygasa (`not_found`) | Nie |
| `docker_compose_ps` | Usługi projektu compose | Nie |
| `docker_compose_logs` | Logi usługi projektu | Nie |
| `docker_compose_config` | Rozwiązany plik compose | Nie |
| `docker_compose_up` | `compose up` projektu | **Tak — wymaga zgody** |
| `docker_compose_down` | `compose down` projektu | **Tak — wymaga zgody** |

Hook `pre_tool_call` eskaluje każdą mutację do bramki zgody. `rule_key` obejmuje **całe** argv (`docker_exec:<całe cmd>`), więc zgoda „always" na `sh -c` nie przepuszcza innych poleceń. `docker_pull_status` i odczyty nie eskalują.

## API panelu

Trasy pod `/api/plugins/docker-ctl`. Bramkę sesji dashboardu obsługuje warstwa nadrzędna. Błędy routera zwracają `detail` z polami `error`, `kind`, `fix`. Liczba tras: **19** (`grep -c '@router\.' dashboard/plugin_api.py`).

| Metoda | Ścieżka | Wejście | Kształt odpowiedzi sukcesu |
|---|---|---|---|
| GET | `/status` | — | `{ok, daemon, socket, version, api, containers, running, stopped, images, driver}`; przy awarii demona obiekt `ok:false` i `daemon:false` |
| GET | `/containers` | `?all=true\|false` | `{ok:true, containers:[{id,name,image,state,status,ports,health}]}` |
| GET | `/containers/{name}/logs` | `?tail=...` (domyślnie 100, ograniczane do 1–5000) | `{ok:true, container, tail, logs}` |
| GET | `/containers/{name}/health` | — | `{ok:true, name, state, health, failing_streak, restarts, started_at, exit_code, last_log}` |
| GET | `/images` | — | `{ok:true, images:[{tags,id,size_mb}]}` |
| GET | `/volumes` | — | `{ok:true, volumes:[{name,driver,mountpoint,size_mb}]}` |
| GET | `/networks` | — | `{ok:true, networks:[{name,driver,scope,containers}]}` |
| GET | `/usage` | — | `{ok:true, images_mb, containers_mb, volumes_mb, counts:{images,containers,volumes}}` |
| GET | `/containers/{name}/inspect` | `?raw=true\|false` (raw wymaga `confirmed=true`) | `{ok:true, container, inspect:<JSON Engine API>}` |
| POST | `/images/pull` | JSON `{ref}`; HTTP 202 | `{ok:true, id, status:"pulling"}` |
| GET | `/images/pull/{pull_id}` | — | `{ok:true, status, progress?, error?}`; po 600 s `404 not_found` |
| POST | `/containers/{name}/exec` | JSON `{cmd:[...], allow_any?:boolean}`; bez `?confirmed=true` → 403 `exec_denied` | `{ok:true, exit_code, output}` |
| POST | `/containers/{name}/{action}` | `action ∈ {start, stop, restart, unpause}`; po zgodzie panelu `?confirmed=true` | `{ok:true, container, action, already, state}` |
| GET | `/compose/projects` | — | `{ok:true, projects:[{path, name, dir}]}`; skan `~/Work` i `~/Projects`, cache 30 s |
| GET | `/compose/ps` | `?path=<plik>` | `{ok:true, project, services:[{Service,State,Health,Ports,...}]}` |
| GET | `/compose/logs` | `?path=&service=&tail=` | `{ok:true, project, service, logs}` |
| GET | `/compose/config` | `?path=<plik>` | `{ok:true, project, config:<rozwiązany plik>}` |
| POST | `/compose/up` | `?path=&detach=true`; bez `?confirmed=true` → 403 `exec_denied` | `{ok:true, project, up}` |
| POST | `/compose/down` | `?path=&volumes=false`; bez `?confirmed=true` → 403 `exec_denied` | `{ok:true, project, down}` |

`{name}` to nazwa kontenera albo skrócone ID; jest walidowane przed wywołaniem demona. Akcje spoza `start`, `stop`, `restart`, `unpause` są odrzucane.

## Zakładki panelu

- **Kontenery** — lista, status, health, logi (100/500/2000 linii), inspekcja i dostępne akcje.
- **Obrazy** — obrazy lokalne oraz pull z obserwacją statusu.
- **Projekty** — wykryte pliki compose pod `~/Work` i `~/Projects`: lista usług (`ps`) z kolorem stanu i health, logi, `Podnieś`/`Zatrzymaj` z oknem potwierdzenia. Warianty środowiskowe (`docker-compose.dev.yml`) są osobnymi pozycjami.
- **Wolumeny** — lista wolumenów, driver, mountpoint i rozmiar.
- **Sieci** — lista sieci, driver, scope i liczba kontenerów.
- **Zasoby** — użycie miejsca i liczniki obrazów, kontenerów oraz wolumenów.

## Bezpieczeństwo `exec`

Domyślna allowlista poleceń: `ls`, `cat`, `ps`, `env`, `echo`, `nginx`, `pg_isready`, `redis-cli`. **Nie ma `sh`/`bash`**: interpreter przyjmuje dowolne polecenie argumentem (`sh -c "..."`), więc jego obecność zniosłaby całą allowlistę. Argumenty z metaznakami powłoki (`; | & \` $( > <` i znak nowej linii) są odrzucane nawet dla programów z listy. Polecenie spoza listy wymaga zgody (`allow_any=true`), a `docker_exec` zawsze przechodzi przez bramkę zgody. Domyślny limit wynosi **60 sekund**, konfigurowany przez `DOCKER_CTL_EXEC_TIMEOUT`.

**UWAGA:** przy timeoutcie proces uruchomiony w kontenerze nie jest zabijany i może nadal działać.

## Wznawianie kontenerów (`unpause`)

`unpause` jest osobną akcją `docker_action` i trasą panelu, bo `start` na wstrzymanym kontenerze zwraca `409` z instrukcją użycia `unpause`. Duplikat `unpause` na działającym kontenerze daje `already=true`, nie błąd. Zgoda „always" na `docker_action:unpause` to nowy `rule_key` — stara zgoda na `start` go nie obejmuje.

## Compose

Projekty compose **wymagają binarki `docker compose`** (Engine API nie zna projektów). Argumenty idą zawsze jako lista, nigdy `shell=True`.

- Dozwolone korzenie ścieżki pliku: `~/Work` i `~/Projects` — po `realpath`, więc `../` nie wyprowadza poza korzeń (`invalid_path`).
- Plik musi istnieć, być plikiem i mieć rozszerzenie `.yml` albo `.yaml`.
- Limit czasu: `DOCKER_CTL_COMPOSE_TIMEOUT`, domyślnie 120 s.

## Czego świadomie nie ma

Nie ma `build`. **Montowania ścieżek hosta są odrzucane**: `volumes` przyjmuje wyłącznie `nazwa:/ścieżka` (`invalid_mount`), bo `-v /:/host` obchodzi izolację kontenera. Obsługiwane jest lokalne gniazdo Unix, nie zdalny TCP `DOCKER_HOST`.

## Zmienne `DOCKER_CTL_*`

| Zmienna | Domyślna wartość | Zastosowanie |
|---|---:|---|
| `DOCKER_CTL_EXEC_TIMEOUT` | `60` sekund | Limit czasu żądań Engine API dla `docker_exec` |
| `DOCKER_CTL_COMPOSE_TIMEOUT` | `120` sekund | Limit czasu wywołania `docker compose` |
| `DOCKER_CTL_BODY` | brak | Opcjonalne ciało JSON w trybie diagnostycznym pojedynczego żądania |
| `DOCKER_CTL_TIMEOUT` | `5` sekund | Limit czasu trybu diagnostycznego pojedynczego żądania |
| `HERMES_DOCKER_CTL_LOG_LEVEL` | `INFO` | Poziom loggera `docker_ctl` |

`DOCKER_HOST` jest odrębną zmienną: klient akceptuje w niej wyłącznie `unix://`.

## Logowanie

Logger `docker_ctl` (poziom `INFO`): start i restart workera `newgrp`, nieudany pull, żądania trwające ≥ 1 s, odmowy bramki. Nigdy nie loguje `Config.Env`, pełnego `cmd` ani ciał żądań — tylko metodę, ścieżkę, nazwę zdarzenia i `argv[0]`.

## Testy

```bash
cd ~/.hermes/plugins/docker-ctl
uv run --with pytest --with fastapi --with httpx python -m pytest tests -q
node --import ./tests/register-stub.mjs --test tests/plugin.test.mjs
```

`--import ./tests/register-stub.mjs` jest obowiązkowe: bez niego import `@hermes/plugin-sdk` i `react/jsx-runtime` kończy się błędem.

Na żywym demonie: `newgrp docker -c 'bash verify/live.sh'`.

## Instalacja

```bash
hermes plugins validate ~/.hermes/plugins/docker-ctl
hermes plugins enable docker-ctl
cp -r desktop ~/.hermes/desktop-plugins/docker-ctl
```

Wymaga Hermesa `>=0.23.0`. Narzędzia są dostępne w następnej sesji; panel można przeładować przez ⌘K → „Reload desktop plugins".

## Wsparcie systemów

| System | Status |
|---|---|
| Linux | pełne — `systemctl`, gniazdo `/var/run/docker.sock` |
| macOS | **best-effort** — gniazdo Docker Desktop `~/.docker/run/docker.sock` jest obsługiwane, fallback `newgrp` nie |
| Windows | **best-effort** — Docker Desktop przez nazwany pipe `\\.\pipe\docker_engine`; `DOCKER_HOST=npipe:////./pipe/docker_engine` też działa. Zweryfikowane w CI tylko do progu wsparcia |

Kryterium wsparcia, sprawdzane w CI na macierzy `ubuntu-latest` / `macos-latest` / `windows-latest`:

```bash
python verify/portability.py
```

Trzy kroki: moduły się importują, router dashboardu powstaje, `status` odpowiada bez wyjątku (na runnerze bez Dockera zwraca `ok:false` — to poprawna odpowiedź, nie awaria). Reszta jest best-effort.

Ograniczenia Windows: `http.client` nie zna nazwanych pipe'y, więc request składa się ręcznie (`_NamedPipeHTTP`). Hijack i strumieniowy `exec` nie były tam mierzone.
