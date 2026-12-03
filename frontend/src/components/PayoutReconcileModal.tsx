import { useEffect, useState } from 'react'
import { ApiError, errorText, inputCents, money, mutate, request, type PayoutItem, type PayoutPreview, type PayoutScope } from '../api'
import { Modal } from '../ui'

const scopeLabels = {submitted:'已提交', unreimbursed:'全部未报销', selected:'当前勾选'}
type Rule = 'required'|'excluded'
const differenceLabel = (v:number)=>v===0?'金额相符':(v>0?'实到多 ':'实到少 ')+money(Math.abs(v))

export function PayoutReconcileModal({ids,close,refresh,notify}:{
  ids:string[];close:()=>void;refresh:()=>Promise<void>;notify:(msg:string)=>void
}) {
  const [selectedIds] = useState(ids)
  const [amount,setAmount] = useState('')
  const [scope,setScope] = useState<PayoutScope|null>(null)
  const [rules,setRules] = useState<Record<string,Rule>>({})
  const [serial,setSerial] = useState(0)
  const [trial,setTrial] = useState<{key:string;data:PayoutPreview}|null>(null)
  const [choice,setChoice] = useState(-1)
  const [ack,setAck] = useState(false)
  const [returnOthers,setReturnOthers] = useState(false)
  const [error,setError] = useState('')
  const [stale,setStale] = useState('')
  const [saving,setSaving] = useState(false)
  const [ticket,setTicket] = useState('')
  const cents=inputCents(amount)
  const query=JSON.stringify({scope,received_amount_cents:cents??0,selected_ids:scope==='selected'?selectedIds:[],
    required_ids:Object.keys(rules).filter(k=>rules[k]==='required'),excluded_ids:Object.keys(rules).filter(k=>rules[k]==='excluded')})
  const key=query+'|'+serial
  useEffect(()=>{
    const controller=new AbortController()
    setChoice(-1);setAck(false);setReturnOthers(false);setError('');setTicket('')
    const timer=setTimeout(async()=>{
      try {
        const response=await request('/reconcile/payout/preview',{method:'POST',headers:{'Content-Type':'application/json'},
          body:query,signal:controller.signal})
        const data:PayoutPreview=await response.json()
        if(controller.signal.aborted)return
        setTrial({key,data})
        if(data.result.plans.length===1 && data.result.kind==='exact' && !data.result.truncated && !data.result.has_more) setChoice(0)
      } catch(e) {if(!controller.signal.aborted)setError(errorText(e))}
    },100)
    return ()=>{clearTimeout(timer);controller.abort()}
  },[query,key])
  const data=trial?.key===key?trial.data:null
  const result=cents===null?null:data?.result
  const plan=result?.plans[choice]
  const titleCounts=new Map<string,number>()
  const itemLabels=new Map<string,string>()
  for(const item of data?.candidates??[]) titleCounts.set(item.title,(titleCounts.get(item.title)??0)+1)
  for(const [index,item] of (data?.candidates??[]).entries()) {
    itemLabels.set(item.id,titleCounts.get(item.title)===1?item.title:`${item.title}（第 ${index+1} 笔）`)
  }
  const names=(list:string[])=>list.map(id=>itemLabels.get(id)).join('、') || '无'
  const unmatched=plan && data ? data.candidates.filter(i=>!plan.matched_ids.includes(i.id) && !result?.zero_ids.includes(i.id)) : []
  const returns=unmatched.filter(i=>i.progress==='submitted').map(i=>i.id)
  function resetConfirm() {setAck(false);setReturnOthers(false);setTicket('')}
  async function confirm() {
    if(!data || !plan || saving || !plan.matched_ids.length || (plan.difference_cents!==0 && !ack))return
    const idempotency=ticket || Array.from(crypto.getRandomValues(new Uint8Array(16)),v=>v.toString(16).padStart(2,'0')).join('')
    setTicket(idempotency);setSaving(true);setError('')
    const snapshot=[...data.candidates,...data.skipped].map(({id,progress,state_version,amount_version,amount_cents})=>
      ({id,progress,state_version,amount_version,amount_cents}))
    try {
      await mutate('/reconcile/payout/confirm','POST',{...JSON.parse(query),snapshot,matched_ids:plan.matched_ids,
        return_ids:returnOthers?returns:[],idempotency_key:idempotency,confirm_difference:ack})
      await refresh();notify('已登记到账，'+plan.matched_ids.length+' 笔事项已报销');close()
    } catch(e) {
      if(e instanceof ApiError && e.status===409) {setTrial(null);setRules({});setSerial(n=>n+1);setStale('候选事项已变更，已重新试算，请再次核对。')}
      setError(errorText(e))
    } finally {setSaving(false)}
  }
  function summary(label:string,list:string[]) {
    return <p><b>{label}（{list.length} 笔）</b>　{names(list)}</p>
  }
  function setRule(i:PayoutItem,value:string) {
    setRules(old=>{const next={...old};if(value)next[i.id]=value as Rule;else delete next[i.id];return next})
  }
  const unique=result?.kind==='exact' && result.plans.length===1 && !result.has_more && !result.truncated
  return <Modal wide title="到账核对" busy={saving} onClose={close}><fieldset disabled={saving} className="payout-body">
    <div className="payout-inputs"><label>实际到账金额（元）<input data-initial-focus inputMode="decimal" placeholder="0.00" value={amount}
      onChange={e=>setAmount(e.target.value)}/></label>
    <label>候选范围<select value={scope??trial?.data.scope??'submitted'} onChange={e=>{setScope(e.target.value as PayoutScope);setRules({})}}>
      {Object.entries(scopeLabels).map(([v,label])=><option key={v} value={v}>{label}</option>)}</select></label></div>
    {stale && <p role="alert" className="hint">{stale}</p>}
    {amount && cents===null && <p className="error">请输入非负金额，最多两位小数</p>}
    {error && <p role="alert" className="error">{error} <button type="button" className="text-button" onClick={()=>{setRules({});setSerial(n=>n+1)}}>重新试算</button></p>}
    {data ? <><p className="hint">{data.fallback && '没有已提交事项，已使用全部未报销事项。'}{data.premise}</p>
      <div className="payout-columns"><section><h3>候选 {data.candidates.length} 笔 · {money(data.total_cents)}</h3>
      <div className="payout-candidates">{data.candidates.map(i=><label key={i.id}><span>{itemLabels.get(i.id)}<small>{i.expense_date || '日期未知'} · {money(i.amount_cents)}</small></span>
        <select aria-label={itemLabels.get(i.id)+'的匹配约束'} value={rules[i.id]||''} onChange={e=>setRule(i,e.target.value)}>
          <option value="">待判断</option><option value="required">必含</option><option value="excluded">排除</option></select></label>)}</div>
      {data.skipped_count>0 ? <details><summary>已跳过 {data.skipped_count} 笔</summary>{data.skipped.map(i=><p key={i.id}>{i.title} · {i.reason}</p>)}</details> : <small>已跳过 0 笔</small>}</section>
      <section aria-live="polite"><h3>试算结果</h3>
      {!result ? <p>输入到账金额后查看匹配结果。</p> : <>
        {result.kind==='exact' && cents===result.maximum_cents && result.maximum_cents>result.minimum_cents && <p>可选正金额事项已全额匹配。</p>}
        {result.kind==='empty' && <p>当前范围没有金额已确认的候选事项。</p>}
        {result.truncated && <p>已达搜索上限，仅显示已找到的组合。请缩小范围或指定必含、排除事项。</p>}
        {result.kind==='above_maximum' && <p>超过可选合计，{differenceLabel(cents!-result.maximum_cents)}。</p>}
        {result.kind==='below_minimum' && <p>低于必含合计，{differenceLabel(cents!-result.minimum_cents)}。</p>}
        {unique && plan && <><h4>本次未匹配事项 · {money(unmatched.reduce((s,i)=>s+(i.amount_cents??0),0))}</h4>
          <p>{names(unmatched.map(i=>i.id))}</p><h4>匹配到账 · {money(plan.amount_cents)}</h4><p>{names(plan.matched_ids)}</p></>}
        {result.kind==='exact' && !unique && !result.truncated && <>{summary('所有匹配方案均不包含',result.certain_unpaid)}
          {summary('所有匹配方案均包含',result.certain_paid)}{summary('随方案变化',result.uncertain)}</>}
        {result.zero_ids.length>0 && summary('零元项，无法凭到账金额判断',result.zero_ids)}
        {result.kind==='approximate' && <p>没有精确匹配。以下按差额从小到大排列。</p>}
        {result.has_more && <p>精确方案超过 20 组，可调整约束继续收窄。</p>}
        {!unique && result.plans.map((p,n)=><label className="payout-plan" key={p.matched_ids.join(',')}><input type="radio" name="payout-plan"
          checked={choice===n} onChange={()=>{setChoice(n);resetConfirm()}}/><span>方案 {n+1} · {money(p.amount_cents)} · {differenceLabel(p.difference_cents)}
          <small>{names(p.matched_ids)}</small></span></label>)}
      </>}</section></div></> : !error && <p>正在试算…</p>}
    {plan && <div className="payout-options">{plan.difference_cents!==0 && <label><input type="checkbox" checked={ack}
      onChange={e=>{setAck(e.target.checked);setTicket('')}}/>确认差额（{differenceLabel(plan.difference_cents)}），单独登记</label>}
      {!!returns.length && <label><input type="checkbox" checked={returnOthers} onChange={e=>{setReturnOthers(e.target.checked);setTicket('')}}/>
        同时将未匹配的 {returns.length} 笔已提交事项退回未提交</label>}</div>}
  </fieldset><div className="modal-foot"><button className="btn secondary" disabled={saving} onClick={close}>取消</button>
    <button className="btn primary" disabled={saving || !plan?.matched_ids.length || (!!plan.difference_cents && !ack)}
      onClick={()=>void confirm()}>将匹配的 {plan?.matched_ids.length??0} 项标记为已报销</button></div></Modal>
}
