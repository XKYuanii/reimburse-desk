import type { Notice, Notify } from './api'
import { RoleSelect } from './components/RoleSelect'
import { isVirtualMaterialError, VirtualEndpointNotice } from './VirtualEndpointNotice'
import { BundleSuggestions, suggestionMembers } from './components/BundleSuggestions'
import type { BundleSuggestion } from './api'
import { ApiError, canPreview, currentSessionGuard, isImageMaterial, progressNames, deleteFile, findCapture, type CaptureReceipt, errorText, friendlyMessage, inputCents, money, mutate, parseNames, request, roleNames, type Expense, type RecognitionChannel, type Role, type SourceFile } from './api'
import { useEffect, useId, useLayoutEffect, useMemo, useRef, useState, useSyncExternalStore, type FormEvent, type ReactNode, type RefObject } from 'react'
import { useFormProblem, CompareOriginals, Icon, ListCheck, Modal, OriginalPreview, WorkspaceEmpty } from './ui'
import { isDesktop, pickImportFiles, readSelectedFile } from './desktop/bridge'
import { archiveSummary, droppedFiles, folderFiles, folderLimit, materialAccept, rarHint, uploadMaterial } from './materialFiles'

type Refresh = () => Promise<void>
interface Receipt { rowId: number; id?: string; jobStatus?: CaptureReceipt['job_status']; jobError?: string; name: string; record?: SourceFile; digest?: string; duplicate?: boolean; error?: string; note?: string }

export async function executeBatchDelete(opts: {
  pending: SourceFile[]
  alive: () => boolean
  signal?: AbortSignal
  deleteOps: Map<string, string>
  runDelete: typeof deleteFile
}) {
  const { pending, alive, signal, deleteOps, runDelete } = opts
  const deleted = new Set<string>()
  const errors: string[] = []
  for (const file of pending) {
    if (!alive() || signal?.aborted) return null
    const hasEpoch = file.import_epoch != null
    const key = `${file.sha256}:${file.import_epoch ?? 0}`
    let opId = hasEpoch ? deleteOps.get(key) : undefined
    if (hasEpoch && !opId) {
      opId = typeof crypto !== 'undefined' && typeof crypto.randomUUID === 'function'
        ? crypto.randomUUID()
        : `del-${Date.now()}-${Math.random().toString(36).slice(2, 10)}`
      deleteOps.set(key, opId)
    }
    const delOpts = hasEpoch || signal
      ? {
          ...(hasEpoch ? { opId, expectedImportEpoch: file.import_epoch } : {}),
          ...(signal ? { signal } : {}),
        }
      : undefined
    try {
      await runDelete(file.sha256, delOpts)
      if (hasEpoch) deleteOps.delete(key)
      if (!alive() || signal?.aborted) return null
      deleted.add(file.sha256)
    } catch (e) {
      if (!alive() || signal?.aborted || (e instanceof DOMException && e.name === 'AbortError')) return null
      errors.push(file.original_name + ' · ' + errorText(e))
    }
  }
  return alive() && !signal?.aborted ? { deleted, errors } : null
}

export async function uploadClipboardFiles(files: File[], upload: (files: File[], auto: boolean) => Promise<Notice>):Promise<Notice> {
  if (files.length > 20) return {message:'一次最多粘贴 20 份材料，请分批粘贴',kind:'error'}
  if (files.reduce((bytes, file) => bytes + file.size, 0) > 64 * 1024 * 1024) return {message:'粘贴材料总大小超过 64 MiB，请分批粘贴',kind:'error'}
  return upload(files, true)
}

function jobFields(receipt: CaptureReceipt) {
  return { jobStatus: receipt.job_status, jobError: receipt.job_status === 'failed' ? friendlyMessage(receipt.job_error, '请重试或上传更清晰的原件') : undefined }
}
export function useImport(refresh: Refresh, reader: RefObject<((signal: AbortSignal) => Promise<void>) | null>, managed: boolean) {
  const [receipts, setReceipts] = useState<Receipt[]>([])
  const [progress, setProgress] = useState('')
  const importing = useRef(false)
  const nextRowId = useRef(1)
  const [batchId, setBatchId] = useState(0)
  const [collapsed, setCollapsed] = useState(false)
  const [suggestionId, setSuggestionId] = useState<string | null>(null)

  function beginBatch() {
    setBatchId(n => n + 1)
    setCollapsed(false)
    setSuggestionId(null)
  }

  const jobs = useRef(new Set<string>())
  useLayoutEffect(() => {
    async function checkReceipts(signal: AbortSignal) {
      for (const id of Array.from(jobs.current)) {
        const receipt = await findCapture(id, signal)
        if (signal.aborted) return
        if (!receipt || receipt.job_status === 'done' || receipt.job_status === 'failed') {
          jobs.current.delete(id)
          setReceipts(rows => receipt ? rows.map(row => row.id === id ? {...row,...jobFields(receipt)} : row)
            : rows.filter(row => row.id !== id))
        }
      }
    }
    reader.current = checkReceipts
    return () => { reader.current = null }
  }, [reader])
  // The phone sender has no access to the management sync endpoint.
  useEffect(() => {
    if (managed) return
    const abort = new AbortController()
    let checking = false
    const timer = window.setInterval(async () => {
      if (checking || !jobs.current.size || document.hidden) return
      checking = true
      try {
        const count = jobs.current.size
        await reader.current?.(abort.signal)
        if (!abort.signal.aborted && jobs.current.size !== count) await refresh()
      } catch { /* Retry on the next visible tick. */ }
      finally { checking = false }
    }, 1500)
    return () => { abort.abort(); clearInterval(timer) }
  }, [managed, reader, refresh])

  function track(receipt: CaptureReceipt) {
    if (receipt.job_status === 'queued' || receipt.job_status === 'running') jobs.current.add(receipt.capture_id)
    return { rowId: nextRowId.current++, id: receipt.capture_id, ...jobFields(receipt),
      name: receipt.original_name, digest: receipt.sha256, duplicate: receipt.file_reused }
  }
  async function nativePaste():Promise<Notice> {
    const response = await request('/clipboard/paste', { method: 'POST' })
    const result: { receipts: CaptureReceipt[]; message: string; errors: string[] } = await response.json()
    const errors = result.errors.map(error => friendlyMessage(error, '读取剪贴板材料失败，请重新选择文件'))
    beginBatch()
    setReceipts([...result.receipts.map(track), ...errors.map(error => ({rowId: nextRowId.current++, name: '剪贴板', error}))])
    if (result.receipts.length) await refresh()
    return {kind:errors.length ? 'error' : result.receipts.length ? 'success' : 'info',message:[friendlyMessage(result.message, ''), result.receipts.length && '已粘贴导入 ' + result.receipts.length + ' 份材料，后台识别归集中',
      ...new Set(errors)].filter(Boolean).join('；')}
  }

  async function upload(files: (File | string)[], auto = false):Promise<Notice> {
    if (!files.length) return {message:'没有可导入的材料',kind:'error'}
    if (importing.current) return {message:'正在导入材料，请稍后重试',kind:'error'}
    let imported = 0, reused = 0, skipped = 0, failed = 0
    let stopped = ''
    let error = ''
    importing.current = true
    beginBatch()
    setReceipts([])
    try {
      for (const [i, selected] of files.entries()) {
        setProgress('正在导入 ' + (i + 1) + ' / ' + files.length)
        const name = typeof selected === 'string' ? selected.split(/[\\/]/).pop() || '' : selected.name
        const rows: Receipt[] = []
        try {
          if (/\.rar$/i.test(name)) throw new Error(rarHint)
          const file = typeof selected === 'string' ? await readSelectedFile(selected) : selected
          if (!file) throw new Error('请重新选择本地文件')
          const report = await uploadMaterial(file, auto)
          for (const entry of report.receipts) {
            rows.push('capture_id' in entry.receipt ? {...track(entry.receipt), name: entry.name}
              : {rowId: nextRowId.current++, name: entry.name, record: entry.receipt, duplicate: entry.reused})
          }
          imported += report.imported; reused += report.reused; skipped += report.skipped; failed += report.failed
          if (report.stopped) stopped = report.stopped
          if (/\.zip$/i.test(name)) rows.unshift({rowId: nextRowId.current++, name, note: archiveSummary(report)})
        } catch (e) {
          error = errorText(e); failed++
          rows.push({rowId: nextRowId.current++, name, error})
        }
        setReceipts(previous => [...previous, ...rows])
      }
      await refresh()
      return {kind:failed || stopped ? 'error' : imported || reused ? 'success' : 'info',message:['已导入 ' + imported + ' 份材料', reused && '复用 ' + reused + ' 份', skipped && '跳过 ' + skipped + ' 份',
        failed && failed + ' 份失败', error, stopped].filter(Boolean).join('；')}
    } finally {
      importing.current = false
      setProgress('')
    }
  }
  async function retry(digest: string, textOnly=false) {
    await request('/files/' + digest + (textOnly ? '/reprocess?text_only=true' : '/reprocess'), {method: 'POST'})
    const ids = receipts.flatMap(row => row.digest === digest && row.id ? [row.id] : [])
    for (const id of ids) jobs.current.add(id)
    setReceipts(previous => previous.map(row => row.id && ids.includes(row.id) ? {...row, jobStatus: 'queued', jobError: undefined} : row))
    if (ids.length) window.dispatchEvent(new Event('workspace-sync'))
  }
  function forget(digests: Set<string>) {
    setReceipts(previous => previous.filter(row => !digests.has(row.digest || row.record?.sha256 || '')))
  }
  function dismiss(ids: number[]) {
    setReceipts(previous => dismissReceipts(previous, ids))
  }
  return { batchId, receipts, progress, upload, nativePaste, retry, forget, dismiss, collapsed, setCollapsed, suggestionId, setSuggestionId }
}

