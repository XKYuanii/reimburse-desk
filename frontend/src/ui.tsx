import { ComparisonPage, OriginalComparison, type PageLayout } from './components/OriginalComparison'
import { ComparisonPdf } from './components/ComparisonPdf'
import { RoleSelect } from './components/RoleSelect'
import { comparisonPartner, expenseOriginals } from './expenseOriginals'
import { createContext, useCallback, useContext, useEffect, useId, useLayoutEffect, useMemo, useRef, useState, type ReactNode } from 'react'
import { ApiError, canPreview, captureSessionIdentity, errorText, expenseProgress, get, isReadyForSubmission, isSessionIdentityCurrent, mutate, progressNames, readResponseBlob, readResponseJson, request, type Expense, type Orientation, type SessionIdentity, type SourceFile } from './api'
import { peekCachedBlob, previewCacheKey, recordCachedBlobSize, releaseObjectUrl, revalidateOrFetchBlob } from './previewCache'

import { isDesktop, localWorkspace, openOriginalFile, openUprightFile } from './desktop/bridge'

export function OpenPreviewFile({url, label, open, className = 'text-button'}: {
  url: string; label: string; open: () => Promise<void>; className?: string
}) {
  const [error,setError] = useState('')
  if (!isDesktop()) return <a className={className} href={url} target="_blank" rel="noreferrer">{label} <Icon name="external" size={14}/></a>
  return <>{error && <small className="error" role="alert">{error}</small>}
    <button type="button" className={className} onClick={()=>{setError(''); void open().catch(e=>setError(errorText(e)))}}>
      {label} <Icon name="external" size={14}/></button></>
}

// Chromium's PDF viewer and newly opened tabs may still be taking a reference to the blob.
const releasePreview = releaseObjectUrl

export function FileOriginal({file, close}: {file: SourceFile; close: (viewed: boolean) => void}) {
  const [viewed,setViewed] = useState(false)
  return <Modal title={file.original_name} wide onClose={() => close(viewed)}>
    <OriginalFileContent file={file} viewed={setViewed} downloaded={() => close(true)}/>
  </Modal>
}

function PreviewFailure({reason,retry,label='读取原件失败'}:{reason:string;retry:()=>void;label?:string}) {
  return <div className="preview-failure"><details><summary>{label}</summary><p>{reason}</p></details>
    <button type="button" className="text-button" onClick={retry}>重试</button></div>
}
function OriginalFileContent({file, viewed, downloaded}: {
  file: SourceFile; viewed?: (value:boolean) => void; downloaded?: () => void
}) {
  const [url, setUrl] = useState('')
  const [xml, setXml] = useState('')
  const [error, setError] = useState('')
  const [retry,setRetry] = useState(0)
  useEffect(() => {
    setError('')
    const abort = new AbortController()
    const mountSid = captureSessionIdentity()
    let objectUrl = ''
    async function load() {
      const data = await readResponseBlob(await request('/files/' + file.sha256 + '/original', {signal: abort.signal}))
      const content = file.format === 'xml' ? await data.text() : ''
      if (!abort.signal.aborted && isSessionIdentityCurrent(mountSid)) {
        objectUrl = URL.createObjectURL(data)
        setUrl(objectUrl); setXml(content); viewed?.(!!content)
      }
    }
    void load().catch(e => { if (!abort.signal.aborted && isSessionIdentityCurrent(mountSid)) setError(errorText(e)) })
    return () => { abort.abort(); if (objectUrl) window.setTimeout(() => URL.revokeObjectURL(objectUrl), 1500) }
  }, [file.sha256, file.format, viewed, retry])
  return <div className="form-body">
    {xml && <pre className="original-xml">{xml}</pre>}
    {error ? <PreviewFailure reason={error} retry={()=>setRetry(n=>n+1)}/> : url ?
      <a className="text-button" href={url} download={file.original_name} onClick={downloaded}>下载原件</a> :
      <p role="status">正在读取原件…</p>}
  </div>
}

interface PreviewProps {
  file: SourceFile; label: string; refresh: () => Promise<void>; locked?: boolean; thumbnail?: boolean; inline?: boolean
  itemId?: string; candidate?:boolean; defer?: boolean
}
interface PreviewAsset { key: string; path: string; blob: Blob; url: string; pdf: boolean; size?:{width:number; height:number}; hash: string|null; version: number; etag: string|null; sid: SessionIdentity }
type ComparisonScope = { owner: string; hashes: string[] }
type SelectedPreview = {scope?: ComparisonScope; digest: string; secondary?: string; itemId?: string; candidate?:boolean; label: string; seed: PreviewAsset|null; locked: boolean}
const PreviewContext = createContext<((selected: SelectedPreview) => void)|null>(null)

