import { ExpenseConfirmation } from './components/ExpenseConfirmation'
import { useLayoutEffect, useMemo, useState, type ReactNode, type RefObject } from 'react'
import { PayoutReconcileModal } from './components/PayoutReconcileModal'
import { ExportRange } from './components/ExportDialogs'
import { BundleSuggestions } from './components/BundleSuggestions'
import { ProgressBadge, useExpenseContextMenu } from './components/ExpenseMenu'
import { ProgressControl } from './components/ProgressControl'
import { ApiError, type Notify, claimSummary, confirmedClaim, displayClaim, expenseProgress, isReadyForSubmission, progressNames, amountLabel, mutate, type BundleSuggestion, type SourceFile, categoryNames, errorText, reasonIssue, roleNames, money, yuan, type Expense } from './api'
import { Icon, ListCheck, PaperArt, WorkspaceEmpty } from './ui'

export function Summary({ items, onPayout }: { items: Expense[]; onPayout: () => void }) {
  const drafts = byProgress(items, 'unsubmitted')
  const submitted = byProgress(items, 'submitted')
  const ready = readyForSubmission(drafts).length
  const total = claimSummary(items)
  const canReconcile = items.some(item => !item.legacy_sealed && item.progress !== 'reimbursed' && confirmedClaim(item) != null)
  const frozen = claimSummary(submitted)
  return <section className="summary" aria-label="报销概览">
    <div className="metric total"><div className="metric-label"><Icon name="wallet" size={18} />已核定金额合计</div>
      <div className="big-money">{total.cents === null ? '—' : <><small>¥</small>{yuan(total.cents)}</>}</div>
      <span className="metric-foot">已核定 {total.known} 笔{total.pending}</span><PaperArt /></div>
    {([{ title:'未提交', count:drafts.length, ready:true, foot:'可申报 '+ready+' 笔 · 需处理 '+(drafts.length-ready)+' 笔' },
      { title:'已提交待到账', count:submitted.length, ready:false, foot:'已知申报额 '+money(frozen.cents)+frozen.pending }]).map(m =>
      <div key={m.title} className={'metric standard ' + (m.ready ? 'complete' : 'pending')}>
        <div className="metric-label"><span className="metric-icon"><Icon name={m.ready ? 'circleCheck' : 'clock'} size={19} /></span>{m.title}</div>
        <div className="metric-value">{m.count}<small>笔</small></div>
        <div className="metric-bottom"><span className="metric-foot"><i className="dot" />{m.foot}</span>
          {!m.ready && canReconcile && <button className="text-button" onClick={onPayout}>到账核对</button>}</div>
      </div>)}
  </section>
}

export function byProgress(items:Expense[], progress:string) {
  return items.filter(item => progress === 'all' || expenseProgress(item) === progress)
}
export function readyForSubmission(items:Expense[]) {
  return items.filter(isReadyForSubmission)
}