export function InvoiceReview({ file, refresh }: { file: SourceFile; refresh: Refresh }) {
  const [open, setOpen] = useState(false)
  if (file.role !== 'invoice' && file.role !== 'other') return null
  return <><button className="text-button" onClick={() => setOpen(true)}>核定发票</button>
    {open && <InvoiceForm file={file} refresh={refresh} close={() => setOpen(false)} />}</>
}

function InvoiceForm({ file, refresh, close }: { file: SourceFile; refresh: Refresh; close: () => void }) {
  const [number, setNumber] = useState(file.invoice?.invoice_no ?? '')
  const [amount, setAmount] = useState(file.invoice ? (file.invoice.amount_cents / 100).toFixed(2) : '')
  const [date, setDate] = useState(file.invoice?.issue_date ?? file.event_date ?? '')
  const [busy, setBusy] = useState(false)
  const [error, setError] = useState('')
  const {formProblem,fieldProblem,errorId} = useFormProblem(error)
  async function submit(event: FormEvent<HTMLFormElement>) {
    event.preventDefault()
    const problem = formProblem(event.currentTarget)
    if (problem) { setError(problem); return }
    const cents = inputCents(amount)
    if (cents === null) { setError(fieldProblem(event.currentTarget.elements.namedItem('amount') as HTMLInputElement,'请输入含税金额，最多保留两位小数')); return }
    setBusy(true)
    setError('')
    try {
      await mutate('/files/' + file.sha256 + '/invoice', 'PATCH',
        { invoice_no: number, amount_cents: cents, issue_date: date || null })
      await refresh()
      close()
    } catch (e) { setError(errorText(e)); setBusy(false) }
  }
  return <Modal title="人工核定发票" onClose={close} busy={busy}>
    <form noValidate onSubmit={submit}><fieldset className="form-body" disabled={busy}>
      <strong>{file.original_name}</strong>
      {canPreview(file) &&
        <OriginalPreview file={file} refresh={refresh} label="查看原件核对" />}
      <label>20 位发票号码<input data-initial-focus required title="请输入完整的 20 位数字发票号码" inputMode="numeric" pattern="[0-9]{20}" maxLength={20}
        value={number} onChange={e => setNumber(e.target.value)} /></label>
      <div className="form-grid"><label>价税合计（元）<input name="amount" required inputMode="decimal"
        value={amount} onChange={e => setAmount(e.target.value)} /></label>
      <label>开票日期<input type="date" value={date} onChange={e => setDate(e.target.value)} /></label></div>
      {file.role !== 'invoice' && <p className="hint">核定后，此材料将作为发票计入关联事项。</p>}
      {error && <p id={errorId} className="error" role="alert">{error}</p>}
    </fieldset><div className="modal-foot"><button type="button" className="btn secondary" onClick={close} disabled={busy}>取消</button>
      <button className="btn primary" disabled={busy}>{busy ? '保存中…' : '确认核定'}</button></div></form>
  </Modal>
}

function recognitionSummary(file: SourceFile, receipt?: Receipt) {
  const online = file.llm_error || file.text_llm_notice
  const jobError = receipt?.jobError
  const sameOnlineError = [file.llm_error, file.text_llm_notice].some(reason => reason && friendlyMessage(reason, '请核对材料信息') === jobError)
  if (file.ocr_error || (jobError && !sameOnlineError) || (!online && (receipt?.jobStatus === 'failed' || file.status === 'failed'))) return '已入库，识别失败'
  if (online) {
    const hasResult = file.status === 'parsed' || file.amount_cents != null || file.paid_amount_cents != null || !!file.invoice
    return '已入库，在线识别未完成' + (hasResult ? '，已保留本地结果' : '')
  }
  if (file.vision_candidate) return '已入库，模型建议待核对'
  if (receipt?.jobStatus === 'done' && file.status !== 'parsed') return '已入库，未识别出有效信息'
  return ''
}

