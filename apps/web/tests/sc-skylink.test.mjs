// Sanar y Criar: Pago Móvil through Skylink Pay in the store pages: the cart
// keeps the Skylink method first with its test flag, the order pays at
// Skylink's page, and every new text exists in both languages.

import { describe, expect, test } from 'bun:test'
import fs from 'node:fs'
import path from 'node:path'

const { quoteMethods, isPlausibleSkylinkToken } = await import('../lib/sc-cart.ts')
const { cartMethods, purchasePay } = await import('../components/Store/Cart/payMethods.ts')
const { MANUAL_METHODS } = await import('../components/Payments/commerce.ts')

describe('Skylink in the cart', () => {
  test('first in the list, with the test flag only when it is a test', () => {
    const quote = {
      methods: [
        { method: 'skylink', currency: 'VES', amount: 7500, rate: 300, rate_date: '2026-11-21', rate_source: 'skylink', error: null, test: true },
        { method: 'pago_movil', currency: 'VES', amount: 7400, rate: 296, rate_date: '2026-11-21', rate_source: 'bcv', error: null },
      ],
    }
    const methods = cartMethods(quote)
    expect(methods.map((m) => m.method)).toEqual(['skylink', 'pago_movil'])
    expect(methods[0].test).toBe(true)
    expect('test' in methods[1]).toBe(false)
    expect(MANUAL_METHODS[0]).toBe('skylink')
    expect(quoteMethods(quote, ['pago_movil']).map((m) => m.method)).toEqual(['pago_movil'])
  })

  test('an order paid with Skylink is paid in bolívares', () => {
    const pay = purchasePay({ method: 'skylink', pay_currency: 'VES', pay_amount: 7500, amount: 25, amount_ves: 7500 })
    expect(pay).toEqual({ method: 'skylink', currency: 'VES', amount: 7500 })
  })

  test('the token_ws check matches the API', () => {
    expect(isPlausibleSkylinkToken('0f3a9c1e2b7d4a8f9e6c5b4a3d2e1f00aa11bb22cc33dd44')).toBe(true)
    expect(isPlausibleSkylinkToken('short')).toBe(false)
    expect(isPlausibleSkylinkToken('has space here')).toBe(false)
    expect(isPlausibleSkylinkToken('a/b/../c?d=1')).toBe(false)
    expect(isPlausibleSkylinkToken(null)).toBe(false)
  })
})

describe('Skylink texts', () => {
  const read = (file) => JSON.parse(fs.readFileSync(path.resolve(import.meta.dirname, '..', file), 'utf8'))
  const keys = [
    'method.skylink_description', 'method.list_skylink', 'method.test_notice',
    'confirm.hint_skylink', 'confirm.button_skylink', 'confirm.redirecting_skylink',
    'purchase.skylink_title', 'purchase.skylink_pay', 'purchase.skylink_waiting', 'purchase.skylink_link_gone',
    'purchase.skylink_amount', 'purchase.skylink_paid_with', 'purchase.skylink_reference', 'purchase.skylink_test',
    'result.title', 'result.description', 'result.not_found_title', 'result.not_found_description',
    'result.error_title', 'result.retry', 'result.login_title', 'result.login', 'result.my_purchases',
  ]
  for (const lng of ['es', 'en']) {
    test(`cart.${lng}.json has every Skylink key`, () => {
      const tree = read(`locales-sc/cart.${lng}.json`).sc_cart
      for (const key of keys) {
        const value = key.split('.').reduce((node, part) => node?.[part], tree)
        expect(typeof value === 'string' && value.length > 0).toBe(true)
      }
      expect(read(`locales-sc/commerce.${lng}.json`).sc_commerce.methods.skylink).toBeTruthy()
    })
  }
})
