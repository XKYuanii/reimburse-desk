import type { Notice, Notify } from './api'
import { ExpenseConfirmation } from './components/ExpenseConfirmation'
import { Suspense, lazy, useCallback, useEffect, useRef, useState, useSyncExternalStore } from 'react'
import { createRoot } from 'react-dom/client'
import { ExpenseMenus } from './components/ExpenseMenu'
import { expenseSnapshot, mutate, type SyncState, ApiError, authorizeLink, redeemCode, currentSessionGuard, invalidateWorkspaceSession, workspaceScope, clearPairingCode, deviceToken, errorText, exportSelected, get, getWithRevision, isWorkspaceExpired, readRoute, staleWorkspaceMessage, storeToken, workspaceCredential, type BundleSuggestion, type Expense, type SourceFile } from './api'
import { SubmitExport, type SavedExport } from './components/ExportDialogs'
import { Inbox, type InboxReader } from './Inbox'
import { Board } from './Board'
import { mergeSuggestions } from './components/BundleSuggestions'
import type { BundleAssistState } from './api'
import { CaptureView, PairingCard } from './CaptureView'
import { ExpenseDetail } from './ExpenseDetail'
import { ItineraryEditor } from './ItineraryEditor'
import { AmountReview, ExpenseForm } from './ExpenseForm'
import { clearLiveFeedback, ImportPanel, Library, partitionSuggestions, uploadClipboardFiles, useImport } from './materials'

