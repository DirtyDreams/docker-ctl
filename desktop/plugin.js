/**
 * Docker — panel w Hermes Desktop dla wtyczki `docker-ctl`.
 *
 * Ładowany bez kompilacji: tylko `@hermes/plugin-sdk` i `react*`, UI przez
 * `jsx()` (nie JSX). Backend: `/api/plugins/docker-ctl/*` — ten sam adapter,
 * którego używają narzędzia agenta, więc panel i agent nie mogą się rozjechać.
 *
 * Czyste funkcje mapowania (STATE_LABELS, toneFor, actionSet, formatRow,
 * statusLine) są eksportowane, żeby `node --test` sprawdził je bez aplikacji.
 */

import {
  Badge,
  Button,
  ROUTES_AREA,
  SIDEBAR_NAV_AREA,
  Dialog,
  DialogContent,
  DialogDescription,
  DialogHeader,
  DialogTitle,
  EmptyState,
  ErrorState,
  ScrollArea,
  Separator,
  Skeleton,
  StatusDot
} from '@hermes/plugin-sdk'
import { jsx, jsxs } from 'react/jsx-runtime'
import { useCallback, useEffect, useState } from 'react'

const ID = 'docker-ctl'
const ROUTE = '/docker'
const POLL_MS = 8_000

/** Stan kontenera Dockera → polska etykieta. Jedyne miejsce z tym słownikiem. */
export const STATE_LABELS = {
  running: 'działa',
  exited: 'zatrzymany',
  created: 'utworzony',
  paused: 'wstrzymany',
  restarting: 'restartuje',
  dead: 'martwy',
  removing: 'usuwany'
}

/** Kropka statusu: good / warn / bad / muted (tony StatusDot z rdzenia). */
export function toneFor(row) {
  if (!row) return 'muted'
  if (row.health === 'unhealthy') return 'bad'
  if (row.health === 'starting') return 'warn'
  if (row.state === 'running') return 'good'
  if (row.state === 'restarting' || row.state === 'paused') return 'warn'
  if (row.state === 'dead') return 'bad'
  return 'muted'
}

/** Które przyciski pokazać — zależy tylko od stanu, nie od historii kliknięć. */
export function actionSet(state) {
  if (state === 'running') return ['restart', 'stop']
  if (state === 'exited' || state === 'created' || state === 'dead') return ['start']
  if (state === 'paused') return ['unpause']
  return ['start']
}

/** Błąd akcji → komunikat bez ujawniania surowego tekstu demona przy konflikcie. */
export function errorText(err) {
  if (err?.kind === 'conflict') {
    return {
      title: 'Kontener jest wstrzymany',
      description: 'Odwstrzymaj (unpause) kontener, a następnie ponów tę akcję.'
    }
  }
  if (err?.kind === 'invalid_name') {
    return {
      title: 'Niepoprawna nazwa kontenera',
      description: err.fix || 'Nazwa musi pasować do [a-zA-Z0-9][a-zA-Z0-9_.-] albo być skróconym ID.'
    }
  }
  if (err?.kind === 'not_found') {
    return {
      title: 'Nie ma takiego kontenera',
      description: 'Kontener mógł zostać usunięty. Odśwież listę.'
    }
  }
  if (err?.kind === 'daemon_down') {
    return {
      title: 'Docker nieosiągalny',
      description: err.fix || 'Uruchom demona: sudo systemctl start docker'
    }
  }
  if (err?.kind === 'permission_denied') {
    return {
      title: 'Brak uprawnień do gniazda Dockera',
      description: err.fix || 'Dodaj użytkownika do grupy docker i zaloguj się ponownie.'
    }
  }
  return { title: 'Nie udało się wykonać akcji', description: err?.message || 'Nieznany błąd.' }
}

export const ACTION_LABELS = { start: 'Uruchom', stop: 'Zatrzymaj', restart: 'Restart', unpause: 'Wznów' }

/** Akcje wymagające potwierdzenia — przerywają działający kontener. */
export const DESTRUCTIVE_ACTIONS = ['stop', 'restart']

/** Czy pokazać okno potwierdzenia dla tej akcji. */
export function needsConfirm(op) {
  return DESTRUCTIVE_ACTIONS.includes(op)
}

/** Treść potwierdzenia — jedno miejsce z tekstem, testowalne bez aplikacji. */
export function confirmText(op, name) {
  if (op === 'stop') {
    return {
      title: `Zatrzymać ${name}?`,
      description: 'Kontener przestanie przyjmować ruch do czasu ponownego uruchomienia.',
      confirmLabel: 'Zatrzymaj'
    }
  }
  if (op === 'restart') {
    return {
      title: `Zrestartować ${name}?`,
      description: 'Kontener zostanie zatrzymany i uruchomiony ponownie; połączenia w trakcie zostaną zerwane.',
      confirmLabel: 'Restart'
    }
  }
  if (op === 'compose-up') {
    return {
      title: `Podnieść ${name}?`,
      description: 'Compose uruchomi usługi projektu. Jeśli projekt już działa, compose zaktualizuje tylko to, co się zmieniło.',
      confirmLabel: 'Podnieś'
    }
  }
  if (op === 'compose-down') {
    return {
      title: `Zatrzymać ${name}?`,
      description: 'Compose zatrzyma i usunie kontenery tego projektu. Wolumeny zostają.',
      confirmLabel: 'Zatrzymaj'
    }
  }
  return { title: ACTION_LABELS[op] || op, description: '', confirmLabel: 'Wykonaj' }
}

