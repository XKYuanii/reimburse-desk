import { useEffect, useState } from 'react'
import { amountLabel, attachmentPath, categoryNames, errorText, expensePath, request, type Copy, get, issues, money, mutate, roleNames, type Expense, type SourceFile } from './api'
import { FileInfo, InvoiceReview, RoleSelect, RecognitionNotes } from './materials'
import { Icon, Modal, OpenPreviewFile, OriginalPreview, Status } from './ui'
import { ItineraryEditor } from './ItineraryEditor'

import { openDerivedCopy } from './desktop/bridge'

function Thumbnail({ file }: { file: SourceFile }) {
  return ['jpg', 'jpeg', 'png', 'webp', 'gif'].includes(file.format.toLowerCase())
    ? <OriginalPreview digest={file.sha256} label={'查看原图：' + file.original_name} thumbnail /> : null
}

export function ExpenseDetail({ item, items, recognizing, onDelete, files, refresh, edit, notify, onExport }: {
  items: Expense[]; recognizing: ReadonlySet<string>; onDelete: (item: Expense) => void
  onExport: (ids:string[])=>Promise<void>; item: Expense; files: SourceFile[]; refresh: () => Promise<void>; edit: () => void; notify: (message: string) => void
}) {
  const [candidates, setCandidates] = useState<SourceFile[]>([])
  const [loading, setLoading] = useState(true)
  const [candidateError, setCandidateError] = useState('')
  const [retry, setRetry] = useState(0)
  const [manual, setManual] = useState('')
  const [busy, setBusy] = useState(false)
  const [error, setError] = useState('')
  const [merge,setMerge] = useState<string | null>(null)
  const [mergeError,setMergeError] = useState('')
  const [editingFile, setEditingFile] = useState('')
  const [previews, setPreviews] = useState<{name: string; url: string; digest: string; copyHash: string}[]>([])
  useEffect(() => () => previews.forEach(p => URL.revokeObjectURL(p.url)), [previews])
  const path = expensePath(item.id)
  async function run(action: () => Promise<void>) {
    setBusy(true); setError('')
    try { await action(); await refresh() } catch (e) { setError(errorText(e)) } finally { setBusy(false) }
  }
  async function generate() {
    const copies: Record<string, Copy> = await (await mutate(path + '/itineraries/reason', 'POST',
      {expected_reason: item.reason})).json()
    const next = []
    try {
      for (const [digest, copy] of Object.entries(copies)) {
        const pdf = await (await request(attachmentPath(item.id, digest) + '/preview?copy_hash=' + copy.sha256)).blob()
        next.push({digest, copyHash: copy.sha256, name: files.find(f => f.sha256 === digest)?.original_name || '行程单', url: URL.createObjectURL(pdf)})
      }
      setPreviews(next)
    } catch (e) { next.forEach(p => URL.revokeObjectURL(p.url)); throw e }
  }
  useEffect(() => {
    const abort = new AbortController()
    setLoading(true); setCandidateError('')
    get<SourceFile[]>(path + '/candidates', abort.signal)
      .then(data => { if (!abort.signal.aborted) setCandidates(data) })
      .catch(e => { if (!abort.signal.aborted) setCandidateError(errorText(e)) })
      .finally(() => { if (!abort.signal.aborted) setLoading(false) })
    return () => abort.abort()
  }, [item, path, retry])
  const available = files.filter(file => !item.attachments.some(a => a.sha256 === file.sha256))
  const editingLink = item.attachments.find(a => a.sha256 === editingFile)
  const source = files.find(f => f.sha256 === editingFile)
  async function changeLink(digest: string, attach: boolean) {
    setBusy(true); setError('')
    try {
      const role = files.find(file=>file.sha256===digest)?.role
      await mutate(attachmentPath(item.id, digest), attach ? 'PUT' : 'DELETE',
        attach && role && role !== 'other' ? {expected_role: role} : undefined)
      setManual('')
      await refresh()
      notify(attach ? '已确认关联材料' : '已解除材料关联')
    } catch (e) { setError(errorText(e)) } finally { setBusy(false) }
  }
  const mergeable = items.filter(other=>other.id !== item.id && !other.sealed)
  const itinerary = item.category === 'transport' && item.transactions.some(t => t.roles.includes('itinerary'))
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
    <div className="page-heading"><div><a className="back-link" href="#board"><Icon name="back" size={14} />报销单</a><h1>{item.title}</h1></div>
      <div className="actions"><button type="button" className="icon-button more-actions" popoverTarget="expense-actions" aria-label="更多事项操作" title="更多事项操作">···</button>
        <div id="expense-actions" popover="auto" className="expense-menu">
        <button popoverTarget="expense-actions" popoverTargetAction="hide" disabled={busy} onClick={() => void run(async () => {
        await mutate(path + '/seal', 'PUT', {sealed: !item.sealed})
      })}>{item.sealed ? '解封事项' : '封板事项'}</button>
</div>
        <button className="btn secondary danger" disabled={busy || item.sealed} onClick={()=>onDelete(item)}>删除</button>
        <button className="btn secondary" disabled={item.sealed} onClick={edit}><Icon name="edit" size={16} />编辑事项</button><button className="btn primary" disabled={busy} onClick={()=>void run(()=>onExport([item.id]))}><Icon name="download" size={16}/>导出</button></div></div>
    <section className="card detail-summary"><div className="detail-facts"><div><small>申报金额</small><strong className="detail-money">{money(item.amount_source === 'pending' ? null : item.claim_amount_cents)}</strong><small>{amountLabel(item)}</small></div>
      <div><small>分类</small><b>{categoryNames[item.category]}</b></div><div><small>发生日期</small><b>{item.expense_date || '未填写'}</b></div>
      <div><small>齐套状态</small><Status item={item} /></div></div>
      {issues(item) && <p className="issue">{issues(item)}</p>}<p className="reason"><b>报销事由</b> {item.reason || '未填写'}</p>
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
      {itinerary &&
        <div className="bundle-foot"><span>{item.reason || '请先编辑事项，填写统一事由'}</span><button className="btn secondary" disabled={busy || !item.reason || item.sealed}
          onClick={() => void run(generate)}>统一写事由并预览</button></div>}</section>}
    {previews.length > 0 && <Modal title="行程单批量预览" wide onClose={() => setPreviews([])}>
      {previews.map(p => <div className="batch-preview" key={p.url}><div className="preview-head"><b>{p.name}</b><OpenPreviewFile url={p.url} label="单独打开"
        open={()=>openDerivedCopy(item.id,p.digest,p.copyHash)}/></div><iframe title={p.name} src={p.url + '#toolbar=0&navpanes=0&view=FitH'} /></div>)}</Modal>}
    {error && <p className="error" role="alert">{error}</p>}
    <section className="card" id="linked-materials"><div className="section-head"><h2>已关联材料 <span className="count">{item.attachments.length}</span></h2></div>
      {item.attachments.map(link => {
        const file = files.find(f => f.sha256 === link.sha256)
        return file && <div key={link.sha256} className="material-row"><FileInfo file={file} recognizing={recognizing.has(file.sha256)} />
          <Thumbnail file={file} />
          <div className="file-meta"><b>{money(file.amount_cents)}</b><small>{roleNames[file.role]} · {file.event_date || '日期未知'}</small></div>
          <div className="actions attachment-actions"><fieldset disabled={busy || item.sealed}>
            <RoleSelect file={file} refresh={refresh}/>{(file.role === 'invoice' || file.role === 'other') && <InvoiceReview file={file} refresh={refresh}/>}</fieldset>{file.format === 'pdf' && <OriginalPreview digest={file.sha256} label="查看原件" />}
            {item.category === 'transport' && file.format === 'pdf' && file.role === 'itinerary' &&
              <button className="text-button" disabled={item.sealed && !link.derived} onClick={() => setEditingFile(file.sha256)}>{link.derived ? '预览事由副本' : '编辑行程事由'}</button>}
            <button className="text-button muted" disabled={busy || item.sealed} onClick={() => void changeLink(file.sha256, false)}>解除关联</button>{item.attachments.length > 1 && <button className="text-button" disabled={busy || item.sealed} onClick={() => void run(async () => { await mutate(attachmentPath(item.id, file.sha256) + '/split', 'POST'); notify('已拆出原件') })}>拆出原件</button>}</div>
        </div>
      })}
      {!item.attachments.length && <p className="empty-text">尚未关联材料，请核对下方候选或从材料库选择。</p>}
      <div className="manual"><label>从材料库选择<select disabled={busy || item.sealed} value={manual} onChange={e => setManual(e.target.value)}>
        <option value="">选择待关联材料</option>{available.map(f => <option key={f.sha256} value={f.sha256}>{f.item_title ? f.item_title + ' · ' : ''}{roleNames[f.role]} · {f.original_name} · {money(f.amount_cents)} · {f.event_date || '日期未知'}</option>)}</select></label>
        <button className="btn secondary" disabled={!manual || busy || item.sealed} onClick={() => void changeLink(manual, true)}><Icon name="link" size={15} />确认关联</button></div>
    </section>
    <section className="card"><div className="section-head"><h2>待确认候选材料</h2></div>
      <p className="hint inset">系统按发生日期与申报金额推荐，确认后才会关联。</p>
      {loading ? <p className="empty-text">正在查询候选…</p> : candidateError ? <p className="error inset" role="alert">{candidateError} <button className="text-button" onClick={() => setRetry(n => n + 1)}>重试</button></p> :
        candidates.length ? candidates.map(f => <div className="comparison" key={f.sha256}>
          <div><small>本事项</small><strong>{item.title}</strong><span>{money(item.claim_amount_cents)} · {item.expense_date}</span></div>
          <div className="candidate-file"><Thumbnail file={f} />
            <div><small>候选 · {roleNames[f.role]}</small><strong>{f.item_title || roleNames[f.role]}</strong><small>原文件 · {f.original_name}</small><span>{money(f.amount_cents)} · {f.event_date}</span>
              <RecognitionNotes file={f} /></div></div>
          <button className="btn secondary" disabled={busy} onClick={() => void changeLink(f.sha256, true)}>确认关联</button></div>) :
          <p className="empty-text">{item.expense_date ? '暂无同日同金额的待确认材料。' : '填写事项发生日期后即可获取推荐。'}</p>}
    </section>
    {editingLink && source && <ItineraryEditor item={item} link={editingLink} file={source} close={() => { setEditingFile(''); void refresh() }} />}
    {merge !== null && <Modal title="合并其他事项" busy={busy} onClose={()=>setMerge(null)}>
      <div className="form-body"><p>保留「{item.title}」，将所选事项的交易和材料并入其中。</p>
        <label>并入事项<select value={merge} disabled={busy} onChange={e=>setMerge(e.target.value)}>
          <option value="">选择事项</option>{mergeable.map(other=><option key={other.id} value={other.id}>{other.title}</option>)}</select></label>
        {mergeError && <p className="error" role="alert">{mergeError}</p>}</div>
      <div className="modal-foot"><button className="btn secondary" data-initial-focus disabled={busy} onClick={()=>setMerge(null)}>取消</button>
        <button className="btn primary" disabled={busy || item.sealed || !mergeable.some(other=>other.id===merge)} onClick={()=>void mergeItems()}>确认合并</button></div></Modal>}
  </>
}