const DismissComparison = createContext<(owner:string)=>void>(()=>{})

export function CompareOriginals({files, primary=files[0], secondary=files.find(f=>f!==primary), label='对比原件', className='btn secondary'}: {
  files: SourceFile[]; primary?: SourceFile; secondary?: SourceFile; label?:string; className?:string
}) {
  const owner = useId()
  const open = useContext(PreviewContext)
  const dismiss = useContext(DismissComparison)
  const membership=files.map(f=>f.sha256).join('|')
  useLayoutEffect(()=>()=>dismiss(owner),[dismiss,owner,membership])
  return <button type="button" className={className} disabled={!primary || !secondary}
    onClick={()=>primary && secondary && open?.({digest:primary.sha256, secondary:secondary.sha256,
      scope:{owner,hashes:files.map(f=>f.sha256)}, label:primary.original_name, locked:true, seed:null})}>{label}</button>
}

export function PreviewProvider({ files, items, currentItemId, route, refresh, children }: {
  files: SourceFile[]; items: Expense[]; currentItemId?: string; route:string; refresh: () => Promise<void>; children: ReactNode
}) {
  const [selected,setSelected] = useState<(SelectedPreview & {route:string})|null>(null)
  const file = selected && files.find(f=>f.sha256 === selected.digest)
  const item = selected?.itemId ? items.find(i=>i.id === selected.itemId && i.id === currentItemId) : undefined
  const dismiss = useCallback((owner:string)=>setSelected(s=>s?.scope?.owner === owner ? null : s),[])
  const scope=selected?.scope
  const candidate=selected?.candidate
  const comparisonFiles=useMemo(()=>{
    if (scope) {
      const byHash=new Map(files.map(f=>[f.sha256,f]))
      return scope.hashes.flatMap(hash=>byHash.get(hash) ?? [])
    }
    if (!item || !file || candidate) return []
    return [file,...expenseOriginals(item,files).flatMap(row=>row.file && row.file.sha256!==file.sha256 ? [row.file] : [])]
  },[scope,files,item,file,candidate])
  const active = !!file && selected?.route === route && (!selected.itemId || !!item && (selected.candidate || item.attachments.some(a=>a.sha256 === file.sha256)))
  const choices = comparisonFiles.filter(f=>f !== file)
  const secondary = choices.find(f=>f.sha256 === selected?.secondary)
  function protectedOriginal(digest: string) { return items.some(i=>i.sealed && i.attachments.some(a=>a.sha256 === digest)) }
  useEffect(() => {
    if (selected && (!active || selected.scope && !secondary)) setSelected(null)
    else if (selected?.secondary && !secondary) setSelected({...selected, secondary:undefined})
  }, [selected, active, secondary])
  return <DismissComparison.Provider value={dismiss}><PreviewContext.Provider value={next=>setSelected({...next,route})}>{children}
    {active && file && selected?.scope && secondary && <Modal wide title="对比原件" onClose={()=>setSelected(null)}>
      <OriginalComparison files={comparisonFiles} initial={[file.sha256,secondary.sha256,...choices.filter(f=>f!==secondary).map(f=>f.sha256)]}
        protectedFile={protectedOriginal} renderAsset={(f,layout)=><ComparisonAsset file={f} layout={layout} refresh={refresh}/>}/>
    </Modal>}
    {active && file && selected && !selected.scope && <PreviewDialog key={file.sha256} file={file} label={selected.label}
      seed={selected.seed} refresh={refresh} close={()=>setSelected(null)} comparisonFiles={comparisonFiles} secondary={secondary}
      compare={digest=>setSelected({...selected,seed:null,secondary:digest})} protectedOriginal={protectedOriginal}
      locked={selected.locked || protectedOriginal(file.sha256)}/>}
  </PreviewContext.Provider></DismissComparison.Provider>
}

function sameSession(a: SessionIdentity, b: SessionIdentity) {
  return a.gen === b.gen && a.scope === b.scope && a.cred === b.cred
}

