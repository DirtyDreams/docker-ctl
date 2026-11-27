/**
 * Czyste funkcje panelu — sprawdzane bez aplikacji Desktop.
 * `node --test` z podstawionym SDK (register-stub.mjs).
 */
import test from 'node:test'
import assert from 'node:assert/strict'

import plugin, {
  ACTION_LABELS,
  DockerPage,
  DESTRUCTIVE_ACTIONS,
  STATE_LABELS,
  actionSet,
  confirmText,
  errorText,
  formatRow,
  formatVolume,
  formatNetwork,
  formatComposeProject,
  formatComposeRow,
  composeActionSet,
  filterRows,
  usageTiles,
  healthLine,
  LOG_TAILS,
  logsPath,
  needsConfirm,
  portLink,
  portLinks,
  statusLine,
  toneFor,
  transportError
} from '../desktop/plugin.js'

test('plugin deklaruje id równe nazwie katalogu', () => {
  assert.equal(plugin.id, 'docker-ctl')
})

test('running jest zielony, unhealthy wygrywa z running', () => {
  assert.equal(toneFor({ state: 'running' }), 'good')
  assert.equal(toneFor({ state: 'running', health: 'unhealthy' }), 'bad')
  assert.equal(toneFor({ state: 'running', health: 'starting' }), 'warn')
  assert.equal(toneFor({ state: 'exited' }), 'muted')
  assert.equal(toneFor({ state: 'dead' }), 'bad')
})

test('zestaw akcji zależy tylko od stanu', () => {
  assert.deepEqual(actionSet('running'), ['restart', 'stop'])
  assert.deepEqual(actionSet('exited'), ['start'])
  assert.deepEqual(actionSet('created'), ['start'])
  assert.deepEqual(actionSet('dead'), ['start'])
  assert.equal(toneFor({ state: 'paused' }), 'warn')
})

test('wstrzymany kontener ma przycisk Wznów, a nie zero przycisków', () => {
  // Regresja: actionSet('paused') zwracał [] — komunikat konfliktu kazał użyć
  // unpause, którego panel nie miał.
  assert.deepEqual(actionSet('paused'), ['unpause'])
  assert.equal(ACTION_LABELS.unpause, 'Wznów')
})

test('konflikt dla wstrzymanego kontenera pokazuje wskazówkę unpause', () => {
  const text = errorText({ kind: 'conflict', message: 'raw daemon message' })
  assert.match(`${text.title} ${text.description}`, /wstrzyman/i)
  assert.match(text.description, /unpause/)
  assert.doesNotMatch(`${text.title} ${text.description}`, /raw daemon message/)
})

test('każda akcja z actionSet ma etykietę', () => {
  for (const state of Object.keys(STATE_LABELS)) {
    for (const op of actionSet(state)) {
      assert.ok(ACTION_LABELS[op], `brak etykiety dla ${op}`)
    }
  }
})

test('formatRow tłumaczy stan i skleja porty', () => {
  const v = formatRow({ name: 'redis', image: 'redis:7', state: 'running', ports: ['6379->6379/tcp'], health: 'healthy' })
  assert.equal(v.state, 'działa')
  assert.equal(v.tone, 'good')
  assert.equal(v.ports, '6379->6379/tcp')
  assert.equal(v.health, 'healthy')
})

test('formatRow znosi brakujące pola', () => {
  const v = formatRow({ name: 'x' })
  assert.equal(v.image, '?')
  assert.equal(v.state, '?')
  assert.equal(v.ports, '')
})

test('filterRows zachowuje listę dla all i filtruje według stanu', () => {
  const rows = [{ state: 'running' }, { state: 'exited' }, { state: 'running' }]
  assert.equal(filterRows(rows).length, 3)
  assert.deepEqual(filterRows(rows, 'exited'), [{ state: 'exited' }])
  assert.deepEqual(filterRows(null), [])
})

test('formatVolume udostępnia nazwę, driver, mountpoint i rozmiar', () => {
  assert.deepEqual(formatVolume({ name: 'db', driver: 'local', mountpoint: '/var/lib/db', size_mb: 12.5 }), {
    name: 'db', driver: 'local', mountpoint: '/var/lib/db', size: '12.5 MB'
  })
})

