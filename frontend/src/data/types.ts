/** 工作台的记录、分页结果与操作回执。 */

export type EntryRow = {
  id: number
  status: string
  pending: boolean
  abnormal: boolean
  [field: string]: string | number | boolean
}

export type ModuleMeta = {
  key: string
  name: string
  entity: string
  desc: string
  fields: string[]
  statuses: string[]
  actions: string[]
  actionTargets: Record<string, string>
  hold?: { action: string; source: string; match_field: string; source_status: string; message: string } | null
  metrics: string[]
}

export type PageResult = {
  items: EntryRow[]
  total: number
  page: number
  size: number
}

export type ActionResult = {
  ok: boolean
  message: string
  entry?: EntryRow | null
  application_id?: string | null
  retryable?: boolean
}

export type RiskReceipt = {
  receipt_no: string
  risk_code: string
  legacy_id: number | null
  target_id: number | null
  source_status: string | null
  source_risk_level: string | null
  phase: string
  migrated_at?: string | null
  recovered_at?: string | null
}

export type RiskLink = {
  risk_code: string
  found: boolean
  entry: EntryRow | null
  receipt: RiskReceipt | null
  resolvable: boolean
  recovery_available: boolean
}

export type ReportRiskLinks = {
  report_id: number
  报告编号?: string
  summary_original: string
  codes: string[]
  links: RiskLink[]
  all_resolvable: boolean
}

export type OverviewResult = {
  cards: { label: string; value: number }[]
  modules: { name: string; created: number; pending: number; abnormal: number }[]
}
