import { useState } from 'react'
import { roleNames, type Expense, type SourceFile } from '../api'
import { localWorkspace } from '../desktop/bridge'
import { Icon, Modal, type IconName } from '../ui'

export interface Command { label: string; icon: IconName; run: () => void; hint?: string }
export function CommandPanel({ items, files, actions, close }: { items: Expense[]; files: SourceFile[]; actions: Command[]; close: () => void }) {
  const [query, setQuery] = useState('')
  const [index, setIndex] = useState(0)
  const term = query.trim().toLowerCase()
  const rows: Command[] = [
    ...[...actions, { label: '打开手机快传', icon: 'phone' as const, run: () => { location.hash = localWorkspace() ? 'inbox' : 'capture' } }].filter(a => a.label.includes(term)),
    ...items.filter(i => [i.title, i.reason, ...i.transactions.map(t => t.title)].join(' ').toLowerCase().includes(term))
      .map(i => ({ label: i.title, icon: 'receipt' as const, hint: '报销事项', run: () => { location.hash = 'expense/' + i.id } })),
    ...files.filter(f => [f.item_title, f.original_name, f.invoice?.invoice_no, f.order_no, f.merchant].join(' ').toLowerCase().includes(term))
      .map(f => ({ label: f.item_title || f.original_name, icon: 'file' as const, hint: roleNames[f.role], run: () => { location.hash = 'materials?file=' + f.sha256 } })),
  ]
  function choose(row?: Command) { if (row) { close(); row.run() } }
  const search = <label className="command-search"><Icon name="search" size={20}/><input data-initial-focus
    aria-label="搜索商品、发票或命令" placeholder="搜索事项、商品、发票号码或命令…" value={query} onChange={e => { setQuery(e.target.value); setIndex(0) }}
    onKeyDown={e => {
      if (e.nativeEvent.isComposing) return
      if (e.key === 'Enter') { e.preventDefault(); choose(rows[index]) }
      if (rows.length && ['ArrowDown', 'ArrowUp'].includes(e.key)) {
        e.preventDefault(); const next = (index + (e.key === 'ArrowDown' ? 1 : -1) + rows.length) % rows.length
        setIndex(next); document.getElementById('command-' + next)?.scrollIntoView({ block: 'nearest' })
      }
    }} /></label>
  return <Modal title="工作区搜索" onClose={close} header={search}><div className="command-results">{rows.map((r, i) => <button id={'command-' + i} key={i} className={i === index ? 'current' : ''}
      onClick={() => choose(r)}><Icon name={r.icon} size={17} /><span>{r.label}</span><small>{r.hint}</small></button>)}
      {!rows.length && <p className="empty-text">没有匹配的事项、材料或命令</p>}</div></Modal>
}
