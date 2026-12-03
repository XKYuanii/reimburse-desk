import { useEffect, useState } from 'react'
import { attachmentPath, canPreview, errorText, expensePath, get, money, mutate, roleNames, type Role, type SourceFile } from '../api'
import { FileOriginal, Modal, OriginalPreview } from '../ui'

export type SlotRole = Exclude<Role, 'other'>
type Option = { file: SourceFile; draft_title: string | null }

export function pickerRows(options: Option[], role: SlotRole, more: boolean, search: string) {
  const query = search.trim().toLowerCase()
  return options.filter(({file, draft_title}) => {
    const matchesRole = file.role === role && !file.role_review_required
    return matchesRole !== more && [file.original_name, file.item_title, file.merchant, file.order_no,
      file.invoice?.invoice_no, draft_title, roleNames[file.role]].join(' ').toLowerCase().includes(query)
  })
}

export function MaterialPicker({itemId, initialRole, refresh, close}: {
  itemId: string; initialRole: SlotRole; refresh: () => Promise<void>; close: () => void
}) {
  const [original, setOriginal] = useState<SourceFile | null>(null)
  const [role, setRole] = useState(initialRole)
  const [more, setMore] = useState(false)
  const [search, setSearch] = useState('')
  const [options, setOptions] = useState<Option[]>([])
  const [seen, setSeen] = useState(new Set<string>())
  const [busy, setBusy] = useState(false)
  const [error, setError] = useState('')
  const [loadError,setLoadError] = useState('')
  const [loading, setLoading] = useState(true)
  const [revision, setRevision] = useState(0)
  useEffect(() => {
    const abort = new AbortController()
    setLoadError(''); setLoading(true)
    setOptions([])
    get<Option[]>(expensePath(itemId) + '/material-options', abort.signal)
      .then(rows => { if (!abort.signal.aborted) setOptions(rows) })
      .catch(e => { if (!abort.signal.aborted) setLoadError(errorText(e)) })
      .finally(() => { if (!abort.signal.aborted) setLoading(false) })
    return () => abort.abort()
  }, [itemId, revision])
  async function attach(file: SourceFile) {
    setBusy(true); setError('')
    try {
      await mutate(attachmentPath(itemId, file.sha256), 'PUT', {
        expected_role: file.role, expected_role_version: file.role_version ?? 0, target_role: role,
      })
      await refresh()
      close()
    } catch (e) { setError(errorText(e)); setRevision(n => n + 1) }
    finally { setBusy(false) }
  }
  const rows = pickerRows(options, role, more, search)
  return <Modal title="材料选择器" wide onClose={close} busy={busy}><div className="form-body">
    <div className="form-grid"><label>关联角色<select value={role} disabled={busy} onChange={e => setRole(e.target.value as SlotRole)}>
      {(['payment','detail','invoice','itinerary'] as const).map(r => <option key={r} value={r}>{roleNames[r]}</option>)}
    </select></label><label>搜索材料<input data-initial-focus value={search} onChange={e => setSearch(e.target.value)} /></label></div>
    <div><button type="button" className="btn secondary" aria-pressed={more} onClick={() => setMore(!more)}>{more ? '返回同角色材料' : '更多材料'}</button></div>
    {error && <p role="alert" className="error">{error}</p>}
    {loading ? <p role="status">正在读取材料…</p> : loadError ? <p className="error" role="alert">{loadError} <button type="button" className="text-button" onClick={()=>setRevision(n=>n+1)}>重试</button></p> : rows.length ? rows.map(({file, draft_title}) => {
      const key = file.sha256 + '/' + file.role_version
      return <div className="picker-row" key={key}><div><strong>{file.item_title || file.original_name}</strong>
        <small>{file.item_title && file.original_name + ' · '}{roleNames[file.role]}{file.role_review_required && '（待确认）'} · {money(file.amount_cents)}</small>
        <small>{draft_title ? '来自自动草稿 · ' + draft_title : '未使用'}</small></div>
        <div className="actions">{canPreview(file) ?
          <span onClickCapture={() => setSeen(new Set(seen).add(key))}><OriginalPreview candidate itemId={itemId} file={file} label="查看原件" locked refresh={refresh} /></span> :
          <button className="text-button" onClick={() => setOriginal(file)}>查看原件</button>}
        <button className="btn secondary" disabled={busy || (more && !seen.has(key))} onClick={() => void attach(file)}>
          {more ? '作为' + roleNames[role] + '关联' : '确认关联'}</button></div></div>
    }) : <p className="empty-text">没有符合条件的材料</p>}
    {original && <FileOriginal file={original} close={viewed => {
      if (viewed) setSeen(new Set(seen).add(original.sha256 + '/' + original.role_version))
      setOriginal(null)
    }} />}
  </div></Modal>
}
