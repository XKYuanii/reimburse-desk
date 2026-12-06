import { MaterialPicker, type SlotRole } from './components/MaterialPicker'
import { AttachmentScope } from './components/AttachmentScope'
import { RoleSelect } from './components/RoleSelect'
import { useEffect, useState } from 'react'
import { ProgressControl } from './components/ProgressControl'
import { canPreview, displayClaim, amountLabel, attachmentPath, categoryNames, errorText, expensePath, get, issues, money, mutate, roleNames, type Expense, type SourceFile } from './api'
import { FileInfo, InvoiceReview, MaterialRecognitionBanner, MaterialRecognitionControls, needsProductName, ProductNameAction, RecognitionNotes, requiresProductNamePng, useHasRecognitionStrip, type ProductNameJobs } from './materials'
import { Icon, Modal, OriginalPreview, Status } from './ui'
import { ReasonPreviewButton } from './ItineraryEditor'

function Thumbnail({ file, refresh, locked, itemId, candidate }: { file: SourceFile; refresh: () => Promise<void>; locked: boolean; itemId?: string; candidate?:boolean }) {
  return canPreview(file) && file.format!=='pdf'
    ? <OriginalPreview file={file} refresh={refresh} locked={locked} itemId={itemId} candidate={candidate} label={'查看原图：' + file.original_name} thumbnail /> : null
}

function LinkedAttachmentRow({
  item,
  link,
  file,
  locked,
  busy,
  recognizing,
  titleJobs,
  refresh,
  onAdjust,
  onDetach,
  onSplit,
}: {
  item: Expense
  link: Expense['attachments'][number]
  file: SourceFile
  locked: boolean
  busy: boolean
  recognizing: boolean
  titleJobs: ProductNameJobs
  refresh: () => Promise<void>
  onAdjust: () => void
  onDetach: () => void
  onSplit: () => void
}) {
  const hasStrip = useHasRecognitionStrip(file, recognizing)
  return <div className="material-row detail-attachment-row">
    <FileInfo file={file} recognizing={false} refresh={refresh} locked={locked || item.sealed}
      notes={hasStrip ? null : undefined} />
    <Thumbnail file={file} refresh={refresh} locked={locked} itemId={item.id} />
    <div className="file-meta"><b>{money(file.amount_cents)}</b>
      <small>{link.transaction_id === null ? '本事项共用' : '第' + (item.transactions.findIndex(t => t.id === link.transaction_id) + 1) + '笔交易'}</small>
      <small>{roleNames[file.role]} · {file.event_date || '日期未知'}</small>
    </div>
    <div className="actions attachment-actions">
      <fieldset className="material-controls" disabled={busy || locked}>
        <RoleSelect file={file} refresh={refresh} />
        <InvoiceReview file={file} refresh={refresh} />
        <MaterialRecognitionControls file={file} locked={busy || locked || recognizing} refresh={refresh} />
        {needsProductName(file) && requiresProductNamePng(file) && <ProductNameAction file={file} jobs={titleJobs} locked={locked} />}
      </fieldset>
      {file.format === 'pdf' && <OriginalPreview file={file} refresh={refresh} locked={locked} itemId={item.id} label="查看原件" />}
      {file.role === 'itinerary' && link.derived && <ReasonPreviewButton link={link} />}
      {(item.transactions.length > 1 || ['invoice', 'detail', 'itinerary'].includes(file.role)) &&
        <button className="text-button" disabled={busy || item.sealed} onClick={onAdjust}>调整材料归属</button>}
      <button className="text-button muted" disabled={busy || item.sealed} onClick={onDetach}>解除关联</button>
      {item.attachments.length > 1 && <button className="text-button" disabled={busy || item.sealed} onClick={onSplit}>拆出原件</button>}
    </div>
    <MaterialRecognitionBanner file={file} refresh={refresh} locked={locked || item.sealed} recognizing={recognizing} />
  </div>
}

