import { useEffect, useState } from 'react'
import { attachmentPath, errorText, money, mutate, type Attachment, type Expense, type SourceFile } from '../api'
import { Modal } from '../ui'

export function AttachmentScope({item, file, link, refresh, close}: {
  item: Expense; file: SourceFile; link: Attachment; refresh: () => Promise<void>; close: () => void
}) {
  const [target, setTarget] = useState(link.transaction_id ?? '')
  const [preview, setPreview] = useState<{target: string; item: Expense} | null>(null)
  const [error, setError] = useState('')
  const [busy, setBusy] = useState(false)
  const path = attachmentPath(item.id, file.sha256) + '/scope'
  const changed = target !== (link.transaction_id ?? '')
  useEffect(() => {
    let active = true
    setPreview(null); setError('')
    if (changed) {
      mutate(path + '?preview=true', 'PUT', {transaction_id: target || null, expected_transaction_id: link.transaction_id})
        .then(r => r.json()).then(data => { if (active) setPreview({target, item: data}) })
        .catch(e => { if (active) setError(errorText(e)) })
    }
    return () => { active = false }
  }, [path, target, link.transaction_id, changed, item.amount_version])
  async function save() {
    setBusy(true)
    try {
      await mutate(path, 'PUT', {transaction_id: target || null, expected_transaction_id: link.transaction_id})
      await refresh(); close()
    } catch (e) { setError(errorText(e)) } finally { setBusy(false) }
  }
  return <Modal title="调整材料归属" onClose={close} busy={busy}><div className="form-body"><strong>{file.original_name}</strong>
    <label>材料归属<select value={target} disabled={busy} onChange={e => setTarget(e.target.value)}>
      {['detail','invoice','itinerary'].includes(file.role) && <option value="">本事项共用</option>}
      {item.transactions.map((t, i) => <option key={t.id} value={t.id}>第{i + 1}笔 · {t.title} · {money(t.original_paid_cents)}</option>)}
    </select></label>
    {preview && preview.target === target && <p role="status">调整后可计入金额 {preview.item.confirmed_amount_cents == null ? '待核对' : money(preview.item.confirmed_amount_cents)}
      {preview.item.payment_warning && ' · ' + preview.item.payment_warning}</p>}
    {error && <p role="alert" className="error">{error}</p>}</div>
    <div className="modal-foot"><button className="btn secondary" onClick={close} disabled={busy}>取消</button>
      <button className="btn primary" disabled={busy || !changed || preview?.target !== target} onClick={() => void save()}>保存归属</button></div></Modal>
}