/** Status pojedynczego kontenera jednym zdaniem — panel pokazuje to jako tooltip. */
export function healthLine(health) {
  if (!health) return ''
  const bits = []
  if (health.state) bits.push(health.state)
  if (health.health) bits.push(health.health)
  if (health.restarts != null) bits.push(`${health.restarts} restartów`)
  if (health.exit_code != null && health.state !== 'running') bits.push(`exit ${health.exit_code}`)
  return bits.join(' · ')
}

/** Jedna linia nagłówka panelu — liczniki i stan demona. */
export function statusLine(status) {
  if (!status) return 'sprawdzam demona…'
  if (!status.ok) return status.kind === 'permission_denied' ? 'brak uprawnień do gniazda' : 'demon nieosiągalny'
  const parts = [`${status.running}/${status.containers} działających`]
  if (status.images != null) parts.push(`${status.images} obrazów`)
  if (status.version) parts.push(`v${status.version}`)
  return parts.join(' · ')
}

/** Wiersz kontenera → to, co widać: nazwa, obraz, stan, porty. */
export function formatRow(row) {
  return {
    name: row.name,
    image: row.image || '?',
    state: STATE_LABELS[row.state] || row.state || '?',
    tone: toneFor(row),
    ports: (row.ports || []).join(', '),
    portLinks: portLinks(row.ports),
    health: row.health || null
  }
}

/**
 * Port z listy `host->kontener/proto` → klikalny adres lokalny, albo null.
 *
 * Link tylko dla portów wystawionych na pętli zwrotnej lub na wszystkich
 * interfejsach: port opublikowany wyłącznie na konkretnym adresie hosta
 * (np. 192.168.1.5:8080) nie jest osiągalny pod `localhost`.
 */
export function portLink(port) {
  if (!port || typeof port !== 'string') return null
  const [mapping, proto] = port.split('/')
  const [host, container] = mapping.split('->')
  if (!container) return null           // port nie jest opublikowany
  // IPv6 ma własne dwukropki (`:::443`), więc bierzemy OSTATNI segment jako port
  // i wszystko przed nim jako adres — `lastIndexOf(':')` na `::443` dawało `::` + `443`,
  // ale na `[::]:443` już nie. Ucinamy też nawiasy, które Docker dodaje wokół IPv6.
  const lastColon = host.lastIndexOf(':')
  if (lastColon < 0) {
    // brak adresu — Docker pokazuje sam numer portu
    if (!/^\d+$/.test(host)) return null
    return `http://localhost:${host}`
  }
  const ip = host.slice(0, lastColon).replace(/^\[|\]$/g, '')
  const portNo = host.slice(lastColon + 1)
  if (!/^\d+$/.test(portNo)) return null
  const local = ['0.0.0.0', '127.0.0.1', '::']
  if (ip && !local.includes(ip)) return null
  // https tylko dla 443; reszta to zwykłe http
  const scheme = portNo === '443' ? 'https' : 'http'
  return `${scheme}://localhost:${portNo}`
}

/** Wszystkie klikalne porty wiersza jako [{label, url}]. */
export function portLinks(ports) {
  return (ports || [])
    .map(port => ({ label: port, url: portLink(port) }))
    .filter(entry => entry.url)
}

/** Filtr kontenerów po bieżącym stanie; `all` nie ogranicza listy. */
export function filterRows(rows, state = 'all') {
  return (rows || []).filter(row => state === 'all' || row.state === state)
}

/** Pola wolumenu do widoku listy. */
export function formatVolume(row = {}) {
  return {
    name: row.name || '?',
    driver: row.driver || '?',
    mountpoint: row.mountpoint || '—',
    size: row.size_mb == null ? '—' : `${row.size_mb} MB`
  }
}

/** Pola sieci do widoku listy. */
export function formatNetwork(row = {}) {
  return {
    name: row.name || '?',
    driver: row.driver || '?',
    scope: row.scope || '—',
    containers: row.containers ?? 0
  }
}

/** Kafelki zasobów z odpowiedzi GET /usage. */
export function usageTiles(usage = {}) {
  return [
    { label: 'Obrazy', value: `${usage.images_mb ?? 0} MB`, count: usage.counts?.images ?? 0 },
    { label: 'Kontenery', value: `${usage.containers_mb ?? 0} MB`, count: usage.counts?.containers ?? 0 },
    { label: 'Wolumeny', value: `${usage.volumes_mb ?? 0} MB`, count: usage.counts?.volumes ?? 0 }
  ]
}

/** Projekt compose → wiersz listy. `id` = ścieżka, bo nazwy mogą się powtarzać. */
export function formatComposeProject(row = {}) {
  return {
    id: row.path || '',
    name: row.name || row.path || '?',
    path: row.path || '',
    services: row.services ?? null
  }
}

