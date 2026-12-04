import type { Notify } from '../api'
import { useExpenseContextMenu } from './ExpenseMenu'
import { useEffect, useRef, useState, type CSSProperties } from 'react'
import { errorText, money, phoneDestination, type Expense } from '../api'
import { hideToTray, isDesktop, isMaximized, minimizeWindow, openDataDir, startWindowDrag, toggleMaximize } from '../desktop/bridge'
import { ThemeImage, useAppearance } from '../theme/appearance'
import { Icon, type IconName } from '../ui'

export function TitleBar({ search, notify }: { search: () => void; notify: Notify }) {
  const { dark, toggleDark, theme, toggleClean, ready } = useAppearance()
  const [max, setMax] = useState(false)
  const press = useRef<{ x: number; y: number } | null>(null)
  function run(task: Promise<unknown>) { void task.catch(e => notify(errorText(e),'error')) }
  useEffect(() => {
    if (!isDesktop()) return
    const sync = () => { void isMaximized().then(setMax).catch(e => notify(errorText(e),'error')) }
    sync(); window.addEventListener('resize', sync)
    return () => window.removeEventListener('resize', sync)
  }, [notify])
  const maximize = () => run(toggleMaximize().then(isMaximized).then(setMax))
  return <header className="titlebar" onPointerDown={e => {
    if (!isDesktop() || e.button !== 0 || (e.target as Element).closest('button')) return
    press.current = { x: e.clientX, y: e.clientY }
  }} onPointerMove={e => {
    if (e.buttons !== 1 || !press.current) return
    if (Math.hypot(e.clientX - press.current.x, e.clientY - press.current.y) >= 3) {
      press.current = null; run(startWindowDrag())
    }
  }} onPointerUp={() => { press.current = null }} onDoubleClick={e => {
    if (isDesktop() && !(e.target as Element).closest('button')) maximize()
  }}>
    <div className="title-brand"><svg aria-hidden="true" width="20" height="20" viewBox="10 8 44 48" fill="none" stroke="var(--accent-ink)" strokeWidth="3" strokeLinejoin="round"><path d="M17 12h30l2 2v38l-4-3-4 3-4-3-4 3-4-3-4 3-4-3-6 4V14z"/><path d="M22 21h18M22 28h12m-12 8h6m5 2 4 4 7-9" strokeLinecap="round"/></svg><b>报销台</b></div>
    <button className="command-trigger" onClick={search}><Icon name="search" size={15} />搜索商品、发票或命令…<kbd>Ctrl K</kbd></button>
    <div className="window-tools"><button title={dark ? '切换浅色' : '切换黑夜'} aria-label="切换明暗" disabled={!ready} onClick={toggleDark}><Icon name={dark ? 'sun' : 'moon'} size={16} /></button>
      <button title="纯色模式" aria-label="纯色模式" aria-pressed={theme.clean_office_mode} disabled={!ready} onClick={toggleClean}><Icon name="briefcase" size={17} /></button>
      {isDesktop() && <div className="window-controls"><button aria-label="最小化" onClick={() => run(minimizeWindow())}><Icon name="minimize" size={14} /></button>
        <button aria-label={max ? '还原窗口' : '最大化'} onClick={maximize}><Icon name={max ? 'restore' : 'maximize'} size={14} /></button>
        <button className="close-window" aria-label="关闭到托盘" onClick={() => run(hideToTray())}><Icon name="close" size={16} /></button></div>}
    </div>
  </header>
}
export function SkinLayer({ slot }: { slot: 'canvas' | 'sidebar' }) {
  const { theme } = useAppearance()
  const background = theme.preset_backgrounds[theme.preset]
  if (theme.clean_office_mode || background.slot !== slot || background.source === 'none') return null
  return <div aria-hidden="true" className="skin-layer" style={{ '--skin-opacity': background.opacity, '--skin-blur': background.blur + 'px' } as CSSProperties}>
    {background.source === 'builtin' ? <div className="builtin-background" /> : background.asset_id && <ThemeImage id={background.asset_id} alt="" />}
  </div>
}
const phone = phoneDestination()
const destinations: [string, string, IconName][] = [
  ['board', '工作台', 'board'], ['materials', '材料库', 'folder'], [phone.page, phone.name, 'phone'], ['settings', '设置与关于', 'settings'],
]
function currentDestination(route: string) {
  return route.startsWith('expense/') ? 'board' : route === 'capture' ? phone.page : route
}

export function MobileNav({ route }: { route: string }) {
  const current = currentDestination(route)
  return <nav className="mobile-nav" aria-label="手机导航">{destinations.map(([target, name]) =>
    <a key={target} href={'#' + target} aria-current={current === target ? 'page' : undefined}>
      {target === 'settings' ? '设置' : name}
    </a>)}</nav>
}

export function Sidebar({ route, items, count, connection, network, notify }: { route: string; items: Expense[]; count: number; connection: string; network:boolean|null; notify: Notify }) {
  const contextMenu = useExpenseContextMenu()
  const nav = currentDestination(route)
  const active = items.filter(i => !i.sealed).reverse()
  return <aside className="sidebar"><SkinLayer slot="sidebar" />
    <div className="desk-brand"><span className="brand-mark"><Icon name="layers" size={23} /></span><div><b>个人工作区</b><small>本地报销账本</small></div></div>
    <nav aria-label="主导航">{destinations.map(([target, name, icon]) =>
      <a key={target} href={'#' + target} aria-current={nav === target ? 'page' : undefined} className={'nav-item' + (nav === target ? ' selected' : '')}><Icon name={icon} />{name}{target === 'materials' && <span className="nav-count">{count}</span>}</a>)}</nav>
    <div className="quick-list"><h3>进行中事项 <span>{active.length}</span></h3>{active.map(i => <a key={i.id} {...contextMenu(i)} href={'#expense/' + i.id} title={i.title} className={route === 'expense/' + i.id ? 'current' : ''}>
      <i /><span>{i.title}</span><small className="amount">{money(i.amount_source === 'pending' ? null : i.claim_amount_cents)}</small></a>)}{!active.length && <small>暂无进行中的事项</small>}</div>
    <div className="sidebar-foot">
      <div className="engine-card"><Icon name="storage" size={18} /><div><b><i className={'engine-dot ' + connection} />{connection === 'online' ? '本地引擎已连接' : connection === 'offline' ? '本地引擎离线' : connection === 'pairing' ? '设备待配对' : '正在连接'}</b>
        {connection === 'online' && network != null && <small>{network ? '局域网接收已开启' : '仅本机'}</small>}</div>{isDesktop() && <button className="icon-button" title="打开数据目录" aria-label="打开数据目录" onClick={() => void openDataDir().catch(e => notify(errorText(e),'error'))}><Icon name="folder" size={15} /></button>}</div>
    </div>
  </aside>
}
