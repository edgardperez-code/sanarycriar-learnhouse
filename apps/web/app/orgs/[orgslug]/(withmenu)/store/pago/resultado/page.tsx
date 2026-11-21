// Sanar y Criar: where Skylink Pay sends the buyer back (the panel's fixed
// return URL, https://cursos.sanarycriarve.com/store/pago/resultado, plus
// ?token_ws=<token>). The token only says which order to look at: the API
// asks Skylink before answering, and the order page takes it from there.
import { Metadata } from 'next'
import { redirect } from 'next/navigation'
import { getOrganizationContextInfo } from '@services/organizations/orgs'
import { getServerSession } from '@/lib/auth/server'
import { getOrgSeoConfig, buildPageTitle } from '@/lib/seo/utils'
import StoreUnavailable from '@components/Payments/StoreUnavailable'
import SkylinkReturnPage from '@components/Store/Cart/SkylinkReturnPage'
import { isPlausibleSkylinkToken } from '@/lib/sc-cart'

type PageParams = Promise<{ orgslug: string }>
type SearchParams = Promise<{ token_ws?: string | string[] }>

export async function generateMetadata({ params }: { params: PageParams }): Promise<Metadata> {
  const { orgslug } = await params
  const org = await getOrganizationContextInfo(orgslug, { revalidate: 120, tags: ['organizations'] })
  const seoConfig = getOrgSeoConfig(org)
  return {
    title: buildPageTitle('Tu pago', org?.name || 'Sanar y Criar', seoConfig),
    robots: { index: false, follow: false },
    referrer: 'no-referrer',
  }
}

export default async function SkylinkResultPage({
  params,
  searchParams,
}: {
  params: PageParams
  searchParams: SearchParams
}) {
  const { orgslug } = await params
  const raw = (await searchParams).token_ws
  const token = typeof raw === 'string' && isPlausibleSkylinkToken(raw) ? raw : null
  const session = await getServerSession()

  // Browser-relative redirect (the proxy adds /orgs/{slug}); the token comes
  // back with her after the login.
  if (!session) {
    redirect(
      token
        ? `/login?redirect=${encodeURIComponent(`/store/pago/resultado?token_ws=${token}`)}`
        : '/login?redirect=/account/purchases'
    )
  }

  const org = await getOrganizationContextInfo(orgslug, { revalidate: 120, tags: ['organizations'] })
  const paymentsEnabled = org?.config?.config?.resolved_features?.payments?.enabled ?? org?.config?.config?.features?.payments?.enabled !== false
  if (!paymentsEnabled) {
    return <StoreUnavailable />
  }

  return <SkylinkReturnPage orgslug={orgslug} orgId={org.id} skylinkToken={token} />
}