/** Usługa compose → to, co widać w wierszu. */
export function formatComposeRow(row = {}) {
  return {
    service: row.Service || row.Name || '?',
    state: STATE_LABELS[row.State] || row.State || '?',
    tone: toneFor({ state: row.State, health: row.Health || null }),
    health: row.Health || null,
    ports: row.Ports || ''
  }
}

/** Które akcje projektu pokazać: running → down, inaczej → up. */
export function composeActionSet(state) {
  if (state === 'running') return ['down']
  if (!state) return ['up', 'down']
  return ['up']
}

/**
 * Warstwa transportu panelu: `ctx.rest` — mostek Electrona, ten sam, którego
 * używają ccp i gpx. Surowe `fetch('/api/plugins/…')` nie zna aktualnego
 * połączenia ani tokenu sesji i po przeładowaniu gatewaya kończy się
 * `Failed to fetch` (zmierzone), mimo działającego backendu.
 *
 * `ctx.rest` rzuca błąd z `statusCode` + `message` (kontrakt mostka), więc
 * rodzaj błędu odtwarzamy z kodu HTTP — ten sam, który backend zwraca.
 */
const KIND_BY_STATUS = {
  400: 'unsupported',
  403: 'permission_denied',
  404: 'not_found',
  409: 'conflict',
  422: 'invalid_name',
  503: 'daemon_down',
  504: 'timeout'
}

/** Błąd mostka → {kind, fix} w kształcie, którego oczekuje errorText(). */
export function transportError(error) {
  const status = error?.statusCode
  const kind = KIND_BY_STATUS[status] || 'transport'
  const message = error?.message || String(error)
  // `detail` z backendu jedzie w treści odpowiedzi; wyciągamy `fix`, jeśli jest.
  let fix = ''
  try {
    const payload = typeof error?.body === 'string' ? JSON.parse(error.body) : error?.body
    const detail = payload?.detail || payload
    fix = detail?.fix || ''
  } catch {
    // body nie jest JSON-em — zostaje sam komunikat
  }
  return { kind, message, fix, status }
}

async function api(ctx, path, init) {
  try {
    return await ctx.rest(path, {
      method: init?.method || 'GET',
      body: init?.body,
      timeoutMs: init?.timeoutMs || 20000
    })
  } catch (error) {
    const err = new Error(error?.message || 'żądanie nie powiodło się')
    Object.assign(err, transportError(error))
    throw err
  }
}

function ConfirmDialog({ name, op, onCancel, onConfirm }) {
  const t = confirmText(op, name)
  return jsx(Dialog, {
    open: true,
    onOpenChange: v => { if (!v) onCancel() },
    children: jsx(DialogContent, {
      style: { width: 'min(92vw, 26rem)' },
      children: jsxs('div', {
        style: { display: 'flex', flexDirection: 'column', gap: '0.75rem' },
        children: [
          jsx(DialogHeader, { children: jsxs('div', { children: [
            jsx(DialogTitle, { children: t.title }),
            jsx(DialogDescription, { children: t.description })
          ]}) }),
          jsxs('div', {
            style: { display: 'flex', justifyContent: 'flex-end', gap: '0.5rem' },
            children: [
              jsx(Button, { size: 'sm', variant: 'ghost', onClick: onCancel, children: 'Anuluj' }),
              jsx(Button, { size: 'sm', variant: 'destructive', onClick: onConfirm, children: t.confirmLabel })
            ]
          })
        ]
      })
    })
  })
}

function HealthDialog({ ctx, name, onClose }) {
  const [health, setHealth] = useState(null)
  const [error, setError] = useState(null)

  useEffect(() => {
    let live = true
    api(ctx, `/containers/${encodeURIComponent(name)}/health`)
      .then(b => live && setHealth(b))
      .catch(e => live && setError(e))
    return () => { live = false }
  }, [name])

  const rows = health ? [
    ['Stan', health.state || '?'],
    ['Healthcheck', health.health || 'brak'],
    ['Nieudane próby', health.failing_streak ?? '—'],
    ['Restarty', health.restarts ?? '—'],
    ['Exit code', health.exit_code ?? '—'],
    ['Start', health.started_at || '—'],
    ['Ostatni wynik', health.last_log || '—']
  ] : []

  return jsx(Dialog, {
    open: true,
    onOpenChange: v => { if (!v) onClose() },
    children: jsx(DialogContent, {
      style: { width: 'min(92vw, 34rem)' },
      children: jsxs('div', {
        style: { display: 'flex', flexDirection: 'column', gap: '0.5rem' },
        children: [
          jsx(DialogHeader, { children: jsxs('div', { children: [
            jsx(DialogTitle, { children: `Status — ${name}` }),
            jsx(DialogDescription, { children: 'Stan, healthcheck, restarty i kod wyjścia.' })
          ]}) }),
          error
            ? jsx(ErrorState, { title: errorText(error).title, description: errorText(error).description })
            : health === null
              ? jsx(Skeleton, { style: { height: '8rem' } })
              : jsx('div', {
                  style: { display: 'grid', gridTemplateColumns: 'auto 1fr', gap: '0.25rem 0.75rem', fontSize: '0.75rem' },
                  children: rows.flatMap(([k, v]) => [
                    jsx('span', { style: { color: 'var(--ui-text-tertiary)' }, children: k }, `${k}-k`),
                    jsx('span', { style: { wordBreak: 'break-word' }, children: String(v) }, `${k}-v`)
                  ])
                })
        ]
      })
    })
  })
}