export function RecognitionNotes({ file, receipt, compact, retry }: {
  file: SourceFile; receipt?: Receipt; compact?: boolean; retry?: (digest: string, textOnly?:boolean) => Promise<void>
}) {
  const [sending, setSending] = useState(false)
  const [retryError, setRetryError] = useState('')
  const summary = recognitionSummary(file, receipt)
  if (!summary) return null
  if (!compact && !file.ocr_error && !file.vision_candidate && !file.llm_error && !file.text_llm_notice) return null
  const virtualVision = file.llm_error && isVirtualMaterialError(file.llm_error_code, file.llm_error)
  const virtualText = file.text_llm_notice && isVirtualMaterialError(file.text_llm_notice_code, file.text_llm_notice)
  const virtualReason = virtualVision ? file.llm_error : virtualText ? file.text_llm_notice : null
  const details = new Set([file.ocr_error, !virtualVision && file.llm_error, !virtualText && file.text_llm_notice, receipt?.jobError]
    .filter(Boolean).map(reason => friendlyMessage(reason, '请核对材料信息')))
  const virtualDetail = friendlyMessage(virtualReason, '请核对模型地址')
  if (virtualReason) details.delete(virtualDetail)
  const candidate = file.vision_candidate
  const textRetry = file.status === 'parsed' && !!file.text_llm_notice && !file.ocr_error && !file.llm_error
  const canRetry = textRetry || file.status !== 'parsed' || file.role === 'payment' || !!file.llm_error || !!file.ocr_error || receipt?.jobStatus === 'failed'
  const reasons = <>
    {virtualReason && <VirtualEndpointNotice model={virtualVision ? 'vision' : 'text'} bothModels={!!virtualVision && !!virtualText}
      detail={virtualDetail} insideDetails={compact}/>}
    {[...details].map(detail => <p key={detail}>{compact ? detail : file.ocr_error && detail === friendlyMessage(file.ocr_error, '请核对材料信息') ?
      <><b>本地识别</b>{detail}</> : <>在线增强未完成（{detail}）{file.status === 'parsed' && '，已保留本地结果'}</>}</p>)}
    {candidate && <p><b>模型建议</b>{roleNames[candidate.role]} · {money(candidate.amount_cents)} {candidate.event_date}，请核对原件</p>}
    {!virtualReason && !details.size && !candidate && <p>{parseNames[file.status]}，请核对原件</p>}
    {retry && canRetry && <button type="button" className="text-button" disabled={sending} onClick={async () => {
      setSending(true); setRetryError('')
      try { await retry(file.sha256,textRetry) } catch (e) { setRetryError(errorText(e)) } finally { setSending(false) }
    }}>{textRetry ? '重试字段整理' : '重新识别'}</button>}
    {retryError && <p role="alert">{retryError}</p>}
  </>
  if (!compact) return <div className="recognition-notes">{reasons}</div>
  return <details className="recognition-notes material-diagnostic"><summary>{summary} <span>详情</span></summary>{reasons}</details>
}

interface LiveFeedback {
  requestNumber?: number
  busy?: RecognitionChannel | 'adopt' | 'dismiss'
  error?: string
  errorCode?: string
  errorChannel?: RecognitionChannel
  dismissedStamp?: string
}

const feedbackMap = new Map<string, LiveFeedback>()
const feedbackListeners = new Set<() => void>()

function updateLiveFeedback(sha256: string, patch: Partial<LiveFeedback> | null) {
  if (patch === null) {
    feedbackMap.delete(sha256)
  } else {
    const prev = feedbackMap.get(sha256) ?? {}
    feedbackMap.set(sha256, { ...prev, ...patch })
  }
  for (const fn of feedbackListeners) fn()
}

function subscribeLiveFeedback(listener: () => void) {
  feedbackListeners.add(listener)
  return () => { feedbackListeners.delete(listener) }
}

function useLiveFeedback(sha256: string): LiveFeedback | undefined {
  return useSyncExternalStore(
    subscribeLiveFeedback,
    () => feedbackMap.get(sha256),
    () => undefined,
  )
}

export function clearLiveFeedback() {
  feedbackMap.clear()
  for (const fn of feedbackListeners) fn()
}

const channelNames: Record<RecognitionChannel, string> = {
  local: '本地识别',
  vision: '大模型识图',
  text: '文本整理',
}

function isChannelBusy(busy?: LiveFeedback['busy']): busy is RecognitionChannel {
  return busy === 'local' || busy === 'vision' || busy === 'text'
}

export function useHasRecognitionStrip(file: SourceFile, recognizing = false): boolean {
  const live = useLiveFeedback(file.sha256)
  if (isChannelBusy(live?.busy) || recognizing || live?.error) return true
  if (file.last_recognition && live?.dismissedStamp !== file.last_recognition.updated_at) return true
  if (file.vision_candidate) return true
  return false
}

