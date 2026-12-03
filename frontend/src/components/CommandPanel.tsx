import { useState } from 'react'
import { phoneDestination, roleNames, type Expense, type SourceFile } from '../api'
import { Icon, Modal, type IconName } from '../ui'

export interface Command { label: string; icon: IconName; run: () => void; hint?: string }
export function CommandPanel({ items, files, actions, close }: { items: Expense[]; files: SourceFile[]; actions: Command[]; close: () => void }) {
  const [query, setQuery] = useState('')
  const [index, setIndex] = useState(0)
  const term = query.trim().toLowerCase()
  const phone = phoneDestination()
  const rows: Command[] = [
    ...[...actions, { label: '打开'+phone.name, icon: 'phone' as const, run: () => { location.hash = phone.page } }].filter(a => a.label.includes(term)),
    ...items.filter(i => [i.title, i.reason, ...i.transactions.map(t => t.title)].join(' ').toLowerCase().includes(term))
      .map(i => ({ label: i.title, icon: 'receipt' as const, hint: '报销事项', run: () => { location.hash = 'expense/' + i.id } })),
    ...files.filter(f => [f.item_title, f.original_name, f.invoice?.invoice_no, f.order_no, f.merchant].join(' ').toLowerCase().includes(term))
      .map(f => ({ label: f.item_title || f.original_name, icon: 'file' as const, hint: roleNames[f.role], run: () => { location.hash = 'materials?file=' + f.sha256 } })),
  ]
  const active = Math.min(index, rows.length - 1)
  function choose(row?: Command) { if (row) { close(); row.run() } }
  const search = <label className="command-search"><Icon name="search" size={20}/><input data-initial-focus role="combobox" aria-expanded="true" aria-controls="command-results"
    aria-autocomplete="list" aria-activedescendant={active >= 0 ? 'command-'+active : undefined}
    aria-label="搜索商品、发票或命令" placeholder="搜索事项、商品、发票号码或命令…" value={query} onChange={e => { setQuery(e.target.value); setIndex(0) }}
    onKeyDown={e => {
      if (e.nativeEvent.isComposing) return
      if (e.key === 'Enter') { e.preventDefault(); choose(rows[active]) }
      if (rows.length && ['ArrowDown', 'ArrowUp'].includes(e.key)) {
        e.preventDefault(); const next = (active + (e.key === 'ArrowDown' ? 1 : -1) + rows.length) % rows.length
        setIndex(next); document.getElementById('command-' + next)?.scrollIntoView({ block: 'nearest' })
      }
    }} /></label>
  return <Modal title="工作区搜索" onClose={close} header={search}><div className="command-results" id="command-results" role="listbox" aria-label="搜索结果">{rows.map((r, i) => <button id={'command-' + i} key={i} role="option" aria-selected={i === active} tabIndex={-1} className={i === active ? 'current' : ''}
      onClick={() => choose(r)}><Icon name={r.icon} size={17} /><span>{r.label}</span><small>{r.hint}</small></button>)}
      {!rows.length && <p className="empty-text">没有匹配的事项、材料或命令</p>}</div></Modal>
}
