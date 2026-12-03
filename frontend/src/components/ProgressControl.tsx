import { useState } from 'react'
import { claimSummary, money, progressRequest, type Expense, type Progress } from '../api'
import { ExpenseConfirmation } from './ExpenseConfirmation'

const actions = [
  {label:'标记已提交', target:'submitted', applies:(i:Expense)=>i.progress==='unsubmitted'},
  {label:'标记已报销', target:'reimbursed', applies:(i:Expense)=>i.progress!=='reimbursed'},
  {label:'撤回未提交', target:'unsubmitted', applies:(i:Expense)=>i.progress==='submitted'},
  {label:'撤销到账', target:'submitted', applies:(i:Expense)=>i.progress==='reimbursed'},
  {label:'解除历史封板', target:'unsubmitted', applies:(i:Expense)=>i.legacy_sealed},
] as const

export function ProgressControl({items,refresh}: {items:Expense[]; refresh:()=>Promise<void>}) {
  const [pending,setPending] = useState<{label:string;target:Progress;items:Expense[];applies:(item:Expense)=>boolean}|null>(null)
  return <><select className="progress-control" aria-label="更改报销进度" value="" onChange={e=>{
    const action = actions.find(a=>a.label===e.target.value)
    if (action) setPending({...action,items:items.filter(action.applies)})
  }}><option value="" disabled>更改进度</option>{actions.map(a=>{
    const count = items.filter(a.applies).length
    return count>0 && <option key={a.label} value={a.label}>{a.label}（{count} 笔）</option>
  })}</select>
  {pending && <ExpenseConfirmation title={pending.label} action={'确认'+pending.label} initial={pending.items} applies={pending.applies}
    close={()=>setPending(null)} submit={async rows=>{await progressRequest(pending.target,rows); await refresh()}}>
    {rows=>{
      const total = claimSummary(rows)
      return <><p>{rows.length} 笔事项 · 已知确认金额 {money(total.cents)}</p>
        {total.unknown>0 && <p>{total.unknown} 笔金额待核对</p>}
        <p>{pending.target==='unsubmitted' ? '事项将恢复可编辑，并重新核对金额与材料关联。' : '变更后将保护事项及关联材料。'}</p></>
    }}
  </ExpenseConfirmation>}</>
}
