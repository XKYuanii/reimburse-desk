import { useState, type ReactNode } from 'react'
import { ApiError, confirmedClaim, errorText, get, money, progressNames, type Expense } from '../api'
import { Modal } from '../ui'

export function ExpenseConfirmation({title, action, initial, applies, danger, close, submit, children}: {
  title:string; action:string; initial:Expense[]; applies?:(item:Expense)=>boolean; danger?:boolean
  close:()=>void; submit:(items:Expense[])=>Promise<void>; children:(items:Expense[])=>ReactNode
}) {
  const [targets,setTargets] = useState(initial)
  const [busy,setBusy] = useState(false)
  const [error,setError] = useState('')
  const [needsRead,setNeedsRead] = useState(false)
  const [changed,setChanged] = useState(false)
  async function reload() {
    setNeedsRead(true)
    try {
      const latest = new Map((await get<Expense[]>('/expenses')).map(item=>[item.id,item]))
      setTargets(initial.flatMap(({id})=>{
        const item = latest.get(id)
        return item && (!applies || applies(item)) ? [item] : []
      }))
      setChanged(true); setNeedsRead(false); setError('')
    } catch(e) { setError(errorText(e)) }
  }
  async function confirm() {
    if (busy) return
    setBusy(true); setError('')
    try {
      if (needsRead) { await reload(); return }
      await submit(targets)
      close()
    } catch(e) {
      if (e instanceof ApiError && e.status===409) await reload()
      else setError(errorText(e))
    } finally { setBusy(false) }
  }
  return <Modal title={title} busy={busy} onClose={close}>
    <div className="form-body">{children(targets)}
      {changed && <p role="status">{targets.length ? '事项已变更，请核对后重新确认。' : '没有仍可操作的事项。'}</p>}
      <details key={String(changed)} open={changed || undefined}><summary>核对事项（{targets.length}）</summary>
        <ul>{targets.map(item=><li key={item.id}>{item.title} · {item.legacy_sealed ? '历史封板' : progressNames[item.progress]} · {confirmedClaim(item)==null ? '金额待核对' : money(confirmedClaim(item))}</li>)}</ul></details>
      {error && <p className="error" role="alert">{error}</p>}</div>
    <div className="modal-foot"><button className="btn secondary" data-initial-focus disabled={busy} onClick={close}>取消</button>
      <button className={'btn '+(danger?'danger':'primary')} disabled={busy || (!needsRead && !targets.length)}
        onClick={()=>void confirm()}>{needsRead ? '重新读取事项' : action}</button></div>
  </Modal>
}
