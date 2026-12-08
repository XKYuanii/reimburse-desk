import { getDesktopRuntimeInfo, isDesktop, localWorkspace, saveExportFile } from './desktop/bridge'

export interface Notice { message:string; kind:'success'|'error'|'info' }
export type Notify = (message:string, kind?:Notice['kind'])=>void

export const roleNames = {
  payment: '支付记录', invoice: '发票', detail: '订单详情', itinerary: '行程单', other: '其他材料',
} as const
export type Role = keyof typeof roleNames
export const categoryNames = { general: '一般报销', transport: '交通费' }
export type Category = keyof typeof categoryNames
export interface ModelConnection {
  base_url: string
  api_protocol: 'chat_completions' | 'responses'
  proxy_url: string
  allow_virtual_ip: boolean
}
export interface TextModelSettings extends ModelConnection {
  enabled: boolean
  bundle_assist_enabled: boolean
  model: string
  timeout_seconds: number
  monthly_max_calls: number
  max_input_chars: number
  has_api_key: boolean
  usage: { month: string; calls: number; cache_hits: number; successes: number; failures: number; estimated_tokens: number }
}
export type Mode = 'overlay' | 'appendix' | 'standalone'
export const parseNames = {
  parsed: '已解析', unrecognized: '待人工核对', failed: '识别失败', encrypted: '文件已加密', invalid: '格式异常', limited: '超出解析范围',
}
export type GroupMode = 'none' | 'new' | 'recent' | 'expense' | 'auto'
export const groupModeNames: Record<GroupMode, string> = {
  auto: '逐件自动草稿', new: '新建一笔', recent: '追加到最近一笔', expense: '指定事项', none: '仅入材料库',
}
export type JobStatus = 'queued' | 'running' | 'done' | 'failed'
export const jobStatusNames: Record<JobStatus, string> = {
  queued: '排队识别中', running: '识别中', done: '已完成识别', failed: '识别失败',
}
export interface SyncState {
  revision: number
  listen_lan: boolean | null
  active_jobs: {sha256: string; status: 'queued' | 'running'; title_only: boolean}[]
}
export interface DeviceRecord {
  device_id: string
  name: string
  created_at: string
  last_seen_at: string | null
  revoked_at: string | null
}
export interface DeviceListResponse {
  devices: DeviceRecord[]
  lan_ips: string[]
  mdns_host: string | null
  mdns_active: boolean
  mdns_ip: string | null
}
export interface CaptureReceipt {
  capture_id: string
  sha256: string
  size_bytes: number
  original_name: string
  format: string
  received_at: string
  group_mode: GroupMode
  expense_id: string | null
  job_status: JobStatus
  job_error: string | null
  deduplicated: boolean
  file_reused: boolean
}

