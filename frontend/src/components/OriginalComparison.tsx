import { memo, useCallback, useEffect, useId, useLayoutEffect, useMemo, useRef, useState, type CSSProperties, type ReactNode } from 'react'
import { canPreview, money, request, roleNames, type SourceFile } from '../api'

const limit = 4
type View = {scale:number; angle:number; mode:'fit'|'width'}
const resting:View = {scale:100, angle:0, mode:'fit'}
const zoomSteps = [50,75,100,125,150,200,300,400,500,600]
export type PageLayout = View & {setPageCount:(count:number)=>void}
type RenderAsset = (file:SourceFile, layout:PageLayout)=>ReactNode

export function ComparisonPage({layout, size, children}: {
  layout:PageLayout; size?:{width:number; height:number}; children:ReactNode
}) {
  const {angle,mode,scale} = layout
  const turned = angle%180!==0
  const ratio = size && (turned ? size.height/size.width : size.width/size.height)
  const scaledWidth = `calc(var(--pane-width) * ${scale/100})`
  const scaledHeight = `calc(var(--pane-height) * ${scale/100})`
  const width = ratio && mode==='fit' ? `min(${scaledWidth}, calc(${scaledHeight} * ${ratio}))` : scaledWidth
  return <div className="compare-page" style={{width,aspectRatio:ratio,height:ratio ? undefined : scaledHeight}}>
    <div className={'compare-sheet'+(turned ? ' quarter-turn' : '')}
      style={{transform:angle ? 'rotate('+angle+'deg)' : undefined}}>{children}</div>
  </div>
}

function amount(file: SourceFile) {
  if (file.role === 'invoice') return file.invoice?.amount_cents ?? file.amount_cents
  if (file.role === 'payment') return file.paid_amount_cents ?? file.amount_cents
  return file.amount_cents
}

const RecognitionFields = memo(function RecognitionFields({files, scope, expanded, toggle}: {
  files:SourceFile[]; scope:SourceFile[]; expanded:boolean; toggle:()=>void
}) {
  const tableId = useId()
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
      {different && ' · 差额 '+money(Math.abs(face!-paid!))}</span>}
    <button type="button" className="text-button" aria-controls={tableId} aria-expanded={expanded} onClick={toggle}>
      {expanded ? '收起字段' : '展开字段'}</button></div>
    <table id={tableId} hidden={!expanded}><thead><tr><th scope="col">字段</th>{files.map(f=><th scope="col" key={f.sha256} title={f.original_name}>{roleNames[f.role]}</th>)}</tr></thead>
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
})

