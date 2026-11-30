// Sanar y Criar: Tag Manager loads only on public pages and never with the
// test result or a token in the URL (or the previous one); the sign-up event
// carries no personal data.
import { describe, expect, test } from 'bun:test'
import fs from 'node:fs'
import path from 'node:path'

const { registroEvent } = await import('../components/SanarYCriar/registroEvent.ts')
const source = fs.readFileSync(path.resolve(import.meta.dirname, '../public/sc-gtm.js'), 'utf8')

function run(url, { id = 'GTM-TEST1', referrer = '' } = {}) {
  const { pathname, search, hash } = new URL(url, 'https://x.test')
  const scripts = []
  const calls = []
  const listeners = {}
  const window = {
    location: {
      pathname, search, hash,
      assign: (u) => calls.push(['assign', u]),
      replace: (u) => calls.push(['replace', u]),
      reload: () => calls.push(['reload']),
    },
    history: { pushState: (_s, _t, u) => calls.push(['push', u]), replaceState: (_s, _t, u) => calls.push(['replaceState', u]) },
    addEventListener: (type, fn) => { listeners[type] = fn },
    __RUNTIME_CONFIG__: { NEXT_PUBLIC_SC_GTM_ID: id },
  }
  const document = { referrer, createElement: () => ({}), head: { appendChild: (s) => scripts.push(s.src) } }
  new Function('window', 'document', source)(window, document)
  return { scripts, calls, window, listeners }
}
const load = (url, options) => run(url, options).scripts
const SRC = ['https://www.googletagmanager.com/gtm.js?id=GTM-TEST1']
const signup = (p) => `/signup?redirect=${encodeURIComponent(p)}`

describe('container', () => {
  test('loads on the public pages', () => {
    for (const u of [
      '/', '/signup', signup('/regalo?origen=guia-gratis&guia=abc&oferta=def'), '/regalo?origen=guia-gratis',
      '/store/offers/ab-1', '/course/ab1', '/signup?utm_campaign=50%25+dto', '/signup?x=%E0%A4%A', '/signup?fbclid=IwAR1',
    ]) expect(load(u)).toEqual(SRC)
  })
  test('never elsewhere, nor with the test result or a token', () => {
    for (const u of [
      '/dash', '/login', '/reset', '/verify-email', '/account/purchases', '/store/purchases/ab', '/store/pago/resultado',
      '/regalo?resultado=cita', signup('/regalo?resultado=cita&origen=test'),
      '/signup?redirect=' + encodeURIComponent(encodeURIComponent('/regalo?resultado=cita')),
      '/signup?a=50%25&redirect=' + encodeURIComponent(encodeURIComponent('/regalo?resultado=cita')),
      '/signup?redirect=%2Fregalo%3F%72esultado%3Dcita',
      '/store?token_ws=abc', '/signup?inviteCode=x', '/signup?email=a@b.co', '/regalo#resultado=cita',
    ]) expect(load(u)).toEqual([])
  })
  test('nor when the previous page carried them', () => {
    expect(load('/store/offers/ab', { referrer: 'https://x.test/regalo?resultado=limites' })).toEqual([])
    expect(load('/regalo?origen=guia-gratis', { referrer: 'https://x.test/verify-email?token=1&user=2' })).toEqual([])
    expect(load('/regalo?origen=guia-gratis', { referrer: 'https://x.test/' })).toEqual(SRC)
  })
  test('off without a valid id', () => {
    expect(load('/', { id: '' })).toEqual([])
    expect(load('/', { id: '"><script>' })).toEqual([])
  })
  test('once, also when the sign-up page asks again', () => {
    const r = run('/signup')
    r.window.__scGtmLoad()
    expect(r.scripts).toEqual(SRC)
    const late = run('/login')
    late.window.location.pathname = '/signup'
    late.window.__scGtmLoad()
    expect(late.scripts).toEqual(SRC)
  })
  test('moving inside the app to a sensitive address is a full page load', () => {
    const r = run('/signup')
    r.window.history.pushState({}, '', '/regalo?resultado=cita')
    r.window.history.replaceState({}, '', '/regalo?resultado=cita')
    r.window.history.pushState({}, '', '/regalo?origen=guia-gratis')
    expect(r.calls).toEqual([['assign', '/regalo?resultado=cita'], ['replace', '/regalo?resultado=cita'], ['push', '/regalo?origen=guia-gratis']])
    r.window.location.search = '?resultado=cita'
    let stopped = false
    r.listeners.popstate({ stopImmediatePropagation: () => { stopped = true } })
    expect(stopped).toBe(true)
    expect(r.calls.at(-1)).toEqual(['reload'])
  })
})

describe('event', () => {
  test('free guide and direct sign-ups', () => {
    expect(registroEvent('/regalo?origen=guia-gratis', 'user_1')).toEqual({
      event: 'registro_completado', origen: 'guia-gratis', metodo: 'correo', event_id: 'user_1',
    })
    expect(registroEvent(null, 'user_1').origen).toBe('directo')
  })
  test('a sign-up with a test result is not sent', () => {
    expect(registroEvent('/regalo?resultado=cita&origen=test', 'user_1')).toBeNull()
  })
})