export function MaterialRecognitionControls({ file, refresh, locked = false }: {
  file: SourceFile; refresh: Refresh; locked?: boolean
}) {
  const live = useLiveFeedback(file.sha256)
  const [open, setOpen] = useState(false)
  const [flipUp, setFlipUp] = useState(false)
  const wrapRef = useRef<HTMLSpanElement>(null)
  const latestFile = useRef<SourceFile | null>(null)
  useLayoutEffect(() => {
    latestFile.current = file
    return () => { latestFile.current = null }
  }, [file])
  const busy = live?.busy
  const runningChannel = isChannelBusy(busy) ? busy : null
  const disabled = locked || Boolean(busy) || file.manually_verified
  const showVision = isImageMaterial(file) && file.role !== 'itinerary'

  useEffect(() => {
    if (!open) return
    function onPointer(e: PointerEvent) {
      if (wrapRef.current && !wrapRef.current.contains(e.target as Node)) setOpen(false)
    }
    function onKey(e: KeyboardEvent) {
      if (e.key === 'Escape') setOpen(false)
    }
    function onNav() { setOpen(false) }
    window.addEventListener('pointerdown', onPointer)
    window.addEventListener('keydown', onKey)
    window.addEventListener('hashchange', onNav)
    return () => {
      window.removeEventListener('pointerdown', onPointer)
      window.removeEventListener('keydown', onKey)
      window.removeEventListener('hashchange', onNav)
    }
  }, [open])

  useEffect(() => {
    if (disabled && open) setOpen(false)
  }, [disabled, open])

  function toggleMenu() {
    if (disabled) return
    if (!open && wrapRef.current && typeof window !== 'undefined') {
      const rect = wrapRef.current.getBoundingClientRect()
      setFlipUp(rect.bottom + 190 > window.innerHeight && rect.top > 200)
    }
    setOpen(v => !v)
  }

  async function runChannel(channel: RecognitionChannel) {
    setOpen(false)
    const alive = currentSessionGuard()
    const requestNumber = (feedbackMap.get(file.sha256)?.requestNumber ?? 0) + 1
    const isLatest = () => alive() && feedbackMap.get(file.sha256)?.requestNumber === requestNumber
    updateLiveFeedback(file.sha256, { requestNumber, busy: channel, error: undefined, errorCode: undefined, errorChannel: channel })
    try {
      const res = await mutate('/files/' + file.sha256 + '/recognize', 'POST', { channel })
      const next: SourceFile | null = await res.clone().json().catch(() => null)
      if (!isLatest()) return
      updateLiveFeedback(file.sha256, { busy: undefined, error: undefined, errorCode: undefined, dismissedStamp: undefined })
      await refresh()
      if (next?.last_recognition?.outcome === 'unchanged') {
        const stamp = next.last_recognition.updated_at
        window.setTimeout(() => {
          const cur = feedbackMap.get(file.sha256)
          const displayed = latestFile.current
          if (!isLatest() || cur?.busy || cur?.error || cur?.dismissedStamp === stamp ||
              displayed?.sha256 !== file.sha256 || displayed.last_recognition?.outcome !== 'unchanged' ||
              displayed.last_recognition.updated_at !== stamp) return
          updateLiveFeedback(file.sha256, { dismissedStamp: stamp })
          void mutate('/files/' + file.sha256 + '/recognition-proposal', 'POST', {
            decision: 'dismiss', proposal_id: '', expected_updated_at: stamp,
          }).catch(() => {})
        }, 4200)
      }
    } catch (e) {
      if (!isLatest()) return
      const code = e instanceof ApiError ? e.code : undefined
      updateLiveFeedback(file.sha256, {
        busy: undefined,
        error: errorText(e),
        errorCode: code,
        errorChannel: channel,
      })
    }
  }

  const triggerLabel = runningChannel === 'local' ? '识别中…'
    : runningChannel === 'vision' ? '识图中…'
    : runningChannel === 'text' ? '整理中…'
    : '识别'

  return <span ref={wrapRef} className="recognition-menu-wrap">
    <button type="button"
      className={'recognition-menu-btn' + (open ? ' open' : '')}
      aria-haspopup="menu"
      aria-expanded={open}
      disabled={disabled}
      title={file.manually_verified ? '此材料已人工核定' : '选择手动识别方式'}
      onClick={toggleMenu}>
      {triggerLabel}{!runningChannel && <span className="caret" aria-hidden="true">▾</span>}
    </button>
    {open && <div className={'recognition-menu-popover' + (flipUp ? ' flip-up' : '')} role="menu" aria-label="手动识别方式">
      <button type="button" className="recognition-menu-item" role="menuitem" onClick={() => void runChannel('local')}>
        <b>本地识别</b><span>离线重跑本机解析与 OCR</span>
      </button>
      {showVision && <button type="button" className="recognition-menu-item" role="menuitem" onClick={() => void runChannel('vision')}>
        <b>大模型识图</b><span>按设置页外发权限识图</span>
      </button>}
      <button type="button" className="recognition-menu-item" role="menuitem" onClick={() => void runChannel('text')}>
        <b>文本整理</b><span>仅发本机脱敏文本提炼字段</span>
      </button>
    </div>}
  </span>
}