const SettingsView = lazy(() => import('./SettingsView').then(m => ({ default: m.SettingsView })))
import { Icon, Modal, PreviewProvider } from './ui'
import { isDesktop, localWorkspace, onWindowVisible, openDataDir, pickImportFiles, revealPathInExplorer } from './desktop/bridge'
import { ThemeProvider,presets,useAppearance,type Appearance } from './theme/appearance'
import { MobileNav, TitleBar, Sidebar, SkinLayer } from './components/DesktopShell'
import { FileDrop, inboxDropMessage } from './components/FileDrop'
import { folderLimit, materialAccept } from './materialFiles'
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
  const capture = route === 'capture'
  const [token, setToken] = useState(deviceToken)
  const [items, setItems] = useState<Expense[]>([])
  const [suggestions, setSuggestions] = useState<BundleSuggestion[]>([])
  const [assist, setAssist] = useState<BundleAssistState>({available:false, suggestions:[]})
  const [files, setFiles] = useState<SourceFile[]>([])
  const [connection, setConnection] = useState<'connecting' | 'online' | 'pairing' | 'offline'>('connecting')
  const loaded = connection === 'online'
  const [network,setNetwork] = useState<boolean|null>(null)
  const [loadError, setLoadError] = useState('')
  const [syncDegraded, setSyncDegraded] = useState(false)
  const [toast,setToast] = useState<Notice|null>(null)
  const [exported,setExported] = useState<{batch:SavedExport; current:()=>boolean}|null>(null)
  const [rangeOpen,setRangeOpen] = useState(false)
  const [savedPath,setSavedPath] = useState<string|null>(null)
  const [command,setCommand] = useState(false)
  const [focus,setFocus] = useState<string|null>(null)
  const [selected, setSelected] = useState<string[]>([])
  const [wide,setWide] = useState(()=>matchMedia('(min-width:1024px)').matches)
  const fileInput = useRef<HTMLInputElement>(null)
  const boardExportButton = useRef<HTMLButtonElement>(null)
  const exporting = useRef<AbortController|null>(null)
  const appearance = useAppearance()
  useEffect(()=>{
    const media=matchMedia('(min-width:1024px)')
    const resize=()=>setWide(media.matches)
    media.addEventListener('change',resize)
    return ()=>media.removeEventListener('change',resize)
  },[])
  const [amountReviewId, setAmountReviewId] = useState('')
  const [reasonEdit, setReasonEdit] = useState<{ item: Expense; trips: SourceFile[] } | null>(null)
  function editReason(item: Expense) {
    const linked = new Set(item.attachments.map(a => a.sha256))
    setReasonEdit({ item, trips: files.filter(f => f.role === 'itinerary' && linked.has(f.sha256)) })
  }
  const [form, setForm] = useState<Expense | 'new' | null>(null)
  const revision = useRef(0)
  const session = useRef<AbortController | null>(null)
  const [sessionId,setSessionId] = useState(0)
  const credential = useRef('')
  const scope = useRef(workspaceScope())
  const pairing = useRef<string|null>(null)
  const exchanges = useRef(new Map<string,Promise<string>>())
  const lastRefresh = useRef(0)
  const syncedRevision = useRef<number | undefined>(undefined)
  const retryRefreshTimer = useRef<number | undefined>(undefined)
  const timeout = useRef<number | undefined>(undefined)
  const refresh = useCallback(async (signal?: AbortSignal, attempt = 0) => {
    const active = session.current
    if (!active || pairing.current || isWorkspaceExpired()) return
    clearTimeout(retryRefreshTimer.current)
    retryRefreshTimer.current = undefined
    const version = ++revision.current
    const readSignal = signal ?? active.signal
    const isManaged = localWorkspace() && readRoute().page !== 'capture'
    try {
      const [expRes, libRes, sugRes, state] = await Promise.all([
        getWithRevision<Expense[]>('/expenses',readSignal),
        getWithRevision<SourceFile[]>('/files',readSignal),
        getWithRevision<BundleSuggestion[]>('/bundle/suggestions',readSignal),
        isManaged ? get<BundleAssistState>('/bundle/suggestions/assist-state',readSignal).catch(()=>null) : null])
      if (!readSignal.aborted && !active.signal.aborted && !isWorkspaceExpired() && revision.current === version) {
        const rExp = expRes.revision, rLib = libRes.revision, rSug = sugRes.revision
        const consistent = rExp !== null && rExp === rLib && rExp === rSug
        if (!consistent) {
          // Never commit mixed-revision or untagged lists to the UI; preserve the prior
          // consistent snapshot and expose a recoverable sync state after bounded retries.
          syncedRevision.current = -1
          if (attempt < 2) {
            await new Promise<void>(resolve => { window.setTimeout(resolve, 15 * (attempt + 1)) })
            if (readSignal.aborted || active.signal.aborted || isWorkspaceExpired() || revision.current !== version) return
            return await refresh(signal, attempt + 1)
          }
          if (lastRefresh.current === 0) {
            setConnection('offline')
            setLoadError('工作区数据暂未同步，请重新加载')
          } else {
            setSyncDegraded(true)
          }
          retryRefreshTimer.current = window.setTimeout(() => {
            retryRefreshTimer.current = undefined
            if (session.current === active && !active.signal.aborted && !isWorkspaceExpired()) void refresh()
          }, 120)
          return
        }
        setSyncDegraded(false)
        setItems(expRes.data); setFiles(libRes.data); setSuggestions(sugRes.data); setAssist(state ?? {available:false, suggestions:[]})
        syncedRevision.current = rExp
        lastRefresh.current = Date.now()
        setConnection('online'); setLoadError('')
      }
    } catch (e) {
      if (readSignal.aborted || active.signal.aborted || revision.current !== version || isWorkspaceExpired()) return
      if (signal) throw e
      const unauthorized = e instanceof ApiError && e.status === 401
      setItems([]); setFiles([]); setSuggestions([])
      syncedRevision.current = undefined
      setConnection(unauthorized ? 'pairing' : 'offline')
      setLoadError(unauthorized ? '' : errorText(e))
    }
  }, [])
  const inboxReader = useRef<InboxReader | null>(null)
  const receiptReader = useRef<((signal: AbortSignal) => Promise<void>) | null>(null)
  const managed = localWorkspace() && !capture
  const inbox = route === 'inbox'
  const batch = useImport(refresh, receiptReader, managed)
  const {batchCards} = partitionSuggestions(batch.receipts, suggestions)
  const mergedCards = mergeSuggestions(suggestions, assist.suggestions)
  async function analyze() {
    const result: {suggestions: BundleSuggestion[]; notice: string} =
      await (await mutate('/bundle/suggestions/llm-analyze','POST')).json()
    await refresh()
    if (result.notice) return result.notice
    return mergeSuggestions(suggestions, result.suggestions).length === suggestions.length ? '分析结果已包含在本地建议中' : ''
  }
  const [recognizing,setRecognizing] = useState<ReadonlySet<string>>(new Set())
  const pendingTitles = useRef(new Map<string, 'sending' | 'queued'>())
  const [titleDigests,setTitleDigests] = useState<ReadonlySet<string>>(new Set())
  async function submitTitle(digest: string) {
    if (pendingTitles.current.has(digest) || titleDigests.has(digest)) return
    pendingTitles.current.set(digest, 'sending')
    setTitleDigests(previous => new Set(previous).add(digest))
    try {
      await mutate('/files/' + digest + '/reprocess?title_only=true', 'POST')
      pendingTitles.current.set(digest, 'queued')
      window.dispatchEvent(new Event('workspace-sync'))
    } catch (e) {
      pendingTitles.current.delete(digest)
      setTitleDigests(previous => { const next = new Set(previous); next.delete(digest); return next })
      notify(errorText(e),'error')
    }
  }
  const titleJobs = {active: titleDigests, submit: submitTitle}
  useEffect(() => {
    const active = session.current
    if (!active || !loaded || expired || capture) return
    let lastRevision: number | undefined = syncedRevision.current
    let disposed = false
    let nativeVisible = false
    let timer: number | undefined
    let pending: AbortController | undefined
    let sync: Promise<SyncState> | undefined
    const visible = () => !disposed && !active.signal.aborted && nativeVisible && !document.hidden
    function stop() {
      clearTimeout(timer)
      pending?.abort()
      pending = undefined
      sync = undefined
    }
    async function probe(force = false) {
      if (!visible() || pending) return
      const controller = new AbortController()
      const signal = controller.signal
      pending = controller
      let delay = 5000
      try {
        const queued = Array.from(pendingTitles.current).filter(([,phase]) => phase === 'queued').map(([digest]) => digest)
        if (!managed) {
          // Paired browsers may read individual materials, but not management sync state.
          if (force || Date.now() - lastRefresh.current >= 30_000) await refresh(signal)
          if (signal.aborted) return
          for (const digest of queued) {
            let result
            try { result = await get<{file: SourceFile; active: boolean}>('/files/'+digest+'?include_title_job=true', signal) }
            catch (e) { if (!(e instanceof ApiError && e.status === 404)) throw e }
            if (signal.aborted) return
            const file = result?.file
            setFiles(previous => file ? previous.map(row => row.sha256 === digest ? file : row) : previous.filter(row => row.sha256 !== digest))
            if (!result?.active) pendingTitles.current.delete(digest)
          }
          setTitleDigests(new Set(pendingTitles.current.keys()))
          delay = pendingTitles.current.size ? 1500 : Math.max(1, 30_000 - (Date.now() - lastRefresh.current))
          return
        }
        sync = get<SyncState>('/sync-state',signal)
        void inboxReader.current?.(signal, sync)
        const [state] = await Promise.all([sync, receiptReader.current?.(signal)])
        if (signal.aborted) return
        setNetwork(state.listen_lan)
        const knownRevision = syncedRevision.current !== undefined ? syncedRevision.current : lastRevision
        if (knownRevision !== state.revision || queued.length) {
          const startRev = revision.current
          await refresh(signal)
          if (signal.aborted || revision.current <= startRev) return
          if (syncedRevision.current !== -1) {
            for (const digest of queued) pendingTitles.current.delete(digest)
          }
          lastRevision = syncedRevision.current !== undefined ? syncedRevision.current : state.revision
        } else {
          lastRevision = state.revision
        }
        setRecognizing(new Set(state.active_jobs.filter(job=>!job.title_only).map(job=>job.sha256)))
        setTitleDigests(new Set([...pendingTitles.current.keys(), ...state.active_jobs.filter(job=>job.title_only).map(job=>job.sha256)]))
        delay = state.active_jobs.length ? 1500 : state.listen_lan || inboxReader.current ? 5000 : 0
      } catch { /* Keep the current snapshot and retry a failed probe. */ }
      finally {
        if (pending === controller) {
          pending = undefined
          sync = undefined
          if (visible() && delay) timer = window.setTimeout(probe, delay)
        }
      }
    }
    // An opening inbox can join the running probe without cancelling a workspace refresh.
    function readInbox() {
      if (!visible()) return
      if (pending && sync) void inboxReader.current?.(pending.signal,sync)
      else { clearTimeout(timer); void probe() }
    }
    function checkCache() {
      if (!managed && Date.now() - lastRefresh.current >= 30_000 && !pending && visible()) {
        clearTimeout(timer); void probe()
      }
    }
    function wake() { stop(); if (visible()) void probe(true) }
    let initial = true
    const subscription = onWindowVisible(value => {
      nativeVisible = value; stop()
      if (visible()) void probe(!initial)
      initial = false
    })
    void subscription.catch(() => {})
    window.addEventListener('hashchange',checkCache)
    window.addEventListener('focus',wake)
    window.addEventListener('workspace-sync',wake)
    window.addEventListener('inbox-read',readInbox)
    active.signal.addEventListener('abort',stop)
    document.addEventListener('visibilitychange',wake)
    return () => {
      disposed = true; stop()
      window.removeEventListener('hashchange',checkCache)
      window.removeEventListener('focus',wake)
      window.removeEventListener('workspace-sync',wake)
      window.removeEventListener('inbox-read',readInbox)
      active.signal.removeEventListener('abort',stop)
      document.removeEventListener('visibilitychange',wake)
      void subscription.then(unlisten=>unlisten(),()=>{})
    }
  }, [managed,loaded,expired,capture,refresh,sessionId])
  const [deletion,setDeletion] = useState<Expense[] | null>(null)
  function askDelete(target:Expense|Expense[]) { setDeletion(Array.isArray(target)?target:[target]) }
  async function removeExpense(rows:Expense[]) {
    const ids = new Set(rows.map(i=>i.id))
    await mutate('/expenses/batch-delete','POST',{items:rows.map(expenseSnapshot),allow_protected:rows.some(i=>i.progress!=='unsubmitted'||i.legacy_sealed)})
    setSelected(previous=>previous.filter(value=>!ids.has(value)))
    setFocus(previous=>previous && ids.has(previous) ? null : previous)
    if (rows.some(i=>readRoute().page==='expense/'+i.id)) location.hash='board'
    await refresh()
    notify('已删除报销事项')
  }
  const clearSession = useCallback(() => {
    if (session.current) invalidateWorkspaceSession()
    clearTimeout(retryRefreshTimer.current); retryRefreshTimer.current = undefined
    pairing.current = null; lastRefresh.current = 0; syncedRevision.current = undefined
    session.current?.abort()
    session.current = null
    revision.current++
    setSessionId(id => id + 1)
    setNetwork(null); setItems([]); setFiles([]); setSuggestions([]); setAssist({available:false,suggestions:[]})
    setSelected([]); setFocus(null); setRangeOpen(false); setForm(null); setReasonEdit(null); setAmountReviewId('')
    setToast(null); setSavedPath(null)
    setDeletion(null); setExported(null); setCommand(false); setLoadError(''); setSyncDegraded(false)
    pendingTitles.current.clear(); setRecognizing(new Set()); setTitleDigests(new Set())
    clearLiveFeedback()
  }, [])
  const connect = useCallback(async (code = readRoute().code) => {
    if (isWorkspaceExpired()) return
    clearSession()
    const active = new AbortController()
    session.current = active
    credential.current = workspaceCredential(); scope.current = workspaceScope()
    setToken(deviceToken())
    setConnection('connecting')
    try {
      if (code) {
        pairing.current = code
        const granted = await authorizeLink(code, key=>{
          let pending = exchanges.current.get(key)
          if (!pending) {
            pending = redeemCode(key).finally(()=>exchanges.current.delete(key))
            exchanges.current.set(key, pending)
          }
          return pending
        })
        const next = readRoute()
        if (active.signal.aborted || isWorkspaceExpired() || (next.code && next.code !== code)
            || workspaceScope(next.page) !== scope.current || workspaceCredential(next.page) !== credential.current) return
        storeToken(granted)
        setToken(granted)
        if (readRoute().code === code) clearPairingCode()
      }
      pairing.current = null
      credential.current = workspaceCredential()
      if (!localWorkspace() && !deviceToken()) setConnection('pairing')
      else await refresh()
    } catch (e) {
      if (active.signal.aborted || isWorkspaceExpired()) return
      pairing.current = null
      if (code && e instanceof ApiError && [401,429].includes(e.status)) {
        if (readRoute().code === code) clearPairingCode()
        setConnection('pairing')
      } else setConnection('offline')
      setLoadError(errorText(e))
    }
  }, [clearSession,refresh])
  const changeToken = (value:string) => {
    storeToken(value)
    void connect(null)
  }
  useEffect(() => {
    function unauthorized(event: Event) {
      if (pairing.current || isWorkspaceExpired()) return
      const rejected = (event as CustomEvent<string>).detail
      if (workspaceCredential() !== rejected) return
      if (rejected && rejected === deviceToken()) { storeToken(''); setToken('') }
      credential.current = workspaceCredential()
      clearSession(); setConnection('pairing')
    }
    function navigate() {
      const next = readRoute()
      if ((next.code && next.code !== pairing.current) || (pairing.current && next.page !== 'capture') || workspaceScope(next.page) !== scope.current || workspaceCredential(next.page) !== credential.current) {
        void connect(next.code)
      }
      setSelected([])
      setRangeOpen(false)
      setLocationState(next); setForm(null); setReasonEdit(null)
      setCommand(false); document.querySelector('.workspace')?.scrollTo(0,0); window.scrollTo(0, 0)
    }
    function credentialsChanged() {
      if (workspaceCredential() !== credential.current) void connect()
      else setToken(deviceToken())
    }
    void connect()
    window.addEventListener('workspace-unauthorized', unauthorized)
    window.addEventListener('workspace-expired', clearSession)
    window.addEventListener('storage', credentialsChanged)
    window.addEventListener('hashchange', navigate)
    return () => {
      window.removeEventListener('workspace-unauthorized', unauthorized)
      window.removeEventListener('workspace-expired', clearSession)
      window.removeEventListener('storage', credentialsChanged)
      window.removeEventListener('hashchange', navigate)
      session.current?.abort()
      clearTimeout(retryRefreshTimer.current)
      clearTimeout(timeout.current)
    }
  }, [connect,clearSession])
  const notify = useCallback<Notify>((message,kind='success') => {
    clearTimeout(timeout.current)
    setToast(message ? {message,kind} : null); setSavedPath(null)
    timeout.current = window.setTimeout(() => setToast(null), 5500)
  }, [])
  useEffect(() => {
    function paste(event: ClipboardEvent) {
      if (!localWorkspace() && route==='capture') return
      if (event.defaultPrevented || document.querySelector('dialog[open]')) return
      if (event.composedPath().some(node => node instanceof HTMLElement &&
          (node.matches('input,textarea,select') || node.isContentEditable))) return
      const data = event.clipboardData
      if (route === 'inbox') {
        if (data?.types.includes('Files') || data?.files.length) {
          event.preventDefault(); notify(inboxDropMessage,'info')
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
      void (files.length ? uploadClipboardFiles(files, batch.upload) : batch.nativePaste()).then(result=>notify(result.message,result.kind)).catch(e => notify(errorText(e),'error'))
    }
    window.addEventListener('paste', paste)
    return () => window.removeEventListener('paste', paste)
  })
  const library = route === 'materials'
  const showMobileNav = connection !== 'pairing' && (loaded || !!token || (localWorkspace() && (!capture || !locationState.code)))
  const detail = route.startsWith('expense/')
  const board = !settings && !library && !capture && !inbox && !detail
  const item = detail ? items.find(i=>i.id===route.slice(8)) :
    board ? items.find(i=>i.id===focus) : undefined
  const page = settings?'设置与关于':library?'材料库':inbox?'手机收件':capture?'手机快传':detail?'报销事项详情':'工作台'
  useEffect(()=>{
    const id = new URLSearchParams(location.search).get('workspace') || ''
    document.title = page+' · 报销台'+(/^[0-9a-f]{16}$/.test(id)?' ['+id+']':'')
  },[page])
  async function chooseFiles() {
    if (!isDesktop()) {fileInput.current?.click();return}
    try {
      const selected = await pickImportFiles()
      if (selected.materials.length || selected.limited) {
        const result = await batch.upload(selected.materials)
        notify([result.message, selected.limited && folderLimit].filter(Boolean).join('；'),selected.limited ? 'error' : result.kind)
      }
    }
    catch(e){notify(errorText(e),'error')}
  }
  function showExportReceipt(batch:SavedExport, marked = 0) {
    notify(batch.message + (marked ? ' · 已标记 '+marked+' 笔为已提交' : ''))
    setSavedPath(batch.path ?? '')
  }
  async function doExport(ids:string[], reviewed?:Expense[]) {
    const owner = session.current
    if (!owner || owner.signal.aborted || exporting.current===owner || exported?.current()) return
    const current = currentSessionGuard()
    exporting.current=owner
    setToast(null)
    try {
      const selected = new Set(ids)
      const rows = reviewed ?? items.filter(i=>selected.has(i.id))
      if (rows.length !== selected.size) throw new Error('所选事项已变更，请刷新后重试')
      const batch = await exportSelected(rows)
      if (!current() || !batch) return
      if (batch.pending.length) setExported({batch,current})
      else showExportReceipt(batch)
    }catch(e){if (!current()) return; if (reviewed) throw e; notify(errorText(e),'error'); if (e instanceof ApiError && e.status===409) await refresh()}
    finally{if (exporting.current===owner) exporting.current=null}
  }
  const selectedIds = selected.filter(id => items.some(expense => expense.id === id))
  const exportIds = loaded && board ? selectedIds : loaded && detail && item ? [item.id] : []
  function openExport() { if (loaded && board) boardExportButton.current?.click(); else if (exportIds.length) void doExport(exportIds) }
  const commands: Command[] = [
    ...(loaded ? [{label:'导入材料',icon:'upload' as const,hint:'Ctrl I',run:()=>void chooseFiles()},
      {label:'新建事项',icon:'plus' as const,run:()=>setForm('new')}] : []),
    ...(exportIds.length || loaded && board ? [{label:board ? (exportIds.length ? '导出所选' : '导出报销包') : '导出',icon:'download' as const,hint:'Ctrl E',run:openExport}] : []),
    {label:'打开工作台',icon:'board',run:()=>{location.hash='board'}},
    {label:'外观与主题',icon:'palette',run:()=>{location.hash='settings?tab=appearance'}},
    {label:'切换明暗',icon:'moon',hint:'Ctrl Shift D',run:appearance.toggleDark},
    ...Object.entries(presets).map(([preset,label])=>({
      label:'切换到'+label,icon:'palette' as const,run:()=>appearance.update({preset:preset as Appearance['preset']}),
    })),
    {label:'纯色模式',icon:'briefcase',hint:'Ctrl Shift P',run:appearance.toggleClean},
    ...(isDesktop()?[{label:'打开数据目录',icon:'folder' as const,run:()=>void openDataDir().catch(e=>notify(errorText(e),'error'))}]:[]),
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
        openExport()
      }
    }
    function context(e:MouseEvent) {
      if (e.defaultPrevented) return
      if(isDesktop() && !(e.target as Element).closest('input,textarea,select,[contenteditable=true]') && !window.getSelection()?.toString()) e.preventDefault()
    }
    window.addEventListener('keydown',shortcut);window.addEventListener('contextmenu',context)
    return ()=>{window.removeEventListener('keydown',shortcut);window.removeEventListener('contextmenu',context)}
  })
  const reviewing = items.find(i => i.id === amountReviewId)
  const review = <ReviewPane items={items} recognizing={recognizing} editReason={editReason} titleJobs={titleJobs} onDelete={askDelete} key={item?.id} detail={detail} item={item} files={files} refresh={refresh} edit={()=>item && setAmountReviewId(item.id)} manage={()=>{
    if (!item) return
    location.hash='expense/'+item.id
  }}/>
  const importPanel = <ImportPanel items={items} files={files} refresh={refresh} batch={batch} cards={batchCards} showSuggestions={library} inLibrary={library} notify={notify} pick={()=>void chooseFiles()}/>
  return <PreviewProvider route={route} files={files} items={items} currentItemId={item?.id} refresh={refresh}><ExpenseMenus refresh={refresh} notify={notify} onExport={doExport} onDelete={askDelete}><div className={'app-shell'+(capture?' capture-shell':'')}>
    <TitleBar search={()=>setCommand(true)} notify={notify}/>
    <Sidebar route={route} items={items} count={files.length} connection={connection} network={network} notify={notify}/>
    {showMobileNav && <MobileNav route={route}/>}
    <div className={board || library || inbox ? "workspace workspace-page" : "workspace"}><SkinLayer slot="canvas"/><main>
      {!detail && !settings && !(board && loaded) && <div className="page-heading"><div><h1>{page}</h1></div></div>}
      {appearance.error && !settings && <div className="error" role="alert">{appearance.error} <button className="text-button" onClick={appearance.retry}>重新读取外观</button></div>}
      {connection === 'offline' && !settings && <div className="error retry" role="alert">{loadError} <button className="text-button" onClick={() => void connect()}>重新加载</button></div>}
      {syncDegraded && loaded && !settings && <div className="error retry" role="status">数据正在同步，当前显示上一份已同步内容 <button className="text-button" onClick={() => void refresh()}>刷新</button></div>}
      {settings ? <Suspense fallback={null}><SettingsView section={locationState.settingsTab} modelFocus={locationState.modelFocus} notify={notify}/></Suspense> : connection === 'pairing' ? <PairingCard message={loadError} authorized={changeToken} /> : connection === 'connecting' ? <p className="empty-text">正在连接工作区…</p> :
        capture && (loaded || !readRoute().code) ? <CaptureView key={sessionId} items={items} files={files} productNameDigest={locationState.productNameDigest}
          refresh={refresh} notify={notify} token={token} changeToken={changeToken} /> :
        !loaded ? null :
        inbox ? <Inbox reader={inboxReader}/> : detail ? item ? <div className="detail-workbench"><div className="detail-main"><ExpenseDetail reviewAmount={()=>setAmountReviewId(item.id)} titleJobs={titleJobs} items={items} editReason={editReason} recognizing={recognizing} onDelete={askDelete} key={item.id} item={item} files={files} refresh={refresh} notify={notify} edit={()=>setForm(item)} onExport={doExport}/></div>{review}</div> :
          <div className="card empty-state"><h2>找不到此报销事项</h2><a className="text-button" href="#board">返回工作台</a></div> :
          library ? <>{importPanel}<Library titleJobs={titleJobs} recognizing={recognizing} focusFile={locationState.materialDigest} files={files} items={items} refresh={refresh} onDeleted={batch.forget} receipts={batch.receipts} retry={batch.retry}/></> :
              <Board exportButton={boardExportButton} newExpense={()=>setForm('new')} rangeOpen={rangeOpen} setRangeOpen={setRangeOpen} onDelete={askDelete} editReason={editReason} review={wide && review} suggestions={mergedCards} analyze={assist.available ? analyze : undefined}
                refresh={refresh} items={items} files={files} notify={notify}
                ids={selectedIds} setSelected={setSelected} inspect={wide?setFocus:undefined} current={item?.id} onCurrent={setFocus} onExport={doExport}>
                {importPanel}</Board>}
      </main>
    </div>
    <input ref={fileInput} hidden type="file" multiple accept={materialAccept}
      onChange={e=>{const files=Array.from(e.target.files || []);e.target.value='';if(files.length)void batch.upload(files).then(result=>notify(result.message,result.kind)).catch(e=>notify(errorText(e),'error'))}}/>
    <FileDrop enabled={inbox || loaded && !settings && (localWorkspace() || !capture)} upload={batch.upload} notify={notify}/>
    {command && <CommandPanel items={items} files={files} actions={commands} close={()=>setCommand(false)}/>}
    {reviewing && <AmountReview item={reviewing} files={files} items={items} refresh={refresh} close={() => setAmountReviewId('')}
      saved={async message => { await refresh(); notify(message ?? '已按实付合计确认金额') }} />}
    {reasonEdit && <ItineraryEditor {...reasonEdit} items={items} close={() => setReasonEdit(null)} saved={refresh} />}
    {form && <ExpenseForm item={form === 'new' ? undefined : form} close={() => setForm(null)}
      saved={async () => { await refresh(); notify(form === 'new' ? '已新建报销事项' : '已保存报销事项') }} />}
    {loaded && exported?.current() && <SubmitExport batch={exported.batch} current={exported.current} items={items} refresh={refresh} close={marked=>{
      if (!exported.current()) return
      setExported(null)
      showExportReceipt(exported.batch, marked)
    }}/>}
    {toast && <div className={'toast'+(savedPath !== null ? ' export-receipt' : '')} data-kind={toast.kind} role={toast.kind==='error' ? 'alert' : 'status'}><Icon name={toast.kind==='success'?'circleCheck':toast.kind==='error'?'alert':'info'} size={17} />{toast.message}{savedPath && <button className="reveal" onClick={()=>void revealPathInExplorer(savedPath).catch(e=>notify(errorText(e),'error'))}>打开所在目录</button>}<button className="icon-button" onClick={() => setToast(null)} aria-label="关闭提示"><Icon name="close" size={14} /></button></div>}
    {deletion && <ExpenseConfirmation title="删除报销事项" action="确认删除" danger initial={deletion}
      close={()=>setDeletion(null)} submit={removeExpense}>{rows=>{
        const protectedCount = rows.filter(i=>!i.legacy_sealed && i.progress!=='unsubmitted').length
        const legacyCount = rows.filter(i=>i.legacy_sealed).length
        return <p>将删除 {rows.length} 项{rows.length===1 && '「'+rows[0].title+'」'}{protectedCount+legacyCount>0 && `，其中 ${protectedCount} 项已提交或已报销、${legacyCount} 项为历史封板`}。删除后将从报销记录与到账统计中移除，材料原件仍保留在材料库。</p>
      }}</ExpenseConfirmation>}
    {expired && <Modal title="当前工作区连接已失效" busy onClose={() => {}}>
      <p>{staleWorkspaceMessage}</p><button className="btn primary" onClick={() => location.reload()}>刷新窗口</button>
    </Modal>}
  </div></ExpenseMenus></PreviewProvider>
}

createRoot(document.getElementById('root')!).render(<ThemeProvider><App /></ThemeProvider>)
