import { useCallback, useEffect, useMemo, useRef, useState, type ReactNode } from 'react'
import { captureSessionIdentity, get, isSessionIdentityCurrent, type SessionIdentity } from '../api'
import {
  evictCachedBlob,
  evictCachedPdfInfo,
  getCachedPdfInfo,
  previewCacheKey,
  revalidateOrFetchBlob,
  setCachedPdfInfo,
} from '../previewCache'
import { ComparisonPage, type PageLayout } from './OriginalComparison'

type PageSize = {width:number; height:number}
type PdfInfo = {available:boolean; page_count:number; pages:PageSize[]}

function PdfPage({path, page, width, height, layout, name, fallback}: {
  path:string; page:number; width:number; height:number; layout:PageLayout; name:string; fallback:(page:number)=>void
}) {
  const slot = useRef<HTMLDivElement>(null)
  const [pageAsset,setPageAsset] = useState<{key:string; url:string; sid:SessionIdentity} | null>(null)
  const size = useMemo(() => ({ width, height }), [width, height])
  const sid = captureSessionIdentity()
  const cacheKey = previewCacheKey(path, page, sid)
  const visibleUrl = pageAsset && pageAsset.key === cacheKey && isSessionIdentityCurrent(pageAsset.sid) ? pageAsset.url : ''
  useEffect(()=>{
    const controller = new AbortController()
    const mountSid = captureSessionIdentity()
    const key = previewCacheKey(path, page, mountSid)
    let ownedUrl = ''
    setPageAsset(prev => (prev && prev.key === key ? prev : null))
    async function load() {
      try {
        const verified = await revalidateOrFetchBlob({
          cacheKey: key,
          urlPath: path + '/' + page,
          version: page,
          decodeSize: false,
          fixedSize: { width, height },
          signal: controller.signal,
        })
        if (controller.signal.aborted || !isSessionIdentityCurrent(mountSid)) return
        ownedUrl = URL.createObjectURL(verified.blob)
        setPageAsset({ key, url: ownedUrl, sid: verified.sid })
      } catch {
        if (!controller.signal.aborted && isSessionIdentityCurrent(mountSid)) {
          if (ownedUrl) { URL.revokeObjectURL(ownedUrl); ownedUrl = '' }
          setPageAsset(null)
          fallback(page)
        }
      }
    }
    const observer = new IntersectionObserver(entries=>{
      if (!entries.some(entry=>entry.isIntersecting)) return
      observer.disconnect()
      void load()
    },{root:slot.current!.closest('.compare-viewport'), rootMargin:'160px'})
    observer.observe(slot.current!)
    return ()=>{
      observer.disconnect()
      controller.abort()
      if (ownedUrl) URL.revokeObjectURL(ownedUrl)
    }
  },[cacheKey,path,page,width,height,fallback])
  return <ComparisonPage layout={layout} size={size}>
    <div className="compare-pdf-page" ref={slot}>{visibleUrl
      ? <img src={visibleUrl} alt={name+' 第 '+page+' 页'} draggable={false} onError={()=>{evictCachedBlob(cacheKey); fallback(page)}}/>
      : <small role="status">正在读取第 {page} 页…</small>}</div>
  </ComparisonPage>
}

export function ComparisonPdf({digest, name, layout, renderNative}: {
  digest:string; name:string; layout:PageLayout; renderNative:(page:number)=>ReactNode
}) {
  const path = '/files/'+digest+'/pdf-pages'
  const [info,setInfo] = useState<PdfInfo | undefined>(undefined)
  const [nativePage,setNativePage] = useState(0)
  const fallback = useCallback((page:number)=>setNativePage(page),[])
  const {setPageCount} = layout
  useEffect(()=>{
    const sid = captureSessionIdentity()
    const cached = sid.scope === 'local' ? getCachedPdfInfo<PdfInfo>(path, sid) : undefined
    if (cached?.available && cached.pages?.length) {
      setInfo(cached)
      setPageCount(cached.page_count)
    } else {
      setInfo(undefined)
    }
    const controller = new AbortController()
    get<PdfInfo>(path,controller.signal).then(result=>{
      if (controller.signal.aborted || !isSessionIdentityCurrent(sid)) return
      if (result.available && result.pages?.length) {
        setCachedPdfInfo(sid, path, result)
        setInfo(result)
        setPageCount(result.page_count)
      } else {
        evictCachedPdfInfo(path, sid)
        fallback(1)
      }
    }).catch(()=>{
      if (!controller.signal.aborted && isSessionIdentityCurrent(sid)) {
        evictCachedPdfInfo(path, sid)
        fallback(1)
      }
    })
    return ()=>controller.abort()
  },[path,setPageCount,fallback])
  if (nativePage) return renderNative(nativePage)
  if (!info) return <small role="status">正在读取原件…</small>
  return <>{info.pages.map((size,i)=><PdfPage key={path+':'+(i+1)} page={i+1} path={path} width={size.width} height={size.height}
    layout={layout} name={name} fallback={fallback}/>)}
    {info.page_count>info.pages.length && <button className="text-button" onClick={()=>fallback(info.pages.length+1)}>查看后续页</button>}
  </>
}