export function MaterialRecognitionBanner({ file, refresh, locked = false, recognizing = false }: {
  file: SourceFile; refresh?: Refresh; locked?: boolean; recognizing?: boolean
}) {
  const live = useLiveFeedback(file.sha256)
  const runningChannel = isChannelBusy(live?.busy) ? live.busy : null
  const isRunning = Boolean(runningChannel || recognizing)
  const cand = file.vision_candidate
  const rec = file.last_recognition
  const showRec = Boolean(rec && live?.dismissedStamp !== rec.updated_at)

  async function decideProposal(decision: 'adopt' | 'dismiss', proposalId: string) {
    if (!refresh) return
    const alive = currentSessionGuard()
    updateLiveFeedback(file.sha256, { busy: decision, error: undefined, errorCode: undefined })
    try {
      await mutate('/files/' + file.sha256 + '/recognition-proposal', 'POST', {
        decision,
        proposal_id: proposalId,
      })
      if (!alive()) return
      updateLiveFeedback(file.sha256, { busy: undefined, error: undefined, dismissedStamp: undefined })
      await refresh()
    } catch (e) {
      if (!alive()) return
      updateLiveFeedback(file.sha256, { busy: undefined, error: errorText(e) })
    }
  }

  async function dismissNeutral(stamp: string) {
    updateLiveFeedback(file.sha256, { dismissedStamp: stamp })
    const alive = currentSessionGuard()
    try {
      await mutate('/files/' + file.sha256 + '/recognition-proposal', 'POST', {
        decision: 'dismiss', proposal_id: '', expected_updated_at: stamp,
      })
      if (alive() && refresh) await refresh()
    } catch { /* Optimistic close remains in effect */ }
  }

  async function decideLegacyCandidate(decision: 'adopt' | 'dismiss') {
    if (!cand || !refresh) return
    const alive = currentSessionGuard()
    updateLiveFeedback(file.sha256, { busy: decision, error: undefined, errorCode: undefined })
    try {
      await mutate('/files/' + file.sha256 + '/vision-candidate', 'POST', {
        decision,
        expected_role: cand.role,
        expected_amount_cents: cand.amount_cents ?? null,
        expected_event_date: cand.event_date ?? null,
        expected_invoice: cand.invoice ?? null,
      })
      if (!alive()) return
      updateLiveFeedback(file.sha256, { busy: undefined, error: undefined, dismissedStamp: undefined })
      await refresh()
    } catch (e) {
      if (!alive()) return
      updateLiveFeedback(file.sha256, { busy: undefined, error: errorText(e) })
    }
  }

  if (isRunning) {
    const label = runningChannel === 'local' ? '正在本地识别…'
      : runningChannel === 'vision' ? '正在大模型识图…'
      : runningChannel === 'text' ? '正在文本整理…'
      : '正在识别中…'
    return <div className="recognition-strip running" role="status">
      <div className="strip-body">
        <span className="strip-dot" aria-hidden="true" />
        <span><b>{label}</b> 完成后若有新增或变更字段，将在此展示对比供确认</span>
      </div>
      <div className="strip-actions" />
    </div>
  }

  if (live?.error) {
    const isVirtual = isVirtualMaterialError(live.errorCode, live.error)
    const mentionsSettings = live.error.includes('设置')
    return <div className="recognition-strip error" role="alert">
      <div className="strip-body">
        {isVirtual ? (
          <VirtualEndpointNotice model={live.errorChannel === 'text' ? 'text' : 'vision'} detail={friendlyMessage(live.error, '请核对模型地址')} />
        ) : (
          <span>{live.error}</span>
        )}
      </div>
      <div className="strip-actions">
        {!isVirtual && mentionsSettings && <a className="btn secondary sm" href="#settings">去设置开启</a>}
        <button type="button" className="strip-close" aria-label="关闭提示"
          onClick={() => updateLiveFeedback(file.sha256, { error: undefined, errorCode: undefined })}>×</button>
      </div>
    </div>
  }

  const proposal = showRec && rec?.outcome === 'pending' ? rec.proposal : null
  if (proposal) {
    return <div className="recognition-strip candidate" role="status">
      <div className="strip-body">
        <span className="strip-pill">{channelNames[proposal.channel]} · 待确认变更</span>
        {proposal.diffs.map(d => (
          <span className="diff-chip" key={d.field}>
            <span>{d.label}</span> <s>{d.before}</s> <span className="arrow" aria-hidden="true">→</span> <b>{d.after}</b>
          </span>
        ))}
      </div>
      {refresh && !locked && !file.manually_verified ? <div className="strip-actions">
        <button type="button" className="btn secondary sm" disabled={Boolean(live?.busy)}
          onClick={() => void decideProposal('dismiss', proposal.id)}>保留原值</button>
        <button type="button" className="btn primary sm" disabled={Boolean(live?.busy)}
          onClick={() => void decideProposal('adopt', proposal.id)}>
          {live?.busy === 'adopt' ? '采用中…' : '采用结果'}
        </button>
      </div> : <div className="strip-actions" />}
    </div>
  }

  if (showRec && rec) {
    return <div className="recognition-strip neutral" role="status">
      <div className="strip-body">
        <span className="strip-pill">{channelNames[rec.channel]}</span>
        <span className="strip-summary">{rec.summary}</span>
      </div>
      <div className="strip-actions">
        <button type="button" className="strip-close" aria-label="关闭识别结果" onClick={() => void dismissNeutral(rec.updated_at)}>×</button>
      </div>
    </div>
  }

  if (cand) {
    return <div className="recognition-strip candidate" role="status">
      <div className="strip-body">
        <span className="strip-pill">大模型识图 · 待确认建议</span>
        {cand.role !== file.role && <span className="diff-chip"><span>类型</span> <s>{roleNames[file.role]}</s> <span className="arrow" aria-hidden="true">→</span> <b>{roleNames[cand.role]}</b></span>}
        {cand.amount_cents != null && cand.amount_cents !== file.amount_cents && <span className="diff-chip"><span>金额</span> <s>{file.amount_cents != null ? money(file.amount_cents) : '未识别'}</s> <span className="arrow" aria-hidden="true">→</span> <b>{money(cand.amount_cents)}</b></span>}
        {cand.event_date && cand.event_date !== file.event_date && <span className="diff-chip"><span>日期</span> <s>{file.event_date || '未识别'}</s> <span className="arrow" aria-hidden="true">→</span> <b>{cand.event_date}</b></span>}
        {cand.invoice && cand.invoice.invoice_no !== file.invoice?.invoice_no && <span className="diff-chip"><span>票号</span> <s>{file.invoice?.invoice_no || '未识别'}</s> <span className="arrow" aria-hidden="true">→</span> <b>{cand.invoice.invoice_no}</b></span>}
      </div>
      {refresh && !locked && !file.manually_verified ? <div className="strip-actions">
        <button type="button" className="btn secondary sm" disabled={Boolean(live?.busy)} onClick={() => void decideLegacyCandidate('dismiss')}>保留原值</button>
        <button type="button" className="btn primary sm" disabled={Boolean(live?.busy)} onClick={() => void decideLegacyCandidate('adopt')}>
          {live?.busy === 'adopt' ? '采用中…' : '采用结果'}
        </button>
      </div> : <div className="strip-actions" />}
    </div>
  }

  return null
}

export function needsProductName(file: SourceFile) {
  const title = (file.item_title || '').normalize('NFKC').trim()
  return file.status === 'parsed' && !file.manually_verified &&
    (!title || /(?:…|\.{3})$/.test(title) || title.split('(').length > title.split(')').length)
}

export function requiresProductNamePng(file: SourceFile) {
  return ['heic', 'heif'].includes(file.format.toLowerCase())
}

export interface ProductNameJobs {
  active: ReadonlySet<string>
  submit: (digest: string) => void
}
export function ProductNameAction({ file, jobs, locked=false }: { file: SourceFile; jobs: ProductNameJobs; locked?:boolean }) {
  const busy = jobs.active.has(file.sha256)
  if (!locked && !busy && requiresProductNamePng(file)) {
    return <a className="text-button" href={'#capture?product_name=' + file.sha256}>去手机快传补传识别 PNG</a>
  }
  return <button className="text-button product-name-action" disabled={busy || locked} onClick={() => jobs.submit(file.sha256)}>
    {busy ? '识别中…' : '补识别商品名'}</button>
}

function LinkedProgress({owners}: {owners:Expense[]}) {
  const label = (i:Expense)=>i.legacy_sealed ? '历史封板' : progressNames[i.progress]
  const labels = [...new Set(owners.map(label))]
  if (!labels.length || (labels.length===1 && labels[0]==='未提交')) return null
  if (labels.length===1) return <small className="linked-progress">关联事项{labels[0]}</small>
  return <details className="linked-progress"><summary>关联 {owners.length} 项</summary>
    {owners.map(i=><small key={i.id}>{i.title} · {label(i)}</small>)}</details>
}
export function FileInfo({ file, recognizing = false, owners, notes }: {
  file: SourceFile; recognizing?: boolean; owners?: Expense[]; notes?: ReactNode; refresh?: Refresh; locked?: boolean
}) {
  return <div className="file-info"><span className="file-tile"><Icon name="file" /></span>
    <div><strong>{file.item_title?.trim() || (recognizing ? file.original_name : roleNames[file.role])}</strong><small>{recognizing ? '正在识别中…' : <>{roleNames[file.role]} · {file.format.toUpperCase()} · {file.manually_verified && file.role === 'invoice' ? '已人工核定' : parseNames[file.status]}
      {file.role_review_required && (file.vision_candidate ? ' · 材料角色待核对' : file.role_source === 'llm' ? ' · 角色由 AI 识别建议，请核对'
        : file.role_source === 'filename' ? ' · 角色由文件名推测，待确认' : ' · 材料角色待核对')}
      {file.invoice && <> · 票号 <span className="number">{file.invoice.invoice_no}</span></>}</>}</small>
      {file.order_no && <small>订单号 <span className="number">{file.order_no}</span></small>}
      {file.merchant && <small>{file.merchant}</small>}<small>原文件 · {file.original_name}</small>
      {owners && <LinkedProgress owners={owners}/>}
      {notes === undefined ? <RecognitionNotes file={file}/> : notes}</div>
  </div>
}
export function partitionSuggestions(receipts: Receipt[], cards: BundleSuggestion[]) {
  const hashes = new Set(receipts.map(row=>row.digest || row.record?.sha256).filter(Boolean))
  const batchCards: BundleSuggestion[] = [], otherCards: BundleSuggestion[] = []
  for (const card of cards) {
    const hit = suggestionMembers(card).some(t=>t.source_hashes.some(h=>hashes.has(h)))
    if (hit) batchCards.push(card)
    else otherCards.push(card)
  }
  return {batchCards, otherCards}
}

