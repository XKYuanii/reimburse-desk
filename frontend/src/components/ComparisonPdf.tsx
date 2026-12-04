import { useCallback, useEffect, useRef, useState, type ReactNode } from 'react'
import { get, request } from '../api'
import { ComparisonPage, type PageLayout } from './OriginalComparison'

type PageSize = {width:number; height:number}
type PdfInfo = {available:boolean; page_count:number; pages:PageSize[]}

function PdfPage({path, page, size, layout, name, fallback}: {
  path:string; page:number; size:PageSize; layout:PageLayout; name:string; fallback:(page:number)=>void
}) {
  const slot = useRef<HTMLDivElement>(null)
  const [url,setUrl] = useState('')
  useEffect(()=>{
    const controller = new AbortController()
    let ownedUrl = ''
    async function load() {
      const response = await request(path+'/'+page,{signal:controller.signal})
      const blob = await response.blob()
      if (controller.signal.aborted) return
      ownedUrl = URL.createObjectURL(blob)
      setUrl(ownedUrl)
    }
    const observer = new IntersectionObserver(entries=>{
      if (!entries.some(entry=>entry.isIntersecting)) return
      observer.disconnect()
      void load().catch(()=>{if (!controller.signal.aborted) fallback(page)})
    },{root:slot.current!.closest('.compare-viewport'), rootMargin:'160px'})
    observer.observe(slot.current!)
    return ()=>{
      observer.disconnect()
      controller.abort()
      if (ownedUrl) URL.revokeObjectURL(ownedUrl)
    }
  },[path,page,fallback])
  return <ComparisonPage layout={layout} size={size}>
    <div className="compare-pdf-page" ref={slot}>{url
      ? <img src={url} alt={name+' 第 '+page+' 页'} draggable={false} onError={()=>fallback(page)}/>
      : <small role="status">正在读取第 {page} 页…</small>}</div>
  </ComparisonPage>
}

export function ComparisonPdf({digest, name, layout, renderNative}: {
  digest:string; name:string; layout:PageLayout; renderNative:(page:number)=>ReactNode
}) {
  const path = '/files/'+digest+'/pdf-pages'
  const [info,setInfo] = useState<PdfInfo>()
  const [nativePage,setNativePage] = useState(0)
  const fallback = useCallback((page:number)=>setNativePage(page),[])
  const {setPageCount} = layout
  useEffect(()=>{
    const controller = new AbortController()
    get<PdfInfo>(path,controller.signal).then(result=>{
      if (controller.signal.aborted) return
      if (result.available && result.pages?.length) {
        setInfo(result)
        setPageCount(result.page_count)
      } else fallback(1)
    }).catch(()=>{if (!controller.signal.aborted) fallback(1)})
    return ()=>controller.abort()
  },[path,setPageCount,fallback])
  if (nativePage) return renderNative(nativePage)
  if (!info) return <small role="status">正在读取原件…</small>
  return <>{info.pages.map((size,i)=><PdfPage key={i} page={i+1} path={path} size={size}
    layout={layout} name={name} fallback={fallback}/>)}
    {info.page_count>info.pages.length && <button className="text-button" onClick={()=>fallback(info.pages.length+1)}>查看后续页</button>}
  </>
}
