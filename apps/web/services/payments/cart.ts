'use server';
// Sanar y Criar: cart and manual-payment order calls (contract §B.2, §D.2;
// methods: contrato-pagos-manuales.md §A.4, §A.5).
// Every call returns getResponseMetadata ({success, data, status}) and never
// throws on an HTTP error, so callers can read the backend `detail`
// ({code, message, ...}) of a 4xx.
import { getAPIUrl } from '@services/config/config';
import { RequestBodyWithAuthHeader, getResponseMetadata, secureFetch } from '@services/utils/ts/requests';

const paymentsBase = (orgId: number) => `${getAPIUrl()}payments/${encodeURIComponent(String(orgId))}`;

/**
 * Prices, status of each product, the total in US$ and what it costs with
 * each manual method that is on (`methods`). Public (uses the session when
 * there is one).
 */
export async function getCartQuote(orgId: number, offerUuids: string[], access_token?: string | null) {
  const result = await secureFetch(
    `${paymentsBase(orgId)}/cart/quote`,
    RequestBodyWithAuthHeader('POST', { offer_uuids: offerUuids }, null, access_token || '')
  );
  return getResponseMetadata(result);
}

/**
 * Creates the order (HTTP 201 with the Purchase), paid with one of the manual
 * methods: "pago_movil" | "transferencia" | "zelle" | "binance", or with
 * "skylink" (the Purchase then carries skylink.payment_url, where she pays).
 */
export async function checkoutCart(orgId: number, offerUuids: string[], method: string, access_token: string) {
  const result = await secureFetch(
    `${paymentsBase(orgId)}/cart/checkout`,
    RequestBodyWithAuthHeader(
      'POST',
      { offer_uuids: offerUuids, provider: method === 'skylink' ? 'skylink' : 'manual', method },
      null,
      access_token
    )
  );
  return getResponseMetadata(result);
}

/** The buyer's orders, most recent first: {items: Purchase[]}. */
export async function getMyPurchases(orgId: number, access_token: string) {
  const result = await secureFetch(
    `${paymentsBase(orgId)}/purchases/mine`,
    RequestBodyWithAuthHeader('GET', null, null, access_token)
  );
  return getResponseMetadata(result);
}

/** One order of the buyer (404 when it is not theirs). */
export async function getPurchase(orgId: number, purchaseUuid: string, access_token: string) {
  const result = await secureFetch(
    `${paymentsBase(orgId)}/purchases/${encodeURIComponent(purchaseUuid)}`,
    RequestBodyWithAuthHeader('GET', null, null, access_token)
  );
  return getResponseMetadata(result);
}

/** Back from Skylink Pay with ?token_ws: {purchase_uuid} of that payment (hers only; 404 otherwise). */
export async function getSkylinkReturn(orgId: number, skylinkToken: string, access_token: string) {
  const result = await secureFetch(
    `${paymentsBase(orgId)}/purchases/skylink/${encodeURIComponent(skylinkToken)}`,
    RequestBodyWithAuthHeader('GET', null, null, access_token)
  );
  return getResponseMetadata(result);
}

/** The buyer cancels an unpaid order. */
export async function cancelPurchase(orgId: number, purchaseUuid: string, access_token: string) {
  const result = await secureFetch(
    `${paymentsBase(orgId)}/purchases/${encodeURIComponent(purchaseUuid)}/cancel`,
    RequestBodyWithAuthHeader('POST', null, null, access_token)
  );
  return getResponseMetadata(result);
}