export function dismissReceipts(receipts: Receipt[], ids: number[]) {
  const closed = new Set(ids)
  return receipts.filter(row => !closed.has(row.rowId))
}

export function groupReceipts(receipts: Receipt[]) {
  const groups: Receipt[][] = []
  const failed = new Map<string, Receipt[]>()
  for (const row of receipts) {
    const group = row.error && failed.get(row.error)
    if (group) group.push(row)
    else {
      const rows = [row]
      groups.push(rows)
      if (row.error) failed.set(row.error, rows)
    }
  }
  return groups
}

function ImportFailures({rows, dismiss}: {rows: Receipt[]; dismiss: (ids: number[]) => void}) {
  const multiple = rows.length > 1
  return <div className="import-error-row"><details className="material-diagnostic">
    <summary>{multiple ? rows.length + ' 份材料导入失败' : rows[0].name + ' · 导入失败'} <span>详情</span></summary>
    <p>{friendlyMessage(rows[0].error, '无法导入，请重新选择文件')}</p>
    {multiple && rows.map(row => <div className="import-error-row" key={row.rowId}><span>{row.name}</span>
      <button className="icon-button" aria-label={'关闭 ' + row.name + ' 的提示'} onClick={() => dismiss([row.rowId])}>×</button></div>)}
  </details><button className="icon-button" aria-label={multiple ? '关闭这组提示' : '关闭此提示'}
    onClick={() => dismiss(rows.map(row => row.rowId))}>×</button></div>
}