export const LOG_TAILS = [100, 500, 2000]

/** Ścieżka logów — jedno miejsce, w którym tail trafia do API. */
export const logsPath = (name, tail) => `/containers/${encodeURIComponent(name)}/logs?tail=${tail}`

function LogsDialog({ ctx, name, onClose }) {
  const [logs, setLogs] = useState(null)
  const [error, setError] = useState(null)
  const [tail, setTail] = useState(LOG_TAILS[0])

  useEffect(() => {
    let live = true
    setLogs(null)
    api(ctx, logsPath(name, tail))
      .then(b => live && setLogs(b.logs || ''))
      .catch(e => live && setError(e))
    return () => { live = false }
  }, [name, tail])

  return jsx(Dialog, {
    open: true,
    onOpenChange: v => { if (!v) onClose() },
    children: jsx(DialogContent, {
      style: { width: 'min(92vw, 52rem)', maxHeight: '85vh' },
      children: jsxs('div', {
        style: { display: 'flex', flexDirection: 'column', gap: '0.5rem', minHeight: 0 },
        children: [
          jsx(DialogHeader, { children: jsxs('div', { children: [
            jsx(DialogTitle, { children: `Logi — ${name}` }),
            jsx(DialogDescription, { children: `Ostatnie ${tail} linii, stdout i stderr.` })
          ]}) }),
          jsx('label', {
            style: { fontSize: '0.75rem' },
            children: ['Liczba linii ', jsx('select', {
              value: String(tail),
              onChange: e => setTail(Number(e.target.value)),
              children: LOG_TAILS.map(n => jsx('option', { value: String(n), children: String(n) }, n))
            })]
          }),
          error
            ? jsx(ErrorState, { title: 'Nie udało się pobrać logów', description: error.message })
            : logs === null
              ? jsx(Skeleton, { style: { height: '12rem' } })
              : jsx('pre', {
                  style: {
                    margin: 0, padding: '0.5rem', overflow: 'auto', maxHeight: '60vh',
                    fontSize: '0.75rem', lineHeight: 1.45, whiteSpace: 'pre-wrap',
                    color: 'var(--ui-text-secondary)'
                  },
                  children: logs || '(brak logów)'
                })
        ]
      })
    })
  })
}

function ContainerRow({ row, onAction, onLogs, onStatus, busy }) {
  const view = formatRow(row)
  return jsxs('div', {
    style: {
      display: 'flex', flexWrap: 'wrap', alignItems: 'center', gap: '0.375rem',
      padding: '0.375rem 0.5rem', borderBottom: '1px solid var(--ui-stroke-secondary)'
    },
    children: [
      jsx(StatusDot, { tone: view.tone }),
      // Nazwa dostaje własną linię: przy wąskim pasku każda próba zmieszczenia
      // akcji obok niej wypychała przyciski poza panel (były obcinane).
      jsxs('div', {
        style: { flex: '1 1 8rem', minWidth: 0 },
        children: [
          jsxs('div', {
            style: { display: 'flex', alignItems: 'center', gap: '0.375rem' },
            children: [
              jsx('span', {
                style: { fontWeight: 500, overflow: 'hidden', textOverflow: 'ellipsis', whiteSpace: 'nowrap' },
                children: view.name
              }),
              view.health ? jsx(Badge, { children: view.health }) : null
            ]
          }),
          jsxs('div', {
            style: { fontSize: '0.6875rem', color: 'var(--ui-text-tertiary)', overflow: 'hidden', textOverflow: 'ellipsis', whiteSpace: 'nowrap' },
            children: [
              view.image,
              view.ports ? ` · ${view.ports}` : '',
              ` · ${view.state}`,
              // Porty wystawione lokalnie są klikalne — reszta zostaje tekstem.
              ...view.portLinks.map(link => jsx('a', {
                href: link.url,
                target: '_blank',
                rel: 'noreferrer',
                title: link.url,
                style: { marginLeft: '0.375rem', color: 'var(--ui-text-secondary)', textDecoration: 'underline' },
                children: link.url.replace('http://localhost:', ':').replace('https://localhost:', ':')
              }, link.url))
            ]
          })
        ]
      }),
      // Akcje w osobnym, zawijającym wierszu — zawsze w zasięgu, nigdy obcięte.
      jsxs('div', {
        style: { display: 'flex', flexWrap: 'wrap', gap: '0.25rem', flexBasis: '100%', justifyContent: 'flex-end' },
        children: [
          jsx(Button, { size: 'xs', variant: 'ghost', onClick: () => onStatus(row.name), children: 'Status' }),
          jsx(Button, { size: 'xs', variant: 'ghost', onClick: () => onLogs(row.name), children: 'Logi' }),
          ...actionSet(row.state).map(op =>
            jsx(Button, {
              size: 'xs', variant: 'ghost', disabled: busy === `${row.name}:${op}`,
              onClick: () => onAction(row.name, op),
              children: busy === `${row.name}:${op}` ? '…' : ACTION_LABELS[op]
            }, op)
          )
        ]
      })
    ]
  })
}