function usePreviewAsset(path: string, version: number, load: boolean, retry: number,
                         refresh: PreviewProps['refresh'], seed: PreviewAsset|null = null) {
  const [asset,setAsset] = useState<PreviewAsset|null>(null)
  const [errState,setErrState] = useState<{key:string; text:string}|null>(null)
  const activeRef = useRef<{url:string; path:string; sid:SessionIdentity}|null>(null)
  useEffect(() => () => {
    if (activeRef.current) {
      releasePreview(activeRef.current.url)
      activeRef.current = null
    }
  }, [])
  const sid = captureSessionIdentity()
  const cacheKey = previewCacheKey(path + '/preview', version, sid)
  const hasCurrentError = load && errState?.key === cacheKey
  const validAsset = load && !hasCurrentError && asset && asset.path === path && sameSession(asset.sid, sid) && isSessionIdentityCurrent(asset.sid) ? asset : null
  const error = hasCurrentError ? errState.text : ''
  const currentVersionAsset = validAsset?.version === version ? validAsset : null
  const layoutSize = currentVersionAsset?.size ?? peekCachedBlob(cacheKey, sid)?.size ?? (seed && seed.path === path && seed.version === version && sameSession(seed.sid, sid) && isSessionIdentityCurrent(seed.sid) ? seed.size : undefined)
  useEffect(()=>{
    if (!load) {
      if (activeRef.current) {
        releasePreview(activeRef.current.url)
        activeRef.current = null
      }
      setAsset(null)
      setErrState(null)
      return
    }
    const abort = new AbortController()
    const mountSid = captureSessionIdentity()
    const key = previewCacheKey(path + '/preview', version, mountSid)
    if (activeRef.current && (activeRef.current.path !== path || !sameSession(activeRef.current.sid, mountSid) || !isSessionIdentityCurrent(activeRef.current.sid))) {
      releasePreview(activeRef.current.url)
      activeRef.current = null
    }
    setAsset(prev => (prev && prev.path === path && sameSession(prev.sid, mountSid) && isSessionIdentityCurrent(prev.sid) ? prev : null))
    setErrState(null)
    let tempUrl = ''
    async function fetchAsset() {
      try {
        const verified = await revalidateOrFetchBlob({
          cacheKey: key,
          urlPath: path + '/preview?rotation_version=' + version,
          version,
          decodeSize: false,
          bypassCache: retry > 0,
          signal: abort.signal,
        })
        if (abort.signal.aborted || !isSessionIdentityCurrent(mountSid)) return
        tempUrl = URL.createObjectURL(verified.blob)
        let size = verified.size
        if (!verified.pdf) {
          const img = new Image()
          img.src = tempUrl
          await img.decode()
          if (abort.signal.aborted || !isSessionIdentityCurrent(mountSid)) return
          if (!size) {
            size = { width: img.naturalWidth, height: img.naturalHeight }
            recordCachedBlobSize(key, mountSid, size)
          }
        }
        const promotedUrl = tempUrl
        tempUrl = ''
        if (activeRef.current && activeRef.current.url !== promotedUrl) {
          releasePreview(activeRef.current.url)
        }
        activeRef.current = { url: promotedUrl, path, sid: verified.sid }
        setAsset({
          key,
          path,
          blob: verified.blob,
          url: promotedUrl,
          pdf: verified.pdf,
          size,
          hash: verified.hash,
          version: verified.version,
          etag: verified.etag,
          sid: verified.sid,
        })
      } catch(e) {
        if (tempUrl) {
          releasePreview(tempUrl)
          tempUrl = ''
        }
        if (!abort.signal.aborted && isSessionIdentityCurrent(mountSid)) {
          if (activeRef.current) {
            releasePreview(activeRef.current.url)
            activeRef.current = null
          }
          setAsset(null)
          setErrState({key, text: errorText(e)})
          if (e instanceof ApiError && e.status===409) await refresh()
        }
      }
    }
    void fetchAsset()
    return ()=>{
      abort.abort()
      if (tempUrl) {
        releasePreview(tempUrl)
        tempUrl = ''
      }
    }
  },[cacheKey,path,version,load,retry,refresh])
  return {asset:validAsset,error,layoutSize}
}

function previewContent(asset: PreviewAsset|null, label: string, expanded: boolean, angle = 0) {
  if (!asset) return <small role="status">正在读取原件…</small>
  return asset.pdf ? <iframe tabIndex={expanded ? 0 : -1} title={label} src={asset.url+'#toolbar=0&navpanes=0&view='+(expanded?'FitH':'Fit')}/> :
    <img src={asset.url} alt={label} className={expanded && angle%180 ? 'quarter-turn' : undefined}
      style={expanded ? {transform:'rotate('+angle+'deg)'} : undefined}/>
}

export function OriginalPreview(props: PreviewProps) {
  return <PreviewTrigger key={props.file.sha256} {...props}/>
}

