import { useRef, useState } from 'react'
import { ApiError, confirmedClaim, errorText, exportSelected, money, updateProgressSnapshot, type Expense } from '../api'
import { revealPathInExplorer } from '../desktop/bridge'
import { Icon, Modal } from '../ui'

export type SavedExport = NonNullable<Awaited<ReturnType<typeof exportSelected>>>

export function SubmitExport({batch, items, close, refresh, notify}: {
  batch: SavedExport; items: Expense[]; close: () => void; refresh: () => Promise<void>; notify: (message:string) => void
}) {
  const sending = useRef(false)
  const [busy, setBusy] = useState(false)
  const [error, setError] = useState('')
  const [conflict, setConflict] = useState(false)
  const pendingAmount = batch.pending.filter(i=>i.pendingAmount).length
  const changed = conflict ? batch.pending.filter(({version})=>{
    const row = items.find(i=>i.id===version.id)
    return !row || row.state_version!==version.expected_state_version || row.amount_version!==version.expected_amount_version
      || row.sealed || row.progress!==version.expected_progress
  }) : []
  async function submit() {
    if (sending.current || conflict) return
    sending.current = true
    setBusy(true)
    try {
      await updateProgressSnapshot('submitted', batch.pending.map(i=>i.version))
      await refresh()
      notify('已将 '+batch.pending.length+' 笔事项标记为已提交')
      close()
    } catch (e) {
      setError(errorText(e))
      if (e instanceof ApiError && e.status===409) { setConflict(true); await refresh() }
    } finally { sending.current=false; setBusy(false) }
  }
  return <Modal title="导出完成" busy={busy} onClose={close}>
    <div className="form-body"><p>{batch.message}。是否将本次导出的 <strong>{batch.pending.length} 笔未提交事项</strong>标记为已提交？</p>
      {pendingAmount>0 && <small>其中 {pendingAmount} 笔金额待核对。</small>}
      {error && <p role="alert" className="error">{error}{conflict && '。本次导出文件已保留。'}
        {changed.length>0 && '已变更事项：'+changed.map(i=>i.title).join('、')}</p>}
    </div><div className="modal-foot">
      {batch.path && <button className="text-button" onClick={()=>void revealPathInExplorer(batch.path!).catch(e=>setError(errorText(e)))}>打开所在目录</button>}
      <button className="btn secondary" data-initial-focus disabled={busy} onClick={close}>暂不标记</button>
      <button className="btn primary" disabled={busy || conflict} onClick={()=>void submit()}>标记为已提交</button>
    </div></Modal>
}

export function ExportRange({rows, ready, close, confirm}: {
  rows: Expense[]; ready: Expense[]; close: () => void; confirm: (ids:string[]) => void
}) {
  const [ids,setIds] = useState(()=>new Set(ready.map(i=>i.id)))
  const chosen = rows.filter(i=>ids.has(i.id))
  const total = chosen.reduce((sum,i)=>sum+(confirmedClaim(i) ?? 0),0)
  const pending = chosen.filter(i=>confirmedClaim(i)===null).length
  return <Modal title="选择导出范围" onClose={close}>
    <div className="form-body"><p>当前筛选共 {rows.length} 笔，可申报 {ready.length} 笔。</p>
      <div className="export-range">{rows.map(row=><label className="check-row" key={row.id}>
        <input type="checkbox" checked={ids.has(row.id)} onChange={e=>{
          const next = new Set(ids)
          if (e.target.checked) next.add(row.id)
          else next.delete(row.id)
          setIds(next)
        }}/>{row.title} · {confirmedClaim(row)===null ? '金额待核对' : money(confirmedClaim(row))}</label>)}</div>
      <strong>已选 {chosen.length} 笔 · 已核定金额 {money(total)}</strong>{pending>0 && <small>{pending} 笔金额待核对</small>}
    </div><div className="modal-foot"><button className="btn secondary" onClick={close}>取消</button>
      <button className="btn primary" disabled={!chosen.length} onClick={()=>confirm(chosen.map(i=>i.id))}><Icon name="download"/>确认导出</button>
    </div></Modal>
}