function CompareCell({file,locked,view,onPatch,renderAsset}: {
  file:SourceFile; locked:boolean; view:View; onPatch:(hash:string, patch:Partial<View>)=>void; renderAsset:RenderAsset
}) {
  const stage = useRef<HTMLDivElement>(null)
  const viewport = useRef<HTMLDivElement>(null)
  const drag = useRef<{id:number; x:number; y:number; left:number; top:number}|null>(null)
  const anchor = useRef<{page:Element; x:number; y:number; clientX:number; clientY:number}|null>(null)
  const [pageCount,setPageCount] = useState(0)
  const previewable = canPreview(file)
  const stateRef = useRef({ hash: file.sha256, view, onPatch, previewable })
  stateRef.current = { hash: file.sha256, view, onPatch, previewable }
  const update = useCallback((patch: Partial<View>) => stateRef.current.onPatch(stateRef.current.hash, patch), [])

  useLayoutEffect(()=>{
    const frame = stage.current!
    const pane = viewport.current!
    function measure() {
      // The stable vertical gutter is already excluded from clientWidth. A horizontal
      // scrollbar consumes clientHeight, so fit against the non-scrolling stage height.
      pane.style.setProperty('--pane-width',pane.clientWidth+'px')
      pane.style.setProperty('--pane-height',frame.clientHeight+'px')
    }
    measure()
    const observer = new ResizeObserver(measure)
    observer.observe(frame)
    return ()=>observer.disconnect()
  },[])

  useLayoutEffect(()=>{
    const pane = viewport.current!
    const point = anchor.current
    if (point?.page.isConnected) {
      const rect = point.page.getBoundingClientRect()
      pane.scrollBy(rect.left+rect.width*point.x-point.clientX, rect.top+rect.height*point.y-point.clientY)
    }
    anchor.current = null
  },[view.scale,view.mode,view.angle])

  useEffect(()=>{
    const pane = viewport.current!
    let rafId = 0
    let pendingScale: number | null = null
    let pendingEvent: { target: Element | null; clientX: number; clientY: number } | null = null
    function flushZoom() {
      rafId = 0
      const { hash, view: cur, onPatch: apply } = stateRef.current
      if (pendingScale === null || pendingScale === cur.scale) {
        pendingScale = null
        pendingEvent = null
        return
      }
      const ev = pendingEvent
      const nextScale = pendingScale
      pendingScale = null
      pendingEvent = null
      const page = ev?.target?.closest('.compare-page') ?? pane.querySelector('.compare-page')
      if (page && ev) {
        const rect = page.getBoundingClientRect()
        if (rect.width > 0 && rect.height > 0) {
          anchor.current = {
            page,
            x: (ev.clientX - rect.left) / rect.width,
            y: (ev.clientY - rect.top) / rect.height,
            clientX: ev.clientX,
            clientY: ev.clientY,
          }
        }
      }
      apply(hash, { scale: nextScale })
    }
    function wheel(event:WheelEvent) {
      const { view: cur, previewable: ok } = stateRef.current
      if (!event.ctrlKey || !ok) return
      event.preventDefault()
      const base = pendingScale ?? cur.scale
      const delta = event.deltaY * (event.deltaMode===1 ? 16 : event.deltaMode===2 ? pane.clientHeight : 1)
      const scale = Math.max(50,Math.min(600, Math.round(base*Math.exp(-delta/500))))
      if (scale === base) return
      pendingScale = scale
      pendingEvent = { target: event.target as Element | null, clientX: event.clientX, clientY: event.clientY }
      if (!rafId) rafId = requestAnimationFrame(flushZoom)
    }
    pane.addEventListener('wheel',wheel,{passive:false})
    return ()=>{
      if (rafId) cancelAnimationFrame(rafId)
      pane.removeEventListener('wheel',wheel)
    }
  },[])

  const layout = useMemo<PageLayout>(()=>({...view,setPageCount}),[view])

  function reset(mode:View['mode']) {
    update({mode,scale:100,angle:0})
    viewport.current?.scrollTo(0,0)
  }
  return <section className="compare-cell" aria-label={file.original_name} data-digest={file.sha256}>
    <div className="compare-caption"><b title={file.original_name}>{file.original_name}</b>
      {pageCount>0 && <small>共 {pageCount} 页</small>}{locked && <small>关联事项受保护</small>}</div>
    <div ref={stage} className="compare-stage">
      <div ref={viewport} className="compare-viewport" tabIndex={previewable ? 0 : undefined} aria-label={previewable?'平移 '+file.original_name:undefined}
        onKeyDown={e=>{
          if (e.target!==e.currentTarget || !previewable) return
          const offsets:Record<string,[number,number]>={ArrowLeft:[-32,0],ArrowRight:[32,0],ArrowUp:[0,-32],ArrowDown:[0,32]}
          const delta=offsets[e.key]
          if (delta) { e.preventDefault(); e.currentTarget.scrollBy(...delta) }
        }}
        onPointerDown={e=>{
          if (!previewable || e.pointerType==='touch' || e.button!==0 || !(e.target as Element).closest('.compare-page')) return
          const pane=e.currentTarget
          pane.focus({preventScroll:true})
          drag.current={id:e.pointerId,x:e.clientX,y:e.clientY,left:pane.scrollLeft,top:pane.scrollTop}
          pane.setPointerCapture(e.pointerId)
          pane.classList.add('grabbing')
          e.preventDefault()
        }}
        onPointerMove={e=>{
          const start=drag.current
          if (start?.id===e.pointerId) e.currentTarget.scrollTo(start.left+start.x-e.clientX,start.top+start.y-e.clientY)
        }}
        onLostPointerCapture={e=>{drag.current=null; e.currentTarget.classList.remove('grabbing')}}>
        <div className="compare-media">{renderAsset(file,layout)}</div>
      </div>
    </div>
    {previewable && <div className="compare-controls">
      <button aria-pressed={view.mode==='fit'} onClick={()=>reset('fit')}>适应</button>
      <button aria-pressed={view.mode==='width'} onClick={()=>reset('width')}>铺宽</button>
      <button aria-label="缩小" disabled={view.scale<=50} onClick={()=>update({scale:zoomSteps.filter(n=>n<view.scale).at(-1)})}>−</button>
      <button title="恢复大小和方向" onClick={()=>reset(view.mode)}>{view.scale}%</button>
      <button aria-label="放大" disabled={view.scale>=600} onClick={()=>update({scale:zoomSteps.find(n=>n>view.scale)})}>＋</button>
      <button aria-label="顺时针旋转" onClick={()=>update({angle:(view.angle+90)%360})}>↻</button>
    </div>}
  </section>
}