test('formatNetwork udostępnia driver, zakres i liczbę kontenerów', () => {
  assert.deepEqual(formatNetwork({ name: 'bridge', driver: 'bridge', scope: 'local', containers: 2 }), {
    name: 'bridge', driver: 'bridge', scope: 'local', containers: 2
  })
})

test('usageTiles mapuje zużycie i liczniki na trzy kafelki', () => {
  assert.deepEqual(usageTiles({ images_mb: 10, containers_mb: 20, volumes_mb: 30, counts: { images: 1, containers: 2, volumes: 3 } }), [
    { label: 'Obrazy', value: '10 MB', count: 1 },
    { label: 'Kontenery', value: '20 MB', count: 2 },
    { label: 'Wolumeny', value: '30 MB', count: 3 }
  ])
})

test('statusLine mówi po polsku o każdej awarii', () => {
  assert.equal(statusLine(null), 'sprawdzam demona…')
  assert.equal(statusLine({ ok: false, kind: 'permission_denied' }), 'brak uprawnień do gniazda')
  assert.equal(statusLine({ ok: false, kind: 'daemon_down' }), 'demon nieosiągalny')
  assert.equal(
    statusLine({ ok: true, running: 2, containers: 3, images: 5, version: '29.9.2' }),
    '2/3 działających · 5 obrazów · v29.9.2'
  )
})

test('register() daje dwa wkłady: stronę i wiersz w pasku', () => {
  const seen = []
  plugin.register({ register: c => seen.push(c) })
  assert.equal(seen.length, 2)

  const byArea = Object.fromEntries(seen.map(c => [c.area, c]))
  assert.ok(byArea.routes, 'brak wkładu w ROUTES_AREA')
  assert.ok(byArea['sidebar.nav'], 'brak wkładu w SIDEBAR_NAV_AREA')
  // Prawy panel usunięty — druga zakładka „docker" myliła użytkownika.
  assert.equal(byArea.panes, undefined, 'prawy panel nie powinien być rejestrowany')
})

