import { useCallback, useEffect, useRef, useState, useSyncExternalStore } from 'react'
import { createRoot } from 'react-dom/client'
import { ApiError, authorizeLink, clearPairingCode, deviceToken, errorText, exportSelected, get, isWorkspaceExpired, readRoute, staleWorkspaceMessage, storeToken, type BundleSuggestion, type Expense, type SourceFile } from './api'
import { Inbox } from './Inbox'
import { useWorkspaceLayout } from './useWorkspaceLayout'
import { Board, Summary } from './Board'
import { CaptureView, PairingCard } from './CaptureView'
import { ExpenseDetail } from './ExpenseDetail'
import { ExpenseForm } from './ExpenseForm'
import { SettingsView } from './SettingsView'
import { ImportPanel, Library, uploadClipboardFiles, useImport } from './materials'
import { Icon, Modal } from './ui'
import { isDesktop, localWorkspace, openDataDir, pickImportFiles, revealPathInExplorer } from './desktop/bridge'
import { ThemeProvider,presets,useAppearance,type Appearance } from './theme/appearance'
import { TitleBar, Sidebar, SkinLayer } from './components/DesktopShell'
import { FileDrop, inboxDropMessage } from './components/FileDrop'
import { CommandPanel,type Command } from './components/CommandPanel'
import { ReviewPane } from './components/ReviewPane'
import './styles.css'
import './theme/tokens.css'
import './components/desktop.css'

function subscribeWorkspaceExpiry(listener: () => void) {
  window.addEventListener('workspace-expired', listener)
  return () => window.removeEventListener('workspace-expired', listener)
}