function ComposeLogsDialog({ ctx, path, onClose }) {
  const [logs, setLogs] = useState(null)
  const [error, setError] = useState(null)

  useEffect(() => {
    let live = true
    api(ctx, `/compose/logs?path=${encodeURIComponent(path)}&tail=200`)
      .then(b => live && setLogs(b.logs || ''))
      .catch(e => live && setError(e))
    return () => { live = false }
  }, [path])

  return jsx(Dialog, {
    open: true,
    onOpenChange: v => { if (!v) onClose() },
    children: jsx(DialogContent, {
      style: { width: 'min(92vw, 52rem)', maxHeight: '85vh' },
      children: jsxs('div', {
        style: { display: 'flex', flexDirection: 'column', gap: '0.5rem', minHeight: 0 },
        children: [
          jsx(DialogHeader, { children: jsxs('div', { children: [
            jsx(DialogTitle, { children: `Logi — ${path.split('/').slice(-2)[0]}` }),
            jsx(DialogDescription, { children: 'Ostatnie 200 linii projektu compose.' })
          ]}) }),
          error
            ? jsx(ErrorState, { title: 'Nie udało się pobrać logów', description: error.message })
            : logs === null
              ? jsx(Skeleton, { style: { height: '12rem' } })
              : jsx('pre', {
                  style: {
                    margin: 0, padding: '0.5rem', overflow: 'auto', maxHeight: '60vh',
                    fontSize: '0.75rem', lineHeight: 1.45, whiteSpace: 'pre-wrap',
                    color: 'var(--ui-text-secondary)'
                  },
                  children: logs || '(brak logów)'
                })
        ]
      })
    })
  })
}

