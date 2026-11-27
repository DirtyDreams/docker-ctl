/** Stuby modułów, których Node nie rozwiąże: SDK i React z aplikacji. */
import { registerHooks } from 'node:module'
import { pathToFileURL } from 'node:url'
import { readFileSync } from 'node:fs'
import { dirname, join } from 'node:path'

const here = dirname(new URL(import.meta.url).pathname)

const SDK = join(here, 'sdk-stub.mjs')
const JSX = join(here, 'jsx-stub.mjs')
const REACT = join(here, 'react-stub.mjs')

registerHooks({
  resolve(specifier, context, next) {
    if (specifier === '@hermes/plugin-sdk') return { url: pathToFileURL(SDK).href, shortCircuit: true }
    if (specifier === 'react/jsx-runtime') return { url: pathToFileURL(JSX).href, shortCircuit: true }
    if (specifier === 'react') return { url: pathToFileURL(REACT).href, shortCircuit: true }
    return next(specifier, context)
  }
})