const roleRank: Record<string, number> = {invoice:0, itinerary:1, payment:2, detail:3}
const byRole = (list:SourceFile[]) => list.map((f,i)=>({f,i}))
  .sort((a,b)=>(roleRank[a.f.role] ?? 9)-(roleRank[b.f.role] ?? 9) || a.i-b.i).map(x=>x.f)

export function OriginalComparison({files:source,initial,protectedFile,renderAsset}: {
  files:SourceFile[]; initial:string[]; protectedFile:(hash:string)=>boolean; renderAsset:RenderAsset
}) {
  // The invoice is the reference document, so it always leads; files keep their own order within a role.
  const files = useMemo(()=>byRole(source),[source])
  const [selected,setSelected]=useState(()=>byRole(initial.flatMap(hash=>source.find(f=>f.sha256===hash) ?? [])).map(f=>f.sha256).slice(0,limit))
  const [views,setViews]=useState<Record<string,View>>({})
  const [sync,setSync]=useState(false)
  const [expanded,setExpanded]=useState(true)
  const selectedSet = useMemo(()=>new Set(selected),[selected])
  const visible = useMemo(()=>files.filter(f=>selectedSet.has(f.sha256)),[files,selectedSet])
  const syncRef = useRef(sync)
  syncRef.current = sync
  const filesRef = useRef(files)
  filesRef.current = files
  const update = useCallback((hash:string, patch:Partial<View>, all=syncRef.current)=>{
    setViews(old=>{
      const next={...old,[hash]:{...resting,...old[hash],...patch}}
      if (all && (patch.scale!==undefined || patch.mode!==undefined)) {
        const {scale,mode}=next[hash]
        for (const f of filesRef.current) next[f.sha256]={...resting,...next[f.sha256],scale,mode}
      }
      return next
    })
  },[])
  const toggleExpanded = useCallback(()=>setExpanded(v=>!v),[])
  return <div className={'multi-comparison'+(expanded ? '' : ' fields-collapsed')} style={{'--compare-count':Math.max(1,visible.length)} as CSSProperties}>
    <fieldset className="compare-choices"><legend className="visually-hidden">显示文件，最多四份</legend>
      {files.map(f=><label key={f.sha256} title={f.original_name}><input type="checkbox" value={f.sha256}
        checked={selectedSet.has(f.sha256)} disabled={!selectedSet.has(f.sha256) && visible.length>=limit}
        onChange={e=>setSelected(e.target.checked ? [...visible.map(f=>f.sha256),f.sha256] : selected.filter(h=>h!==f.sha256))}/>
        <span>{f.original_name}</span></label>)}
      <label className="sync-zoom"><input type="checkbox" checked={sync} onChange={e=>{
        setSync(e.target.checked)
        if(e.target.checked && visible.length) update(visible[0].sha256,views[visible[0].sha256] ?? resting,true)
      }}/>同步缩放</label></fieldset>
    {visible.length ? <><div className="original-comparison">{visible.map(f=><CompareCell key={f.sha256} file={f} locked={protectedFile(f.sha256)}
      view={views[f.sha256] ?? resting} onPatch={update} renderAsset={renderAsset}/>)}</div>
      <RecognitionFields files={visible} scope={source} expanded={expanded} toggle={toggleExpanded}/></> : <p className="inset">请选择要对比的文件。</p>}
  </div>
}
