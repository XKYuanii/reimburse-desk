import { useEffect, useId, useLayoutEffect, useRef, useState, type ReactNode } from 'react'
import { errorText, request, type Expense } from './api'

import { isDesktop, openOriginalFile } from './desktop/bridge'

export function OpenPreviewFile({url, label, open, className = 'text-button'}: {
  url: string; label: string; open: () => Promise<void>; className?: string
}) {
  const [error,setError] = useState('')
  if (!isDesktop()) return <a className={className} href={url} target="_blank" rel="noreferrer">{label} <Icon name="external" size={14}/></a>
  return <>{error && <small className="error" role="alert">{error}</small>}
    <button type="button" className={className} onClick={()=>{setError(''); void open().catch(e=>setError(errorText(e)))}}>
      {label} <Icon name="external" size={14}/></button></>
}

export function OriginalPreview({ digest, label, thumbnail = false, inline = false }: {
  digest: string; label: string; thumbnail?: boolean; inline?: boolean
}) {
  const [open,setOpen] = useState(false)
  const [asset,setAsset] = useState<{url:string;pdf:boolean}|null>(null)
  const [error,setError] = useState('')
  const [retry,setRetry] = useState(0)
  const load = thumbnail || inline || open
  useEffect(() => {
    if (!load) return
    const abort = new AbortController()
    let url = ''
    setAsset(null);setError('')
    request('/files/' + digest + '/preview',{signal:abort.signal}).then(r=>r.blob()).then(blob=>{
      if (abort.signal.aborted) return
      url = URL.createObjectURL(blob);setAsset({url,pdf:blob.type==='application/pdf'})
    }).catch(e=>{if(!abort.signal.aborted)setError(errorText(e))})
    return ()=>{abort.abort();if(url)URL.revokeObjectURL(url)}
  },[digest,load,retry])
  const preview = asset?.pdf ? <iframe tabIndex={-1} title={label} src={asset.url+'#toolbar=0&navpanes=0&view=FitH'}/> :
    asset ? <img src={asset.url} alt={label}/> : <small>{error || '正在读取原件…'}</small>
  return <><button type="button" className={inline?'inline-original':thumbnail?'thumb-button':'text-button'} aria-label={label}
    onClick={()=>setOpen(true)}>{inline || thumbnail ? preview : label}
    {inline && <span className="expand-original"><Icon name="expand" size={13}/>放大</span>}</button>
    {open && <Modal wide title={label} onClose={()=>setOpen(false)}><div className="original-lightbox">
      {error ? <p className="error">{error} <button className="text-button" onClick={()=>setRetry(n=>n+1)}>重试</button></p> : preview}
    </div>{asset && <div className="modal-foot"><OpenPreviewFile url={asset.url} label="单独打开原件"
      className="btn secondary" open={()=>openOriginalFile(digest)}/></div>}</Modal>}</>
}

