import { useEffect, useState } from 'react'
import { attachmentPath, canPreview, errorText, expensePath, get, money, mutate, roleNames, type Role, type SourceFile } from '../api'
import { FileOriginal, Modal, OriginalPreview } from '../ui'

export type SlotRole = Exclude<Role, 'other'>
export interface MaterialOption {
  file: SourceFile
  draft_title: string | null
  owner_ids?: string[]
  owner_titles?: string[]
}

function optionOwners(option: MaterialOption): { ids: string[]; titles: string[] } {
  const ids = option.owner_ids ?? []
  const titles = option.owner_titles?.length ? option.owner_titles : (option.draft_title ? [option.draft_title] : [])
  return { ids, titles }
}

export function pickerRows(options: MaterialOption[], role: SlotRole, search: string): MaterialOption[] {
  const query = search.trim().toLowerCase()
  const filtered = options.filter(opt => {
    const { file } = opt
    const { titles } = optionOwners(opt)
    return !query || [
      file.original_name,
      file.item_title,
      file.merchant,
      file.order_no,
      file.invoice?.invoice_no,
      ...titles,
      roleNames[file.role],
    ].join(' ').toLowerCase().includes(query)
  })

  return filtered.sort((a, b) => {
    const aOwned = optionOwners(a).titles.length > 0 ? 1 : 0
    const bOwned = optionOwners(b).titles.length > 0 ? 1 : 0
    if (aOwned !== bOwned) return aOwned - bOwned
    const rank = (f: SourceFile) => (f.role === role ? 0 : f.role === 'other' || f.role_review_required ? 1 : 2)
    return rank(a.file) - rank(b.file)
  })
}

export function MaterialPicker({ itemId, initialRole, refresh, close, notify }: {
  itemId: string; initialRole: SlotRole; refresh: () => Promise<void>; close: () => void; notify?: (message: string) => void
}) {
  const [original, setOriginal] = useState<SourceFile | null>(null)
  const [role, setRole] = useState(initialRole)
  const [search, setSearch] = useState('')
  const [options, setOptions] = useState<MaterialOption[]>([])
  const [busy, setBusy] = useState(false)
  const [error, setError] = useState('')
  const [loadError, setLoadError] = useState('')
  const [loading, setLoading] = useState(true)
  const [revision, setRevision] = useState(0)

  useEffect(() => {
    const abort = new AbortController()
    setLoadError(''); setLoading(true)
    setOptions([])
    get<MaterialOption[]>(expensePath(itemId) + '/material-options', abort.signal)
      .then(rows => { if (!abort.signal.aborted) setOptions(rows) })
      .catch(e => { if (!abort.signal.aborted) setLoadError(errorText(e)) })
      .finally(() => { if (!abort.signal.aborted) setLoading(false) })
    return () => abort.abort()
  }, [itemId, revision])

  async function attach(option: MaterialOption) {
    const { file } = option
    const { ids, titles } = optionOwners(option)
    const moving = ids.length > 0 || titles.length > 0
    setBusy(true); setError('')
    try {
      await mutate(attachmentPath(itemId, file.sha256), 'PUT', {
        expected_role: file.role,
        expected_role_version: file.role_version ?? 0,
        target_role: role,
        move_from_others: moving,
        ...(moving || option.owner_ids !== undefined ? { expected_owner_ids: ids } : {}),
      })
      await refresh()
      notify?.(moving ? '已将材料移入本事项' : '已关联材料')
      close()
    } catch (e) {
      setError(errorText(e))
      setRevision(n => n + 1)
    } finally {
      setBusy(false)
    }
  }

  const rows = pickerRows(options, role, search)

  return <Modal title="材料选择器" wide onClose={close} busy={busy}><div className="form-body">
    <div className="form-grid">
      <label>归入角色<select value={role} disabled={busy} onChange={e => setRole(e.target.value as SlotRole)}>
        {(['payment', 'detail', 'invoice', 'itinerary'] as const).map(r => <option key={r} value={r}>{roleNames[r]}</option>)}
      </select></label>
      <label>搜索材料<input data-initial-focus placeholder="搜文件名、商品名、单号或所属事项" value={search} onChange={e => setSearch(e.target.value)} /></label>
    </div>
    {error && <p role="alert" className="error">{error}</p>}
    {loading ? <p role="status">正在读取材料…</p> : loadError ? <p className="error" role="alert">{loadError} <button type="button" className="text-button" onClick={() => setRevision(n => n + 1)}>重试</button></p> : rows.length ? rows.map(option => {
      const { file } = option
      const { titles } = optionOwners(option)
      const moving = titles.length > 0
      const key = file.sha256 + '/' + (file.role_version ?? 0)
      return <div className="picker-row" key={key}>
        <div>
          <strong>{file.item_title || file.original_name}</strong>
          <small>{file.item_title && file.original_name + ' · '}{roleNames[file.role]}{file.role_review_required && '（待确认）'} · {money(file.amount_cents)}</small>
          <small>{moving ? '当前归属：' + titles.join('、') : '未关联事项'}</small>
        </div>
        <div className="actions">
          {canPreview(file) ?
            <OriginalPreview candidate itemId={itemId} file={file} label="查看原件" locked refresh={refresh} /> :
            <button type="button" className="text-button" onClick={() => setOriginal(file)}>查看原件</button>}
          <button type="button" className="btn secondary" disabled={busy} onClick={() => void attach(option)}>
            {moving ? '移入本事项' : file.role !== role ? '作为' + roleNames[role] + '关联' : '关联'}
          </button>
        </div>
      </div>
    }) : <p className="empty-text">没有可关联的材料</p>}
    {original && <FileOriginal file={original} close={() => setOriginal(null)} />}
  </div></Modal>
}