export function ExpenseDetail({ item, items, recognizing, onDelete, files, refresh, edit, editReason, notify, onExport, reviewAmount, titleJobs }: {
  reviewAmount:()=>void; titleJobs:ProductNameJobs
  editReason: (item: Expense) => void
  items: Expense[]; recognizing: ReadonlySet<string>; onDelete: (item: Expense) => void
  onExport: (ids:string[],reviewed?:Expense[])=>Promise<void>; item: Expense; files: SourceFile[]; refresh: () => Promise<void>; edit: () => void; notify: (message: string) => void
}) {
  const [candidates, setCandidates] = useState<SourceFile[]>([])
  const [loading, setLoading] = useState(true)
  const [candidateError, setCandidateError] = useState('')
  const [retry, setRetry] = useState(0)
  const [picker, setPicker] = useState<SlotRole | null>(null)
  const [adjust, setAdjust] = useState('')
  const [showIgnored, setShowIgnored] = useState(false)
  const [ignored, setIgnored] = useState<SourceFile[]>([])
  const [busy, setBusy] = useState(false)
  const [error, setError] = useState('')
  const [merge,setMerge] = useState<string | null>(null)
  const [mergeError,setMergeError] = useState('')
  const path = expensePath(item.id)
  async function run(action: () => Promise<void>) {
    setBusy(true); setError('')
    try { await action(); await refresh() } catch (e) { setError(errorText(e)) } finally { setBusy(false) }
  }
  useEffect(() => {
    const abort = new AbortController()
    setLoading(true); setCandidateError('')
    Promise.all([get<SourceFile[]>(path + '/candidates', abort.signal),
      showIgnored ? get<SourceFile[]>(path + '/ignored-candidates', abort.signal) : Promise.resolve([])])
      .then(([data, hidden]) => { if (!abort.signal.aborted) { setCandidates(data); setIgnored(hidden) } })
      .catch(e => { if (!abort.signal.aborted) setCandidateError(errorText(e)) })
      .finally(() => { if (!abort.signal.aborted) setLoading(false) })
    return () => abort.abort()
  }, [item, path, retry, showIgnored])
  const adjustedLink = item.attachments.find(a => a.sha256 === adjust)
  const adjustedFile = files.find(f => f.sha256 === adjust)
  async function ignore(digest: string, hidden: boolean) {
    await run(async () => {
      await mutate(path + '/ignored-candidates/' + digest, hidden ? 'PUT' : 'DELETE')
      setRetry(n => n + 1)
    })
  }
  async function changeLink(digest: string, attach: boolean) {
    setBusy(true); setError('')
    try {
      const role = files.find(file=>file.sha256===digest)?.role
      const response = await mutate(attachmentPath(item.id, digest), attach ? 'PUT' : 'DELETE',
        attach && role && role !== 'other' ? {expected_role: role} : undefined)
      const removed = !attach && response.headers.get('X-Expense-Removed') === '1'
      await refresh()
      if (removed && typeof location !== 'undefined') {
        location.hash = 'board'
        notify('已解除关联，空自动事项已自动移除')
      } else {
        notify(attach ? '已确认关联材料' : '已解除材料关联')
      }
    } catch (e) { setError(errorText(e)) } finally { setBusy(false) }
  }
  const mergeable = items.filter(other=>other.id !== item.id && !other.sealed)
  const itinerary = item.category === 'transport' && files.some(f => f.role === 'itinerary' && item.attachments.some(a => a.sha256 === f.sha256))
  async function mergeItems() {
    if (busy || !merge || !mergeable.some(other=>other.id===merge)) return
    setBusy(true); setMergeError('')
    try {
      await mutate('/expenses/merge','POST',{expense_ids:[item.id,merge]})
      setMerge(null); notify('已合并事项')
    } catch (e) { setMergeError(errorText(e)); setMerge('') }
    finally { await refresh(); setBusy(false) }
  }
  return <>
    <div className="page-heading"><div><a className="back-link" href="#board"><Icon name="back" size={14} />返回工作台</a><h1>{item.title}</h1></div>
      <div className="actions"><button className="btn secondary danger" disabled={busy} onClick={()=>onDelete(item)}>删除</button>
        <button className="btn secondary" disabled={item.sealed} onClick={edit}><Icon name="edit" size={16} />编辑事项</button><ProgressControl items={[item]} refresh={refresh}/><button className="btn primary" disabled={busy} onClick={()=>void run(()=>onExport([item.id]))}><Icon name="download" size={16}/>导出</button></div></div>
    <section className="card detail-summary"><div className="detail-facts"><div><small>申报金额</small><strong className="detail-money">{money(displayClaim(item))}</strong><small>{amountLabel(item)}</small><button className="text-button" disabled={item.sealed} onClick={reviewAmount}>核对金额</button></div>
      <div><small>分类</small><b>{categoryNames[item.category]}</b></div><div><small>发生日期</small><b>{item.expense_date || '未填写'}</b></div>
      <div><small>事项状态</small><Status item={item} /></div></div>
      {issues(item) && <p className="issue">{issues(item)}</p>}<p className="reason">
        <b>{item.category === 'transport' ? '出行事由' : '报销事由'}</b> {item.reason || '未填写'}
        {item.category === 'transport' && !item.sealed && <button className="text-button" onClick={() => editReason(item)}>
          {item.reason ? '编辑' : '填写'}</button>}</p>
      <button className="text-button jump-originals" onClick={()=>{
        const pane = document.getElementById('expense-originals')
        pane?.focus({preventScroll:true}); pane?.scrollIntoView({block:'start'})
      }}>对比原件</button>
      {!item.sealed && mergeable.length > 0 && <button className="text-button" disabled={busy}
        onClick={()=>{setMergeError('');setMerge('')}}>合并其他事项</button>}
    </section>
    {(item.transactions.length > 1 || itinerary) && <section className="card"><div className="section-head"><h2>消费交易 <span className="count">{item.transactions.length}</span></h2>
      </div>
      {item.transactions.map(t => <div className="transaction-row" key={t.id}><div><b>{t.title}</b>
        <small>{t.source_hashes.length} 份原件 · 本笔计入实付 {money(t.paid_cents)} · 原凭证实付 {money(t.original_paid_cents)} · 票面 {money(t.invoice_cents)}</small></div>
        {item.transactions.length > 1 && <button className="text-button" disabled={busy || item.sealed} onClick={() => void run(async () => {
          await mutate(path + '/transactions/' + t.id + '/split', 'POST'); notify('已拆出为新事项')
        })}>拆出交易</button>}</div>)}
    </section>}
    {error && <p className="error" role="alert">{error}</p>}
    <section className="card" id="linked-materials"><div className="section-head"><h2>已关联材料 <span className="count">{item.attachments.length}</span></h2></div>
      {item.attachments.map(link => {
        const file = files.find(f => f.sha256 === link.sha256)
        const locked = items.some(i=>i.sealed && i.attachments.some(a=>a.sha256===link.sha256))
        return file && <LinkedAttachmentRow
          key={link.sha256}
          item={item}
          link={link}
          file={file}
          locked={locked}
          busy={busy}
          recognizing={recognizing.has(file.sha256)}
          titleJobs={titleJobs}
          refresh={refresh}
          onAdjust={() => setAdjust(file.sha256)}
          onDetach={() => void changeLink(file.sha256, false)}
          onSplit={() => void run(async () => { await mutate(attachmentPath(item.id, file.sha256) + '/split', 'POST'); notify('已拆出原件') })}
        />
      })}
      {!item.attachments.length && <p className="empty-text">尚未关联材料，请核对下方候选或从材料库选择。</p>}
      <button className="btn secondary" disabled={busy || item.sealed} onClick={() => setPicker(
        (item.category === 'transport' ? ['invoice','itinerary','payment'] as const : ['payment','detail','invoice'] as const)
          .find(role => !files.some(f => f.role === role && item.attachments.some(a => a.sha256 === f.sha256))) ?? 'detail'
      )}><Icon name="link" size={15} />从材料库关联</button>
      {picker && <MaterialPicker itemId={item.id} initialRole={picker} refresh={refresh} notify={notify} close={() => setPicker(null)} />}
      {adjustedLink && adjustedFile && <AttachmentScope item={item} link={adjustedLink} file={adjustedFile}
        refresh={refresh} close={() => setAdjust('')} />}
    </section>
    <section className="card"><div className="section-head"><h2>待确认候选材料</h2></div>
      <p className="hint inset">系统按发生日期与申报金额推荐，确认后才会关联。</p>
      {loading ? <p className="empty-text">正在查询候选…</p> : candidateError ? <p className="error inset" role="alert">{candidateError} <button className="text-button" onClick={() => setRetry(n => n + 1)}>重试</button></p> :
        candidates.length ? candidates.map(f => <div className="comparison" key={f.sha256}>
          <div><small>本事项</small><strong>{item.title}</strong><span>{money(displayClaim(item))} · {item.expense_date}</span></div>
          <div className="candidate-file"><Thumbnail file={f} candidate itemId={item.id} refresh={refresh} locked={items.some(i=>i.sealed && i.attachments.some(a=>a.sha256===f.sha256))}/>
            <div><small>候选 · {roleNames[f.role]}</small><strong>{f.item_title || roleNames[f.role]}</strong><small>原文件 · {f.original_name}</small><span>{money(f.amount_cents)} · {f.event_date}</span>
              <RecognitionNotes file={f} /></div></div>
          <div className="actions"><button className="btn secondary" disabled={busy || item.sealed} onClick={() => void changeLink(f.sha256, true)}>确认关联</button>
            <button className="text-button" disabled={busy || item.sealed} onClick={() => void ignore(f.sha256, true)}>忽略</button></div></div>) :
          <p className="empty-text">{item.expense_date ? '暂无同日同金额的待确认材料。' : '填写事项发生日期后即可获取推荐。'}</p>}
      <button className="text-button" aria-expanded={showIgnored} onClick={() => setShowIgnored(!showIgnored)}>
        {showIgnored ? '收起已忽略候选' : '查看已忽略候选'}</button>
      {showIgnored && !loading && !candidateError && (ignored.length ? ignored.map(f => <div className="transaction-row" key={f.sha256}>
        <span>{f.original_name}</span><button className="text-button" disabled={busy || item.sealed}
          onClick={() => void ignore(f.sha256, false)}>恢复推荐</button></div>) : <p className="empty-text">没有已忽略的候选材料</p>)}
    </section>
    {merge !== null && <Modal title="合并其他事项" busy={busy} onClose={()=>setMerge(null)}>
      <div className="form-body"><p>保留「{item.title}」，将所选事项的交易和材料并入其中。</p>
        <label>并入事项<select value={merge} disabled={busy} onChange={e=>setMerge(e.target.value)}>
          <option value="">选择事项</option>{mergeable.map(other=><option key={other.id} value={other.id}>{other.title}</option>)}</select></label>
        {mergeError && <p className="error" role="alert">{mergeError}</p>}</div>
      <div className="modal-foot"><button className="btn secondary" data-initial-focus disabled={busy} onClick={()=>setMerge(null)}>取消</button>
        <button className="btn primary" disabled={busy || item.sealed || !mergeable.some(other=>other.id===merge)} onClick={()=>void mergeItems()}>确认合并</button></div></Modal>}
  </>
}
