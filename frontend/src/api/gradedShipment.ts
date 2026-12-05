/** 分级装运专用接口封装：合同确认页、批次事实、放行号、降级复核与凭号签收。 */
import { fetchJson, request } from './client'

export type GsRow = Record<string, any>

export interface LedgerRow {
  等级: string
  合同上限kg: number
  累计已签kg: number
  指令在途kg: number
  余额kg: number
  可继续放行kg: number
}

export interface GsActionResult {
  ok: boolean
  message: string
  duplicate?: boolean
  idempotent?: boolean
  settled?: boolean
  reconciliation?: string
  release?: GsRow
  review?: GsRow
  receipt?: GsRow
  task?: GsRow
  difference?: GsRow
  confirmation?: ContractConfirmation
  [key: string]: any
}

export interface ContractConfirmation {
  ok: boolean
  contract_no: string
  contract: GsRow
  ledger: LedgerRow[]
  todos: GsRow[]
  releases: GsRow[]
  receipts: GsRow[]
  reviews: GsRow[]
  differences: GsRow[]
  reallocations: GsRow[]
  original_signoffs: GsRow[]
  pending_differences: GsRow[]
  can_load_kg: Record<string, number>
  next_steps: GsRow[]
}

export interface BatchFacts {
  ok: boolean
  batch: GsRow
  planned_shipments: GsRow[]
  shipped_shipments: GsRow[]
  receipts: GsRow[]
  reviews: GsRow[]
}

export interface GsSnapshot {
  ok: boolean
  contracts: { contract: GsRow; ledger: LedgerRow[]; todos: GsRow[] }[]
  batches: GsRow[]
  releases: GsRow[]
  reviews: GsRow[]
  receipts: GsRow[]
  differences: GsRow[]
  reallocations: GsRow[]
  todos: GsRow[]
}

async function postAction(path: string, body: Record<string, unknown> = {}): Promise<GsActionResult> {
  const response = await request(path, { method: 'POST', body: JSON.stringify(body) })
  return (await response.json()) as GsActionResult
}

export const gradedApi = {
  overview(): Promise<GsSnapshot> {
    return fetchJson<GsSnapshot>('/api/graded_shipment/overview')
  },
  confirmation(contractNo: string): Promise<ContractConfirmation> {
    return fetchJson<ContractConfirmation>(
      `/api/graded_shipment/contracts/${encodeURIComponent(contractNo)}/confirmation`,
    )
  },
  batchFacts(batchNo: string): Promise<BatchFacts> {
    return fetchJson<BatchFacts>(
      `/api/graded_shipment/batches/${encodeURIComponent(batchNo)}/facts`,
    )
  },
  qualityReports(): Promise<{ items: GsRow[]; total: number }> {
    return fetchJson<{ items: GsRow[]; total: number }>('/api/quality?size=200')
  },
  registerContract(body: Record<string, unknown>): Promise<GsActionResult> {
    return postAction('/api/graded_shipment/contracts', body)
  },
  registerBatch(body: Record<string, unknown>): Promise<GsActionResult> {
    return postAction('/api/graded_shipment/batches', body)
  },
  createRelease(body: Record<string, unknown>): Promise<GsActionResult> {
    return postAction('/api/graded_shipment/releases', body)
  },
  createReview(body: Record<string, unknown>): Promise<GsActionResult> {
    return postAction('/api/graded_shipment/reviews', body)
  },
  acceptReview(reviewNo: string): Promise<GsActionResult> {
    return postAction(`/api/graded_shipment/reviews/${encodeURIComponent(reviewNo)}/accept`, {})
  },
  returnReview(reviewNo: string): Promise<GsActionResult> {
    return postAction(`/api/graded_shipment/reviews/${encodeURIComponent(reviewNo)}/return`, {})
  },
  signReceipt(body: Record<string, unknown>): Promise<GsActionResult> {
    return postAction('/api/graded_shipment/receipts', body)
  },
  completeReallocation(taskNo: string): Promise<GsActionResult> {
    return postAction(
      `/api/graded_shipment/reallocations/${encodeURIComponent(taskNo)}/complete`,
      {},
    )
  },
  resetDemo(): Promise<GsActionResult> {
    return postAction('/api/graded_shipment/reset', {})
  },
}