const paths = {
  sun: 'M16 12a4 4 0 1 1-8 0 4 4 0 0 1 8 0 M12 2v2m0 16v2M2 12h2m16 0h2M5 5l1.5 1.5m11 11L19 19M5 19l1.5-1.5m11-11L19 5',
  moon: 'M20 15A9 9 0 0 1 9 4a8.5 8.5 0 1 0 11 11z',
  briefcase: 'M3 7h18v13H3z M8 7V4h8v3 M3 11q9 7 18 0m-9 2v3',
  minimize: 'M4 12h16', maximize: 'M5 5h14v14H5z', restore: 'M8 5V3h13v13h-2 M3 8h13v13H3z',
  palette: 'M21 12c0 5-6 1-8 4-1 2 2 4-1 5A9 9 0 1 1 21 12z M7.5 9h.1m4-3h.1m5 3h.1',
  image: 'M3 4h18v16H3z M4 17l6-6 4 4 3-3 4 4 M16 8h.1',
  expand: 'M4 9V4h5m6 0h5v5M4 15v5h5m6 0h5v-5',
  settings: 'M4 6h8m4 0h4 M4 12h2m4 0h10 M4 18h10m4 0h2 M16 6a2 2 0 1 1-4 0 2 2 0 1 1 4 0 M10 12a2 2 0 1 1-4 0 2 2 0 1 1 4 0 M18 18a2 2 0 1 1-4 0 2 2 0 1 1 4 0',
  monitor: 'M3 4h18v13H3z M12 17v4m-5 0h10',
  storage: 'M3 15l3-10h12l3 10v5H3z M3 15h18 M15 17.5h.2m2.8 0h.2',
  network: 'M9 3h6v5H9z M12 8v4 M5 16v-4h14v4 M2 16h6v5H2z M16 16h6v5h-6z',
  spark: 'm11 3 1.9 5.6L18 11l-5.1 2.2L11 19l-2-5.8L4 11l5-2.4z M19 2v5 M16.5 4.5h5',
  book: 'M12 6c-3-2-6-2.5-10-1v14c4-1.5 7-1 10 1 3-2 6-2.5 10-1V5c-4-1.5-7-1-10 1z M12 6v14',
  lock: 'M5 10h14v11H5z M8 10V7a4 4 0 0 1 8 0v3 M12 14v3',
  info: 'M21 12a9 9 0 1 1-18 0 9 9 0 0 1 18 0 M12 11v5 M12 8h.01',
  board: 'M3 3h7v8H3z M14 3h7v5h-7z M3 15h7v6H3z M14 12h7v9h-7z',
  folder: 'M3 7V5a1 1 0 0 1 1-1h5l2 3h9a1 1 0 0 1 1 1v11a1 1 0 0 1-1 1H4a1 1 0 0 1-1-1V7z',
  upload: 'M7 17H6a4.5 4.5 0 0 1-.8-8.9 7 7 0 0 1 13.5-.3A4.7 4.7 0 0 1 18 17h-1 M12 21V11m-4 4 4-4 4 4',
  plus: 'M12 5v14M5 12h14', close: 'm6 6 12 12M18 6 6 18',
  check: 'm5 12 4 4 10-10', circleCheck: 'M21 11a9 9 0 1 1-6-7.5 M9 10.5l3 3 9-9',
  clock: 'M21 12a9 9 0 1 1-18 0 9 9 0 0 1 18 0 M12 7v5l3 2',
  file: 'M5 3h9l5 5v13H5z M14 3v6h5 M8 13h8m-8 4h5',
  layers: 'm12 3 9 5-9 5-9-5 9-5z M3 12l9 5 9-5 M3 16l9 5 9-5',
  download: 'M12 3v12m-4-4 4 4 4-4 M4 16v4h16v-4',
  search: 'M16 10a6 6 0 1 1-12 0 6 6 0 0 1 12 0 M15 15l6 6',
  calendar: 'M4 6h16v15H4z M8 3v5m8-5v5M4 11h16',
  chevron: 'm9 5 7 7-7 7', back: 'm14 5-7 7 7 7',
  shield: 'M12 2 4 5v6c0 5 3 8 8 11 5-3 8-6 8-11V5z M8.5 11.5l2.5 2.5 4.5-5',
  edit: 'm4 16 11-11 4 4L8 20l-5 1z M13 7l4 4',
  trash: 'M3 6h18 M9 6V3h6v3 M6 6l1 15h10l1-15 M10 10v7m4-7v7',
  link: 'm10 13 4-4 M8.5 15.5l-1 1a3 3 0 0 1-4-4l4-4a3 3 0 0 1 4 0 M12.5 15.5a3 3 0 0 0 4 0l4-4a3 3 0 0 0-4-4l-1 1',
  wallet: 'M3 7l14-4 1 4 M3 7h18v13H3z M21 11h-6v5h6',
  list: 'M8 6h12M8 12h12M8 18h12 M3 6h.2M3 12h.2M3 18h.2',
  arrow: 'M5 12h14m-5-5 5 5-5 5', external: 'M14 3h7v7 M21 3 10 14 M11 5H4v15h15v-7',
  receipt: 'M5 3l2 1.5L10 3l2 1.5L15 3l2 1.5L19 3v18l-3-1.5L13 21l-3-1.5L7 21l-2-1.5z M8.5 9h7m-7 4h5',
  panel: 'M3 4h18v16H3z M9 4v16',
  phone: 'M7 2h10a1 1 0 0 1 1 1v18a1 1 0 0 1-1 1H7a1 1 0 0 1-1-1V3a1 1 0 0 1 1-1z M11 18h2',
  refresh: 'M21 12a9 9 0 1 1-2.64-6.36L21 8 M21 3v5h-5',
}
export type IconName = keyof typeof paths
export function Icon({ name, size = 18 }: { name: IconName; size?: number }) {
  return <svg aria-hidden="true" width={size} height={size} viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="1.75" strokeLinecap="round" strokeLinejoin="round"><path d={paths[name]} /></svg>
}
export function WorkspaceEmpty({ icon, title, description, className = 'empty-state' }: {
  icon: IconName; title?: string; description?: string; className?: string
}) {
  return <div className={'workspace-empty ' + className}><Icon name={icon} size={32} />
    {title && <strong>{title}</strong>}{description && <p>{description}</p>}</div>
}
export function Status({ item }: { item: Expense }) {
  const ready = item.status.light === 'green'
  return <span className={'badge ' + (ready ? 'green' : 'red')}><i />{ready ? '可申报' : item.status.materials_complete ? (item.payment_warning ? '材料齐套·待核对' : '材料齐套·待确认实付') : '待补齐'}</span>
}
export async function copyText(text: string): Promise<boolean> {
  try {
    await navigator.clipboard.writeText(text)
    return true
  } catch {
    return false
  }
}
export function Modal({ title, header, onClose, children, wide = false, busy = false }: {
  title: string; header?: ReactNode; onClose: () => void; children: ReactNode; wide?: boolean; busy?: boolean
}) {
  const ref = useRef<HTMLDialogElement>(null)
  const outsideDown = useRef(false)
  const outside = (event: React.MouseEvent<HTMLDialogElement>) => {
    if (event.target !== event.currentTarget) return false
    const {left,right,top,bottom} = event.currentTarget.getBoundingClientRect()
    return event.clientX < left || event.clientX >= right || event.clientY < top || event.clientY >= bottom
  }
  const id = useId()
  useLayoutEffect(() => {
    const dialog = ref.current!
    const trigger = document.activeElement
    dialog.showModal()
    dialog.querySelector<HTMLElement>('[data-initial-focus]')?.focus()
    return () => {
      dialog.close()
      queueMicrotask(() => {
        if (document.querySelector('dialog[open]')) return
        const target = trigger instanceof HTMLElement && trigger !== document.body && trigger.isConnected && !trigger.matches(':disabled')
          ? trigger : document.querySelector<HTMLElement>('nav [aria-current="page"]')
        target?.focus({ preventScroll: true })
      })
    }
  }, [])
  useLayoutEffect(() => {
    if (!busy) return
    function keepOpen(event: KeyboardEvent) {
      if (event.key === 'Escape') event.preventDefault()
    }
    document.addEventListener('keydown', keepOpen, true)
    return () => document.removeEventListener('keydown', keepOpen, true)
  }, [busy])
  return <dialog ref={ref} closedby={busy ? 'none' : 'closerequest'} className={wide ? 'modal wide' : 'modal'} aria-labelledby={header ? undefined : id} aria-label={header ? title : undefined} aria-busy={busy}
    onPointerDown={e => { outsideDown.current = !busy && e.isPrimary && e.button === 0 && outside(e) }}
    onPointerCancel={() => { outsideDown.current = false }}
    onClick={e => {
      const close = outsideDown.current && !busy && outside(e)
      outsideDown.current = false
      if (close) onClose()
    }}
    onCancel={event => { event.preventDefault(); if (!busy) onClose() }}>
    <div className="modal-head">{header ?? <h2 id={id}>{title}</h2>}<button type="button" className="icon-button" aria-label="关闭" disabled={busy} onClick={onClose}><Icon name="close" /></button></div>
    {children}
  </dialog>
}
export function formProblem(form: HTMLFormElement) {
  const field = form.querySelector<HTMLInputElement>('input:invalid, select:invalid, textarea:invalid')
  if (!field) return ''
  const name = field.labels?.[0]?.textContent?.trim() || '此项'
  const state = field.validity
  requestAnimationFrame(() => field.focus())
  if (state.badInput || state.stepMismatch) return name + '需要填写有效的整数'
  if (state.valueMissing) return '请填写' + name
  if (state.rangeUnderflow || state.rangeOverflow) return name + '应在 ' + field.min + ' 至 ' + field.max + ' 之间'
  return field.title || ('请检查' + name + '的格式')
}

export function ListCheck({ checked, mixed = false, onChange, name, caption, className = '', disabled = false }: {
  checked: boolean; mixed?: boolean; onChange: () => void; name: string; caption?: boolean; className?: string; disabled?: boolean
}) {
  const ref = useRef<HTMLInputElement>(null)
  useLayoutEffect(() => { if (ref.current) ref.current.indeterminate = mixed }, [mixed])
  return <label className={'check-row ' + className}>
    <input ref={ref} type="checkbox" aria-label={name} checked={checked} disabled={disabled} onChange={onChange} />
    {caption && name}
  </label>
}

export function PaperArt({ small = false }: { small?: boolean }) {
  return <div className={'paper-art' + (small ? ' small' : '')} aria-hidden="true">
    <div className="sheet back-sheet" /><div className="sheet front-sheet"><b>¥</b><i /><i /><span /></div>
    {small && <div className="art-check"><Icon name="check" size={11} /></div>}
  </div>
}