export interface Orientation {
  rotation: 0 | 90 | 180 | 270
  rotation_version: number
  rotation_source: 'manual' | 'auto'
  locked: boolean
  supports_rotation: boolean
  rotation_reason: string | null
  needs_upright_copy: boolean
  has_upright_copy: boolean
  copy_hash: string | null
}
export const canPreview = (file: SourceFile) => /^(pdf|png|jpe?g|gif|webp|bmp|tiff?)$/i.test(file.format)
export const isImageMaterial = (file: SourceFile) => /^(png|jpe?g|gif|webp|bmp|tiff?|heic|heif)$/i.test(file.format)
export type RecognitionChannel = 'local' | 'vision' | 'text'
export interface RecognitionDiffItem {
  field: string
  label: string
  before: string
  after: string
}
export interface ManualRecognitionProposal {
  id: string
  source_sha: string
  channel: RecognitionChannel
  role: Role
  amount_cents: number | null
  paid_amount_cents: number | null
  invalidate_paid: boolean
  event_date: string | null
  invoice: { invoice_no: string; amount_cents: number; issue_date: string | null } | null
  item_title: string | null
  merchant: string | null
  remarks?: string | null
  order_no: string | null
  payment_no: string | null
  diffs: RecognitionDiffItem[]
}
export interface ManualRecognitionFeedback {
  channel: RecognitionChannel
  outcome?: 'pending' | 'unchanged' | 'empty'
  summary: string
  updated_at: string
  proposal?: ManualRecognitionProposal | null
  error?: boolean
}
export interface SourceFile extends Pick<Orientation, 'rotation' | 'rotation_version' | 'rotation_source'> {
  sha256: string
  original_name: string
  format: string
  role: Role
  merchant: string | null
  item_title: string | null
  order_no: string | null
  payment_no: string | null
  paid_amount_cents: number | null
  list_amount_cents: number | null
  discount_amount_cents: number | null
  manually_verified: boolean
  role_review_required: boolean
  role_version?: number
  import_epoch?: number | null
  vision_candidate?: {role: Role; amount_cents: number|null; event_date: string|null; invoice?: {invoice_no: string; amount_cents: number; issue_date: string | null} | null; conflicts: string[]} | null
  last_recognition?: ManualRecognitionFeedback | null
  role_source?: 'filename' | 'llm' | null
  ocr_error: string | null
  llm_error?: string | null
  llm_error_code?: string | null
  text_llm_notice?: string | null
  text_llm_notice_code?: string | null
  status: keyof typeof parseNames
  amount_cents: number | null
  event_date: string | null
  invoice: { invoice_no: string; amount_cents: number; issue_date: string | null } | null
}
export interface ExpenseFields {
  title: string
  category: Category
  claim_amount_cents: number
  expense_date: string | null
  reason: string
}
export interface Copy { sha256: string; mode: Mode }
export interface Attachment {
  transaction_id: string | null
  expense_id: string
  sha256: string
  allocation_cents: number | null
  derived: Copy | null
}
export interface Transaction {
  payment_warning?: string
  auto_bound_hashes?: string[]
  id: string
  expense_id: string
  source_hashes: string[]
  title: string
  merchant: string | null
  date: string | null
  roles: Role[]
  paid_cents: number | null
  original_paid_cents: number | null
  invoice_cents: number | null
}
export interface BundleSuggestion {
  id: string; kind: 'bind' | 'combine' | 'trip' | 'multi_order' | 'multi_invoice'
  source?: 'llm'
  left: Transaction; right: Transaction; members: Transaction[]
  left_transactions: Transaction[]; right_transactions: Transaction[]
  evidence: string[]; missing: string[]; paid_cents?: number | null; invoice_cents?: number | null; delta_cents?: number
  payment_count?: number
  rows?: {date: string; amount_cents: number; transaction_id: string}[]
}
export interface BundleAssistState { available: boolean; suggestions: BundleSuggestion[] }
export type PayoutScope = 'submitted' | 'unreimbursed' | 'selected'
export interface PayoutItem {
  id:string; title:string; expense_date:string|null; progress:Progress; amount_cents:number|null
  state_version:number; amount_version:number
}
export interface PayoutPreview {
  scope:PayoutScope; fallback:boolean; total_cents:number; skipped_count:number; premise:string
  candidates:PayoutItem[]; skipped:(PayoutItem & {reason:string})[]
  result:{
    kind:'empty'|'exact'|'approximate'|'above_maximum'|'below_minimum'|'incomplete'
    plans:{matched_ids:string[];amount_cents:number;difference_cents:number}[]
    has_more:boolean;truncated:boolean; certain_paid:string[];certain_unpaid:string[];uncertain:string[]
    zero_ids:string[];minimum_cents:number;maximum_cents:number
  }
}
export const progressNames = {unsubmitted: '未提交', submitted: '已提交', reimbursed: '已报销'} as const
export type Progress = keyof typeof progressNames
export interface Expense extends ExpenseFields {
  progress: Progress
  legacy_sealed: boolean
  submitted_amount_cents: number | null
  submitted_at: string | null
  reimbursed_at: string | null
  state_version: number
  amount_version: number
  review_amount_cents: number | null
  invoice_total_cents: number | null
  transactions: Transaction[]
  excel_project?: string
  sealed: boolean
  title_locked: boolean
  category_locked: boolean
  reason_locked: boolean
  id: string
  amount_source: 'manual' | 'payment' | 'estimated' | 'pending'
  auto_created: boolean
  amount_locked: boolean
  confirmed_amount_cents: number | null
  manual_amount_cents: number | null
  payment_state: 'missing' | 'review' | 'confirmed'
  payment_warning: string
  status: { materials_complete: boolean; payment_confirmed: boolean; light: 'red' | 'green'; missing: (Role | 'reason' | 'invoice_amount' | 'invoice_coverage' | 'itinerary_copy' | 'multiple_itineraries')[]; conflicts: string[] }
  attachments: Attachment[]
}

