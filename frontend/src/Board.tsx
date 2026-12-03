import { useLayoutEffect, useState, type ReactNode } from 'react'
import { PayoutReconcileModal } from './components/PayoutReconcileModal'
import { ProgressBadge, useExpenseContextMenu } from './components/ExpenseMenu'
import { ProgressControl } from './components/ProgressControl'
import { confirmedClaim, displayClaim, progressNames, amountLabel, mutate, roleNames, type BundleSuggestion, type Transaction, type SourceFile, categoryNames, errorText, issues, money, yuan, type Expense } from './api'
import { Icon, ListCheck, PaperArt, WorkspaceEmpty } from './ui'

export function Summary({ items }: { items: Expense[] }) {
  const drafts = items.filter(i=>i.progress==='unsubmitted')
  const submitted = items.filter(i=>i.progress==='submitted')
  const ready = drafts.filter(i=>i.status.light==='green').length
  return <section className="summary" aria-label="报销概览">
    <div className="metric total"><div className="metric-label"><Icon name="wallet" size={18} />已确认申报金额</div>
      <div className="big-money"><small>¥</small>{yuan(items.reduce((sum, i) => sum + (confirmedClaim(i) ?? 0), 0))}</div>
      <span className="metric-foot">共 <b>{items.length}</b> 笔报销事项</span><PaperArt /></div>
    {([{ title:'未提交', count:drafts.length, ready:true, foot:'可申报 '+ready+' 笔 · 待补齐 '+(drafts.length-ready)+' 笔' },
      { title:'已提交待到账', count:submitted.length, ready:false, foot:'已知申报额 '+money(submitted.reduce((s,i)=>s+(i.submitted_amount_cents??0),0)) }]).map(m =>
      <div key={m.title} className={'metric standard ' + (m.ready ? 'complete' : 'pending')}>
        <div className="metric-label"><span className="metric-icon"><Icon name={m.ready ? 'circleCheck' : 'clock'} size={19} /></span>{m.title}</div>
        <div className="metric-value">{m.count}<small>笔</small></div>
        <span className="metric-foot"><i className="dot" />{m.foot}</span>
      </div>)}
  </section>
}

function Evidence({ tx, files }: { tx: Transaction; files: SourceFile[] }) {
  const detail = files.find(f => tx.source_hashes.includes(f.sha256) && f.amount_cents !== null)
  return <div className="bundle-evidence"><small>{tx.roles.map(r => roleNames[r]).join(' / ')} · {tx.date || '日期未知'}</small>
    <b>{tx.title}</b>{tx.merchant && <span>{tx.merchant}</span>}
    <div>{tx.paid_cents !== null && <strong>本笔计入实付 {money(tx.paid_cents)}</strong>}
      {tx.original_paid_cents !== tx.paid_cents && <span>原凭证实付 {money(tx.original_paid_cents)}</span>}
      {tx.invoice_cents !== null && <strong>票面 {money(tx.invoice_cents)}</strong>}
      {tx.paid_cents === null && tx.invoice_cents === null && detail && <strong>明细 {money(detail.amount_cents)}</strong>}</div></div>
}

