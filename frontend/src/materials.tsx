import { RoleSelect } from './components/RoleSelect'
import { BundleSuggestions, suggestionMembers } from './components/BundleSuggestions'
import type { BundleSuggestion } from './api'
import { useEffect, useLayoutEffect, useRef, useState, type FormEvent, type RefObject } from 'react'
import { canPreview, progressNames, deleteFile, findCapture, type CaptureReceipt, errorText, friendlyMessage, inputCents, money, mutate, parseNames, request, roleNames, type Expense, type Role, type SourceFile } from './api'
import { formProblem, Icon, ListCheck, Modal, OriginalPreview, WorkspaceEmpty } from './ui'
import { isDesktop, pickImportFiles, readSelectedFile } from './desktop/bridge'
import { archiveSummary, droppedFiles, folderFiles, folderLimit, materialAccept, rarHint, uploadMaterial } from './materialFiles'

type Refresh = () => Promise<void>
interface Receipt { rowId: number; id?: string; jobStatus?: CaptureReceipt['job_status']; jobError?: string; name: string; record?: SourceFile; digest?: string; duplicate?: boolean; error?: string; note?: string }

export async function uploadClipboardFiles(files: File[], upload: (files: File[], auto: boolean) => Promise<string>) {
  if (files.length > 20) return '一次最多粘贴 20 份材料，请分批粘贴'
  if (files.reduce((bytes, file) => bytes + file.size, 0) > 64 * 1024 * 1024) return '粘贴材料总大小超过 64 MiB，请分批粘贴'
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
  async function nativePaste() {
    const response = await request('/clipboard/paste', { method: 'POST' })
    const result: { receipts: CaptureReceipt[]; message: string; errors: string[] } = await response.json()
    const errors = result.errors.map(error => friendlyMessage(error, '读取剪贴板材料失败，请重新选择文件'))
    setBatchId(n => n + 1)
    setReceipts([...result.receipts.map(track), ...errors.map(error => ({rowId: nextRowId.current++, name: '剪贴板', error}))])
    if (result.receipts.length) await refresh()
    return [friendlyMessage(result.message, ''), result.receipts.length && '已粘贴导入 ' + result.receipts.length + ' 份材料，后台识别归集中',
      ...new Set(errors)].filter(Boolean).join('；')
  }

  async function upload(files: (File | string)[], auto = false) {
    if (!files.length) return '没有可导入的材料'
    if (importing.current) return '正在导入材料，请稍后重试'
    let imported = 0, reused = 0, skipped = 0, failed = 0
    let stopped = ''
    let error = ''
    importing.current = true
    setBatchId(n => n + 1)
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
      return ['已导入 ' + imported + ' 份材料', reused && '复用 ' + reused + ' 份', skipped && '跳过 ' + skipped + ' 份',
        failed && failed + ' 份失败', error, stopped].filter(Boolean).join('；')
    } finally {
      importing.current = false
      setProgress('')
    }
  }
  async function retry(row: Receipt) {
    if (!row.digest || !row.id) return
    try {
      await request('/files/' + row.digest + '/reprocess', {method: 'POST'})
      jobs.current.add(row.id)
      setReceipts(previous => previous.map(r => r.id === row.id ? {...r, jobStatus: 'queued', jobError: undefined} : r))
    } catch (e) {
      setReceipts(previous => previous.map(r => r.id === row.id ? {...r, jobError: errorText(e)} : r))
    }
  }
  function forget(digests: Set<string>) {
    setReceipts(previous => previous.filter(row => !digests.has(row.digest || row.record?.sha256 || '')))
  }
  function dismiss(ids: number[]) {
    setReceipts(previous => dismissReceipts(previous, ids))
  }
  return { batchId, receipts, progress, upload, nativePaste, retry, forget, dismiss, clear: () => setReceipts([]) }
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
  async function submit(event: FormEvent<HTMLFormElement>) {
    event.preventDefault()
    const problem = formProblem(event.currentTarget)
    if (problem) { setError(problem); return }
    const cents = inputCents(amount)
    if (cents === null) { setError('请输入含税金额，最多保留两位小数'); return }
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
      <div className="form-grid"><label>价税合计（元）<input required inputMode="decimal"
        value={amount} onChange={e => setAmount(e.target.value)} /></label>
      <label>开票日期<input type="date" value={date} onChange={e => setDate(e.target.value)} /></label></div>
      {file.role !== 'invoice' && <p className="hint">核定后，此材料将作为发票计入关联事项。</p>}
      {error && <p className="error" role="alert">{error}</p>}
    </fieldset><div className="modal-foot"><button type="button" className="btn secondary" onClick={close} disabled={busy}>取消</button>
      <button className="btn primary" disabled={busy}>{busy ? '保存中…' : '确认核定'}</button></div></form>
  </Modal>
}

