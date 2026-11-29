import { fetchJson, request } from './client'
import { moduleMeta } from '@/data/modules'
import type { ActionResult, EntryRow, OverviewResult, PageResult } from '@/data/types'

export { moduleMeta }

export async function listEntries(
  key: string,
  filters: Record<string, string> = {},
): Promise<PageResult> {
  const query = new URLSearchParams(filters).toString()
  const response = await request(`/api/${key}?${query}`)
  if (!response.ok) throw new Error('业务数据读取失败')
  return await response.json()
}

export async function createEntry(
  key: string,
  values: Record<string, string>,
): Promise<ActionResult> {
  const response = await request(`/api/${key}`, {
    method: 'POST',
    body: JSON.stringify({ values }),
  })
  return await response.json()
}

export async function runAction(
  key: string,
  id: number,
  action: string,
): Promise<ActionResult> {
  const response = await request(`/api/${key}/${id}/actions`, {
    method: 'POST',
    body: JSON.stringify({ action }),
  })
  return await response.json()
}

export async function downloadEntries(
  key: string,
  filters: Record<string, string> = {},
): Promise<void> {
  const query = new URLSearchParams(filters).toString()
  const response = await request(`/api/${key}/export?${query}`)
  if (!response.ok) throw new Error('业务数据导出失败')
  const url = URL.createObjectURL(await response.blob())
  const anchor = document.createElement('a')
  anchor.href = url
  anchor.download = `${key}.csv`
  document.body.appendChild(anchor)
  anchor.click()
  document.body.removeChild(anchor)
  URL.revokeObjectURL(url)
}

export async function loadOverview(): Promise<OverviewResult> {
  const response = await request('/api/overview')
  if (!response.ok) throw new Error('运营概览读取失败')
  return await response.json()
}

// ---- 离线补测与点位核销 ----

export async function postJson<T>(path: string, body: unknown): Promise<T> {
  const response = await request(path, {
    method: 'POST',
    body: JSON.stringify(body),
  })
  if (!response.ok) throw new Error(`接口返回 ${response.status}，办理未完成`)
  return (await response.json()) as T
}

export async function fetchSupplement<T>(path: string): Promise<T> {
  return fetchJson<T>(`/api/supplement${path}`)
}

export const supplementService = {
  importTable: (payload: Record<string, unknown>) => postJson('/api/supplement/import', payload),
  correctRow: (rowId: number, values: Record<string, unknown>) =>
    postJson(`/api/supplement/rows/${rowId}/correct`, { values }),
  batches: () => fetchSupplement('/batches'),
  pendingLogs: () => fetchSupplement('/pending-logs'),
  vouchers: () => fetchSupplement('/vouchers'),
  readings: (point: string, sampledAt?: string) => {
    const query = new URLSearchParams({ point })
    if (sampledAt) query.set('sampled_at', sampledAt)
    return fetchSupplement(`/readings?${query.toString()}`)
  },
  lateReading: (payload: Record<string, unknown>) => postJson('/api/supplement/late-reading', payload),
  closeLog: (logId: number, voucherNo: string) =>
    postJson(`/api/supplement/inspect-logs/${logId}/close`, { voucher_no: voucherNo }),
  logReview: (logId: number) => fetchSupplement(`/inspect-logs/${logId}/review`),
  reviews: () => fetchSupplement('/reviews'),
  closeReview: (caseId: number, adoptedReadingId: number, remark: string) =>
    postJson(`/api/supplement/reviews/${caseId}/close`, {
      adopted_reading_id: adoptedReadingId,
      remark,
    }),
  issueHazard: (hazardId: number, team: string) =>
    postJson(`/api/supplement/hazards/${hazardId}/issue`, { team }),
}
