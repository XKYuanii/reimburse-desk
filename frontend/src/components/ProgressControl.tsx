import { useState } from 'react'
import { confirmedClaim, errorText, money, progressRequest, type Expense, type Progress } from '../api'
import { Modal } from '../ui'

const actions = [
  {label:'标记已提交', target:'submitted', applies:(i:Expense)=>i.progress==='unsubmitted'},
  {label:'标记已报销', target:'reimbursed', applies:(i:Expense)=>i.progress!=='reimbursed'},
  {label:'撤回未提交', target:'unsubmitted', applies:(i:Expense)=>i.progress==='submitted'},
  {label:'撤销到账', target:'submitted', applies:(i:Expense)=>i.progress==='reimbursed'},
  {label:'解除历史封板', target:'unsubmitted', applies:(i:Expense)=>i.legacy_sealed},
] as const

export function ProgressControl({items,refresh}: {items:Expense[]; refresh:()=>Promise<void>}) {
  const [pending,setPending] = useState<{label:string;target:Progress;items:Expense[]}|null>(null)
  const [busy,setBusy] = useState(false)
  const [error,setError] = useState('')
  async function confirm() {
    if (!pending || busy) return
    setBusy(true)
    try {
      await progressRequest(pending.target,pending.items)
      setPending(null)
      await refresh()
    } catch(e) { setError(errorText(e)); await refresh() }
    finally { setBusy(false) }
  }
  const unknown = pending?.items.filter(i=>confirmedClaim(i)===null).length || 0
  return <><select className="progress-control" aria-label="更改报销进度" value="" onChange={e=>{
    const action = actions.find(a=>a.label===e.target.value)
    if (action) { setError(''); setPending({...action,items:items.filter(action.applies)}) }
  }}><option value="" disabled>更改进度</option>{actions.map(a=>{
    const count = items.filter(a.applies).length
    return count>0 && <option key={a.label} value={a.label}>{a.label}（{count} 笔）</option>
  })}</select>
  {pending && <Modal title={pending.label} busy={busy} onClose={()=>setPending(null)}>
    <div className="form-body"><p>{pending.items.length} 笔事项 · 已知确认金额 {money(pending.items.reduce((s,i)=>s+(confirmedClaim(i)??0),0))}</p>
      {unknown>0 && <p>{unknown} 笔金额待核对</p>}
      {pending.target==='unsubmitted' ? <p>事项将恢复可编辑，并重新核对金额与材料关联。</p> :
        <p>变更后将保护事项及关联材料。</p>}
      {error && <p role="alert" className="error">{error}</p>}</div>
    <div className="modal-foot"><button className="btn secondary" disabled={busy} onClick={()=>setPending(null)}>取消</button>
      <button className="btn primary" disabled={busy || !!error} onClick={()=>void confirm()}>确认{pending.label}</button></div>
  </Modal>}</>
}