function BoardIssue({ item, editReason }: { item: Expense; editReason: (item: Expense) => void }) {
  const { conflicts, missing, light } = item.status
  if (conflicts.length) return <small className="conflict">票面金额冲突</small>
  if (missing.includes('multiple_itineraries')) return <small>需拆分行程单</small>
  const reason = reasonIssue(item)
  if (reason) return item.sealed ? <small>{reason}</small> :
    <button type="button" className="text-button reason-issue" onClick={() => editReason(item)}>{reason}</button>
  const role = missing.find((key): key is keyof typeof roleNames => key in roleNames)
  if (role) return <small>缺{roleNames[role]}</small>
  if (missing.includes('invoice_amount')) return <small>发票金额待核对</small>
  if (missing.includes('invoice_coverage')) return <small>发票金额不足</small>
  return light === 'red' ? <small>实付待核对</small> : null
}
export function Board({ exportButton, children, review, items, files, ids, setSelected, notify, suggestions, analyze, refresh, inspect, current, onCurrent, onExport, onDelete, editReason, newExpense, rangeOpen, setRangeOpen }: {
  exportButton?:RefObject<HTMLButtonElement|null>; children?: ReactNode; newExpense: () => void; rangeOpen: boolean; setRangeOpen: (value:boolean) => void
  editReason: (item: Expense) => void
  analyze?: () => Promise<string>
  onDelete:(items:Expense[])=>void; review: ReactNode; ids: string[]; setSelected: (ids: string[]) => void
  onCurrent: (id: string) => void
  current?: string; inspect?: (id:string)=>void; onExport:(ids:string[],reviewed?:Expense[])=>Promise<void>
  suggestions: BundleSuggestion[]; refresh: () => Promise<void>; items: Expense[]; files: SourceFile[]; notify: Notify }) {
  const contextMenu = useExpenseContextMenu()
  const idSet = useMemo(() => new Set(ids), [ids])
  const selectedItems = useMemo(() => items.filter(i => idSet.has(i.id)), [items, idSet])
  const [payout,setPayout] = useState(false)
  const [acting, setActing] = useState(false)
  const [suggestionsOpen, setSuggestionsOpen] = useState(false)
  const [analyzing, setAnalyzing] = useState(false)
  async function analyzeOnce() {
    if (!analyze || analyzing) return
    setAnalyzing(true)
    try { const notice = await analyze(); if (notice) notify(notice) }
    catch (e) { setError(errorText(e)) }
    finally { setAnalyzing(false) }
  }

  const [filter, setFilter] = useState('all')
  const [search, setSearch] = useState('')
  const [error, setError] = useState('')
  const [progress,setProgress] = useState('all')
  const query = search.trim().toLowerCase()
  const pool = useMemo(() => byProgress(items,progress).filter(item => item.title.toLowerCase().includes(query)), [items, progress, query])
  const shown = useMemo(() => pool.filter(item => filter === 'all' || item.status.light === filter).reverse(), [pool, filter])
  const shownSet = useMemo(() => new Set(shown.map(row => row.id)), [shown])
  const hiddenCount = useMemo(() => selectedItems.filter(i => !shownSet.has(i.id)).length, [selectedItems, shownSet])
  const [crossExport,setCrossExport] = useState<Expense[]|null>(null)
  const checked = !inspect && ids.filter(id => shownSet.has(id)).at(-1)
  const visibleCurrent = checked || (current && shownSet.has(current) ? current : '') || shown[0]?.id || ''
  useLayoutEffect(() => {
    onCurrent(visibleCurrent)
  }, [onCurrent, visibleCurrent])
  const byHash = useMemo(() => new Map(files.map(file => [file.sha256, file])), [files])
  function description(item: Expense) {
    const first = byHash.get(item.attachments[0]?.sha256)
    return first && [first.item_title, first.merchant].filter(value => value && value !== item.title).join(' · ')
  }
  const ready = useMemo(() => readyForSubmission(shown), [shown])
  const green = useMemo(() => pool.filter(i=>i.status.light==='green').length, [pool])
  const allShown = shown.length > 0 && shown.every(item => idSet.has(item.id))
  const partlyShown = !allShown && shown.some(item => idSet.has(item.id))
  function selectShown() {
    const others = ids.filter(id => !shownSet.has(id))
    setSelected(allShown ? others : [...others, ...shown.map(item => item.id)])
  }
  async function change(path: string, message: string, body?: object) {
    setActing(true); setError('')
    try { await mutate(path, 'POST', body); await refresh(); notify(message) }
    catch (e) { setError(errorText(e)); await refresh() } finally { setActing(false) }
  }
  return <><div className="page-heading board-heading"><div><h1>工作台</h1></div><div className="actions" role="group" aria-label="工作台操作">
    <button ref={exportButton} disabled={!shown.length && !selectedItems.length} className="btn primary" onClick={()=>{
      if (hiddenCount) setCrossExport(selectedItems)
      else if (ids.length) {
        setError('')
        void onExport(ids,selectedItems).catch(async e=>{
          const message = errorText(e)
          setError(message); notify(message,'error')
          if (e instanceof ApiError && e.status===409) await refresh()
        })
      }
      else setRangeOpen(true)
    }}><Icon name="download" size={16}/>
      {ids.length ? '导出所选（'+ids.length+'）' : '导出报销包'}</button>
  </div></div>
    {rangeOpen && <ExportRange rows={shown} ready={ready} refresh={refresh} close={()=>setRangeOpen(false)}
      confirm={rows=>onExport(rows.map(i=>i.id),rows)}/>}
    {crossExport && <ExpenseConfirmation title="导出所选事项" action="确认导出" initial={crossExport} close={()=>setCrossExport(null)}
      submit={rows=>onExport(rows.map(i=>i.id),rows)}>{rows=><p>将导出所选的 {rows.length} 项。</p>}</ExpenseConfirmation>}
    {payout && <PayoutReconcileModal ids={ids} close={()=>setPayout(false)} refresh={refresh} notify={notify}/>}
    <Summary items={items} onPayout={()=>setPayout(true)}/>
    {children}
    {(suggestions.length > 0 || analyze) && <section className="suggestions-section">
      <button className="suggestions-toggle" aria-expanded={suggestionsOpen} onClick={()=>setSuggestionsOpen(!suggestionsOpen)}>
        <Icon name="spark" size={16}/>归集建议 · {suggestions.length}<Icon name="chevron" size={15}/></button>
      {suggestionsOpen && <>{analyze && <div className="bundle-analyze"><button className="btn secondary" disabled={analyzing}
    onClick={()=>void analyzeOnce()}><Icon name="spark" size={15}/>{analyzing ? '正在分析…' : '大模型分析未归集事项'}</button></div>}
    <BundleSuggestions cards={suggestions} files={files} refresh={refresh} notify={notify}/></>}</section>}
    <div className="workbench"><section className="card board-list">
    <div className="section-head"><div className="heading-icon"><Icon name="list" size={19} /><h2>报销事项</h2></div>
      <div className="actions"><button className="text-button create-expense" onClick={newExpense}><Icon name="plus" size={15}/>新建事项</button>{ids.length > 1 && <button className="btn secondary" disabled={acting || items.some(i => ids.includes(i.id) && i.sealed)}
        title="保留最先选择的事项" onClick={() => void change('/expenses/merge', '已合并事项', {expense_ids: ids})}>合并事项</button>}</div></div>
    {items.length > 0 && <div className="list-tools"><div className="segments" aria-label="齐套状态筛选">
      {([['all', '全部', pool.length], ['green', '已通过核对', green], ['red', '需处理', pool.length - green]] as const).map(([v, label, count]) =>
        <button key={v} aria-pressed={filter === v} className={filter === v ? 'active' : ''} onClick={() => setFilter(v)}>{label}<span>{count}</span></button>)}
    </div><select aria-label="按报销进度筛选" value={progress} onChange={e=>setProgress(e.target.value)}>
      <option value="all">全部进度</option>{Object.entries(progressNames).map(([k,v])=><option key={k} value={k}>{v}</option>)}
      {items.some(i=>i.legacy_sealed) && <option value="legacy">历史封板</option>}</select><label className="search"><Icon name="search" size={16} /><input aria-label="搜索事项" placeholder="搜索事项" value={search} onChange={e => setSearch(e.target.value)} /></label>
      {shown.length > 0 && <ListCheck className="mobile-selection" caption name="全选当前列表" mixed={partlyShown} checked={allShown} onChange={selectShown} />}</div>}
    {shown.length > 0 ? <div className="board-rows"><table className="expense-table"><thead><tr><th className="check-cell"><ListCheck name="全选当前列表" mixed={partlyShown} checked={allShown} onChange={selectShown} /></th>
      <th>事项名称</th><th className="category">分类</th><th>申报金额</th><th>状态</th><th aria-label="详情" /></tr></thead>
      <tbody>{shown.map(item => <tr key={item.id} tabIndex={0} {...contextMenu(item)} onKeyDown={e=>{
        if (e.target===e.currentTarget && (e.key==='Enter' || e.key===' ')) {
          e.preventDefault()
          if (inspect) inspect(item.id)
          else location.hash='expense/'+item.id
        } else contextMenu(item).onKeyDown(e)
      }} className={item.id===current ? 'inspected' : undefined} onClick={event => {
        if ((event.target as Element).closest('a, button, input, .check-cell') || window.getSelection()?.toString()) return
        if (inspect) inspect(item.id)
        else location.hash = 'expense/' + item.id
      }}>
        <td className="check-cell"><ListCheck name={'选择' + item.title} checked={ids.includes(item.id)}
          onChange={() => setSelected(ids.includes(item.id) ? ids.filter(id => id !== item.id) : [...ids, item.id])} /></td>
        <td className="item-name"><a href={'#expense/' + item.id}>{item.title}</a>{description(item) && <small>{description(item)}</small>}<small>{item.expense_date || '未填写日期'} · {item.attachments.length} 份材料</small></td>
        <td className="category">{categoryNames[item.category]}</td><td className="claim">{money(displayClaim(item))}{amountLabel(item) && <small>{amountLabel(item)}</small>}</td>
        <td className="status-cell"><ProgressBadge item={item} />
          <BoardIssue item={item} editReason={row => { onCurrent(row.id); editReason(row) }} /></td>
        <td className="row-link"><a href={'#expense/' + item.id} aria-label={'查看' + item.title}><Icon name="chevron" size={16} /></a></td>
      </tr>)}</tbody></table></div> :
      items.length > 0 ? <div className="empty-state"><Icon name="receipt" size={28}/><strong>没有匹配的报销事项</strong>
        <button className="text-button" onClick={() => { setFilter('all'); setSearch(''); setProgress('all') }}>清除筛选</button></div> :
      <WorkspaceEmpty icon="receipt" title="暂无报销事项" description="拖入报销材料可自动创建草稿，也可点击「新建事项」。" />}
    {(shown.length > 0 || ids.length > 0) && <div className="table-foot"><span>{hiddenCount ? `已选 ${ids.length} 项，其中 ${hiddenCount} 项不在当前列表` : <>已选择 <b>{ids.length}</b> 项</>}</span>{ids.length>0 && <><ProgressControl items={selectedItems} refresh={refresh}/><button className="text-button danger" onClick={()=>onDelete(selectedItems)}>删除所选</button></>}<button className="text-button" disabled={!ready.length} onClick={() => setSelected(ready.map(i => i.id))}>全选可申报项</button></div>}
    {error && <p className="error inset" role="alert">{error}</p>}
  </section>{review}</div></>
}
