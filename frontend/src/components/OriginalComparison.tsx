import { useEffect, useRef, useState, type CSSProperties, type ReactNode } from 'react'
import { canPreview, money, request, roleNames, type SourceFile } from '../api'

const limit = 4
const resting = {scale:100, angle:0, x:0, y:0}
type View = typeof resting

function amount(file: SourceFile) {
  if (file.role === 'invoice') return file.invoice?.amount_cents ?? file.amount_cents
  if (file.role === 'payment') return file.paid_amount_cents ?? file.amount_cents
  return file.amount_cents
}

function RecognitionFields({files, scope}: {files: SourceFile[]; scope: SourceFile[]}) {
  const invoices=scope.filter(f=>f.role==='invoice')
  const payments=scope.filter(f=>f.role==='payment')
  const invoice=invoices.length===1 ? invoices[0] : undefined
  const [result,setResult]=useState<{scope:SourceFile[]; paid?:number|null}>()
  const compareAmounts=!!invoice && payments.length>0
  useEffect(()=>{
    if (!compareAmounts) return
    const controller=new AbortController()
    async function readPayment() {
      const response=await request('/comparison/payment',{method:'POST',signal:controller.signal,
        headers:{'Content-Type':'application/json'},body:JSON.stringify(scope.map(f=>f.sha256))})
      const {paid_cents}:{paid_cents:number|null}=await response.json()
      if (!controller.signal.aborted) setResult({scope,paid:paid_cents})
    }
    void readPayment().catch(()=>{if (!controller.signal.aborted) setResult({scope})})
    return ()=>controller.abort()
  },[scope,compareAmounts])
  const current=result?.scope===scope ? result : undefined
  const paid=current?.paid
  const paymentLabel=!current ? '核对中…' : paid===undefined ? '暂无法核对' : paid===null ? '待核对' : money(paid)
  const face=invoice?.status==='parsed' ? invoice.invoice?.amount_cents : null
  const different=face!=null && paid!=null && face!==paid
  const rows = [
    {name:'金额', value:(f:SourceFile)=>amount(f)==null ? '' : money(amount(f)!)},
    {name:'日期', value:(f:SourceFile)=>f.invoice?.issue_date || f.event_date || ''},
    {name:'商户', value:(f:SourceFile)=>f.merchant || ''},
    {name:'发票号码', value:(f:SourceFile)=>f.invoice?.invoice_no || ''},
    {name:'订单号', value:(f:SourceFile)=>f.order_no || ''},
  ]
  return <div className="compare-fields"><div className="compare-fields-head"><h3>识别字段</h3>
    {invoice && payments.length>0 && <span className={different ? 'field-difference' : ''}>
      发票票面 {face==null ? '待核对' : money(face)} · {payments.length>1 ? '支付合计' : '实付'} {paymentLabel}
      {different && ' · 差额 '+money(Math.abs(face!-paid!))}</span>}</div>
    <table><thead><tr><th scope="col">字段</th>{files.map(f=><th scope="col" key={f.sha256} title={f.original_name}>{roleNames[f.role]}</th>)}</tr></thead>
      <tbody>{rows.map((row,i)=>{
        const values=files.map(row.value)
        if (i>2 && !values.some(Boolean)) return null
        const unequal=new Set(values.filter(Boolean)).size>1
        return <tr key={row.name}><th scope="row">{row.name}</th>{files.map((f,n)=>{
          const mismatch=!!values[n] && (i===0 && invoice && payments.length ? different &&
            (f===invoice || payments.length===1 && f===payments[0]) : unequal)
          return <td key={f.sha256} className={mismatch?'field-difference':undefined}>
            {mismatch && <span className="visually-hidden">不一致，</span>}{values[n] || '—'}</td>
        })}</tr>
      })}</tbody></table></div>
}