function PreviewTrigger({ file, label, refresh, locked=false, thumbnail=false, inline=false, itemId, candidate, defer=false }: PreviewProps) {
  const select = useContext(PreviewContext)
  const ref = useRef<HTMLButtonElement>(null)
  const [visible,setVisible] = useState(false)
  const previewable = canPreview(file)
  useEffect(() => {
    if (!defer || !previewable || visible || !ref.current) return
    const observer = new IntersectionObserver(entries => {
      if (entries.some(e=>e.isIntersecting)) setVisible(true)
    })
    observer.observe(ref.current)
    return () => observer.disconnect()
  }, [defer, previewable, visible])
  const load = previewable && (thumbnail || inline) && (!defer || visible)
  const {asset,error} = usePreviewAsset('/files/'+file.sha256,file.rotation_version ?? 0,load,0,refresh)
  return <button type="button" ref={ref} className={inline?'inline-original':thumbnail?'thumb-button':'text-button'} aria-label={label}
    data-original={inline ? file.sha256 : undefined}
    onClick={e=>{
      e.currentTarget.focus({preventScroll:true})
      select?.({digest:file.sha256,itemId,candidate,label:label==='查看原件' ? file.original_name : label,seed:asset,locked})
    }}>{inline || thumbnail ? previewable ? error || previewContent(asset,label,false) : <b>{file.format.toUpperCase()}</b> : label}
    {inline && <span className="expand-original"><Icon name="expand" size={13}/>{previewable ? '放大' : '查看原件'}</span>}</button>
}

type ComparisonProps = Pick<PreviewProps, 'file'|'refresh'> & {layout:PageLayout}
function ComparisonAsset(props:ComparisonProps) {
  const {file,layout} = props
  if (!canPreview(file)) return <OriginalFileContent file={file}/>
  if (file.format.toLowerCase()==='pdf') return <ComparisonPdf digest={file.sha256} name={file.original_name}
    layout={layout} renderNative={page=><ComparisonPreview {...props} page={page}/>}/>
  return <ComparisonPreview {...props}/>
}

function ComparisonPreview({file, refresh, layout, page=1}: ComparisonProps & {page?:number}) {
  const [retry,setRetry] = useState(0)
  const version = file.rotation_version ?? 0
  const {asset,error,layoutSize} = usePreviewAsset('/files/'+file.sha256,version,true,retry,refresh)
  if (error) return <PreviewFailure reason={error} retry={()=>setRetry(n=>n+1)}/>
  if (!asset || asset.version!==version) return <ComparisonPage layout={layout} size={layoutSize}><small role="status">正在读取原件…</small></ComparisonPage>
  return <ComparisonPage layout={layout} size={asset.size}>{asset.pdf
    ? <iframe title={file.original_name} src={asset.url+'#toolbar=0&navpanes=0&page='+page+'&view='+(layout.mode==='width'?'FitH':'Fit')}/>
    : <img src={asset.url} alt={file.original_name} draggable={false}/>}</ComparisonPage>
}