export function ImportPanel({ batch, files, refresh, pick, items=[], cards=[], notify, inLibrary=false, showSuggestions=true }: {
  showSuggestions?: boolean; inLibrary?: boolean
  items?:Expense[]; cards?: BundleSuggestion[]; notify?: Notify;
  pick?: () => void; batch: ReturnType<typeof useImport>; files: SourceFile[]; refresh: Refresh
}) {
  const input = useRef<HTMLInputElement>(null)
  const folder = useRef<HTMLInputElement>(null)
  const resultsId = useId()
  async function importSelection(selection: {materials: (File|string)[]; limited: boolean}, auto = false) {
    const result = await batch.upload(selection.materials, auto)
    notify?.([result.message, selection.limited && folderLimit].filter(Boolean).join('；'),selection.limited ? 'error' : result.kind)
  }
  async function chooseFolder() {
    if (!isDesktop()) { folder.current?.click(); return }
    try {
      const selection = await pickImportFiles(true)
      if (selection.materials.length || selection.limited) await importSelection(selection)
    } catch (e) { notify?.(errorText(e),'error') }
  }
  const [dragging, setDragging] = useState(false)
  const pending = !!batch.progress || batch.receipts.some(r=>r.jobStatus === 'queued' || r.jobStatus === 'running')
  const autoHashes = new Set(batch.receipts.filter(r=>r.id && !r.duplicate).map(r=>r.digest))
  const autoCount = items.filter(item=>item.transactions?.some(t=>t.source_hashes.length > 1 &&
    t.auto_bound_hashes?.some(h=>autoHashes.has(h)))).length
  const received = batch.receipts.filter(row => row.id || row.record || row.digest).length
  const failures = batch.receipts.filter(row => row.error).length
  return <section className="import-section" aria-label="批量导入材料">
    <input ref={input} type="file" hidden multiple accept={materialAccept}
      onChange={e => { void batch.upload(Array.from(e.target.files || [])); e.target.value = '' }} />
    <div className={'dropzone' + (dragging ? ' dragging' : '')}
      onDragOver={e => { e.preventDefault(); setDragging(true) }}
      onDragLeave={e => { if (!(e.relatedTarget instanceof Node) || !e.currentTarget.contains(e.relatedTarget)) setDragging(false) }}
      onDrop={e => { e.preventDefault(); setDragging(false)
        if (!isDesktop()) void droppedFiles(e.dataTransfer).then(result => importSelection(result, true)).catch(() => notify?.('无法读取拖入的材料','error'))
      }}>
      <span className="upload-icon"><Icon name="upload" size={27} /></span>
      <span className="drop-copy"><strong>{batch.progress || (dragging ? '松开即可导入' : '拖入报销材料')}</strong>
        <small>拖入或粘贴会创建草稿；选择文件或文件夹仅入材料库</small></span>
      <div className="import-choices"><button type="button" className="btn secondary" disabled={!!batch.progress}
        onClick={pick || (() => input.current?.click())}><Icon name="plus" size={15} />选择文件</button>
        <button type="button" className="btn secondary" disabled={!!batch.progress} onClick={() => void chooseFolder()}>
          <Icon name="folder" size={15}/>选择文件夹</button></div>
    </div>
    <input ref={node => { folder.current = node; node?.setAttribute('webkitdirectory', '') }} type="file" hidden multiple
      onChange={e => { const files = Array.from(e.target.files || []); e.target.value = ''
        if (files.length) void importSelection(folderFiles(files)).catch(e => notify?.(errorText(e),'error')) }} />
    {batch.receipts.length > 0 && <div className="card results" key={batch.batchId}>
      <div className="section-head"><h3>本次导入 {received} 份{batch.collapsed && ' · 待确认 ' + cards.length + ' 条'}{batch.collapsed && failures > 0 && ' · ' + failures + ' 份导入失败'}</h3>
        <button className="text-button" aria-expanded={!batch.collapsed} aria-controls={resultsId}
          onClick={() => {
            if (!batch.collapsed && !batch.suggestionId && cards.length) batch.setSuggestionId(cards[0].id)
            batch.setCollapsed(!batch.collapsed)
          }}>{batch.collapsed ? '展开结果' : '收起结果'}</button></div>
      <div id={resultsId} hidden={batch.collapsed}>
      <div className="batch-bundles" role="status">
        {pending && <span>识别中…</span>}
        {autoCount > 0 && <span>已自动归集 {autoCount} 项</span>}
        {cards.length > 0 ? <span>待确认归集建议 {cards.length} 条</span> :
          !pending && <span>{batch.receipts.some(r=>r.id) ? '暂无待确认建议' :
            batch.receipts.some(r=>r.record) ? '仅入材料库' : '导入未完成'}</span>}
      </div>
      {showSuggestions && !batch.collapsed && <BundleSuggestions cards={cards} files={files} refresh={refresh} notify={notify}
        selectedId={batch.suggestionId} onSelect={batch.setSuggestionId}/>}
      {groupReceipts(batch.receipts).map(rows => {
        const receipt = rows[0]
        if (receipt.note) return <p key={receipt.rowId} role="status">{receipt.name} · {receipt.note}</p>
        if (receipt.error) return <ImportFailures key={receipt.error} rows={rows} dismiss={batch.dismiss} />
        const stored = files.find(f => f.sha256 === (receipt.digest || receipt.record?.sha256))
        const file = stored || receipt.record
        const locked = items.some(i=>i.sealed && i.attachments.some(a=>a.sha256===file?.sha256))
        const recognizing = receipt.jobStatus === 'queued' || receipt.jobStatus === 'running'
        const summary = !recognizing && file && recognitionSummary(file, receipt)
        return <div className="material-row" key={receipt.rowId}>{file ? <>
          <FileInfo file={file} recognizing={recognizing} notes={summary ? inLibrary && stored ?
            <a className="receipt-detail-link" href={'#materials?file=' + file.sha256}>查看材料</a> :
            <RecognitionNotes compact file={file} receipt={receipt} retry={!file.manually_verified && !locked ? batch.retry : undefined}/> : null}/>
          <div className="file-meta"><b>{money(file.amount_cents)}</b>
            <small>{receipt.duplicate ? '重复文件，已去重' : '已导入'}{receipt.name !== file.original_name && ' · ' + receipt.name}</small></div>
          <div className="actions">{summary &&
            <button className="icon-button" aria-label="关闭此提示" title="关闭此提示" onClick={() => batch.dismiss([receipt.rowId])}>×</button>}
            <fieldset className="material-controls" disabled={locked}><RoleSelect file={file} refresh={refresh} /><InvoiceReview file={file} refresh={refresh} /></fieldset></div>
        </> : <p>{receipt.name} · 已收件</p>}{!file && receipt.jobStatus === 'failed' &&
          <details className="material-diagnostic"><summary>识别失败 <span>详情</span></summary>
            <p>{friendlyMessage(receipt.jobError, '请核对原件')}</p></details>}</div>
      })}
    </div></div>}
  </section>
}
function LibraryMaterialRow({
  file,
  receipt,
  recognizing,
  checked,
  onToggle,
  owners,
  isSealed,
  refresh,
  retry,
  titleJobs,
  onAskDelete,
}: {
  file: SourceFile
  receipt?: Receipt
  recognizing: boolean
  checked: boolean
  onToggle: () => void
  owners: Expense[]
  isSealed: boolean
  refresh: Refresh
  retry?: (digest: string, textOnly?: boolean) => Promise<void>
  titleJobs: ProductNameJobs
  onAskDelete: () => void
}) {
  const processing = recognizing || receipt?.jobStatus === 'queued' || receipt?.jobStatus === 'running'
  const live = useLiveFeedback(file.sha256)
  const manualBusy = isChannelBusy(live?.busy)
  const hasStrip = useHasRecognitionStrip(file, processing)
  return <div className="material-row library-row">
    <ListCheck name={'选择 ' + file.original_name} checked={checked} onChange={onToggle} />
    <FileInfo file={file} recognizing={false} owners={owners} refresh={refresh} locked={isSealed}
      notes={hasStrip ? null : <RecognitionNotes compact file={file} receipt={receipt}
        retry={file.manually_verified || isSealed ? undefined : retry} />} />
    <div className="file-meta"><b>{money(file.amount_cents)}</b><small>{file.event_date || '日期未识别'}</small></div>
    <div className="actions library-actions">
      <OriginalPreview file={file} refresh={refresh} locked={isSealed} label="查看原件" />
      <fieldset className="material-controls" disabled={isSealed || manualBusy}>
        <RoleSelect file={file} refresh={refresh} />
        <InvoiceReview file={file} refresh={refresh} />
        <MaterialRecognitionControls file={file} locked={Boolean(processing) || isSealed} refresh={refresh} />
        {needsProductName(file) && requiresProductNamePng(file) && <ProductNameAction file={file} locked={isSealed} jobs={titleJobs} />}
        <span className="action-divider" aria-hidden="true" />
        <button type="button" className="text-button danger" aria-label={'删除 ' + file.original_name} onClick={onAskDelete}>删除</button>
      </fieldset>
    </div>
    <MaterialRecognitionBanner file={file} refresh={refresh} locked={isSealed} recognizing={processing} />
  </div>
}