export function RecognitionNotes({ file }: { file: SourceFile }) {
  if (!file.ocr_error && !file.llm_error && !file.text_llm_notice && !file.vision_candidate) return null
  return <div className="recognition-notes">
    {file.ocr_error && <p><b>本地识别</b>{friendlyMessage(file.ocr_error, '本地识别未完成，请核对原件')}</p>}
    {file.vision_candidate && <p><b>模型建议</b>{roleNames[file.vision_candidate.role]} · {money(file.vision_candidate.amount_cents)} {file.vision_candidate.event_date}，请核对原件</p>}
    {[...new Set([file.llm_error, file.text_llm_notice].filter(Boolean).map(reason => friendlyMessage(reason, '请核对材料信息')))]
      .map(reason => <p key={reason}>在线增强未完成（{reason}），已保留本地结果</p>)}
  </div>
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
    return <a className="text-button" href={'#capture?product_name=' + file.sha256}>去手机采集页补传识别 PNG</a>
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
export function FileInfo({ file, recognizing = false, owners }: { file: SourceFile; recognizing?: boolean; owners?:Expense[] }) {
  return <div className="file-info"><span className="file-tile"><Icon name="file" /></span>
    <div><strong>{file.item_title?.trim() || (recognizing ? file.original_name : roleNames[file.role])}</strong><small>{recognizing ? '正在识别中…' : <>{roleNames[file.role]} · {file.format.toUpperCase()} · {file.manually_verified && file.role === 'invoice' ? '已人工核定' : parseNames[file.status]}
      {file.role_review_required && (file.vision_candidate ? ' · 材料角色待核对' : file.role_source === 'llm' ? ' · 角色由 AI 识别建议，请核对'
        : file.role_source === 'filename' ? ' · 角色由文件名推测，待确认' : ' · 材料角色待核对')}
      {file.invoice && <> · 票号 <span className="number">{file.invoice.invoice_no}</span></>}</>}</small>
      {file.order_no && <small>订单号 <span className="number">{file.order_no}</span></small>}
      {file.merchant && <small>{file.merchant}</small>}<small>原文件 · {file.original_name}</small>
      {owners && <LinkedProgress owners={owners}/>}<RecognitionNotes file={file} /></div>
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
  const [expanded, setExpanded] = useState(false)
  const many = rows.length > 1
  return <div className="import-failures">{many && <div className="import-error-row">
    <span>{rows.length} 个项目未导入 · {rows[0].error}</span>
    <button className="text-button" aria-expanded={expanded} onClick={() => setExpanded(!expanded)}>{expanded ? '收起' : '展开查看'}</button>
    <button className="icon-button" aria-label="关闭这组提示" title="关闭这组提示" onClick={() => dismiss(rows.map(r => r.rowId))}>×</button></div>}
    {(!many || expanded) && rows.map(row => <div className="import-error-row" key={row.rowId}>
      <span>{row.name} · {row.error}</span><button className="icon-button" aria-label="关闭此提示" title="关闭此提示"
        onClick={() => dismiss([row.rowId])}>×</button></div>)}</div>
}

export function ImportPanel({ batch, files, refresh, pick, items=[], cards=[], notify }: {
  items?:Expense[]; cards?: BundleSuggestion[]; notify?: (message: string)=>void;
  pick?: () => void; batch: ReturnType<typeof useImport>; files: SourceFile[]; refresh: Refresh
}) {
  const input = useRef<HTMLInputElement>(null)
  const folder = useRef<HTMLInputElement>(null)
  async function importSelection(selection: {materials: (File|string)[]; limited: boolean}, auto = false) {
    const message = await batch.upload(selection.materials, auto)
    notify?.([message, selection.limited && folderLimit].filter(Boolean).join('；'))
  }
  async function chooseFolder() {
    if (!isDesktop()) { folder.current?.click(); return }
    try {
      const selection = await pickImportFiles(true)
      if (selection.materials.length || selection.limited) await importSelection(selection)
    } catch (e) { notify?.(errorText(e)) }
  }
  const [dragging, setDragging] = useState(false)
  const pending = !!batch.progress || batch.receipts.some(r=>r.jobStatus === 'queued' || r.jobStatus === 'running')
  const autoHashes = new Set(batch.receipts.filter(r=>r.id && !r.duplicate).map(r=>r.digest))
  const autoCount = items.filter(item=>item.transactions?.some(t=>t.source_hashes.length > 1 &&
    t.auto_bound_hashes?.some(h=>autoHashes.has(h)))).length
  return <section className="import-section" aria-label="批量导入材料">
    <input ref={input} type="file" hidden multiple accept={materialAccept}
      onChange={e => { void batch.upload(Array.from(e.target.files || [])); e.target.value = '' }} />
    <button className={'dropzone' + (dragging ? ' dragging' : '')} disabled={!!batch.progress}
      onClick={pick || (() => input.current?.click())}
      onDragOver={e => { e.preventDefault(); setDragging(true) }}
      onDragLeave={e => { if (!(e.relatedTarget instanceof Node) || !e.currentTarget.contains(e.relatedTarget)) setDragging(false) }}
      onDrop={e => { e.preventDefault(); setDragging(false)
        if (!isDesktop()) void droppedFiles(e.dataTransfer).then(result => importSelection(result, true)).catch(() => notify?.('无法读取拖入的材料'))
      }}>
      <span className="upload-icon"><Icon name="upload" size={27} /></span>
      <span className="drop-copy"><strong>{batch.progress || (dragging ? '松开即可导入' : '拖入报销材料')}</strong>
        <small>拖入或 Ctrl+V 自动建草稿，选择文件可仅入材料库</small></span>
      <span className="btn secondary choose"><Icon name="plus" size={15} />选择文件</span>
    </button>
    <input ref={node => { folder.current = node; node?.setAttribute('webkitdirectory', '') }} type="file" hidden multiple
      onChange={e => { const files = Array.from(e.target.files || []); e.target.value = ''
        if (files.length) void importSelection(folderFiles(files)).catch(e => notify?.(errorText(e))) }} />
    <button type="button" className="text-button" disabled={!!batch.progress} onClick={() => void chooseFolder()}>选择文件夹</button>
    {batch.receipts.length > 0 && <div className="card results" key={batch.batchId}>
      <div className="section-head"><h3>本次导入 <span className="count">{batch.receipts.filter(row => !row.note).length}</span></h3>
        <button className="text-button" disabled={!!batch.progress} onClick={batch.clear}>收起结果</button></div>
      <div className="batch-bundles" role="status">
        {pending && <span>识别中…</span>}
        {autoCount > 0 && <span>已自动归集 {autoCount} 项</span>}
        {cards.length > 0 ? <span>待确认归集建议 {cards.length} 条</span> :
          !pending && <span>{batch.receipts.some(r=>r.id) ? '暂无待确认建议' :
            batch.receipts.some(r=>r.record) ? '仅入材料库' : '导入未完成'}</span>}
      </div>
      <BundleSuggestions cards={cards} files={files} refresh={refresh} notify={notify}/>
      {groupReceipts(batch.receipts).map(rows => {
        const receipt = rows[0]
        if (receipt.note) return <p key={receipt.rowId} role="status">{receipt.name} · {receipt.note}</p>
        if (receipt.error) return <ImportFailures key={receipt.error} rows={rows} dismiss={batch.dismiss} />
        const file = files.find(f => f.sha256 === (receipt.digest || receipt.record?.sha256)) || receipt.record
        const locked = items.some(i=>i.sealed && i.attachments.some(a=>a.sha256===file?.sha256))
        const needsReview = receipt.jobStatus === 'done' && file && file.status !== 'parsed'
        return <div className="material-row" key={receipt.rowId}>{file ? <>
          <FileInfo file={file} recognizing={receipt.jobStatus === 'queued' || receipt.jobStatus === 'running'}/><div className="file-meta"><b>{money(file.amount_cents)}</b>
            {(receipt.jobError || needsReview) && <small role="alert">{receipt.jobError ? '已收件，识别失败 · ' + receipt.jobError : '已收件，未识别出有效信息'}
              </small>}
            <small>{receipt.duplicate ? '重复文件，已去重' : '已导入'}{receipt.name !== file.original_name && ' · ' + receipt.name}</small></div>
          <div className="actions">{(receipt.jobError || needsReview) &&
            <button className="icon-button" aria-label="关闭此提示" title="关闭此提示" onClick={() => batch.dismiss([receipt.rowId])}>×</button>}
            {(receipt.jobError || needsReview) && !file.manually_verified && !locked &&
            <button type="button" className="text-button" onClick={() => void batch.retry(receipt)}>重新识别</button>}
            <fieldset className="material-controls" disabled={locked}><RoleSelect file={file} refresh={refresh} /><InvoiceReview file={file} refresh={refresh} /></fieldset></div>
        </> : <p>{receipt.name} · 已收件</p>}</div>
      })}
    </div>}
  </section>
}
export function Library({ files, items, refresh, onDeleted, focusFile, recognizing, titleJobs }: {
  titleJobs: ProductNameJobs
  recognizing?: ReadonlySet<string>; focusFile?: string|null; files: SourceFile[]; items: Expense[]; refresh: Refresh; onDeleted: (digests: Set<string>) => void
}) {
  const [search, setSearch] = useState('')
  const [role,setRole] = useState<Role|''>('')
  const [format,setFormat] = useState('')
  const formats = [...new Set(files.map(f=>f.format))].sort()
  const [focused,setFocused] = useState(focusFile)
  useEffect(()=>{setFocused(focusFile);setSearch('');setRole('');setFormat('')},[focusFile])
  const [selected, setSelected] = useState(new Set<string>())
  const [pending, setPending] = useState<SourceFile[]>([])
  const [busy, setBusy] = useState(false)
  const [result, setResult] = useState('')
  const list = files.filter(f => (!focused || f.sha256===focused) && (!role || f.role===role) && (!format || f.format===format) && [f.item_title, f.merchant, roleNames[f.role], f.original_name, f.invoice?.invoice_no].join(' ').toLowerCase().includes(search.trim().toLowerCase())).reverse()
  const checked = list.filter(file => selected.has(file.sha256))
  const sealed = new Set(items.filter(item => item.sealed).flatMap(item => item.attachments.map(link => link.sha256)))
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
    setBusy(true)
    const deleted = new Set<string>()
    const errors: string[] = []
    try {
      for (const file of pending) {
        try {
          await deleteFile(file.sha256)
          deleted.add(file.sha256)
        } catch (e) { errors.push(file.original_name + ' · ' + errorText(e)) }
      }
      onDeleted(deleted)
      setSelected(previous => new Set([...previous].filter(digest => !deleted.has(digest))))
      setResult(['已删除 ' + deleted.size + ' 份材料', ...errors].join('\n'))
      await refresh()
    } finally {
      setBusy(false)
      setPending([])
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
      {checked.length > 0 && <>
        <ListCheck name={search.trim() ? '全选搜索结果' : '全选当前列表'} caption checked={checked.length === list.length}
          mixed={checked.length < list.length}
          onChange={() => setSelected(new Set(checked.length === list.length ? [] : list.map(file => file.sha256)))} />
        <button className="text-button danger" disabled={checked.some(f=>sealed.has(f.sha256))} onClick={() => setPending(checked)}>删除选中（{checked.length}）</button>
      </>}
    </div>
    {result && <div className="library-result" role="status">{result}
      <button className="icon-button" aria-label="关闭删除结果" onClick={() => setResult('')}><Icon name="close" size={16} /></button></div>}
    <div className="panel-scroll">{list.map(file => <div className="material-row library-row" key={file.sha256}>
      <ListCheck name={'选择 ' + file.original_name} checked={selected.has(file.sha256)} onChange={() => toggle(file.sha256)} />
      <FileInfo file={file} recognizing={recognizing?.has(file.sha256)} owners={items.filter(i=>i.attachments.some(a=>a.sha256===file.sha256))}/><div className="file-meta"><b>{money(file.amount_cents)}</b><small>{file.event_date || '日期未识别'}</small></div>
      <div className="actions">{canPreview(file) && <OriginalPreview file={file} refresh={refresh} locked={sealed.has(file.sha256)} label="查看原件"/>}<fieldset className="material-controls" disabled={sealed.has(file.sha256)}><RoleSelect file={file} refresh={refresh} /><InvoiceReview file={file} refresh={refresh} />
        {needsProductName(file) && <ProductNameAction file={file} locked={sealed.has(file.sha256)} jobs={titleJobs} />}
        <button className="text-button danger" aria-label={'删除 ' + file.original_name} onClick={() => setPending([file])}>删除</button></fieldset></div>
    </div>)}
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