function PreviewDialog({ file, refresh, locked, seed, close, comparisonFiles, secondary, protectedOriginal, compare }: PreviewProps & {
  seed: PreviewAsset|null; close: ()=>void; comparisonFiles: SourceFile[]; secondary?: SourceFile
  protectedOriginal:(hash:string)=>boolean; compare: (digest?: string)=>void
}) {
  const path = '/files/' + file.sha256
  const [direction,setDirection] = useState<Orientation|null>(null)
  const [notice,setNotice] = useState('')
  const [failure,setFailure] = useState('')
  const [retry,setRetry] = useState(0)
  const [busy,setBusy] = useState(false)
  const [remoteOriginal,setRemoteOriginal] = useState('')
  const version = Math.max(file.rotation_version ?? 0,direction?.rotation_version ?? 0)
  const previewable = canPreview(file)
  const singlePreview=previewable && !secondary
  const {asset,error} = usePreviewAsset(path,version,singlePreview,retry,refresh,seed)
  const [view,setView] = useState({version,angle:0})
  const angle = view.version === asset?.version ? view.angle : 0
  const pdf = file.format.toLowerCase()==='pdf'
  useEffect(()=>{
    if (pdf || !singlePreview) return
    const controller = new AbortController()
    get<Orientation>(path+'/orientation',controller.signal).then(value=>{
      if (!controller.signal.aborted) setDirection(value)
    }).catch(e=>{if(!controller.signal.aborted)setFailure(errorText(e))})
    return ()=>controller.abort()
  },[path,pdf,singlePreview,file.rotation_version,locked,retry])
  useEffect(()=>{
    if (!singlePreview || isDesktop() || localWorkspace()) return
    const controller = new AbortController()
    const mountSid = captureSessionIdentity()
    let url = ''
    request(path+'/original',{signal:controller.signal}).then(r=>readResponseBlob(r)).then(blob=>{
      if (!controller.signal.aborted && isSessionIdentityCurrent(mountSid)) { url=URL.createObjectURL(blob);setRemoteOriginal(url) }
    }).catch(e=>{if (!controller.signal.aborted && isSessionIdentityCurrent(mountSid))setFailure(errorText(e))})
    return ()=>{controller.abort();releasePreview(url);setRemoteOriginal('')}
  },[path,singlePreview,retry])
  function turn(delta:number) {
    setView(previous => ({version, angle:((previous.version === version ? previous.angle : 0) + delta + 360) % 360}))
    setNotice('')
  }
  async function applyDirection(action:'save' | 'auto' | 'recognize') {
    if (!direction || busy || direction.rotation_version !== version) return
    setBusy(true);setNotice('');setFailure('')
    try {
      const change = action === 'auto' ? {mode:'auto'} : {rotation:(direction.rotation+angle)%360}
      const body = {...change, expected_rotation_version:version}
      if (action === 'recognize') {
        const response = await mutate(path+'/reprocess-orientation','POST',body)
        setNotice((await readResponseJson<{notice:string}>(response)).notice)
      } else {
        const response = await mutate(path+'/orientation','PUT',body)
        const saved = await readResponseJson<Orientation>(response)
        setDirection(saved)
        if (saved.rotation_version===version) setView({version,angle:0})
      }
      await refresh()
      window.dispatchEvent(new Event('workspace-sync'))
    } catch(e) {
      setFailure(errorText(e))
      if(e instanceof ApiError && e.status===409) {setRetry(n=>n+1);await refresh()}
    } finally {setBusy(false)}
  }
  const copy = !!(asset?.hash || direction?.needs_upright_copy || direction?.has_upright_copy)
  const protectedFile = !!(locked || direction?.locked)
  const originalUrl = localWorkspace() ? '/api'+path+'/original' : remoteOriginal
  const ready = !busy && direction?.supports_rotation && direction.rotation_version===version && asset?.version===version
  async function repair() {
    setBusy(true);setFailure('')
    try {
      const response = await mutate(path+'/reprocess?local_repair=true','POST')
      const job = await response.json()
      setNotice(job.job_status==='done' ? '已完成本地重读' : '已排入本地重读')
      await refresh()
    } catch(e) {setFailure(errorText(e))} finally {setBusy(false)}
  }
  const content = !previewable ? <OriginalFileContent file={file} downloaded={close}/> :
    error ? <PreviewFailure reason={error} retry={()=>setRetry(n=>n+1)}/>
    : previewContent(asset,file.original_name,true,angle)
  const title = secondary ? '对比原件' : file.original_name
  return <Modal wide title={title} busy={busy} onClose={close}
    header={<><h2 title={title}>{title}</h2>
      {!secondary && previewable && <RoleSelect file={file} refresh={refresh} locked={busy || protectedFile}/>}
      {comparisonFiles.length>1 && <button type="button" className="btn secondary" disabled={busy}
        onClick={()=>compare(secondary ? undefined : comparisonPartner(file, comparisonFiles.filter(f=>f!==file))?.sha256)}>{secondary ? '返回单件' : '并排对比'}</button>}</>}>
    {secondary ? <OriginalComparison files={comparisonFiles} initial={[file.sha256,secondary.sha256]} protectedFile={protectedOriginal}
      renderAsset={(f,layout)=><ComparisonAsset file={f} layout={layout} refresh={refresh}/>}/> : previewable ? <div className="original-lightbox">{content}</div> : content}
    {!secondary && previewable && <div className="modal-foot original-foot"><div className="preview-controls">
      {!pdf && <fieldset disabled={!ready}>
        <button className="btn secondary" onClick={()=>turn(-90)}>向左旋转</button>
        <button className="btn secondary" onClick={()=>turn(90)}>向右旋转</button>
        {!protectedFile && angle!==0 && <button className="btn secondary" onClick={()=>void applyDirection('save')}>保存当前方向</button>}
        {!protectedFile && !angle && (direction?.rotation_source ?? file.rotation_source)==='manual' && <button className="text-button" onClick={()=>void applyDirection('auto')}>恢复自动方向</button>}
        {!protectedFile && !file.manually_verified && <button className="text-button" onClick={()=>void applyDirection('recognize')}>按当前方向重新识别</button>}
      </fieldset>}
      {localWorkspace() && !protectedFile && <button disabled={busy} className="text-button" onClick={()=>void repair()}>本地重读</button>}
    </div><div className="preview-open">
      {copy && asset?.version===version && asset.hash && <OpenPreviewFile url={asset.url} label="单独打开" className="btn secondary" open={()=>openUprightFile(file.sha256,asset.hash!,version)}/>}
      {originalUrl ? <OpenPreviewFile url={originalUrl} label={copy?'打开原始文件':'单独打开原件'} className={copy?'text-button':'btn secondary'} open={()=>openOriginalFile(file.sha256)}/> :
        <button disabled className="btn secondary">单独打开原件</button>}
    </div>{failure ? <details className="preview-status error"><summary>操作未完成</summary><p>{failure}</p>
      <button className="text-button" disabled={busy} onClick={()=>{setFailure('');setRetry(n=>n+1)}}>重新读取原件</button></details> :
      <small className="preview-status" role="status">{notice || direction?.rotation_reason || (protectedFile?'关联事项受保护':'')}</small>}</div>}
  </Modal>
}

