import { useExpenseContextMenu } from './ExpenseMenu'
import { useEffect, useRef, useState, type CSSProperties } from 'react'
import { errorText, get, money, type Expense } from '../api'
import { hideToTray, isDesktop, isMaximized, localWorkspace, minimizeWindow, openDataDir, startWindowDrag, toggleMaximize } from '../desktop/bridge'
import { ThemeImage, useAppearance } from '../theme/appearance'
import { Icon, type IconName } from '../ui'

type Notice = (message: string) => void
export function TitleBar({ search, notify }: { search: () => void; notify: Notice }) {
  const { dark, toggleDark, theme, toggleClean, ready } = useAppearance()
  const [max, setMax] = useState(false)
  const press = useRef<{ x: number; y: number } | null>(null)
  function run(task: Promise<unknown>) { void task.catch(e => notify(errorText(e))) }
  useEffect(() => {
    if (!isDesktop()) return
    const sync = () => { void isMaximized().then(setMax).catch(e => notify(errorText(e))) }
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
const destinations: [string, string, IconName][] = [
  ['board', '报销单', 'board'], ['materials', '材料库', 'folder'], [localWorkspace() ? 'inbox' : 'capture', '手机快传', 'phone'], ['settings', '设置与关于', 'settings'],
]
export function Sidebar({ route, items, count, connection, notify }: { route: string; items: Expense[]; count: number; connection: string; notify: Notice }) {
  const contextMenu = useExpenseContextMenu()
  const [network, setNetwork] = useState<boolean | null>(null)
  useEffect(() => {
    if (!localWorkspace() || connection !== 'online') return
    const abort = new AbortController()
    get<{ listen_lan: boolean | null }>('/settings/runtime', abort.signal).then(r => setNetwork(r.listen_lan)).catch(() => { })
    return () => abort.abort()
  }, [connection])
  const nav = route.startsWith('expense/') ? 'board' : route === 'capture' && localWorkspace() ? 'inbox' : route
  const active = items.filter(i => !i.sealed).reverse()
  return <aside className="sidebar"><SkinLayer slot="sidebar" />
    <div className="desk-brand"><span className="brand-mark"><Icon name="layers" size={23} /></span><div><b>个人工作区</b><small>本地报销账本</small></div></div>
    <nav aria-label="主导航">{destinations.map(([target, name, icon]) =>
      <a key={target} href={'#' + target} aria-current={nav === target ? 'page' : undefined} className={'nav-item' + (nav === target ? ' selected' : '')}><Icon name={icon} />{name}{target === 'materials' && <span className="nav-count">{count}</span>}</a>)}</nav>
    <div className="quick-list"><h3>进行中事项 <span>{active.length}</span></h3>{active.map(i => <a key={i.id} {...contextMenu(i)} href={'#expense/' + i.id} title={i.title} className={route === 'expense/' + i.id ? 'current' : ''}>
      <i /><span>{i.title}</span><small className="amount">{money(i.amount_source === 'pending' ? null : i.claim_amount_cents)}</small></a>)}{!active.length && <small>暂无进行中的事项</small>}</div>
    <div className="sidebar-foot">
      <div className="engine-card"><Icon name="storage" size={18} /><div><b><i className={'engine-dot ' + connection} />{connection === 'online' ? '本地引擎已连接' : connection === 'offline' ? '本地引擎离线' : connection === 'pairing' ? '设备待配对' : '正在连接'}</b>
        <small>{network === null ? '局域网状态未知' : network ? 'iPhone 快传就绪' : '仅本机'}</small></div>{isDesktop() && <button className="icon-button" title="打开数据目录" aria-label="打开数据目录" onClick={() => void openDataDir().catch(e => notify(errorText(e)))}><Icon name="folder" size={15} /></button>}</div>
    </div>
  </aside>
}