export function expenseProgress(item: Expense) {
  return item.legacy_sealed || (item.progress === 'unsubmitted' && item.sealed) ? 'legacy' : item.progress
}
export function isReadyForSubmission(item: Expense) {
  return expenseProgress(item) === 'unsubmitted' && item.status.light === 'green'
}
export function confirmedClaim(item: Expense) {
  return item.progress === 'unsubmitted' ? item.confirmed_amount_cents : item.submitted_amount_cents
}
export function claimSummary(items: Expense[]) {
  const known = items.map(confirmedClaim).filter(cents => cents != null)
  const unknown = items.length - known.length
  const cents = items.length && !known.length ? null : known.reduce((sum, amount) => sum + amount, 0)
  return { cents, known: known.length, unknown, pending: unknown ? ' · 金额待核对 ' + unknown + ' 笔' : '' }
}

export function displayClaim(item: Expense) {
  return item.progress === 'unsubmitted' && item.amount_source !== 'pending' ? item.claim_amount_cents : confirmedClaim(item)
}
export function expenseSnapshot(i:Expense) {
  return {id:i.id, expected_progress:i.progress, expected_state_version:i.state_version, expected_amount_version:i.amount_version}
}
export function progressRequest(target: Progress, items: Expense[]) {
  return updateProgressSnapshot(target, items.map(expenseSnapshot))
}
export function updateProgressSnapshot(target: Progress, items: ReturnType<typeof expenseSnapshot>[]) {
  return mutate('/expenses/progress','POST',{target_progress:target, items})
}
export function amountLabel(item: Expense) {
  if (item.progress === 'submitted' || item.progress === 'reimbursed') return item.submitted_amount_cents === null ? '提交时金额待核对' : ''
  if (item.confirmed_amount_cents === null) return item.payment_state === 'missing' ? '待支付确认 · 缺支付记录' : '待核对实付'
  if (item.amount_locked) return '已人工核对锁定'
  return { estimated: '暂估（待支付确认）', pending: '待确认实付', manual: '', payment: '支付记录实付' }[item.amount_source]
}

const currency = new Intl.NumberFormat('zh-CN', { minimumFractionDigits: 2, maximumFractionDigits: 2 })
export const yuan = (cents: number) => currency.format(cents / 100)
export const money = (cents: number | null) => cents === null ? '—' : '¥' + yuan(cents)
export function inputCents(amount: string) {
  const normalized = amount.trim().normalize('NFKC')
  if (!/^\d{1,10}(\.\d{1,2})?$/.test(normalized)) return null
  const [whole, fraction = ''] = normalized.split('.')
  return Number(whole) * 100 + Number(fraction.padEnd(2, '0'))
}
// Only present user-facing diagnostics. Provider errors and validation payloads may include private input.
export function friendlyMessage(value: unknown, fallback: string) {
  if (typeof value !== 'string') return fallback
  const message = value.trim().replace(/^Value error,\s*/, '')
    .replaceAll('（X-Device-Token）', '').replaceAll('设备配对凭据', '设备凭据')
    .replaceAll('X-Device-Token', '设备凭据').replace(/(?:设备\s*)?Token/gi, '设备凭据')
    .replaceAll('支付凭证', '支付记录').replaceAll('消费明细', '订单详情')
    .replaceAll('SQLite', '数据库').replaceAll('SHA-256', '文件指纹').replaceAll('schema_version', '数据版本')
    .replace(/(?:Windows\s*)?OCR/g, '文字识别').replaceAll('API Key', '密钥')
  if (!/\p{Script=Han}/u.test(message) || /[\r\n]|traceback|exception|error:|[a-z]+_[a-z]+|[a-z]:\\|\b[a-z]{2,} [a-z]{2,}\b/i.test(message)) return fallback
  return message
}

