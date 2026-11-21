'use client'
// Sanar y Criar: back from Skylink Pay with ?token_ws. Exchanges the token for
// her order (the API consults Skylink first) and opens the order page, which
// keeps asking while Skylink has not confirmed. Retries a failed network call
// three times before showing an error.
import React, { useCallback, useEffect, useRef, useState } from 'react'
import Link from 'next/link'
import { useRouter } from 'next/navigation'
import { AlertCircle, ArrowRight, Loader2, LogIn, RefreshCw } from 'lucide-react'
import GeneralWrapperStyled from '@components/Objects/StyledElements/Wrappers/GeneralWrapper'
import { useLHSession } from '@components/Contexts/LHSessionContext'
import { getUriWithOrg } from '@services/config/config'
import { getSkylinkReturn } from '@services/payments/cart'
import { withRedirect } from '@components/Payments/commerce'
import { useCartT } from './useCartT'

const PRIMARY_BTN =
  'inline-flex items-center justify-center gap-2 rounded-full font-semibold transition-colors bg-[#190933] hover:bg-[#41375B] text-white focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-[#7D75E2] focus-visible:ring-offset-2'
const SECONDARY_BTN =
  'inline-flex items-center justify-center gap-2 rounded-full font-semibold transition-colors bg-white hover:bg-[#EEEDFF] text-[#190933] border border-[#BBBBFF] focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-[#7D75E2] focus-visible:ring-offset-2'
const ATTEMPTS = 3

type State = 'loading' | 'not_found' | 'error' | 'login'

function Message({ icon, title, description, children }: {
  icon: React.ReactNode
  title: string
  description?: string
  children?: React.ReactNode
}) {
  return (
    <div className="flex flex-col items-center justify-center py-20 text-center" role="status">
      <div className="w-14 h-14 rounded-2xl bg-[#EEEDFF] flex items-center justify-center mb-4">{icon}</div>
      <h1 className="font-bold text-[#190933] text-xl">{title}</h1>
      {description && <p className="text-sm text-[#584F72] mt-1 max-w-sm">{description}</p>}
      {children}
    </div>
  )
}

export default function SkylinkReturnPage({
  orgslug,
  orgId,
  skylinkToken,
}: {
  orgslug: string
  orgId: number
  skylinkToken: string | null
}) {
  const { ct } = useCartT()
  const router = useRouter()
  const session = useLHSession() as any
  const accessToken: string | null = session?.data?.tokens?.access_token ?? null
  const [state, setState] = useState<State>(skylinkToken ? 'loading' : 'not_found')
  const running = useRef(false)

  const resolve = useCallback(async () => {
    if (!skylinkToken || !accessToken || running.current) return
    running.current = true
    for (let attempt = 1; attempt <= ATTEMPTS; attempt++) {
      try {
        const res = await getSkylinkReturn(orgId, skylinkToken, accessToken)
        const uuid = res.success ? res.data?.purchase_uuid : null
        if (typeof uuid === 'string' && /^[0-9a-fA-F-]{8,64}$/.test(uuid)) {
          // replace: going back must not return here (nor to Skylink's page).
          router.replace(getUriWithOrg(orgslug, `/store/purchases/${uuid}`))
          return
        }
        if (res.status === 404) {
          setState('not_found')
          running.current = false
          return
        }
        if (res.status === 401) {
          setState('login')
          running.current = false
          return
        }
      } catch {
        /* network: try again */
      }
      if (attempt < ATTEMPTS) await new Promise((r) => setTimeout(r, 1500 * attempt))
    }
    setState('error')
    running.current = false
  }, [skylinkToken, accessToken, orgId, orgslug, router])

  useEffect(() => {
    resolve()
  }, [resolve])

  const purchasesHref = getUriWithOrg(orgslug, '/account/purchases')

  if (!accessToken && session?.status !== 'loading' && skylinkToken && state !== 'not_found') {
    const back = `/store/pago/resultado?token_ws=${skylinkToken}`
    return (
      <GeneralWrapperStyled>
        <Message icon={<LogIn size={24} className="text-[#6559CA]" aria-hidden="true" />} title={ct('result.login_title')}>
          <Link href={getUriWithOrg(orgslug, withRedirect('/login', back))} className={`${PRIMARY_BTN} mt-5 px-6 min-h-[44px] text-sm`}>
            <LogIn size={15} aria-hidden="true" /> {ct('result.login')}
          </Link>
        </Message>
      </GeneralWrapperStyled>
    )
  }

  if (state === 'not_found' || state === 'login') {
    return (
      <GeneralWrapperStyled>
        <Message
          icon={<AlertCircle size={26} className="text-[#6559CA]" aria-hidden="true" />}
          title={state === 'login' ? ct('result.login_title') : ct('result.not_found_title')}
          description={state === 'login' ? undefined : ct('result.not_found_description')}
        >
          <Link href={purchasesHref} className={`${PRIMARY_BTN} mt-5 px-5 min-h-[44px] text-sm`}>
            {ct('result.my_purchases')} <ArrowRight size={14} aria-hidden="true" />
          </Link>
        </Message>
      </GeneralWrapperStyled>
    )
  }

  if (state === 'error') {
    return (
      <GeneralWrapperStyled>
        <Message icon={<AlertCircle size={26} className="text-red-500" aria-hidden="true" />} title={ct('result.error_title')}>
          <div className="mt-5 flex flex-wrap justify-center gap-2">
            <button
              type="button"
              onClick={() => {
                setState('loading')
                resolve()
              }}
              className={`${SECONDARY_BTN} px-5 min-h-[44px] text-sm`}>
              <RefreshCw size={14} aria-hidden="true" /> {ct('result.retry')}
            </button>
            <Link href={purchasesHref} className={`${PRIMARY_BTN} px-5 min-h-[44px] text-sm`}>
              {ct('result.my_purchases')} <ArrowRight size={14} aria-hidden="true" />
            </Link>
          </div>
        </Message>
      </GeneralWrapperStyled>
    )
  }

  return (
    <GeneralWrapperStyled>
      <Message
        icon={<Loader2 size={26} className="animate-spin text-[#6559CA]" aria-hidden="true" />}
        title={ct('result.title')}
        description={ct('result.description')}
      />
    </GeneralWrapperStyled>
  )
}
