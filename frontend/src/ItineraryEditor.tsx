import { useEffect, useState, type FormEvent } from 'react'
import { attachmentPath, errorText, expensePath, mutate, request, type Attachment, type Expense, type Mode, type SourceFile } from './api'
import { openDerivedCopy } from './desktop/bridge'
import { Modal, OpenPreviewFile } from './ui'

export function commonReasons(items: Expense[]) {
  const counts = new Map<string, number>()
  for (const item of [...items].reverse()) {
    const reason = item.reason.trim()
    if (item.category === 'transport' && reason) counts.set(reason, (counts.get(reason) ?? 0) + 1)
  }
  return [...counts.keys()].sort((a, b) => counts.get(b)! - counts.get(a)!).slice(0, 3)
}

export async function saveItineraryReason(item: Expense, trips: SourceFile[], reason: string, mode: Mode, refresh: () => Promise<void>) {
  await mutate(expensePath(item.id) + '/itineraries/reason', 'POST', {
    reason: reason.trim(), expected_reason: item.reason, mode, expected_itineraries: trips.map(f => f.sha256)
  })
  await refresh()
}

function ReasonPreview({ link, close }: { link: Attachment; close: () => void }) {
  const [url, setUrl] = useState('')
  const [error, setError] = useState('')
  const hash = link.derived!.sha256
  const path = attachmentPath(link.expense_id, link.sha256) + '/preview?copy_hash=' + hash
  useEffect(() => {
    const abort = new AbortController()
    let objectUrl = ''
    request(path, { signal: abort.signal }).then(r => r.blob()).then(blob => {
      if (!abort.signal.aborted) {
        objectUrl = URL.createObjectURL(blob)
        setUrl(objectUrl)
      }
    }).catch(e => { if (!abort.signal.aborted) setError(errorText(e)) })
    return () => { abort.abort(); if (objectUrl) URL.revokeObjectURL(objectUrl) }
  }, [path])
  return <Modal title="事由文件" wide onClose={close}><div className="batch-preview">
    {url ? <><div className="preview-head"><OpenPreviewFile url={url} label="单独打开"
      open={() => openDerivedCopy(link.expense_id, link.sha256, hash)} /></div>
      <iframe title="事由文件预览" src={url + '#toolbar=0&navpanes=0&view=FitH'} /></> :
      error ? <p className="error" role="alert">{error}</p> : <p role="status">正在读取事由文件…</p>}
  </div></Modal>
}

export function ReasonPreviewButton({ link }: { link: Attachment }) {
  const [open, setOpen] = useState(false)
  return <><button type="button" className="text-button" onClick={() => setOpen(true)}>查看事由文件</button>
    {open && link.derived && <ReasonPreview key={link.derived.sha256} link={link} close={() => setOpen(false)} />}</>
}

export function ItineraryEditor({ item, trips, items, close, saved }: {
  item: Expense; trips: SourceFile[]; items: Expense[]; close: () => void; saved: () => Promise<void>
}) {
  const [reason, setReason] = useState(item.reason)
  const pdfOnly = trips.every(f => f.format === 'pdf')
  const [mode, setMode] = useState<Mode>(() => !pdfOnly || item.attachments.some(a => a.derived?.mode === 'standalone')
    ? 'standalone' : 'overlay')
  const [busy, setBusy] = useState(false)
  const [error, setError] = useState('')
  const choices = commonReasons(items)
  const preview = item.attachments.find(a => a.derived)
  async function submit(event: FormEvent) {
    event.preventDefault()
    if (busy || !reason.trim()) return
    setBusy(true)
    setError('')
    try {
      await saveItineraryReason(item, trips, reason, mode, saved)
      close()
    } catch (e) { setError(errorText(e)) } finally { setBusy(false) }
  }
  return <Modal title="出行事由" onClose={close} busy={busy}><form onSubmit={submit}>
    <fieldset className="form-body reason-form" disabled={busy}>
      <label>{item.title}<textarea data-initial-focus aria-label="出行事由" rows={3} maxLength={4000}
        value={reason} onChange={e => setReason(e.target.value)} /></label>
      {choices.length > 0 && <div className="tags" aria-label="常用事由">{choices.map(text =>
        <button key={text} type="button" title={text} aria-pressed={reason === text} onClick={() => setReason(text)}>{text}</button>)}</div>}
      {trips.length ? <fieldset className="modes"><legend>交付方式</legend>
        <label className="check-row"><input type="radio" name="reason-mode" disabled={!pdfOnly} checked={mode === 'overlay'}
          onChange={() => setMode('overlay')} />写入行程单</label>
        <label className="check-row"><input type="radio" name="reason-mode" checked={mode === 'standalone'}
          onChange={() => setMode('standalone')} />生成独立说明 PDF</label>
        <small aria-live="polite">{mode === 'standalone' ? '导出原件并附出行事由说明。' : '事由写入行程单 PDF，文件名沿用交易名称。'}</small>
      </fieldset> : <small>关联行程单后可生成事由文件。</small>}
      {preview && <div><ReasonPreviewButton link={preview} /></div>}
      {error && <p className="error" role="alert">{error}</p>}
    </fieldset><div className="modal-foot">
      <button className="btn secondary" type="button" disabled={busy} onClick={close}>取消</button>
      <button className="btn primary" disabled={busy || !reason.trim()}>{busy ? '保存中…' : '保存'}</button>
    </div></form></Modal>
}