export const errorText = (e: unknown) => friendlyMessage(e instanceof Error ? e.message : e, '操作未完成，请重试')

const requestFailures: Record<number, string> = {
  400: '请核对填写内容后重试', 401: '设备凭据无效或已失效，请重新配对', 403: '当前设备没有此操作权限',
  404: '记录不存在，请刷新后重试', 409: '记录已变更，请刷新后重新核对', 413: '文件过大，请选择较小的文件',
  415: '文件格式不支持，请重新选择', 422: '填写内容有误，请检查必填项和格式', 429: '操作过于频繁，请稍后重试',
}
export const expensePath = (id: string) => '/expenses/' + encodeURIComponent(id)
export const attachmentPath = (id: string, digest: string) => expensePath(id) + '/attachments/' + digest
export function reasonIssue(item: Expense) {
  if (item.category !== 'transport') return ''
  if (item.status.missing.includes('reason')) return '缺出行事由'
  return item.status.missing.includes('itinerary_copy') ? '事由文件待生成' : ''
}
export function issues(item: Expense, includeReason = true) {
  const result: string[] = item.payment_warning ? [friendlyMessage(item.payment_warning, '请核对支付记录与实付金额')] : []
  if (item.status.missing.includes('multiple_itineraries')) result.push('含多份行程单，请按行程单拆分事项')
  const missing = item.status.missing.filter(key => key !== 'reason' && key !== 'itinerary_copy' && key !== 'multiple_itineraries')
  if (includeReason && reasonIssue(item)) result.unshift(reasonIssue(item))
  if (missing.length) {
    result.push('缺少' + missing.map(key => key === 'invoice_amount' ? '发票未解析出金额' : key === 'invoice_coverage' ? '足额发票' : roleNames[key]).join('、'))
  }
  if (item.status.conflicts.length) result.push('票面金额冲突 · ' + item.status.conflicts.join('、'))
  return result.join(' ｜ ')
}

const TOKEN_KEY = 'reimburse_device_token'
export const deviceToken = () => typeof localStorage === 'undefined' ? '' : (localStorage.getItem(TOKEN_KEY) ?? '')
export function storeToken(value: string) {
  if (value) localStorage.setItem(TOKEN_KEY, value)
  else localStorage.removeItem(TOKEN_KEY)
}

export function localDateTime(value: string) {
  return new Date(value).toLocaleString('zh-CN')
}

export function workspaceCredential(page = readRoute().page) {
  return localWorkspace() && page !== 'capture' ? '' : deviceToken()
}

export function workspaceScope(page = readRoute().page) {
  return localWorkspace() && page !== 'capture' ? 'local' : 'device'
}