export function byProgress(items:Expense[], progress:string) {
  return items.filter(i=>progress==='all' || (progress==='legacy' ? i.legacy_sealed : i.progress===progress))
}
export function readyForSubmission(items:Expense[]) {
  return items.filter(i=>i.progress==='unsubmitted' && !i.sealed && i.status.light==='green')
}
export function Board({ review, items, files, ids, setSelected, notify, suggestions, refresh, inspect, current, onCurrent, onExport, onDelete }: {
  onDelete:(items:Expense[])=>void; review: ReactNode; ids: string[]; setSelected: (ids: string[]) => void
  onCurrent: (id: string) => void
  current?: string; inspect?: (id:string)=>void; onExport:(ids:string[])=>Promise<void>
  suggestions: BundleSuggestion[]; refresh: () => Promise<void>; items: Expense[]; files: SourceFile[]; notify: (message: string) => void }) {
  const contextMenu = useExpenseContextMenu()
  const selectedItems = items.filter(i=>ids.includes(i.id))
  const [payout,setPayout] = useState(false)
  const [acting, setActing] = useState(false)
  const [expanded,setExpanded] = useState(true)
  const [page, setPage] = useState(0)
  const [filter, setFilter] = useState('all')
  const [search, setSearch] = useState('')
  const [exporting, setExporting] = useState(false)
  const [error, setError] = useState('')
  const [progress,setProgress] = useState('all')
  const pool = byProgress(items,progress)
  const shown = pool.filter(item => (filter === 'all' || item.status.light === filter) && item.title.toLowerCase().includes(search.trim().toLowerCase())).reverse()
  const checked = !inspect && ids.filter(id => shown.some(item => item.id === id)).at(-1)
  const visibleCurrent = checked || shown.find(item => item.id === current)?.id || shown[0]?.id || ''
  useLayoutEffect(() => {
    onCurrent(visibleCurrent)
  }, [onCurrent, visibleCurrent])
  const byHash = new Map(files.map(file => [file.sha256, file]))
  function description(item: Expense) {
    const first = byHash.get(item.attachments[0]?.sha256)
    return first && [first.item_title, first.merchant].filter(value => value && value !== item.title).join(' · ')
  }
  const ready = readyForSubmission(shown)
  const green = pool.filter(i=>i.status.light==='green').length
  const allShown = shown.length > 0 && shown.every(item => ids.includes(item.id))
  const partlyShown = !allShown && shown.some(item => ids.includes(item.id))
  function selectShown() {
    const others = ids.filter(id => !shown.some(item => item.id === id))
    setSelected(allShown ? others : [...others, ...shown.map(item => item.id)])
  }
  async function download() {
    setError(''); setExporting(true)
    try { await onExport(ids) }
    catch (e) { setError(errorText(e)) } finally { setExporting(false) }
  }
  async function change(path: string, message: string, body?: object) {
    setActing(true); setError('')
    try { await mutate(path, 'POST', body); await refresh(); notify(message) }
    catch (e) { setError(errorText(e)); await refresh() } finally { setActing(false) }
  }
  const index = Math.min(page, suggestions.length - 1)
  const card = suggestions[index]
  return <>{card && <details className="card bundle-card" open={expanded} onToggle={e=>setExpanded(e.currentTarget.open)}><summary>智能归集建议 <small>{suggestions.length}</small></summary>
    <div className="section-head"><h3>核对交易</h3><div className="actions">
      <button className="icon-button pager" disabled={index <= 0} aria-label="上一条建议" onClick={() => setPage(index - 1)}><Icon name="back" /></button>
      <small>{index + 1} / {suggestions.length}</small>
      <button className="icon-button pager" disabled={index + 1 >= suggestions.length} aria-label="下一条建议" onClick={() => setPage(index + 1)}><Icon name="chevron" /></button></div></div>
    <div className="bundle-compare">{(card.kind === 'combine'
      ? [card.left_transactions, card.right_transactions] : [[card.left], [card.right]]).map(side =>
      <div key={side[0].id}>{side.map(tx => <Evidence key={tx.id} tx={tx} files={files} />)}</div>)}</div>
    <div className="bundle-foot"><span>{card.kind === 'combine' ? '同日消费，可保留各笔交易并合报' : '疑似同一笔消费，请核对凭证'}</span>
      <div className="actions"><button className="btn secondary" disabled={acting} onClick={() => void change('/bundle/suggestions/' + card.id + '/reject', '已永久忽略该关联')}>不是同一笔</button>
      <button className="btn primary" disabled={acting} onClick={() => void change('/bundle/suggestions/' + card.id + '/confirm', '已确认归集')}>{card.kind === 'combine' ? '确认合报' : '确认合并'}</button></div></div></details>}
    <div className="workbench"><section className="card board-list">
    <div className="section-head"><div className="heading-icon"><Icon name="list" size={19} /><h2>报销事项</h2></div>
      <div className="actions">{ids.length > 1 && <button className="btn secondary" disabled={acting || items.some(i => ids.includes(i.id) && i.sealed)}
        title="保留最先选择的事项" onClick={() => void change('/expenses/merge', '已合并事项', {expense_ids: ids})}>合并事项</button>}
      <button className="btn secondary payout-trigger" onClick={()=>setPayout(true)}>到账核对</button>
      {items.length>0 && <button className="btn secondary export" disabled={!ids.length || exporting} onClick={download}><Icon name="download" size={16} />
        {exporting ? '正在导出…' : '导出所选'}</button>}</div></div>
    {payout && <PayoutReconcileModal ids={ids} close={()=>setPayout(false)} refresh={refresh} notify={notify}/>}
    {items.length > 0 && <div className="list-tools"><div className="segments" aria-label="齐套状态筛选">
      {([['all', '全部', pool.length], ['green', '可申报', green], ['red', '待补齐', pool.length - green]] as const).map(([v, label, count]) =>
        <button key={v} aria-pressed={filter === v} className={filter === v ? 'active' : ''} onClick={() => setFilter(v)}>{label}<span>{count}</span></button>)}
    </div><select aria-label="按报销进度筛选" value={progress} onChange={e=>setProgress(e.target.value)}>
      <option value="all">全部进度</option>{Object.entries(progressNames).map(([k,v])=><option key={k} value={k}>{v}</option>)}
      {items.some(i=>i.legacy_sealed) && <option value="legacy">历史封板</option>}</select><label className="search"><Icon name="search" size={16} /><input aria-label="搜索事项" placeholder="搜索事项" value={search} onChange={e => setSearch(e.target.value)} /></label>
      {shown.length > 0 && <ListCheck className="mobile-selection" caption name="全选当前列表" mixed={partlyShown} checked={allShown} onChange={selectShown} />}</div>}
    {shown.length > 0 ? <div className="board-rows"><table className="expense-table"><thead><tr><th className="check-cell"><ListCheck name="全选当前列表" mixed={partlyShown} checked={allShown} onChange={selectShown} /></th>
      <th>事项名称</th><th className="category">分类</th><th>申报金额</th><th>状态</th><th aria-label="详情" /></tr></thead>
      <tbody>{shown.map(item => <tr key={item.id} tabIndex={0} {...contextMenu(item)} className={item.id===current ? 'inspected' : undefined} onClick={event => {
        if ((event.target as Element).closest('a, button, input, .check-cell') || window.getSelection()?.toString()) return
        if (inspect) inspect(item.id)
        else location.hash = 'expense/' + item.id
      }}>
        <td className="check-cell"><ListCheck name={'选择' + item.title} checked={ids.includes(item.id)}
          onChange={() => setSelected(ids.includes(item.id) ? ids.filter(id => id !== item.id) : [...ids, item.id])} /></td>
        <td className="item-name"><a href={'#expense/' + item.id} onClick={e=>{if(inspect){e.preventDefault();inspect(item.id)}}}>{item.title}</a>{description(item) && <small>{description(item)}</small>}<small>{item.expense_date || '未填写日期'} · {item.attachments.length} 份材料</small></td>
        <td className="category">{categoryNames[item.category]}</td><td className="claim">{money(displayClaim(item))}{amountLabel(item) && <small>{amountLabel(item)}</small>}</td>
        <td className="status-cell"><ProgressBadge item={item} />{issues(item) && <small>{issues(item)}</small>}</td>
        <td className="row-link"><a href={'#expense/' + item.id} aria-label={'查看' + item.title}><Icon name="chevron" size={16} /></a></td>
      </tr>)}</tbody></table></div> :
      items.length > 0 ? <div className="empty-state"><Icon name="receipt" size={28}/><strong>没有匹配的报销事项</strong>
        <button className="text-button" onClick={() => { setFilter('all'); setSearch(''); setProgress('all') }}>清除筛选</button></div> :
      <WorkspaceEmpty icon="receipt" title="暂无报销事项" description="拖入报销材料可自动创建草稿，也可点击「新建事项」。" />}
    {(shown.length > 0 || ids.length > 0) && <div className="table-foot"><span>已选择 <b>{ids.length}</b> 项</span>{ids.length>0 && <><ProgressControl items={selectedItems} refresh={refresh}/><button className="text-button danger" onClick={()=>onDelete(selectedItems)}>删除所选</button></>}<button className="text-button" disabled={!ready.length || exporting} onClick={() => setSelected(ready.map(i => i.id))}>全选可申报项</button></div>}
    {error && <p className="error inset" role="alert">{error}</p>}
  </section>{review}</div></>
}