function App() {
  const expired = useSyncExternalStore(subscribeWorkspaceExpiry, isWorkspaceExpired)
  const [locationState, setLocationState] = useState(readRoute)
  const route = locationState.page
  const settings = route === 'settings'
  const [token, setToken] = useState(deviceToken)
  const [items, setItems] = useState<Expense[]>([])
  const [suggestions, setSuggestions] = useState<BundleSuggestion[]>([])
  const [files, setFiles] = useState<SourceFile[]>([])
  const [connection, setConnection] = useState<'connecting' | 'online' | 'pairing' | 'offline'>('connecting')
  const loaded = connection === 'online'
  const [loadError, setLoadError] = useState('')
  const [toast,setToast] = useState('')
  const [savedPath,setSavedPath] = useState('')
  const [command,setCommand] = useState(false)
  const [focus,setFocus] = useState<string|null>(null)
  const [selected, setSelected] = useState<string[]>([])
  const [wide,setWide] = useState(()=>matchMedia('(min-width:1024px)').matches)
  const fileInput = useRef<HTMLInputElement>(null)
  const exporting = useRef(false)
  const appearance = useAppearance()
  useEffect(()=>{
    const media=matchMedia('(min-width:1024px)')
    const resize=()=>setWide(media.matches)
    media.addEventListener('change',resize)
    return ()=>media.removeEventListener('change',resize)
  },[])
  const [form, setForm] = useState<Expense | 'new' | null>(null)
  const revision = useRef(0)
  const pairing = useRef<{ code: string; pending: Promise<void> } | null>(null)
  const timeout = useRef<number | undefined>(undefined)
  const refresh = useCallback(async () => {
    const version = ++revision.current
    if (pairing.current) {
      try { await pairing.current.pending } catch { return }
      if (version !== revision.current) return
    }
    try {
      const [expenses, library, pending] = await Promise.all([
        get<Expense[]>('/expenses'), get<SourceFile[]>('/files'), get<BundleSuggestion[]>('/bundle/suggestions')])
      if (revision.current === version) { setItems(expenses); setFiles(library); setSuggestions(pending); setConnection('online'); setLoadError('') }
    } catch (e) {
      if (revision.current !== version) return
      const unauthorized = e instanceof ApiError && e.status === 401
      setItems([]); setFiles([]); setSuggestions([])
      setConnection(unauthorized ? 'pairing' : 'offline')
      setLoadError(unauthorized ? '' : errorText(e))
    }
  }, [])
  const batch = useImport(refresh)
  useEffect(() => {
    let current = true
    async function start() {
      const { code } = locationState
      // A navigation during exchange must wait for the single-use request already in flight.
      if (code && pairing.current?.code !== code) {
        const previous = pairing.current?.pending
        const pending = Promise.resolve(previous).catch(() => {}).then(() => authorizeLink(code))
        pairing.current = { code, pending }
      }
      const attempt = pairing.current
      try {
        await attempt?.pending
        if (!current) return
        if (code) clearPairingCode()
        setToken(deviceToken())
        if (!localWorkspace() && !deviceToken()) setConnection('pairing')
        else await refresh()
      } catch (e) {
        if (!current) return
        if (code && e instanceof ApiError && [401, 429].includes(e.status)) {
          clearPairingCode()
          setConnection('pairing')
        } else if (!code) {
          if (pairing.current === attempt) pairing.current = null
          await refresh()
          return
        } else {
          setConnection('offline')
        }
        setLoadError(errorText(e))
      } finally {
        if (current && pairing.current === attempt) pairing.current = null
      }
    }
    void start()
    return () => { current = false }
  }, [locationState, refresh, settings])
  useEffect(() => {
    function unauthorized() {
      if (pairing.current || readRoute().code) return
      setConnection('pairing'); setLoadError(''); setForm(null); setItems([]); setFiles([])
    }
    function navigate() {
      revision.current++
      setSelected([])
      setConnection('connecting'); setLoadError(''); setLocationState(readRoute()); setForm(null)
      setCommand(false); document.querySelector('.workspace')?.scrollTo(0,0); window.scrollTo(0, 0)
    }
    window.addEventListener('workspace-unauthorized', unauthorized)
    window.addEventListener('hashchange', navigate)
    return () => {
      window.removeEventListener('workspace-unauthorized', unauthorized)
      window.removeEventListener('hashchange', navigate)
      clearTimeout(timeout.current)
    }
  }, [])
  const notify = useCallback((message: string) => {
    clearTimeout(timeout.current)
    setToast(message); setSavedPath('')
    timeout.current = window.setTimeout(() => setToast(''), 5500)
  }, [])
  useEffect(() => {
    function paste(event: ClipboardEvent) {
      if (!localWorkspace() && route==='capture') return
      if (event.defaultPrevented) return
      if (event.composedPath().some(node => node instanceof HTMLElement &&
          (node.matches('input,textarea,select') || node.isContentEditable))) return
      const data = event.clipboardData
      if (route === 'inbox') {
        if (data?.types.includes('Files') || data?.files.length) {
          event.preventDefault(); notify(inboxDropMessage)
        }
        return
      }
      const files = Array.from(data?.files ?? [])
      if (!files.length) {
        for (const item of Array.from(data?.items ?? [])) {
          const file = item.kind === 'file' && item.getAsFile()
          if (file) files.push(file)
        }
      }
      const localWindows = isDesktop() || (['localhost', '127.0.0.1', '[::1]'].includes(location.hostname) && /Windows/i.test(navigator.userAgent))
      if (!files.length && !localWindows) return
      event.preventDefault()
      void (files.length ? uploadClipboardFiles(files, batch.upload) : batch.nativePaste()).then(notify).catch(e => notify(errorText(e)))
    }
    window.addEventListener('paste', paste)
    return () => window.removeEventListener('paste', paste)
  })
  const library = route === 'materials'
  const capture = route === 'capture'
  const detail = route.startsWith('expense/')
  const inbox = route === 'inbox'
  const board = !settings && !library && !capture && !inbox && !detail
  const workspace = useWorkspaceLayout(loaded && (board || library || inbox), route)
  const item = detail ? items.find(i=>i.id===route.slice(8)) :
    board ? items.find(i=>i.id===focus) : undefined
  const page = settings?'设置与关于':library?'材料库':inbox?'手机收件':capture?'手机快传':detail?'事项详情':'报销单工作台'
  useEffect(()=>{
    const id = new URLSearchParams(location.search).get('workspace') || ''
    document.title = page+' · 报销台'+(/^[0-9a-f]{16}$/.test(id)?' ['+id+']':'')
  },[page])
  async function chooseFiles() {
    if (!isDesktop()) {fileInput.current?.click();return}
    try {const paths=await pickImportFiles();if(paths.length)notify(await batch.upload(paths))}
    catch(e){notify(errorText(e))}
  }
  async function doExport(ids:string[]) {
    if(exporting.current)return
    exporting.current=true
    let destination=''
    try {
      if(await exportSelected(ids,path=>{destination=path})) {
        notify(isDesktop()?'报销材料已保存':'已开始下载报销材料')
        setSavedPath(destination)
      }
    }catch(e){notify(errorText(e))}finally{exporting.current=false}
  }
  const selectedIds = selected.filter(id => items.some(expense => expense.id === id))
  const exportIds = loaded && board ? selectedIds : loaded && detail && item ? [item.id] : []
  const commands: Command[] = [
    ...(loaded ? [{label:'导入材料',icon:'upload' as const,hint:'Ctrl I',run:()=>void chooseFiles()},
      {label:'新建事项',icon:'plus' as const,run:()=>setForm('new')}] : []),
    ...(exportIds.length ? [{label:board ? '导出所选' : '导出',icon:'download' as const,hint:'Ctrl E',run:()=>void doExport(exportIds)}] : []),
    {label:'外观与主题',icon:'palette',run:()=>{location.hash='settings?tab=appearance'}},
    {label:'切换明暗',icon:'moon',hint:'Ctrl Shift D',run:appearance.toggleDark},
    ...Object.entries(presets).map(([preset,label])=>({
      label:'切换到'+label,icon:'palette' as const,run:()=>appearance.update({preset:preset as Appearance['preset']}),
    })),
    {label:'纯色模式',icon:'briefcase',hint:'Ctrl Shift P',run:appearance.toggleClean},
    ...(isDesktop()?[{label:'打开数据目录',icon:'folder' as const,run:()=>void openDataDir().catch(e=>notify(errorText(e)))}]:[]),
  ]
  useEffect(()=>{
    function shortcut(e:KeyboardEvent) {
      if ((!e.ctrlKey && !e.metaKey) || e.altKey || e.isComposing || e.repeat) return
      const key=e.key.toLowerCase()
      if(!e.shiftKey && key==='k' && (command || !document.querySelector('dialog[open]'))) {e.preventDefault();setCommand(!command);return}
      if(document.querySelector('dialog[open]'))return
      if(e.shiftKey && key==='d'){e.preventDefault();appearance.toggleDark()}
      if(e.shiftKey && key==='p'){e.preventDefault();appearance.toggleClean()}
      if(!e.shiftKey && loaded && key==='i'){e.preventDefault();void chooseFiles()}
      if (!e.shiftKey && key === 'e' && (board || detail)) {
        e.preventDefault()
        if (exportIds.length) void doExport(exportIds)
      }
    }
    function context(e:MouseEvent) {
      if(isDesktop() && !(e.target as Element).closest('input,textarea,select,[contenteditable=true]') && !window.getSelection()?.toString()) e.preventDefault()
    }
    window.addEventListener('keydown',shortcut);window.addEventListener('contextmenu',context)
    return ()=>{window.removeEventListener('keydown',shortcut);window.removeEventListener('contextmenu',context)}
  })
  const review = <ReviewPane key={item?.id} detail={detail} item={item} files={files} refresh={refresh} edit={()=>item && setForm(item)} manage={()=>{
    if (!item) return
    if (detail) document.getElementById('linked-materials')?.scrollIntoView({block:'start'})
    else location.hash='expense/'+item.id
  }}/>
  return <div className={'app-shell'+(capture?' capture-shell':'')}>
    <TitleBar search={()=>setCommand(true)} notify={notify}/>
    <Sidebar route={route} items={items} count={files.length} connection={connection} notify={notify}/>
    {!capture && <nav className="mobile-nav" aria-label="手机导航"><a href="#board">报销单</a><a href="#materials">材料库</a><a href={localWorkspace() ? '#inbox' : '#capture'}>手机快传</a><a href="#settings">设置</a></nav>}
    <div className={board || library || inbox ? "workspace workspace-page" : "workspace"} ref={workspace}><SkinLayer slot="canvas"/><main>
      {!detail && !settings && <div className="page-heading"><div><h1>{page}</h1></div>
        {board && loaded && <button className="btn primary" onClick={()=>setForm('new')}><Icon name="plus" size={16}/>新建事项</button>}</div>}
      {appearance.error && !settings && <div className="error" role="alert">{appearance.error} <button className="text-button" onClick={appearance.retry}>重新读取外观</button></div>}
      {connection === 'offline' && !settings && <div className="error retry" role="alert">{loadError} <button className="text-button" onClick={() => { setConnection('connecting'); setLocationState(readRoute()) }}>重新加载</button></div>}
      {settings ? <SettingsView section={locationState.settingsTab} notify={notify}/> : connection === 'pairing' ? <PairingCard message={loadError} authorized={value => {
        storeToken(value); setToken(value); setLoadError(''); setConnection('connecting'); void refresh()
      }} /> : connection === 'connecting' ? <p className="empty-text">正在连接工作区…</p> :
        capture && (loaded || !readRoute().code) ? <CaptureView items={items} files={files} productNameDigest={locationState.productNameDigest}
          refresh={refresh} notify={notify} token={token}
        changeToken={value => { storeToken(value); setToken(value); void refresh() }} /> :
        !loaded ? null :
        inbox ? <Inbox/> : detail ? item ? <div className="detail-workbench"><div className="detail-main"><ExpenseDetail key={item.id} item={item} files={files} refresh={refresh} notify={notify} edit={()=>setForm(item)} onExport={doExport}/></div>{review}</div> :
          <div className="card empty-state"><h2>找不到此报销事项</h2><a className="text-button" href="#board">返回报销单</a></div> :
          <>{board && <Summary items={items}/>}
            <ImportPanel files={files} refresh={refresh} batch={batch} pick={()=>void chooseFiles()}/>
            {library ? <Library focusFile={locationState.materialDigest} files={files} items={items} refresh={refresh} onDeleted={batch.forget}/> :
              <Board review={wide && review} suggestions={suggestions} refresh={refresh} items={items} files={files} notify={notify}
                ids={selectedIds} setSelected={setSelected} inspect={wide?setFocus:undefined} current={item?.id} onCurrent={setFocus} onExport={doExport}/>}</>}
      </main>
    </div>
    <input ref={fileInput} hidden type="file" multiple accept=".pdf,.ofd,.xml,image/*,.heic,.heif,.tif,.tiff"
      onChange={e=>{const files=Array.from(e.target.files || []);e.target.value='';if(files.length)void batch.upload(files).then(notify).catch(e=>notify(errorText(e)))}}/>
    <FileDrop enabled={inbox || loaded && !settings && (localWorkspace() || !capture)} upload={batch.upload} notify={notify}/>
    {command && <CommandPanel items={items} files={files} actions={commands} close={()=>setCommand(false)}/>}
    {form && <ExpenseForm item={form === 'new' ? undefined : form} close={() => setForm(null)}
      saved={async () => { await refresh(); notify(form === 'new' ? '已新建报销事项' : '已保存报销事项') }} />}
    {toast && <div className="toast" role="status"><Icon name="circleCheck" size={17} />{toast}{savedPath && <button className="reveal" onClick={()=>void revealPathInExplorer(savedPath).catch(e=>notify(errorText(e)))}>打开所在目录</button>}<button className="icon-button" onClick={() => setToast('')} aria-label="关闭提示"><Icon name="close" size={14} /></button></div>}
    {expired && <Modal title="当前工作区连接已失效" busy onClose={() => {}}>
      <p>{staleWorkspaceMessage}</p><button className="btn primary" onClick={() => location.reload()}>刷新窗口</button>
    </Modal>}
  </div>
}

createRoot(document.getElementById('root')!).render(<ThemeProvider><App /></ThemeProvider>)