export function DockerPage({ ctx, variant = 'pane' }) {
  // `page` = pełnoekranowa strona z lewego paska; `pane` = wąski panel w prawym.
  // Deklaracja MUSI być przed `header`: nagłówek liczy się wcześniej i odwołanie
  // do `isPage` z dolnej części funkcji dawało TDZ („before initialization").
  const isPage = variant === 'page'
  const [status, setStatus] = useState(null)
  const [rows, setRows] = useState(null)
  const [error, setError] = useState(null)
  const [busy, setBusy] = useState(null)
  const [logsFor, setLogsFor] = useState(null)
  const [statusFor, setStatusFor] = useState(null)
  const [pending, setPending] = useState(null)
  const [notice, setNotice] = useState(null)
  // Osobno od `error`: poller czyści `error` co 8 s, więc błąd akcji w nim ginął.
  const [actionError, setActionError] = useState(null)
  const [tab, setTab] = useState('Kontenery')
  const [stateFilter, setStateFilter] = useState('all')
  const [resource, setResource] = useState(null)
  const [imageRef, setImageRef] = useState('')
  const [pulling, setPulling] = useState(false)
  // Projekty compose: osobny stan od `resource`, bo lista i usługi ładują się inaczej.
  const [projectOpen, setProjectOpen] = useState(null)
  const [composeServices, setComposeServices] = useState(null)
  const [composeLogsFor, setComposeLogsFor] = useState(null)
  const [composeBusy, setComposeBusy] = useState(null)
  const [composePending, setComposePending] = useState(null)

  const refresh = useCallback(async () => {
    try {
      const st = await api(ctx, '/status')
      setStatus(st)
      if (!st.ok) {
        setRows([])
        setError(st)
        return
      }
      const body = await api(ctx, '/containers')
      setRows(body.containers || [])
      setError(null)
    } catch (e) {
      setError(e)
      setRows([])
    }
  }, [])

  useEffect(() => {
    refresh()
    const timer = setInterval(() => {
      if (document.visibilityState === 'visible') refresh()
    }, POLL_MS)
    return () => clearInterval(timer)
  }, [refresh])

  const refreshResource = useCallback(async () => {
    const route = { Obrazy: '/images', Projekty: '/compose/projects', Wolumeny: '/volumes', Sieci: '/networks', Zasoby: '/usage' }[tab]
    if (!route) return
    try { setResource(await api(ctx, route)); setError(null) } catch (e) { setError(e) }
  }, [tab])
  useEffect(() => { setResource(null); refreshResource() }, [refreshResource])

  const run = useCallback(async (name, op) => {
    setBusy(`${name}:${op}`)
    try {
      // Trasa akcji zawsze wymaga `confirmed` — klik w panelu jest tą zgodą;
      // bez flagi nawet `start`/`unpause` kończyło się 403.
      const res = await api(ctx, `/containers/${encodeURIComponent(name)}/${op}?confirmed=true`, { method: 'POST' })
      // `already: true` znaczy, że nic nie zmieniono — panel mówi to wprost zamiast udawać sukces.
      if (res.already) setNotice(`${name}: już w tym stanie, nic nie zmieniono`)
      await refresh()
    } catch (e) {
      setActionError({ ...e, ...errorText(e) })
    } finally {
      setBusy(null)
    }
  }, [refresh])

  const requestAction = useCallback((name, op) => {
    if (needsConfirm(op)) setPending({ name, op })
    else run(name, op)
  }, [run])

  const confirmPending = useCallback(() => {
    const p = pending
    setPending(null)
    if (p) run(p.name, p.op)
  }, [pending, run])

  const loadServices = useCallback(async (path) => {
    if (projectOpen === path) { setProjectOpen(null); setComposeServices(null); return }
    setProjectOpen(path)
    setComposeServices(null)
    try {
      const body = await api(ctx, `/compose/ps?path=${encodeURIComponent(path)}`)
      setComposeServices(body.services || [])
    } catch (e) {
      setComposeServices([])
      setActionError({ ...e, ...errorText(e) })
    }
  }, [projectOpen])

  const runCompose = useCallback(async (path, op) => {
    setComposeBusy(`${path}:${op}`)
    try {
      const query = `?path=${encodeURIComponent(path)}&confirmed=true`
      await api(ctx, `/compose/${op}${query}`, { method: 'POST' })
      setNotice(`${op === 'up' ? 'Podniesiono' : 'Zatrzymano'}: ${path.split('/').slice(-2)[0]}`)
      setProjectOpen(null)
      setComposeServices(null)
      await refreshResource()
    } catch (e) {
      setActionError({ ...(e?.title ? e : { ...e, ...errorText(e) }) })
    } finally {
      setComposeBusy(null)
    }
  }, [refreshResource])

  const requestComposeAction = useCallback((path, op) => {
    setComposePending({ path, op })     // up/down zawsze za oknem potwierdzenia
  }, [])

  const pullImage = async () => {
    const ref = imageRef.trim()
    setPulling(true)
    try {
      const result = await api(ctx, '/images/pull', { method: 'POST', body: { ref } })
      setImageRef('')
      // Pull jest asynchroniczny: bez pollowania użytkownik widzi tylko "uruchomiono"
      // i nie wie, czy obraz doszedł. Pytamy o stan aż do done/error.
      for (let i = 0; i < 150; i++) {
        const st = await api(ctx, `/images/pull/${encodeURIComponent(result.id)}`)
        if (st.status === 'done') { setNotice(`Pobrano ${ref}`); break }
        if (st.status === 'error' || st.status === 'pull_failed') {
          setActionError({ ...errorText({ kind: 'pull_failed', message: st.error || 'pull nie powiódł się' }) })
          break
        }
        setNotice(`Pobieranie ${ref}… (${i + 1})`)
        await new Promise(r => setTimeout(r, 2000))
      }
      await refreshResource()
    } catch (e) {
      setActionError({ ...e, ...errorText(e) })
    } finally { setPulling(false) }
  }

  const header = jsxs('div', {
    style: { display: 'flex', alignItems: 'center', justifyContent: 'space-between', padding: '0.5rem' },
    children: [
      jsxs('div', { children: [
        jsx('div', { style: { fontWeight: 600, fontSize: isPage ? '1.125rem' : '0.8125rem' }, children: 'Docker' }),
        jsx('div', { style: { fontSize: '0.6875rem', color: 'var(--ui-text-tertiary)' }, children: statusLine(status) })
      ]}),
      jsx(Button, { size: 'sm', variant: 'ghost', onClick: tab === 'Kontenery' ? refresh : refreshResource, children: 'Odśwież' })
    ]
  })

  const tabs = ['Kontenery', 'Obrazy', 'Projekty', 'Wolumeny', 'Sieci', 'Zasoby']
  let body
  if (tab !== 'Kontenery' && error) {
    body = jsx('div', { style: { padding: '0.5rem' }, children: jsx(ErrorState, { title: 'Nie udało się pobrać danych', description: error.message || error.fix || 'Spróbuj ponownie.' }) })
  } else if (tab !== 'Kontenery' && resource === null) {
    body = jsx(Skeleton, { style: { height: '4rem' } })
  } else if (tab === 'Obrazy') {
    const images = resource?.images || []
    body = jsxs('div', { style: { flex: 1, minHeight: 0, overflow: 'auto' }, children: [
      jsxs('div', { style: { display: 'flex', gap: '0.25rem', padding: '0.5rem' }, children: [
        jsx('input', { 'aria-label': 'Obraz do pobrania', value: imageRef, placeholder: 'np. alpine:3.20', onChange: e => setImageRef(e.target.value), style: { minWidth: 0, flex: 1 } }),
        jsx(Button, { size: 'sm', disabled: !imageRef.trim() || pulling, onClick: pullImage, children: pulling ? 'Pobieranie…' : 'Pull' })
      ]}),
      ...images.map((row, i) => jsx('div', { style: { padding: '0.375rem 0.5rem', borderBottom: '1px solid var(--ui-stroke-secondary)' }, children: `${(row.tags || []).join(', ')} · ${row.size_mb ?? '—'} MB` }, row.id || i))
    ] })
  } else if (tab === 'Projekty') {
    const projects = resource?.projects || []
    body = projects.length ? jsx(ScrollArea, {
      style: { flex: 1, minHeight: 0 },
      children: projects.map(project => {
        const view = formatComposeProject(project)
        const open = projectOpen === view.id
        return jsxs('div', {
          style: { borderBottom: '1px solid var(--ui-stroke-secondary)' },
          children: [
            jsxs('div', {
              style: { display: 'flex', flexWrap: 'wrap', alignItems: 'center', gap: '0.375rem', padding: '0.375rem 0.5rem' },
              children: [
                jsx('div', {
                  style: { flex: '1 1 9rem', minWidth: 0 },
                  children: jsxs('div', {
                    style: { fontWeight: 500, overflow: 'hidden', textOverflow: 'ellipsis', whiteSpace: 'nowrap' },
                    title: view.path,
                    children: view.name
                  })
                }),
                jsx(Button, { size: 'xs', variant: 'ghost', onClick: () => loadServices(view.path), children: open ? 'Ukryj' : 'Usługi' }),
                jsx(Button, { size: 'xs', variant: 'ghost', onClick: () => setComposeLogsFor(view.path), children: 'Logi' }),
                ...composeActionSet(project.state).map(op =>
                  jsx(Button, {
                    size: 'xs', variant: 'ghost', disabled: composeBusy === `${view.path}:${op}`,
                    onClick: () => requestComposeAction(view.path, op),
                    children: composeBusy === `${view.path}:${op}` ? '…' : (op === 'up' ? 'Podnieś' : 'Zatrzymaj')
                  }, op)
                )
              ]
            }),
            open
              ? jsxs('div', {
                  style: { padding: '0 0.5rem 0.5rem', fontSize: '0.6875rem' },
                  children: composeServices === null
                    ? jsx(Skeleton, { style: { height: '2rem' } })
                    : (composeServices.length
                        ? composeServices.map(svc => {
                            const s = formatComposeRow(svc)
                            return jsx('div', {
                              style: { display: 'flex', alignItems: 'center', gap: '0.375rem', padding: '0.125rem 0' },
                              children: [
                                jsx(StatusDot, { tone: s.tone }),
                                jsx('span', { children: s.service }),
                                jsx('span', { style: { color: 'var(--ui-text-tertiary)' }, children: `· ${s.state}${s.health ? ` · ${s.health}` : ''}${s.ports ? ` · ${s.ports}` : ''}` })
                              ]
                            }, s.service)
                          })
                        : jsx('div', { style: { color: 'var(--ui-text-tertiary)' }, children: 'projekt nie ma uruchomionych usług' }))
                })
              : null
          ]
        }, view.id)
      })
    }) : jsx(EmptyState, {
      title: 'Brak projektów compose',
      description: 'Nie znaleziono plików docker-compose.yml pod ~/Work ani ~/Projects.'
    })
  } else if (tab === 'Wolumeny') {
    body = jsx(ScrollArea, { style: { flex: 1, minHeight: 0 }, children: (resource?.volumes || []).map((row, i) => { const v = formatVolume(row); return jsx('div', { style: { padding: '0.375rem 0.5rem', borderBottom: '1px solid var(--ui-stroke-secondary)', fontSize: '0.75rem', overflowWrap: 'anywhere' }, children: `${v.name} · ${v.driver} · ${v.mountpoint} · ${v.size}` }, v.name || i) }) })
  } else if (tab === 'Sieci') {
    body = jsx(ScrollArea, { style: { flex: 1, minHeight: 0 }, children: (resource?.networks || []).map((row, i) => { const n = formatNetwork(row); return jsx('div', { style: { padding: '0.375rem 0.5rem', borderBottom: '1px solid var(--ui-stroke-secondary)', fontSize: '0.75rem' }, children: `${n.name} · ${n.driver} · ${n.scope} · ${n.containers} kontenerów` }, n.name || i) }) })
  } else if (tab === 'Zasoby') {
    body = jsxs('div', { style: { display: 'grid', gridTemplateColumns: 'repeat(auto-fit, minmax(8rem, 1fr))', gap: '0.5rem', padding: '0.5rem', alignContent: 'start' }, children: usageTiles(resource || {}).map(tile => jsxs('div', { style: { padding: '0.75rem', border: '1px solid var(--ui-stroke-secondary)', borderRadius: '0.5rem' }, children: [jsx('div', { children: tile.label }), jsx('div', { style: { fontWeight: 600 }, children: tile.value }), jsx('div', { children: `${tile.count} szt.` })] }, tile.label)) })
  } else if (error && !rows?.length) {
    body = jsx('div', { style: { padding: '0.5rem' }, children: jsx(ErrorState, {
      title: error.title || (error.kind === 'permission_denied' ? 'Brak uprawnień do Dockera' : 'Docker nieosiągalny'),
      description: error.title ? error.description : [error.message, error.fix].filter(Boolean).join('\n')
    }) })
  } else if (rows === null) {
    body = jsx('div', { style: { padding: '0.5rem' }, children: jsx(Skeleton, { style: { height: '4rem' } }) })
  } else {
    const visibleRows = filterRows(rows, stateFilter)
    body = jsxs('div', { style: { display: 'flex', flexDirection: 'column', flex: 1, minHeight: 0 }, children: [
      jsxs('label', { style: { padding: '0.375rem 0.5rem', fontSize: '0.75rem' }, children: ['Stan ', jsx('select', { value: stateFilter, onChange: e => setStateFilter(e.target.value), children: [jsx('option', { value: 'all', children: 'Wszystkie' }), ...Object.entries(STATE_LABELS).map(([value, label]) => jsx('option', { value, children: label }, value))] })] }),
      visibleRows.length ? jsx(ScrollArea, {
        style: { flex: 1, minHeight: 0 },
        children: visibleRows.map(row => jsx(ContainerRow, { row, onAction: requestAction, onLogs: setLogsFor, onStatus: setStatusFor, busy }, row.id))
      }) : jsx(EmptyState, { title: 'Brak kontenerów', description: 'Nie znaleziono kontenerów dla tego filtra.' })
    ] })
  }

  return jsxs('div', {
    style: {
      display: 'flex', flexDirection: 'column', height: '100%',
      fontSize: isPage ? '0.875rem' : '0.8125rem',
      padding: isPage ? '0.75rem 1rem' : 0
    },
    children: [
      header,
      jsx(Separator, {}),
      jsx('div', { role: 'tablist', 'aria-label': 'Zasoby Dockera', style: { display: 'flex', gap: '0.25rem', padding: '0.25rem', overflowX: 'auto' }, children: tabs.map(name => jsx(Button, { role: 'tab', 'aria-selected': tab === name, size: 'xs', variant: tab === name ? 'secondary' : 'ghost', onClick: () => setTab(name), children: name }, name)) }),
      // Błąd akcji musi być widoczny także przy pełnej liście — wcześniej warunek
      // `error && !rows.length` połykał go i klik wyglądał na nic nie robiący.
      actionError
        ? jsxs('div', {
            style: {
              padding: '0.375rem 0.5rem', fontSize: '0.6875rem',
              color: 'var(--ui-text-primary)', background: 'var(--ui-bg-quaternary)'
            },
            children: [
              jsx('div', { style: { fontWeight: 600 }, children: actionError.title || 'Nie udało się wykonać akcji' }),
              jsx('div', { style: { color: 'var(--ui-text-tertiary)' }, children: actionError.description || actionError.message }),
              jsx(Button, { size: 'xs', variant: 'ghost', onClick: () => setActionError(null), children: 'Zamknij' })
            ]
          })
        : null,
      body,
      notice
        ? jsxs('div', {
            style: { padding: '0.375rem 0.5rem', fontSize: '0.6875rem', color: 'var(--ui-text-tertiary)' },
            children: [
              notice,
              jsx(Button, { size: 'sm', variant: 'ghost', onClick: () => setNotice(null), children: 'OK' })
            ]
          })
        : null,
      logsFor ? jsx(LogsDialog, { ctx, name: logsFor, onClose: () => setLogsFor(null) }) : null,
      statusFor ? jsx(HealthDialog, { ctx, name: statusFor, onClose: () => setStatusFor(null) }) : null,
      pending ? jsx(ConfirmDialog, {
        name: pending.name,
        op: pending.op,
        onCancel: () => setPending(null),
        onConfirm: confirmPending
      }) : null,
      composeLogsFor ? jsx(ComposeLogsDialog, {
        ctx, path: composeLogsFor, onClose: () => setComposeLogsFor(null)
      }) : null,
      composePending ? jsx(ConfirmDialog, {
        name: composePending.path.split('/').slice(-2)[0],
        op: composePending.op === 'up' ? 'compose-up' : 'compose-down',
        onCancel: () => setComposePending(null),
        onConfirm: () => {
          const p = composePending
          setComposePending(null)
          if (p) runCompose(p.path, p.op)
        }
      }) : null
    ]
  })
}

export default {
  id: ID,
  name: 'Docker',
  register(ctx) {
    // Pełnoekranowa strona: wpis w routach + wiersz w lewym pasku (pod wbudowanymi,
    // jak DirtyForge i Tailscale). `tier: 'advanced'` — spójnie z Artifacts.
    ctx.register({
      id: 'page',
      area: ROUTES_AREA,
      data: { path: ROUTE },
      render: () => jsx(DockerPage, { ctx, variant: 'page' })
    })
    ctx.register({
      id: 'nav',
      area: SIDEBAR_NAV_AREA,
      data: { path: ROUTE, label: 'Docker', codicon: 'package', tier: 'advanced' }
    })
    // Prawy panel USUNIĘTY: po dodaniu strony był drugą zakładką „docker" w prawym
    // pasku i mylił. Zostaje jedna droga — strona z lewego paska.
  }
}
