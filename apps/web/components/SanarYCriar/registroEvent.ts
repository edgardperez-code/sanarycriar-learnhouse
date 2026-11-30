// Sanar y Criar: the dataLayer event of a finished sign-up, for Google Tag
// Manager. Sent once the API answered 200 (the account exists; the email is
// verified later). No name, email or test result ever goes here: `event_id`
// only lets Meta join this event with the server one.
import { parseRegaloParams, regaloPathFrom } from './regalo'

export const REGISTRO_EVENT = 'registro_completado'

/** Version of the sign-up consent wording (sc_learning.regalo.consent): change it with the text. */
export const REGISTRO_CONSENT_VERSION = '2026-11-30'

/** The consent box is only asked on sign-ups for the free guide (never from the test). */
export function asksConsent(regaloPath: string | null | undefined): boolean {
  const path = regaloPathFrom(regaloPath)
  if (!path) return false
  const params = parseRegaloParams(path.slice(path.indexOf('?')))
  return !params.resultado && params.origen !== 'test'
}

export function registroEvent(regaloPath: string | null | undefined, userUuid: unknown) {
  const path = regaloPathFrom(regaloPath)
  const params = path ? parseRegaloParams(path.slice(path.indexOf('?'))) : null
  if (params?.resultado) return null
  return {
    event: REGISTRO_EVENT,
    origen: params ? params.origen : 'directo',
    metodo: 'correo',
    event_id: typeof userUuid === 'string' ? userUuid : '',
  }
}

/** Nothing happens while the container is not loaded on this page. Never throws. */
export function pushRegistro(regaloPath: string | null | undefined, userUuid: unknown): void {
  try {
    const w = window as any
    const event = w.__scGtm ? registroEvent(regaloPath, userUuid) : null
    if (event) w.dataLayer.push(event)
  } catch {
    /* measuring never breaks a sign-up */
  }
}
