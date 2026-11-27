/** Minimum SDK: komponenty jako znaczniki, żeby render nie wybuchał w testach. */
const tag = name => function Stub() { return null }
export const Badge = tag('Badge')
export const Button = tag('Button')
export const Dialog = tag('Dialog')
export const DialogContent = tag('DialogContent')
export const DialogDescription = tag('DialogDescription')
export const DialogHeader = tag('DialogHeader')
export const DialogTitle = tag('DialogTitle')
export const EmptyState = tag('EmptyState')
export const ErrorState = tag('ErrorState')
export const ScrollArea = tag('ScrollArea')
export const Separator = tag('Separator')
export const Skeleton = tag('Skeleton')
export const StatusDot = tag('StatusDot')
export const cn = (...a) => a.filter(Boolean).join(' ')
export const haptic = () => {}
export const Tip = tag('Tip')
export const useValue = atom => (atom && atom.get ? atom.get() : undefined)
export const usePluginI18n = () => (k, ...a) => k
export const host = { notify() {}, navigate() {}, request: async () => ({}) }
// Obszary rejestracji — te same nazwy co w prawdziwym SDK (src/app/routes.ts).
export const ROUTES_AREA = 'routes'
export const SIDEBAR_NAV_AREA = 'sidebar.nav'
export const PALETTE_AREA = 'palette'
export const STATUSBAR_AREAS = { left: 'statusBar.left', right: 'statusBar.right' }