const paths = {
  alert: 'M12 3 2 21h20L12 3z M12 9v5m0 3h.01',
  sun: 'M16 12a4 4 0 1 1-8 0 4 4 0 0 1 8 0 M12 2v2m0 16v2M2 12h2m16 0h2M5 5l1.5 1.5m11 11L19 19M5 19l1.5-1.5m11-11L19 5',
  moon: 'M20 15A9 9 0 0 1 9 4a8.5 8.5 0 1 0 11 11z',
  briefcase: 'M3 7h18v13H3z M8 7V4h8v3 M3 11q9 7 18 0m-9 2v3',
  minimize: 'M4 12h16', maximize: 'M5 5h14v14H5z', restore: 'M8 5V3h13v13h-2 M3 8h13v13H3z',
  palette: 'M21 12c0 5-6 1-8 4-1 2 2 4-1 5A9 9 0 1 1 21 12z M7.5 9h.1m4-3h.1m5 3h.1',
  image: 'M3 4h18v16H3z M4 17l6-6 4 4 3-3 4 4 M16 8h.1',
  expand: 'M4 9V4h5m6 0h5v5M4 15v5h5m6 0h5v-5',
  settings: 'M4 6h8m4 0h4 M4 12h2m4 0h10 M4 18h10m4 0h2 M16 6a2 2 0 1 1-4 0 2 2 0 1 1 4 0 M10 12a2 2 0 1 1-4 0 2 2 0 1 1 4 0 M18 18a2 2 0 1 1-4 0 2 2 0 1 1 4 0',
  monitor: 'M3 4h18v13H3z M12 17v4m-5 0h10',
  storage: 'M3 15l3-10h12l3 10v5H3z M3 15h18 M15 17.5h.2m2.8 0h.2',
  network: 'M9 3h6v5H9z M12 8v4 M5 16v-4h14v4 M2 16h6v5H2z M16 16h6v5h-6z',
  spark: 'm11 3 1.9 5.6L18 11l-5.1 2.2L11 19l-2-5.8L4 11l5-2.4z M19 2v5 M16.5 4.5h5',
  book: 'M12 6c-3-2-6-2.5-10-1v14c4-1.5 7-1 10 1 3-2 6-2.5 10-1V5c-4-1.5-7-1-10 1z M12 6v14',
  lock: 'M5 10h14v11H5z M8 10V7a4 4 0 0 1 8 0v3 M12 14v3',
  info: 'M21 12a9 9 0 1 1-18 0 9 9 0 0 1 18 0 M12 11v5 M12 8h.01',
  board: 'M3 3h7v8H3z M14 3h7v5h-7z M3 15h7v6H3z M14 12h7v9h-7z',
  folder: 'M3 7V5a1 1 0 0 1 1-1h5l2 3h9a1 1 0 0 1 1 1v11a1 1 0 0 1-1 1H4a1 1 0 0 1-1-1V7z',
  upload: 'M7 17H6a4.5 4.5 0 0 1-.8-8.9 7 7 0 0 1 13.5-.3A4.7 4.7 0 0 1 18 17h-1 M12 21V11m-4 4 4-4 4 4',
  plus: 'M12 5v14M5 12h14', close: 'm6 6 12 12M18 6 6 18',
  check: 'm5 12 4 4 10-10', circleCheck: 'M21 11a9 9 0 1 1-6-7.5 M9 10.5l3 3 9-9',
  clock: 'M21 12a9 9 0 1 1-18 0 9 9 0 0 1 18 0 M12 7v5l3 2',
  file: 'M5 3h9l5 5v13H5z M14 3v6h5 M8 13h8m-8 4h5',
  layers: 'm12 3 9 5-9 5-9-5 9-5z M3 12l9 5 9-5 M3 16l9 5 9-5',
  download: 'M12 3v12m-4-4 4 4 4-4 M4 16v4h16v-4',
  search: 'M16 10a6 6 0 1 1-12 0 6 6 0 0 1 12 0 M15 15l6 6',
  calendar: 'M4 6h16v15H4z M8 3v5m8-5v5M4 11h16',
  chevron: 'm9 5 7 7-7 7', back: 'm14 5-7 7 7 7',
  shield: 'M12 2 4 5v6c0 5 3 8 8 11 5-3 8-6 8-11V5z M8.5 11.5l2.5 2.5 4.5-5',
  edit: 'm4 16 11-11 4 4L8 20l-5 1z M13 7l4 4',
  trash: 'M3 6h18 M9 6V3h6v3 M6 6l1 15h10l1-15 M10 10v7m4-7v7',
  link: 'm10 13 4-4 M8.5 15.5l-1 1a3 3 0 0 1-4-4l4-4a3 3 0 0 1 4 0 M12.5 15.5a3 3 0 0 0 4 0l4-4a3 3 0 0 0-4-4l-1 1',
  wallet: 'M3 7l14-4 1 4 M3 7h18v13H3z M21 11h-6v5h6',
  list: 'M8 6h12M8 12h12M8 18h12 M3 6h.2M3 12h.2M3 18h.2',
  arrow: 'M5 12h14m-5-5 5 5-5 5', external: 'M14 3h7v7 M21 3 10 14 M11 5H4v15h15v-7',
  receipt: 'M5 3l2 1.5L10 3l2 1.5L15 3l2 1.5L19 3v18l-3-1.5L13 21l-3-1.5L7 21l-2-1.5z M8.5 9h7m-7 4h5',
  panel: 'M3 4h18v16H3z M9 4v16',
  phone: 'M7 2h10a1 1 0 0 1 1 1v18a1 1 0 0 1-1 1H7a1 1 0 0 1-1-1V3a1 1 0 0 1 1-1z M11 18h2',
  refresh: 'M21 12a9 9 0 1 1-2.64-6.36L21 8 M21 3v5h-5',
}
export type IconName = keyof typeof paths
export function Icon({ name, size = 18 }: { name: IconName; size?: number }) {
  return <svg aria-hidden="true" width={size} height={size} viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="1.75" strokeLinecap="round" strokeLinejoin="round"><path d={paths[name]} /></svg>
}
export function WorkspaceEmpty({ icon, title, description, className = 'empty-state' }: {
  icon: IconName; title?: string; description?: string; className?: string
}) {
  return <div className={'workspace-empty ' + className}><Icon name={icon} size={32} />
    {title && <strong>{title}</strong>}{description && <p>{description}</p>}</div>
}
export function Status({ item }: { item: Expense }) {
  const progress = expenseProgress(item)
  if (progress === 'legacy') return <span className="badge progress-legacy" title="进度待确认">历史封板<span className="visually-hidden">，进度待确认</span></span>
  if (progress !== 'unsubmitted') return <span className={'badge progress-' + progress}>{progressNames[progress]}</span>
  if (isReadyForSubmission(item)) return <span className="badge progress-ready">可申报</span>
  return <span className="badge progress-warn">{item.payment_warning || item.status.materials_complete ? '待核对' : '待补齐'}</span>
}
export async function copyText(text: string): Promise<boolean> {
  try {
    await navigator.clipboard.writeText(text)
    return true
  } catch {
    return false
  }
}
const openModals: HTMLDialogElement[] = []
export function Modal({ title, header, onClose, children, wide = false, busy = false }: {
  title: string; header?: ReactNode; onClose: () => void; children: ReactNode; wide?: boolean; busy?: boolean
}) {
  const ref = useRef<HTMLDialogElement>(null)
  const outsideDown = useRef(false)
  const outside = (event: React.MouseEvent<HTMLDialogElement>) => {
    if (event.target !== event.currentTarget) return false
    const {left,right,top,bottom} = event.currentTarget.getBoundingClientRect()
    return event.clientX < left || event.clientX >= right || event.clientY < top || event.clientY >= bottom
  }
  const id = useId()
  useLayoutEffect(() => {
    const dialog = ref.current!
    const trigger = document.activeElement
    const previous = openModals.at(-1)
    const review = trigger?.closest('.review-pane')
    const scroll = trigger?.closest('.review-pane') ? ['.review-body','.review-pane','.workspace'].flatMap(selector => {
      const pane = trigger.closest<HTMLElement>(selector)
      return pane ? [{pane, top:pane.scrollTop}] : []
    }) : []
    dialog.showModal()
    openModals.push(dialog)
    dialog.querySelector<HTMLElement>('[data-initial-focus]')?.focus()
    return () => {
      openModals.splice(openModals.indexOf(dialog),1)
      dialog.close()
      queueMicrotask(() => {
        if (openModals.at(-1) !== previous) return
        const digest = trigger instanceof HTMLElement && trigger.dataset.original
        const card = review?.isConnected && digest ? review.querySelector<HTMLElement>('[data-original="'+CSS.escape(digest)+'"]') : null
        const target = trigger instanceof HTMLElement && trigger !== document.body && trigger.isConnected && !trigger.matches(':disabled')
          ? trigger : card ?? previous?.querySelector<HTMLElement>('button:enabled,input:enabled,select:enabled') ?? document.querySelector<HTMLElement>('nav [aria-current="page"]')
        target?.focus({ preventScroll: true })
        if (target === trigger || card) for (const {pane,top} of scroll) pane.scrollTop = top
      })
    }
  }, [])
  useLayoutEffect(() => {
    if (!busy) return
    function keepOpen(event: KeyboardEvent) {
      if (event.key === 'Escape') event.preventDefault()
    }
    document.addEventListener('keydown', keepOpen, true)
    return () => document.removeEventListener('keydown', keepOpen, true)
  }, [busy])
  return <dialog ref={ref} closedby={busy ? 'none' : 'closerequest'} className={wide ? 'modal wide' : 'modal'} aria-labelledby={header ? undefined : id} aria-label={header ? title : undefined} aria-busy={busy}
    onPointerDown={e => { outsideDown.current = !busy && e.isPrimary && e.button === 0 && outside(e) }}
    onPointerCancel={() => { outsideDown.current = false }}
    onClick={e => {
      const close = outsideDown.current && !busy && outside(e)
      outsideDown.current = false
      if (close) onClose()
    }}
    onCancel={event => { event.preventDefault(); if (event.target===event.currentTarget && !busy) onClose() }}>
    <div className="modal-head">{header ?? <h2 id={id} title={title}>{title}</h2>}<button type="button" className="icon-button" aria-label="关闭" disabled={busy} onClick={onClose}><Icon name="close" /></button></div>
    {children}
  </dialog>
}
export function useFormProblem(error?:string) {
  const errorId = useId()
  const [problem,setProblem] = useState<{field:HTMLElement; message:string}|null>(null)
  useLayoutEffect(()=>{
    if (!problem || problem.message!==error) return
    const {field} = problem
    const described = field.getAttribute('aria-describedby')
    field.setAttribute('aria-describedby',[described,errorId].filter(Boolean).join(' '))
    field.setAttribute('aria-invalid','true')
    field.focus()
    return ()=>{
      if (described) field.setAttribute('aria-describedby',described)
      else field.removeAttribute('aria-describedby')
      field.removeAttribute('aria-invalid')
    }
  },[problem,error,errorId])
  function fieldProblem(field:HTMLElement, message:string) { setProblem({field,message}); return message }
  function formProblem(form:HTMLFormElement) {
    const field = form.querySelector<HTMLInputElement>('input:invalid, select:invalid, textarea:invalid')
    if (!field) { setProblem(null); return '' }
    const label = field.labels?.[0]?.cloneNode(true) as HTMLElement|undefined
    label?.querySelectorAll('input,select,textarea,small,[aria-hidden="true"]').forEach(el=>el.remove())
    const name = field.getAttribute('aria-label') || label?.textContent?.trim() || '此项'
    const state = field.validity
    if (state.badInput || state.stepMismatch) return fieldProblem(field,name+'需要填写有效的整数')
    if (state.valueMissing) return fieldProblem(field,'请填写'+name)
    if (state.rangeUnderflow || state.rangeOverflow) return fieldProblem(field,name+'应在 '+field.min+' 至 '+field.max+' 之间')
    return fieldProblem(field,field.title || '请检查'+name+'的格式')
  }
  return {formProblem,fieldProblem,errorId}
}

export function ListCheck({ checked, mixed = false, onChange, name, caption, className = '', disabled = false }: {
  checked: boolean; mixed?: boolean; onChange: () => void; name: string; caption?: boolean; className?: string; disabled?: boolean
}) {
  const ref = useRef<HTMLInputElement>(null)
  useLayoutEffect(() => { if (ref.current) ref.current.indeterminate = mixed }, [mixed])
  return <label className={'check-row ' + className}>
    <input ref={ref} type="checkbox" aria-label={name} checked={checked} disabled={disabled} onChange={onChange} />
    {caption && name}
  </label>
}

export function PaperArt({ small = false }: { small?: boolean }) {
  return <div className={'paper-art' + (small ? ' small' : '')} aria-hidden="true">
    <div className="sheet back-sheet" /><div className="sheet front-sheet"><b>¥</b><i /><i /><span /></div>
    {small && <div className="art-check"><Icon name="check" size={11} /></div>}
  </div>
}