function CompareCell({file,locked,view,update,zoom,asset}: {
  file:SourceFile; locked:boolean; view:View; update:(patch:Partial<View>)=>void; zoom:(scale:number)=>void; asset:ReactNode
}) {
  const drag=useRef<{id:number; left:number; top:number}|null>(null)
  const [browsePdf,setBrowsePdf]=useState(false)
  const previewable=canPreview(file)
  return <section className="compare-cell" aria-label={file.original_name} data-digest={file.sha256}>
    <div className="compare-caption"><b title={file.original_name}>{file.original_name}</b>{locked && <small>关联事项受保护</small>}</div>
    <div className="compare-viewport" tabIndex={previewable ? 0 : undefined} aria-label={previewable?'平移 '+file.original_name:undefined}
      onKeyDown={e=>{
        if (e.target!==e.currentTarget || !previewable) return
        const offsets:Record<string,[number,number]>={ArrowLeft:[-24,0],ArrowRight:[24,0],ArrowUp:[0,-24],ArrowDown:[0,24]}
        const delta=offsets[e.key]
        if (delta) { e.preventDefault(); update({x:view.x+delta[0],y:view.y+delta[1]}) }
      }}
      onPointerDown={e=>{
        if (!previewable || browsePdf || e.button!==0 || (e.target as Element).closest('button,a,summary')) return
        drag.current={id:e.pointerId,left:e.clientX-view.x,top:e.clientY-view.y}
        e.currentTarget.setPointerCapture(e.pointerId)
      }}
      onPointerMove={e=>{
        const start=drag.current
        if (start?.id===e.pointerId) update({x:e.clientX-start.left,y:e.clientY-start.top})
      }}
      onLostPointerCapture={()=>{drag.current=null}}>
      <div className={'compare-media'+(browsePdf?' browse-pdf':'')} style={{transform:
        'translate('+view.x+'px,'+view.y+'px) scale('+view.scale/100+') rotate('+view.angle+'deg)'}}>{asset}</div>
    </div>
    {previewable && <div className="compare-controls">
      <button aria-label="缩小" disabled={view.scale<=50} onClick={()=>zoom(view.scale-25)}>−</button>
      <button title="恢复适应大小和方向" onClick={()=>{update(resting);zoom(100)}}>{view.scale===100?'适应':view.scale+'%'}</button>
      <button aria-label="放大" disabled={view.scale>=300} onClick={()=>zoom(view.scale+25)}>＋</button>
      <button aria-label="顺时针旋转" onClick={()=>update({angle:(view.angle+90)%360})}>↻</button>
      {file.format.toLowerCase()==='pdf' && <button aria-pressed={browsePdf} onClick={()=>setBrowsePdf(!browsePdf)}>浏览 PDF</button>}
    </div>}
  </section>
}

const roleRank: Record<string, number> = {invoice:0, itinerary:1, payment:2, detail:3}
const byRole = (list:SourceFile[]) => list.map((f,i)=>({f,i}))
  .sort((a,b)=>(roleRank[a.f.role] ?? 9)-(roleRank[b.f.role] ?? 9) || a.i-b.i).map(x=>x.f)

export function OriginalComparison({files:source,initial,protectedFile,renderAsset}: {
  files:SourceFile[]; initial:string[]; protectedFile:(hash:string)=>boolean; renderAsset:(file:SourceFile)=>ReactNode
}) {
  // The invoice is the reference document, so it always leads; files keep their own order within a role.
  const files=byRole(source)
  const [selected,setSelected]=useState(()=>byRole(initial.flatMap(hash=>source.find(f=>f.sha256===hash) ?? [])).map(f=>f.sha256).slice(0,limit))
  const [views,setViews]=useState<Record<string,View>>({})
  const [sync,setSync]=useState(false)
  const visible=files.filter(f=>selected.includes(f.sha256))
  const update=(hash:string,patch:Partial<View>)=>setViews(old=>({...old,[hash]:{...resting,...old[hash],...patch}}))
  function zoom(hash:string,scale:number,all=sync) {
    setViews(old=>({...old,...Object.fromEntries((all ? files.map(f=>f.sha256) : [hash])
      .map(h=>[h,{...resting,...old[h],scale}]))}))
  }
  return <div className="multi-comparison" style={{'--compare-count':Math.max(1,visible.length)} as CSSProperties}>
    <fieldset className="compare-choices"><legend className="visually-hidden">显示文件，最多四份</legend>
      {files.map(f=><label key={f.sha256} title={f.original_name}><input type="checkbox" value={f.sha256}
        checked={selected.includes(f.sha256)} disabled={!selected.includes(f.sha256) && visible.length>=limit}
        onChange={e=>setSelected(e.target.checked ? [...visible.map(f=>f.sha256),f.sha256] : selected.filter(h=>h!==f.sha256))}/>
        <span>{f.original_name}</span></label>)}
      <label className="sync-zoom"><input type="checkbox" checked={sync} onChange={e=>{
        setSync(e.target.checked)
        if(e.target.checked && visible.length) zoom(visible[0].sha256,views[visible[0].sha256]?.scale ?? 100,true)
      }}/>同步缩放</label></fieldset>
    {visible.length ? <><div className="original-comparison">{visible.map(f=><CompareCell key={f.sha256} file={f} locked={protectedFile(f.sha256)}
      view={views[f.sha256] ?? resting} update={patch=>update(f.sha256,patch)} zoom={n=>zoom(f.sha256,n)} asset={renderAsset(f)}/>)}</div>
      <RecognitionFields files={visible} scope={source}/></> : <p className="inset">请选择要对比的文件。</p>}
  </div>
}
