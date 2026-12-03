import { useCallback, useEffect, useRef, useState, useSyncExternalStore } from 'react'
import { createRoot } from 'react-dom/client'
import { ExpenseMenus } from './components/ExpenseMenu'
import { expenseSnapshot, mutate, type SyncState, ApiError, authorizeLink, clearPairingCode, deviceToken, errorText, exportSelected, get, isWorkspaceExpired, readRoute, staleWorkspaceMessage, storeToken, type BundleSuggestion, type Expense, type SourceFile } from './api'
import { SubmitExport, type SavedExport } from './components/ExportDialogs'
import { Inbox, type PollReader } from './Inbox'
import { useWorkspaceLayout } from './useWorkspaceLayout'
import { Board, Summary } from './Board'
import { mergeSuggestions } from './components/BundleSuggestions'
import type { BundleAssistState } from './api'
import { CaptureView, PairingCard } from './CaptureView'
import { ExpenseDetail } from './ExpenseDetail'
import { ItineraryEditor } from './ItineraryEditor'
import { AmountReview, ExpenseForm } from './ExpenseForm'
import { SettingsView } from './SettingsView'
import { ImportPanel, Library, partitionSuggestions, uploadClipboardFiles, useImport } from './materials'
import { Icon, Modal, PreviewProvider } from './ui'
import { isDesktop, localWorkspace, onWindowVisible, openDataDir, pickImportFiles, revealPathInExplorer } from './desktop/bridge'
import { ThemeProvider,presets,useAppearance,type Appearance } from './theme/appearance'
import { TitleBar, Sidebar, SkinLayer } from './components/DesktopShell'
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
  const [token, setToken] = useState(deviceToken)
  const [items, setItems] = useState<Expense[]>([])
  const [suggestions, setSuggestions] = useState<BundleSuggestion[]>([])
  const [assist, setAssist] = useState<BundleAssistState>({available:false, suggestions:[]})
  const [files, setFiles] = useState<SourceFile[]>([])
  const [connection, setConnection] = useState<'connecting' | 'online' | 'pairing' | 'offline'>('connecting')
  const loaded = connection === 'online'
  const [loadError, setLoadError] = useState('')
  const [toast,setToast] = useState('')
  const [exported,setExported] = useState<SavedExport|null>(null)
  const [rangeOpen,setRangeOpen] = useState(false)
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
  const [amountReviewId, setAmountReviewId] = useState('')
  const [reasonEdit, setReasonEdit] = useState<{ item: Expense; trips: SourceFile[] } | null>(null)
  function editReason(item: Expense) {
    const linked = new Set(item.attachments.map(a => a.sha256))
    setReasonEdit({ item, trips: files.filter(f => f.role === 'itinerary' && linked.has(f.sha256)) })
  }
  const [form, setForm] = useState<Expense | 'new' | null>(null)
  const revision = useRef(0)
  const pairing = useRef<{ code: string; pending: Promise<void> } | null>(null)
  const timeout = useRef<number | undefined>(undefined)
  const refresh = useCallback(async (signal?: AbortSignal) => {
    const version = ++revision.current
    if (pairing.current) {
      try { await pairing.current.pending } catch { return }
      if (version !== revision.current) return
    }
    try {
      const [expenses, library, pending, state] = await Promise.all([
        get<Expense[]>('/expenses',signal), get<SourceFile[]>('/files',signal), get<BundleSuggestion[]>('/bundle/suggestions',signal),
        localWorkspace() ? get<BundleAssistState>('/bundle/suggestions/assist-state',signal).catch(()=>null) : null])
      if (!signal?.aborted && revision.current === version) {
        setItems(expenses); setFiles(library); setSuggestions(pending); setAssist(state ?? {available:false, suggestions:[]})
        setConnection('online'); setLoadError('')
      }
    } catch (e) {
      if (signal) throw e
      if (revision.current !== version) return
      const unauthorized = e instanceof ApiError && e.status === 401
      setItems([]); setFiles([]); setSuggestions([])
      setConnection(unauthorized ? 'pairing' : 'offline')
      setLoadError(unauthorized ? '' : errorText(e))
    }
  }, [])
  const inboxReader = useRef<PollReader | null>(null)
  const receiptReader = useRef<PollReader | null>(null)
  const managed = localWorkspace() && route !== 'capture'
  const inbox = route === 'inbox'
  const batch = useImport(refresh, receiptReader, managed)
  const {batchCards, otherCards} = partitionSuggestions(batch.receipts, suggestions)
  const mergedCards = mergeSuggestions(suggestions, assist.suggestions)
  const boardCards = mergedCards.filter(card=>card.source === 'llm' || otherCards.includes(card))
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
      notify(errorText(e))
    }
  }
  const titleJobs = {active: titleDigests, submit: submitTitle}
  useEffect(() => {
    if (!loaded || expired || route === 'capture') return
    let lastRevision: number | undefined
    let disposed = false
    let nativeVisible = false
    let timer: number | undefined
    let pending: AbortController | undefined
    const visible = () => !disposed && nativeVisible && !document.hidden
    function stop() {
      clearTimeout(timer)
      pending?.abort()
      pending = undefined
    }
    async function probe() {
      if (!visible() || pending) return
      const controller = new AbortController()
      const signal = controller.signal
      pending = controller
      let delay = 5000
      try {
        const queued = Array.from(pendingTitles.current).filter(([,phase]) => phase === 'queued').map(([digest]) => digest)
        if (!managed) {
          // Paired browsers may read individual materials, but not management sync state.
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
          delay = pendingTitles.current.size ? 1500 : 0
          return
        }
        const [state] = await Promise.all([
          get<SyncState>('/sync-state',signal), inboxReader.current?.(signal), receiptReader.current?.(signal),
        ])
        if (signal.aborted) return
        if (lastRevision !== state.revision || queued.length) {
          const version = revision.current + 1
          await refresh(signal)
          if (signal.aborted || revision.current !== version) return
          for (const digest of queued) pendingTitles.current.delete(digest)
          setRecognizing(new Set(state.active_jobs.filter(job=>!job.title_only).map(job=>job.sha256)))
          setTitleDigests(new Set([...pendingTitles.current.keys(), ...state.active_jobs.filter(job=>job.title_only).map(job=>job.sha256)]))
          lastRevision = state.revision
        }
        delay = state.active_jobs.length ? 1500 : state.listen_lan || inbox ? 5000 : 0
      } catch { /* Keep the current snapshot and retry a failed probe. */ }
      finally {
        if (pending === controller) {
          pending = undefined
          if (visible() && delay) timer = window.setTimeout(probe, delay)
        }
      }
    }
    function wake() { stop(); if (visible()) void probe() }
    const subscription = onWindowVisible(value => { nativeVisible = value; wake() })
    void subscription.catch(() => {})
    window.addEventListener('focus',wake)
    window.addEventListener('workspace-sync',wake)
    document.addEventListener('visibilitychange',wake)
    return () => {
      disposed = true; stop()
      window.removeEventListener('focus',wake)
      window.removeEventListener('workspace-sync',wake)
      document.removeEventListener('visibilitychange',wake)
      void subscription.then(unlisten=>unlisten(),()=>{})
    }
  }, [managed,loaded,expired,route,inbox,refresh])
  const [deletion,setDeletion] = useState<Expense[] | null>(null)
  const [deleteBusy,setDeleteBusy] = useState(false)
  const [deleteError,setDeleteError] = useState('')
  function askDelete(target:Expense|Expense[]) { setDeleteError(''); setDeletion(Array.isArray(target)?target:[target]) }
  const protectedCount = deletion?.filter(i=>i.progress!=='unsubmitted').length ?? 0
  const legacyCount = deletion?.filter(i=>i.legacy_sealed).length ?? 0
  async function removeExpense() {
    if (!deletion || deleteBusy) return
    const ids = new Set(deletion.map(i=>i.id))
    setDeleteBusy(true)
    try {
      await mutate('/expenses/batch-delete','POST',{items:deletion.map(expenseSnapshot),allow_protected:protectedCount+legacyCount>0})
      setDeletion(null)
      setSelected(previous=>previous.filter(value=>!ids.has(value)))
      setFocus(previous=>previous && ids.has(previous) ? null : previous)
      if (deletion.some(i=>readRoute().page==='expense/'+i.id)) location.hash='board'
      await refresh()
      notify('已删除报销事项')
    } catch (e) { setDeleteError(errorText(e)); if (e instanceof ApiError && e.status===409) await refresh() }
    finally { setDeleteBusy(false) }
  }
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
      setConnection('pairing'); setLoadError(''); setForm(null); setReasonEdit(null); setItems([]); setFiles([])
    }
    function navigate() {
      revision.current++
      setSelected([])
      setRangeOpen(false)
      setConnection('connecting'); setLoadError(''); setLocationState(readRoute()); setForm(null); setReasonEdit(null)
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
    try {
      const selected = await pickImportFiles()
      if (selected.materials.length || selected.limited) notify([await batch.upload(selected.materials), selected.limited && folderLimit].filter(Boolean).join('；'))
    }
    catch(e){notify(errorText(e))}
  }
  async function doExport(ids:string[]) {
    if(exporting.current || exported)return
    exporting.current=true
    setToast('')
    try {
      const selected = new Set(ids)
      const rows = items.filter(i=>selected.has(i.id))
      if (rows.length !== selected.size) throw new Error('所选事项已变更，请刷新后重试')
      const batch = await exportSelected(rows)
      if (!batch) return
      if (batch.pending.length) setExported(batch)
      else {
        notify(batch.message)
        setSavedPath(batch.path ?? '')
      }
    }catch(e){notify(errorText(e)); if (e instanceof ApiError && e.status===409) await refresh()}
    finally{exporting.current=false}
  }
  const selectedIds = selected.filter(id => items.some(expense => expense.id === id))
  const exportIds = loaded && board ? selectedIds : loaded && detail && item ? [item.id] : []
  function openExport() { if (exportIds.length) void doExport(exportIds); else if (loaded && board) setRangeOpen(true) }
  const commands: Command[] = [
    ...(loaded ? [{label:'导入材料',icon:'upload' as const,hint:'Ctrl I',run:()=>void chooseFiles()},
      {label:'新建事项',icon:'plus' as const,run:()=>setForm('new')}] : []),
    ...(exportIds.length || loaded && board ? [{label:board ? (exportIds.length ? '导出所选' : '导出报销包') : '导出',icon:'download' as const,hint:'Ctrl E',run:openExport}] : []),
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
  const review = <ReviewPane items={items} editReason={editReason} titleJobs={titleJobs} onDelete={askDelete} key={item?.id} detail={detail} item={item} files={files} refresh={refresh} edit={()=>item && setAmountReviewId(item.id)} manage={()=>{
    if (!item) return
    if (detail) document.getElementById('linked-materials')?.scrollIntoView({block:'start'})
    else location.hash='expense/'+item.id
  }}/>
  const importPanel = <ImportPanel items={items} files={files} refresh={refresh} batch={batch} cards={batchCards} notify={notify} pick={()=>void chooseFiles()}/>
  return <PreviewProvider files={files} items={items} refresh={refresh}><ExpenseMenus refresh={refresh} notify={notify} onExport={doExport} onDelete={askDelete}><div className={'app-shell'+(capture?' capture-shell':'')}>
    <TitleBar search={()=>setCommand(true)} notify={notify}/>
    <Sidebar route={route} items={items} count={files.length} connection={connection} notify={notify}/>
    {!capture && <nav className="mobile-nav" aria-label="手机导航"><a href="#board">报销单</a><a href="#materials">材料库</a><a href={localWorkspace() ? '#inbox' : '#capture'}>手机快传</a><a href="#settings">设置</a></nav>}
    <div className={board || library || inbox ? "workspace workspace-page" : "workspace"} ref={workspace}><SkinLayer slot="canvas"/><main>
      {!detail && !settings && !(board && loaded) && <div className="page-heading"><div><h1>{page}</h1></div></div>}
      {appearance.error && !settings && <div className="error" role="alert">{appearance.error} <button className="text-button" onClick={appearance.retry}>重新读取外观</button></div>}
      {connection === 'offline' && !settings && <div className="error retry" role="alert">{loadError} <button className="text-button" onClick={() => { setConnection('connecting'); setLocationState(readRoute()) }}>重新加载</button></div>}
      {settings ? <SettingsView section={locationState.settingsTab} notify={notify}/> : connection === 'pairing' ? <PairingCard message={loadError} authorized={value => {
        storeToken(value); setToken(value); setLoadError(''); setConnection('connecting'); void refresh()
      }} /> : connection === 'connecting' ? <p className="empty-text">正在连接工作区…</p> :
        capture && (loaded || !readRoute().code) ? <CaptureView items={items} files={files} productNameDigest={locationState.productNameDigest}
          refresh={refresh} notify={notify} token={token}
        changeToken={value => { storeToken(value); setToken(value); void refresh() }} /> :
        !loaded ? null :
        inbox ? <Inbox reader={inboxReader}/> : detail ? item ? <div className="detail-workbench"><div className="detail-main"><ExpenseDetail items={items} editReason={editReason} recognizing={recognizing} onDelete={askDelete} key={item.id} item={item} files={files} refresh={refresh} notify={notify} edit={()=>setForm(item)} onExport={doExport}/></div>{review}</div> :
          <div className="card empty-state"><h2>找不到此报销事项</h2><a className="text-button" href="#board">返回报销单</a></div> :
          library ? <>{importPanel}<Library titleJobs={titleJobs} recognizing={recognizing} focusFile={locationState.materialDigest} files={files} items={items} refresh={refresh} onDeleted={batch.forget}/></> :
              <Board newExpense={()=>setForm('new')} rangeOpen={rangeOpen} setRangeOpen={setRangeOpen} onDelete={askDelete} editReason={editReason} review={wide && review} suggestions={boardCards} analyze={assist.available ? analyze : undefined}
                refresh={refresh} items={items} files={files} notify={notify}
                ids={selectedIds} setSelected={setSelected} inspect={wide?setFocus:undefined} current={item?.id} onCurrent={setFocus} onExport={doExport}>
                <Summary items={items}/>{importPanel}</Board>}
      </main>
    </div>
    <input ref={fileInput} hidden type="file" multiple accept={materialAccept}
      onChange={e=>{const files=Array.from(e.target.files || []);e.target.value='';if(files.length)void batch.upload(files).then(notify).catch(e=>notify(errorText(e)))}}/>
    <FileDrop enabled={inbox || loaded && !settings && (localWorkspace() || !capture)} upload={batch.upload} notify={notify}/>
    {command && <CommandPanel items={items} files={files} actions={commands} close={()=>setCommand(false)}/>}
    {reviewing && <AmountReview item={reviewing} close={() => setAmountReviewId('')}
      saved={async () => { await refresh(); notify('已按实付合计确认金额') }} />}
    {reasonEdit && <ItineraryEditor {...reasonEdit} items={items} close={() => setReasonEdit(null)} saved={refresh} />}
    {form && <ExpenseForm item={form === 'new' ? undefined : form} close={() => setForm(null)}
      saved={async () => { await refresh(); notify(form === 'new' ? '已新建报销事项' : '已保存报销事项') }} />}
    {exported && <SubmitExport batch={exported} items={items} refresh={refresh} notify={notify} close={()=>setExported(null)}/>}
    {toast && <div className="toast" role="status"><Icon name="circleCheck" size={17} />{toast}{savedPath && <button className="reveal" onClick={()=>void revealPathInExplorer(savedPath).catch(e=>notify(errorText(e)))}>打开所在目录</button>}<button className="icon-button" onClick={() => setToast('')} aria-label="关闭提示"><Icon name="close" size={14} /></button></div>}
    {deletion && <Modal title="删除报销事项" busy={deleteBusy} onClose={()=>setDeletion(null)}>
      <p className="modal-copy">将删除 {deletion.length} 项{deletion.length===1 && '「'+deletion[0].title+'」'}{protectedCount+legacyCount>0 && `，其中 ${protectedCount} 项已提交或已报销、${legacyCount} 项为历史封板`}。删除后将从报销记录与到账统计中移除，材料原件仍保留在材料库。</p>
      {deleteError && <p className="error inset" role="alert">{deleteError}</p>}
      <div className="modal-foot"><button className="btn secondary" data-initial-focus disabled={deleteBusy} onClick={()=>setDeletion(null)}>取消</button>
        <button className="btn danger" disabled={deleteBusy || !!deleteError} onClick={()=>void removeExpense()}>确认删除</button></div></Modal>}
    {expired && <Modal title="当前工作区连接已失效" busy onClose={() => {}}>
      <p>{staleWorkspaceMessage}</p><button className="btn primary" onClick={() => location.reload()}>刷新窗口</button>
    </Modal>}
  </div></ExpenseMenus></PreviewProvider>
}

createRoot(document.getElementById('root')!).render(<ThemeProvider><App /></ThemeProvider>)