// Requests in ordinary views share a generation until the workspace reconnects.
let generation = 0
const sessionInvalidationListeners = new Set<() => void>()
export interface SessionIdentity {
  readonly gen: number
  readonly scope: 'local' | 'device'
  readonly cred: string
}
export const sessionGeneration = () => generation
export function captureSessionIdentity(): SessionIdentity {
  if (typeof window === 'undefined' || typeof location === 'undefined') {
    return { gen: generation, scope: 'local', cred: '' }
  }
  return { gen: generation, scope: workspaceScope(), cred: workspaceCredential() }
}
export function isSessionIdentityCurrent(id: SessionIdentity): boolean {
  if (typeof window === 'undefined' || typeof location === 'undefined') {
    return id.gen === generation && !workspaceExpired
  }
  return id.gen === generation && !workspaceExpired && workspaceScope() === id.scope && workspaceCredential() === id.cred
}
export function onSessionInvalidated(listener: () => void) {
  sessionInvalidationListeners.add(listener)
  return () => { sessionInvalidationListeners.delete(listener) }
}
export function invalidateWorkspaceSession() {
  generation++
  for (const fn of sessionInvalidationListeners) fn()
}
export interface RequestSession {
  readonly gen: number
  readonly scope: 'local' | 'device'
  readonly cred: string
  readonly explicitHeader: boolean
}
export function captureRequestSession(path: string, explicitToken: string | null): RequestSession {
  if (typeof window === 'undefined' || typeof location === 'undefined') {
    return { gen: generation, scope: 'local', cred: explicitToken ?? '', explicitHeader: explicitToken !== null }
  }
  const forceDevice = path === '/session' || path === '/capture'
  return {
    gen: generation,
    scope: forceDevice ? 'device' : workspaceScope(),
    cred: explicitToken ?? (forceDevice ? deviceToken() : workspaceCredential()),
    explicitHeader: explicitToken !== null,
  }
}
export function isRequestSessionCurrent(rs: RequestSession, path: string): boolean {
  if (workspaceExpired) return false
  if (path === '/devices/exchange') return true
  if (rs.gen !== generation) return false
  if (typeof window === 'undefined' || typeof location === 'undefined' || rs.explicitHeader) return true
  const forceDevice = path === '/session' || path === '/capture'
  const curScope = forceDevice ? 'device' : workspaceScope()
  const curCred = forceDevice ? deviceToken() : workspaceCredential()
  return curScope === rs.scope && curCred === rs.cred
}
function assertRequestSession(rs: RequestSession, path: string) {
  if (workspaceExpired) throw new ApiError(409, staleWorkspaceMessage)
  if (!isRequestSessionCurrent(rs, path)) throw new DOMException('工作区会话已切换', 'AbortError')
}

export function phoneDestination() {
  return localWorkspace() ? {page:'inbox', name:'手机收件'} : {page:'capture', name:'手机快传'}
}

export function readRoute() {
  const [page, query] = location.hash.slice(1).split('?')
  const params = new URLSearchParams(query)
  const code = (page === 'capture' && params.get('code')) || new URLSearchParams(location.search).get('code')
  return { page: page === 'settings/phone' ? 'settings' : page === 'inbox' && !localWorkspace() ? 'capture' : page || (code || location.pathname.replace(/\/$/, '') === '/capture' ? 'capture' : 'board'), code, settingsTab: page === 'settings/phone' ? 'network' : params.get('tab'), modelFocus: params.get('virtual_ip'), materialDigest: params.get('file'), productNameDigest: params.get('product_name') }
}

export function clearPairingCode() {
  const url = new URL(location.href)
  const [page, query] = url.hash.slice(1).split('?')
  const params = new URLSearchParams(query)
  params.delete('code')
  url.searchParams.delete('code')
  url.hash = (page || 'capture') + (params.size ? '?' + params : '')
  history.replaceState(null, '', url)
}

export class ApiError extends Error {
  constructor(readonly status: number, message: string, readonly code?: string) { super(message) }
}

export const staleWorkspaceMessage = '工作区或后台服务已变更，当前窗口已停止读写。请从托盘完全退出后重新打开报销台，或刷新窗口重新连接。'
let workspaceExpired = false
export const isWorkspaceExpired = () => workspaceExpired

export function currentSessionGuard() {
  const id = captureSessionIdentity()
  return () => isSessionIdentityCurrent(id)
}

const responseSessions = new WeakMap<Response, { rs: RequestSession; path: string }>()