test('strona i wiersz nawigacji wskazują tę samą trasę', () => {
  const seen = []
  plugin.register({ register: c => seen.push(c) })
  const page = seen.find(c => c.area === 'routes')
  const nav = seen.find(c => c.area === 'sidebar.nav')

  assert.equal(page.data.path, nav.data.path)
  assert.match(nav.data.path, /^\//, 'path musi zaczynać się od /')
  assert.equal(nav.data.label, 'Docker')
  assert.ok(nav.data.codicon, 'brak ikony')
})

test('każdy wkład ma unikalny id w swoim obszarze', () => {
  const seen = []
  plugin.register({ register: c => seen.push(c) })
  const ids = seen.map(c => `${c.area}:${c.id}`)
  assert.equal(new Set(ids).size, ids.length, 'zduplikowane id')
})

test('stop i restart wymagają potwierdzenia, start nie', () => {
  assert.equal(needsConfirm('stop'), true)
  assert.equal(needsConfirm('restart'), true)
  assert.equal(needsConfirm('start'), false)
  assert.deepEqual(DESTRUCTIVE_ACTIONS, ['stop', 'restart'])
})

test('potwierdzenie nazywa kontener i mówi, co się stanie', () => {
  const stop = confirmText('stop', 'redis')
  assert.match(stop.title, /redis/)
  assert.match(stop.description, /przestanie/)
  assert.equal(stop.confirmLabel, 'Zatrzymaj')

  const restart = confirmText('restart', 'postgres18')
  assert.match(restart.title, /postgres18/)
  assert.match(restart.description, /ponownie/)
  assert.equal(restart.confirmLabel, 'Restart')

  // start nie ma własnego potwierdzenia, ale kształt musi zostać ten sam
  const start = confirmText('start', 'redis')
  assert.ok(start.title && start.confirmLabel)
})

test('błąd walidacji nazwy mówi wprost, co jest dozwolone', () => {
  const t = errorText({ kind: 'invalid_name', fix: 'nazwa musi pasować do [a-zA-Z0-9][a-zA-Z0-9_.-]' })
  assert.match(t.title, /nazwa/i)
  assert.match(t.description, /a-zA-Z0-9/)
})

test('każdy rodzaj błędu ma polski tytuł, nie surowy tekst demona', () => {
  for (const kind of ['conflict', 'invalid_name', 'not_found', 'daemon_down', 'permission_denied']) {
    const t = errorText({ kind, message: 'raw daemon gibberish' })
    assert.ok(t.title && t.description, `brak komunikatu dla ${kind}`)
    assert.doesNotMatch(t.title, /raw daemon/)
  }
})

test('healthLine składa stan, restarty i kod wyjścia', () => {
  assert.equal(
    healthLine({ state: 'running', health: 'healthy', restarts: 0 }),
    'running · healthy · 0 restartów'
  )
  assert.equal(healthLine({ state: 'exited', exit_code: 137, restarts: 2 }), 'exited · 2 restartów · exit 137')
  // działający kontener nie pokazuje kodu wyjścia
  assert.doesNotMatch(healthLine({ state: 'running', exit_code: 0 }), /exit/)
  assert.equal(healthLine(null), '')
})

test('błąd mostka mapuje się na kind, którego używa errorText', () => {
  // ctx.rest rzuca statusCode + message — bez tej warstwy panel pokazywał
  // surowe "Failed to fetch" i żaden komunikat nie miał rodzaju.
  const cases = {
    400: 'unsupported',
    403: 'permission_denied',
    404: 'not_found',
    409: 'conflict',
    422: 'invalid_name',
    503: 'daemon_down',
    504: 'timeout'
  }
  for (const [status, kind] of Object.entries(cases)) {
    const t = transportError({ statusCode: Number(status), message: 'x' })
    assert.equal(t.kind, kind, `status ${status}`)
    assert.ok(errorText(t).title, `brak komunikatu dla ${kind}`)
  }
})

test('błąd bez kodu HTTP nie udaje udanej odpowiedzi', () => {
  const t = transportError({ message: 'Failed to fetch' })
  assert.equal(t.kind, 'transport')
  assert.equal(t.message, 'Failed to fetch')
  assert.ok(errorText(t).title)
})

test('transportError wyciąga fix z detail w treści odpowiedzi', () => {
  const t = transportError({
    statusCode: 422,
    message: 'niepoprawna nazwa',
    body: JSON.stringify({ detail: { kind: 'invalid_name', fix: 'użyj [a-zA-Z0-9_.-]' } })
  })
  assert.equal(t.fix, 'użyj [a-zA-Z0-9_.-]')
})

test('każdy status z backendu ma odpowiednik w KIND_BY_STATUS', () => {
  // 502 nie ma mapowania (engine_error) — spada na transport, ale nie wybucha.
  assert.equal(transportError({ statusCode: 502, message: 'x' }).kind, 'transport')
})


test('portLink daje klikalny adres tylko dla portów lokalnych', () => {
  // opublikowany na wszystkich interfejsach i na pętli zwrotnej → link
  assert.equal(portLink('0.0.0.0:6379->6379/tcp'), 'http://localhost:6379')
  assert.equal(portLink('127.0.0.1:8080->80/tcp'), 'http://localhost:8080')
  assert.equal(portLink(':::443->443/tcp'), 'https://localhost:443')
  assert.equal(portLink('[::]:8443->8443/tcp'), 'http://localhost:8443')
  // bez IP (Docker pokazuje sam numer portu)
  assert.equal(portLink('3000->3000/tcp'), 'http://localhost:3000')
  // konkretny adres hosta — nieosiągalny pod localhost, zostaje tekstem
  assert.equal(portLink('192.168.1.5:8080->80/tcp'), null)
  // port nieopublikowany
  assert.equal(portLink('6379/tcp'), null)
  assert.equal(portLink(''), null)
  assert.equal(portLink(null), null)
})

test('portLinks zwraca tylko linkowalne porty', () => {
  const links = portLinks(['0.0.0.0:6379->6379/tcp', '192.168.1.5:9000->9000/tcp', '3000->3000/tcp'])
  assert.equal(links.length, 2)
  assert.deepEqual(links.map(l => l.url), ['http://localhost:6379', 'http://localhost:3000'])
})

test('formatRow niesie portLinks obok tekstu portów', () => {
  const v = formatRow({ name: 'redis', state: 'running', ports: ['0.0.0.0:6379->6379/tcp'] })
  assert.equal(v.ports, '0.0.0.0:6379->6379/tcp')
  assert.equal(v.portLinks[0].url, 'http://localhost:6379')
  // wiersz bez portów nie wywala się
  assert.deepEqual(formatRow({ name: 'x' }).portLinks, [])
})


test('DockerPage renderuje się w obu wariantach bez błędu', () => {
  // Regresja: `isPage` było użyte w nagłówku przed deklaracją (TDZ) — panel padał
  // przy renderze („Cannot access isPage before initialization"), choć register()
  // przechodziło. Stub jsx() nie wywołuje komponentów, więc wołamy go wprost.
  const ctx = { rest: async () => ({ ok: true }) }
  for (const variant of ['page', 'pane']) {
    const tree = DockerPage({ ctx, variant })
    assert.ok(tree, `wariant ${variant} zwrócił puste drzewo`)
    assert.equal(typeof tree, 'object')
  }
})

test('wybór liczby linii logów trafia do zapytania', () => {
  assert.deepEqual(LOG_TAILS, [100, 500, 2000])
  assert.equal(logsPath('redis', 100), '/containers/redis/logs?tail=100')
  assert.equal(logsPath('redis', 2000), '/containers/redis/logs?tail=2000')
  // nazwa jest kodowana jak w pozostałych trasach
  assert.equal(logsPath('a b', 500), '/containers/a%20b/logs?tail=500')
})

test('strona i panel różnią się typografią nagłówka', () => {
  const ctx = { rest: async () => ({ ok: true }) }
  const sizeOf = variant => {
    const tree = DockerPage({ ctx, variant })
    const header = tree.props.children[0]
    return header.props.children[0].props.children[0].props.style.fontSize
  }
  assert.equal(sizeOf('page'), '1.125rem')
  assert.equal(sizeOf('pane'), '0.8125rem')
})

test('formatComposeProject bierze ścieżkę jako id, bo nazwy mogą się powtarzać', () => {
  const view = formatComposeProject({ path: '/w/inToTheDarkness/docker-compose.dev.yml', name: 'inToTheDarkness (dev)' })
  assert.equal(view.id, '/w/inToTheDarkness/docker-compose.dev.yml')
  assert.equal(view.name, 'inToTheDarkness (dev)')
  assert.equal(formatComposeProject({}).name, '?')
})

test('formatComposeRow tłumaczy stan i liczy ton z health', () => {
  const running = formatComposeRow({ Service: 'web', State: 'running', Health: 'healthy', Ports: '8080->80/tcp' })
  assert.equal(running.service, 'web')
  assert.equal(running.state, 'działa')
  assert.equal(running.tone, 'good')
  assert.equal(running.ports, '8080->80/tcp')

  const broken = formatComposeRow({ Service: 'api', State: 'running', Health: 'unhealthy' })
  assert.equal(broken.tone, 'bad', 'unhealthy musi być czerwone')

  const stopped = formatComposeRow({ Service: 'db', State: 'exited' })
  assert.equal(stopped.tone, 'muted')
  assert.equal(stopped.health, null)
})

test('composeActionSet proponuje down dla działającego, up dla reszty', () => {
  assert.deepEqual(composeActionSet('running'), ['down'])
  assert.deepEqual(composeActionSet('exited'), ['up'])
  assert.deepEqual(composeActionSet(undefined), ['up', 'down'])
})

test('confirmText zna akcje compose', () => {
  const up = confirmText('compose-up', 'camofox-deploy')
  assert.match(up.title, /Podnieść/)
  assert.equal(up.confirmLabel, 'Podnieś')
  const down = confirmText('compose-down', 'camofox-deploy')
  assert.match(down.title, /Zatrzymać/)
  assert.match(down.description, /Wolumeny zostają/)
})
