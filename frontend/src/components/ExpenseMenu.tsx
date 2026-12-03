import type { Notify } from '../api'
import {createContext, useContext, useLayoutEffect, useRef, useState, type KeyboardEvent, type MouseEvent, type ReactNode} from 'react'
import {createPortal} from 'react-dom'
import {errorText, progressNames, progressRequest, type Expense, type Progress} from '../api'
import {Status} from '../ui'

type ProgressOption = {target:Progress; label:string; checked?:boolean; disabled?:boolean; hint?:string}
export function progressOptions(item:Expense):ProgressOption[] {
  if (item.legacy_sealed) return [
    {target:'unsubmitted',label:'解除封板并设为未提交'}, {target:'submitted',label:'确认为已提交'}, {target:'reimbursed',label:'确认为已报销'},
  ]
  const paid = item.progress === 'reimbursed'
  const options:ProgressOption[] = [
    {target:'unsubmitted',label:paid?'未提交':'撤回到未提交',disabled:paid,hint:paid?'请先撤销到账':undefined},
    {target:'submitted',label:paid?'撤销到账（回到已提交）':'标记已提交'},
    {target:'reimbursed',label:'标记已报销'},
  ]
  return options.map(row=>row.target===item.progress ? {...row,label:progressNames[item.progress],checked:true,disabled:true} : row)
}

type Popup = {item:Expense; kind:'progress'|'context'; trigger:HTMLElement; x:number; y:number}
const MenuContext = createContext<{popup:Popup|null; open:(menu:Popup)=>void} | null>(null)

export function useExpenseContextMenu() {
  const menu = useContext(MenuContext)
  function show(e:MouseEvent<HTMLElement>|KeyboardEvent<HTMLElement>, item:Expense) {
    if (!menu || (e.target as Element).closest('input,textarea,select,[contenteditable=true]') || window.getSelection()?.toString()) return
    e.preventDefault(); e.stopPropagation()
    const trigger = e.currentTarget
    const bounds = trigger.getBoundingClientRect()
    const pointer = 'clientX' in e && (e.clientX!==0 || e.clientY!==0)
    menu.open({item, kind:'context', trigger, x:pointer?e.clientX:bounds.left, y:pointer?e.clientY:bounds.bottom})
  }
  return (item:Expense)=>({
    onContextMenu:(e:MouseEvent<HTMLElement>)=>show(e,item),
    onKeyDown:(e:KeyboardEvent<HTMLElement>)=>{if (e.key==='ContextMenu' || (e.shiftKey && e.key==='F10')) show(e,item)},
  })
}

export function ProgressBadge({item}:{item:Expense}) {
  const menu = useContext(MenuContext)
  const button = useRef<HTMLButtonElement>(null)
  return <button ref={button} type="button" className="progress-badge"
    aria-haspopup="menu" aria-expanded={menu?.popup?.kind==='progress' && menu.popup.item.id===item.id && menu.popup.trigger===button.current}
    onClick={e=>{
      e.stopPropagation()
      const trigger = e.currentTarget, box = trigger.getBoundingClientRect()
      menu?.open({item,kind:'progress',trigger,x:box.left,y:box.bottom+3})
    }}><span className="visually-hidden">更改{item.title}的报销进度，当前状态：</span><Status item={item}/></button>
}

export function ExpenseMenus({children,refresh,notify,onExport,onDelete}:{
  children:ReactNode; refresh:()=>Promise<void>; notify:Notify
  onExport:(ids:string[])=>Promise<void>; onDelete:(item:Expense)=>void
}) {
  const [popup,setPopup] = useState<Popup|null>(null)
  const panel = useRef<HTMLDivElement>(null)
  const changing = useRef(new Set<string>())
  function close() {
    setPopup(null)
    if (popup?.trigger.isConnected) popup.trigger.focus({preventScroll:true})
  }
  useLayoutEffect(()=>{
    if (!popup || !panel.current) return
    const node = panel.current
    const box = node.getBoundingClientRect()
    node.style.left = Math.max(4,Math.min(popup.x,innerWidth-box.width-4))+'px'
    node.style.top = Math.max(4,Math.min(popup.y,innerHeight-box.height-4))+'px'
    node.querySelector<HTMLButtonElement>('button:enabled')?.focus({preventScroll:true})
    const outside = (e:Event)=>{if (!node.contains(e.target as Node)) close()}
    document.addEventListener('pointerdown',outside,true)
    window.addEventListener('resize',close)
    window.addEventListener('hashchange',close)
    return ()=>{
      document.removeEventListener('pointerdown',outside,true)
      window.removeEventListener('resize',close)
      window.removeEventListener('hashchange',close)
    }
  },[popup])
  async function change(item:Expense, target:Progress) {
    if (changing.current.has(item.id)) return
    changing.current.add(item.id)
    try { await progressRequest(target,[item]); notify('已更改为'+progressNames[target]) }
    catch(e) {notify(errorText(e),'error')}
    finally {try {await refresh()} finally {changing.current.delete(item.id)}}
  }
  function navigate(e:KeyboardEvent<HTMLDivElement>) {
    if (e.key==='Escape' || e.key==='Tab') {if (e.key==='Escape') e.preventDefault(); close(); return}
    const buttons = Array.from(e.currentTarget.querySelectorAll<HTMLButtonElement>('button:enabled'))
    const index = buttons.indexOf(document.activeElement as HTMLButtonElement)
    const next = {ArrowDown:index+1, ArrowUp:index-1, Home:0, End:buttons.length-1}[e.key]
    if (next!==undefined) {e.preventDefault();buttons[(next+buttons.length)%buttons.length]?.focus()}
  }
  const context = popup?.kind==='context'
  return <MenuContext.Provider value={{popup,open:setPopup}}>{children}
    {popup && createPortal(<div ref={panel} role="menu" aria-label={context?'事项快捷菜单':'更改报销进度'} className="expense-menu" onKeyDown={navigate}>
      {context && <button role="menuitem" onClick={()=>{close();location.hash='expense/'+popup.item.id}}>查看详情</button>}
      {progressOptions(popup.item).filter(row=>!context || !row.disabled).map(row=>
        <button key={row.target} role={context?'menuitem':'menuitemradio'} aria-checked={context?undefined:!!row.checked}
          disabled={row.disabled} title={row.hint} onClick={()=>{close();void change(popup.item,row.target)}}>
          {row.label}{row.checked && <span aria-hidden="true">✓</span>}{row.hint && <small>{row.hint}</small>}</button>)}
      {context && <><button role="menuitem" onClick={()=>{close();void onExport([popup.item.id])}}>导出</button>
        <hr role="separator"/><button role="menuitem" className="danger" onClick={()=>{close();onDelete(popup.item)}}>删除</button></>}
    </div>,document.body)}
  </MenuContext.Provider>
}
