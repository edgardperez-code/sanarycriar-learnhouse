'use client'
// Sanar y Criar: «Pago Móvil automático (Skylink)» in Pagos › Configuración.
// The merchant code and the API key live in the server (Railway), never in
// the panel: this card only shows whether the server is ready (variable
// names, no values), the switch, and the two URLs to paste in Skylink Pay's
// panel. Turning it on with the server not ready answers
// SKYLINK_NOT_CONFIGURED / SKYLINK_BLOCKED, shown under the header.
import React, { useState } from 'react'
import { useQuery } from '@tanstack/react-query'
import toast from 'react-hot-toast'
import { Copy, Smartphone } from 'lucide-react'
import { getSkylinkSettings, updateSkylinkSettings } from '@services/payments/orders'
import { describePaymentError } from '@components/Payments/commerce'
import { useScT } from '@components/Payments/useScT'
import { OrdersRequestError, unwrap, useOrdersAuth } from '../Orders/useOrdersApi'
import { useOrdersT } from '../Orders/useOrdersT'
import {
  CardFormError,
  CardHeader,
  CardLoadError,
  CardSkeleton,
  CardStatusChip,
  CardSwitch,
  useRefreshManual,
} from './ManualCardParts'

export interface SkylinkSettings {
  enabled: boolean
  /** The server side is complete and open: the switch can be turned on. */
  ready: boolean
  environment: 'apagado' | 'simulador' | 'prueba' | 'produccion' | string
  /** Names of the server variables still missing. */
  missing: string[]
  test_amount_ves: number | null
  admins_only: boolean
  /** What buyers see right now. */
  offered: boolean
  return_url: string
  notify_url: string
}

export const skylinkSettingsKey = (orgId: number) => ['payments', orgId, 'orders', 'skylink'] as const

function UrlRow({ label, value, copyLabel, copiedLabel }: { label: string; value: string; copyLabel: string; copiedLabel: string }) {
  const copy = async () => {
    try {
      await navigator.clipboard.writeText(value)
      toast.success(copiedLabel)
    } catch {
      /* the text stays selectable */
    }
  }
  return (
    <div className="min-w-0">
      <dt className="text-gray-400">{label}</dt>
      <dd className="mt-0.5 flex items-center gap-2 min-w-0">
        <code className="min-w-0 flex-1 rounded-md bg-white border border-[#EAE8F2] px-2 py-1.5 text-[11px] text-gray-700 [overflow-wrap:anywhere]">
          {value}
        </code>
        <button
          type="button"
          onClick={copy}
          aria-label={`${copyLabel}: ${label}`}
          className="inline-flex h-9 w-9 shrink-0 items-center justify-center rounded-full border border-[#EAE8F2] bg-white text-[#6559CA] hover:bg-[#EEEDFF] focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-[#7D75E2]"
        >
          <Copy size={14} aria-hidden />
        </button>
      </dd>
    </div>
  )
}

export default function SkylinkCard() {
  const { ot } = useOrdersT()
  const { sc } = useScT()
  const { orgId, accessToken, ready } = useOrdersAuth()
  const refreshManual = useRefreshManual()
  const [busy, setBusy] = useState(false)
  const [error, setError] = useState<string | null>(null)

  const query = useQuery<SkylinkSettings, OrdersRequestError>({
    queryKey: skylinkSettingsKey(orgId),
    queryFn: async () => unwrap<SkylinkSettings>(await getSkylinkSettings(orgId, accessToken as string)),
    enabled: ready,
    staleTime: 60_000,
  })

  const title = ot('skylink.title')
  const icon = <Smartphone size={20} aria-hidden />
  if (query.isLoading || !ready) return <CardSkeleton />
  if (query.isError || !query.data) return <CardLoadError icon={icon} title={title} message={ot('manual_card.load_error')} />
  const state = query.data

  const toggle = async (enabled: boolean) => {
    if (busy) return
    setBusy(true)
    setError(null)
    const res = await updateSkylinkSettings(orgId, enabled, accessToken as string)
    setBusy(false)
    if (res.success) {
      query.refetch()
      refreshManual(orgId)
      toast.success(enabled ? ot('skylink.toggled_on') : ot('skylink.toggled_off'))
      return
    }
    setError(describePaymentError(res.data, sc, 'errors.generic'))
  }

  const notes = (
    <>
      {!state.ready && state.missing.length > 0 && (
        <p className="text-xs text-amber-700 mt-1">{ot('skylink.server_missing', { fields: state.missing.join(', ') })}</p>
      )}
      {!state.ready && state.missing.length === 0 && state.environment === 'prueba' && (
        <p className="text-xs text-amber-700 mt-1">{ot('skylink.test_closed')}</p>
      )}
      {state.ready && state.environment === 'prueba' && (
        <p className="text-xs text-amber-700 mt-1">
          {ot('skylink.test_mode', { amount: String(state.test_amount_ves ?? '') })}
        </p>
      )}
      {state.ready && state.environment === 'simulador' && (
        <p className="text-xs text-amber-700 mt-1">{ot('skylink.simulator')}</p>
      )}
    </>
  )

  return (
    <div className="border border-[#EAE8F2] rounded-xl overflow-hidden">
      <CardHeader
        icon={icon}
        title={title}
        chip={<CardStatusChip active={state.ready} enabled={state.enabled} ot={ot} />}
        tagline={ot('skylink.tagline')}
        notes={notes}
        actions={
          <CardSwitch
            id="skylink-switch"
            label={ot('skylink.toggle_label')}
            checked={state.enabled}
            busy={busy}
            disabled={busy || (!state.enabled && !state.ready)}
            onChange={toggle}
          />
        }
      />
      <CardFormError message={error} />
      <div className="px-5 py-3 border-t border-[#EAE8F2] bg-[#FFFCF9] text-xs space-y-2">
        <p className="text-gray-600">{ot('skylink.urls_intro')}</p>
        <dl className="grid grid-cols-1 gap-2">
          <UrlRow label={ot('skylink.return_url')} value={state.return_url} copyLabel={ot('skylink.copy')} copiedLabel={ot('skylink.copied')} />
          <UrlRow label={ot('skylink.notify_url')} value={state.notify_url} copyLabel={ot('skylink.copy')} copiedLabel={ot('skylink.copied')} />
        </dl>
        <p className="text-gray-500">{ot('skylink.keys_note')}</p>
      </div>
    </div>
  )
}