function bindResponseSession(res: Response, rs: RequestSession, path: string): Response {
  if (responseSessions.has(res)) return res
  responseSessions.set(res, { rs, path })
  for (const method of ['json', 'blob', 'text', 'arrayBuffer'] as const) {
    const fn = res[method]
    if (typeof fn === 'function') {
      const boundFn = fn.bind(res)
      Object.defineProperty(res, method, {
        configurable: true,
        value: async () => {
          assertRequestSession(rs, path)
          const val = await boundFn()
          assertRequestSession(rs, path)
          return val
        },
      })
    }
  }
  return res
}

export async function readResponseJson<T>(res: Response): Promise<T> {
  const bound = responseSessions.get(res)
  if (bound) assertRequestSession(bound.rs, bound.path)
  const data = await res.json() as T
  if (bound) assertRequestSession(bound.rs, bound.path)
  return data
}

export async function readResponseBlob(res: Response): Promise<Blob> {
  const bound = responseSessions.get(res)
  if (bound) assertRequestSession(bound.rs, bound.path)
  const blob = await res.blob()
  if (bound) assertRequestSession(bound.rs, bound.path)
  return blob
}

export async function request(path: string, init?: RequestInit, options?: { allowNotModified?: boolean }) {
  let response: Response
  const explicitToken = new Headers(init?.headers).get('X-Device-Token')
  const rs = captureRequestSession(path, explicitToken)
  const token = rs.cred
  const desktop = isDesktop()
  if (init?.signal?.aborted) throw new DOMException('Request aborted', 'AbortError')
  if (workspaceExpired) throw new ApiError(409, staleWorkspaceMessage)
  try {
    const headers = new Headers(init?.headers)
    if (token && !path.startsWith('/devices') && !headers.has('X-Device-Token')) headers.set('X-Device-Token', token)
    let base = ''
    if (desktop) {
      const info = await getDesktopRuntimeInfo()
      if (!info.instance_token || !info.workspace_id) throw new Error('缺少工作区标识')
      headers.set('X-Reimburse-Instance', info.instance_token)
      headers.set('X-Reimburse-Workspace', info.workspace_id)
      base = info.backend_url
    }
    if (init?.signal?.aborted) throw new DOMException('Request aborted', 'AbortError')
    assertRequestSession(rs, path)
    response = await fetch(base + '/api' + path, { ...init, headers, redirect: 'error', cache: 'no-store' })
  } catch (e) {
    if (init?.signal?.aborted || e instanceof ApiError || (e instanceof DOMException && e.name === 'AbortError')) throw e
    throw new Error('无法连接本地服务，请检查连接后重试')
  }
  assertRequestSession(rs, path)
  if (options?.allowNotModified && response.status === 304) return bindResponseSession(response, rs, path)
  if (!response.ok) {
    if (response.status === 401 && !init?.signal?.aborted && !path.startsWith('/devices') && path !== '/session' && isRequestSessionCurrent(rs, path) && workspaceCredential() === token) {
      window.dispatchEvent(new CustomEvent('workspace-unauthorized', {detail:token}))
    }
    const data = await response.json().catch(() => ({}))
    assertRequestSession(rs, path)
    if (desktop && response.status === 409 && data?.code === 'workspace_instance_changed') {
      if (!workspaceExpired) {
        workspaceExpired = true
        invalidateWorkspaceSession()
        window.dispatchEvent(new Event('workspace-expired'))
      }
      throw new ApiError(409, staleWorkspaceMessage)
    }
    const fallback = requestFailures[response.status] ?? '本地服务暂时无法完成请求，请稍后重试'
    const details = Array.isArray(data?.detail) ? data.detail.map((entry: { msg?: unknown } | null) => entry?.msg) : [data?.detail]
    const messages = details.map((detail: unknown) => friendlyMessage(detail, fallback))
    throw new ApiError(response.status, [...new Set(messages)].join('；') || fallback, typeof data?.code === 'string' ? data.code : undefined)
  }
  // Title requests wake the scheduler once the submitting view has recorded the acknowledgement.
  if (init?.method === 'POST' && !path.endsWith('/reprocess?title_only=true') &&
      (path.startsWith('/files') || path === '/clipboard/paste' || path === '/capture')) {
    window.dispatchEvent(new Event('workspace-sync'))
  }
  return bindResponseSession(response, rs, path)
}
export function requestConditional(path: string, etag: string | null, signal?: AbortSignal) {
  return request(
    path,
    { signal, headers: etag ? { 'If-None-Match': etag } : undefined },
    { allowNotModified: Boolean(etag) },
  )
}
export async function get<T>(path: string, signal?: AbortSignal): Promise<T> {
  const res = await request(path, { signal })
  return readResponseJson<T>(res)
}
export async function getWithRevision<T>(path: string, signal?: AbortSignal): Promise<{ data: T; revision: number | null }> {
  const res = await request(path, { signal })
  const rawRev = res.headers.get('X-Workspace-Revision')
  const revision = rawRev !== null && /^\d+$/.test(rawRev) ? Number(rawRev) : null
  const data = await readResponseJson<T>(res)
  return { data, revision }
}
export async function findCapture(id: string, signal?: AbortSignal) {
  try { return await get<CaptureReceipt>('/captures/' + encodeURIComponent(id), signal) }
  catch (e) {
    if (e instanceof ApiError && e.status === 404) return null
    throw e
  }
}
export function mutate(path: string, method: 'PUT' | 'PATCH' | 'POST' | 'DELETE', body?: object, signal?: AbortSignal) {
  return request(path, {
    method,
    signal,
    headers: body ? { 'Content-Type': 'application/json' } : undefined,
    body: body ? JSON.stringify(body) : undefined,
  })
}