export function Library({ files, items, refresh, onDeleted, focusFile, recognizing, titleJobs, receipts=[], retry }: {
  receipts?: Receipt[]; retry?: (digest: string, textOnly?:boolean) => Promise<void>
  titleJobs: ProductNameJobs
  recognizing?: ReadonlySet<string>; focusFile?: string|null; files: SourceFile[]; items: Expense[]; refresh: Refresh; onDeleted: (digests: Set<string>) => void
}) {
  const [search, setSearch] = useState('')
  const [role,setRole] = useState<Role|''>('')
  const [format,setFormat] = useState('')
  const formats = useMemo(() => [...new Set(files.map(f=>f.format))].sort(), [files])
  const [focused,setFocused] = useState(focusFile)
  const [selected, setSelected] = useState(new Set<string>())
  const previousFocus = useRef(focusFile)
  useLayoutEffect(() => {
    if (previousFocus.current === focusFile) return
    previousFocus.current = focusFile
    setFocused(focusFile); setSearch(''); setRole(''); setFormat(''); setSelected(new Set())
  }, [focusFile])
  const [pending, setPending] = useState<SourceFile[]>([])
  const [busy, setBusy] = useState(false)
  const [result, setResult] = useState('')
  const normalizedSearch = search.trim().toLowerCase()
  const list = useMemo(() => files.filter(f => (!focused || f.sha256===focused) && (!role || f.role===role) && (!format || f.format===format) && (!normalizedSearch || [f.item_title, f.merchant, roleNames[f.role], f.original_name, f.invoice?.invoice_no].join(' ').toLowerCase().includes(normalizedSearch))).reverse(), [files, focused, role, format, normalizedSearch])
  const checked = useMemo(() => list.filter(file => selected.has(file.sha256)), [list, selected])
  const { sealed, ownersByHash } = useMemo(() => {
    const sealedSet = new Set<string>()
    const owners = new Map<string, Expense[]>()
    for (const item of items) {
      for (const link of item.attachments) {
        if (item.sealed) sealedSet.add(link.sha256)
        let bucket = owners.get(link.sha256)
        if (!bucket) {
          bucket = []
          owners.set(link.sha256, bucket)
        }
        bucket.push(item)
      }
    }
    return { sealed: sealedSet, ownersByHash: owners }
  }, [items])
  const allChecked = list.length > 0 && checked.length === list.length
  const protectedCount = checked.filter(file => sealed.has(file.sha256)).length
  const protectionId = useId()
  const latestReceipt = useMemo(() => new Map(receipts.map(row => [row.digest || row.record?.sha256, row])), [receipts])
  const deleteOps = useRef(new Map<string, string>())
  const mounted = useRef(true)
  const unmountAbort = useRef<AbortController>(new AbortController())
  useLayoutEffect(() => {
    mounted.current = true
    const controller = new AbortController()
    unmountAbort.current = controller
    return () => {
      mounted.current = false
      controller.abort()
    }
  }, [])
  const targets = new Set(pending.map(file => file.sha256))
  const affected = items.filter(item => item.attachments.some(a => targets.has(a.sha256)))

  function toggle(digest: string) {
    setSelected(previous => {
      const next = new Set(previous)
      if (next.has(digest)) next.delete(digest)
      else next.add(digest)
      return next
    })
  }
  async function remove() {
    const current = currentSessionGuard()
    const signal = unmountAbort.current?.signal
    const alive = () => mounted.current && !signal?.aborted && current()
    if (!alive()) return
    setBusy(true)
    try {
      const outcome = await executeBatchDelete({
        pending,
        alive,
        signal,
        deleteOps: deleteOps.current,
        runDelete: deleteFile,
      })
      if (!outcome || !alive()) return
      onDeleted(outcome.deleted)
      setSelected(previous => new Set([...previous].filter(digest => !outcome.deleted.has(digest))))
      setResult(['已删除 ' + outcome.deleted.size + ' 份材料', ...outcome.errors].join('\n'))
      await refresh()
    } finally {
      if (alive()) {
        setBusy(false)
        setPending([])
      }
    }
  }
  function clearFilters() {
    setRole(''); setFormat(''); setSearch(''); setFocused(null); setSelected(new Set())
  }
  return <section className="card library"><div className="section-head"><h2>全部材料 <span className="count">{files.length}</span></h2></div>
    <div className="library-toolbar" role="group" aria-label="材料筛选与操作">
      <select aria-label="按材料类型筛选" value={role} onChange={e=>{setRole(e.target.value as Role|'');setFocused(null);setSelected(new Set())}}><option value="">全部类型</option>
        {Object.entries(roleNames).map(([v,name])=><option key={v} value={v}>{name}</option>)}</select>
      <select aria-label="按文件格式筛选" value={format} onChange={e=>{setFormat(e.target.value);setFocused(null);setSelected(new Set())}}><option value="">全部格式</option>
        {formats.map(value=><option key={value} value={value}>{value.toUpperCase()}</option>)}</select>
      {focused && list.length > 0 && <button className="text-button" onClick={clearFilters}>显示全部材料</button>}
      <label className="search"><Icon name="search" size={16} /><input aria-label="搜索材料" placeholder="搜商品、文件名或票号" value={search}
        onChange={e => { setFocused(null); setSearch(e.target.value); setSelected(new Set()) }} /></label>
    </div>
    <div className="material-row library-selection" role="group" aria-label="选择材料">
      <ListCheck name={search.trim() ? '全选搜索结果' : '全选当前列表'} caption checked={allChecked}
        mixed={checked.length > 0 && !allChecked} disabled={!list.length}
        onChange={() => setSelected(new Set(allChecked ? [] : list.map(file => file.sha256)))} />
      {checked.length>1 && <CompareOriginals files={checked} label="对比所选"/>}
      <button className="text-button danger" disabled={!checked.length || protectedCount > 0}
        aria-describedby={protectedCount ? protectionId : undefined} onClick={() => setPending(checked)}>删除选中{checked.length > 0 && '（' + checked.length + '）'}</button>
      {protectedCount > 0 && <small id={protectionId} role="status">所选材料中有 {protectedCount} 份被已封板事项引用，无法批量删除</small>}
    </div>
    {result && <div className="library-result" role="status">{result}
      <button className="icon-button" aria-label="关闭删除结果" onClick={() => setResult('')}><Icon name="close" size={16} /></button></div>}
    <div className="panel-scroll">{list.map(file => (
      <LibraryMaterialRow
        key={file.sha256}
        file={file}
        receipt={latestReceipt.get(file.sha256)}
        recognizing={Boolean(recognizing?.has(file.sha256))}
        checked={selected.has(file.sha256)}
        onToggle={() => toggle(file.sha256)}
        owners={ownersByHash.get(file.sha256) ?? []}
        isSealed={sealed.has(file.sha256)}
        refresh={refresh}
        retry={retry}
        titleJobs={titleJobs}
        onAskDelete={() => setPending([file])}
      />
    ))}
    {!list.length && (files.length > 0 ? <div className="library-empty empty-state"><Icon name="folder" size={28}/>
      <strong>没有匹配的材料</strong><button className="text-button" onClick={clearFilters}>清除筛选</button></div> :
      <WorkspaceEmpty className="library-empty empty-state" icon="folder" title="暂无材料"
        description="拖入或选择 PDF、OFD、XML 或图片后，可在这里查看原件。" />)}
    </div>
    {pending.length > 0 && <Modal title="删除材料" onClose={() => setPending([])} busy={busy}>
      <div className="form-body"><p>确定删除{pending.length === 1 ? '「' + pending[0].original_name + '」' : '选中的 ' + pending.length + ' 份材料'}？原件及其副本将从材料库移除。</p>
        {affected.length > 0 && <p>涉及 {affected.length} 个关联事项。删除后将重算金额和齐套状态，并清理没有手工内容的空自动草稿。已封板事项的材料会保留。</p>}</div>
      <div className="modal-foot"><button className="btn secondary" data-initial-focus disabled={busy} onClick={() => setPending([])}>取消</button>
        <button className="btn danger" disabled={busy || pending.some(f=>sealed.has(f.sha256))} onClick={() => void remove()}>{busy ? '删除中…' : '确认删除'}</button></div>
    </Modal>}
  </section>
}