export function deleteFile(digest: string, options?: { opId?: string; expectedImportEpoch?: number | null; signal?: AbortSignal }) {
  const qs = new URLSearchParams()
  if (options?.opId) qs.set('op_id', options.opId)
  if (options?.expectedImportEpoch != null) qs.set('expected_import_epoch', String(options.expectedImportEpoch))
  const suffix = qs.toString() ? '?' + qs.toString() : ''
  return mutate('/files/' + encodeURIComponent(digest) + suffix, 'DELETE', undefined, options?.signal)
}

export async function redeemCode(code: string): Promise<string> {
  const res = await mutate('/devices/exchange', 'POST', { code })
  const result = await readResponseJson<{ token: string }>(res)
  return result.token
}

export async function authorizeLink(code: string, exchange = redeemCode) {
  const token = deviceToken()
  if (token) {
    try {
      await request('/session')
      return token
    } catch (e) {
      if (!(e instanceof ApiError && e.status === 401)) throw e
    }
  }
  return exchange(code)
}
export async function exportSelected(items: Expense[]) {
  if (!items.length) throw new Error('请先选择报销事项')
  const snapshot = items.map(expenseSnapshot)
  const pending = items.filter(i=>i.progress==='unsubmitted' && !i.sealed).map(i=>({
    version:expenseSnapshot(i), title:i.title, pendingAmount:i.confirmed_amount_cents===null,
  }))
  const current = currentSessionGuard()
  const response = await mutate('/export','POST',snapshot)
  if (!current()) return null
  const saved = await saveExportFile(response, '报销材料.zip', current)
  if (!current() || !saved) return null
  return {...saved, pending, message: saved.path ? '报销包已保存' : '已发起下载'}
}
export async function downloadZip(response: Response, filename: string, current = currentSessionGuard()) {
  if (!current()) return false
  const saved = await saveExportFile(response, filename, current)
  return current() && !!saved
}
export async function uploadCapture(form: FormData): Promise<CaptureReceipt> {
  const response = await request('/capture', {
    method: 'POST',
    body: form,
  })
  if (response.status !== 200 && response.status !== 201) throw new Error('尚未收到入库回执')
  return readResponseJson<CaptureReceipt>(response)
}
