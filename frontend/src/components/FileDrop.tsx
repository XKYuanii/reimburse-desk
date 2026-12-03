import type { Notice, Notify } from '../api'
import { useEffect, useRef, useState } from 'react'
import { errorText, readRoute } from '../api'
import { isDesktop, onDropHover, onFileDrop } from '../desktop/bridge'
import { Icon } from '../ui'
import { droppedFiles, folderLimit } from '../materialFiles'

export const inboxDropMessage = '手机收件页仅接收手机上传，本机文件请拖入工作台或材料库'

export function FileDrop({ upload, notify, enabled }: { upload: (files: (string | File)[], auto: boolean) => Promise<Notice>; notify: Notify; enabled: boolean }) {
  const [hover, setHover] = useState(false)
  const latest = useRef(upload)
  latest.current = upload
  useEffect(() => {
    if (!enabled) {
      setHover(false)
      const preventNavigation = (e: DragEvent) => {
        if (readRoute().page === 'settings' && e.dataTransfer?.types.includes('Files')) e.preventDefault()
      }
      window.addEventListener('dragover', preventNavigation)
      window.addEventListener('drop', preventNavigation)
      return () => {
        window.removeEventListener('dragover', preventNavigation)
        window.removeEventListener('drop', preventNavigation)
      }
    }
    let active = true
    let depth = 0
    const deliver = (files: (File | string)[], limited = false) => {
      setHover(false); depth = 0
      if (!active) return
      if (readRoute().page === 'inbox') { notify(inboxDropMessage,'info'); return }
      if (readRoute().page === 'settings' || document.querySelector('dialog[open]')) return
      if (!files.length) { notify(limited ? folderLimit : '没有可导入的材料','error'); return }
      void latest.current(files, true).then(result => notify(limited ? result.message + '；' + folderLimit : result.message,limited ? 'error' : result.kind)).catch(e => notify(errorText(e),'error'))
    }
    function relevant(e: DragEvent) {
      return e.dataTransfer?.types.includes('Files') && (readRoute().page === 'inbox' || !(e.target instanceof Element && e.target.closest('.verify-drop,input[type=file]')) && !document.querySelector('dialog[open]'))
    }
    const enter = (e: DragEvent) => { if (relevant(e)) { e.preventDefault(); depth++; setHover(readRoute().page !== 'inbox') } }
    const over = (e: DragEvent) => { if (relevant(e)) { e.preventDefault(); if (e.dataTransfer) e.dataTransfer.dropEffect = 'copy' } }
    const leave = () => { depth = Math.max(0, depth - 1); if (!depth) setHover(false) }
    const drop = (e: DragEvent) => {
      depth = 0; setHover(false)
      if (!relevant(e) || e.defaultPrevented) return
      e.preventDefault()
      if (!isDesktop() && e.dataTransfer) {
        if (readRoute().page === 'inbox') { notify(inboxDropMessage,'info'); return }
        void droppedFiles(e.dataTransfer).then(result => deliver(result.materials, result.limited)).catch(() => notify('无法读取拖入的文件夹','error'))
      }
    }
    const reset = () => { depth = 0; setHover(false) }
    window.addEventListener('dragenter', enter); window.addEventListener('dragover', over)
    window.addEventListener('dragleave', leave); window.addEventListener('drop', drop); window.addEventListener('dragend', reset)
    const subs = [onFileDrop(drop => deliver(drop.materials, drop.limited)), onDropHover(v => { if (active && !document.querySelector('dialog[open]')) setHover(v && readRoute().page !== 'inbox') })]
    for (const sub of subs) void sub.catch(e => { if (active) notify(errorText(e),'error') })
    return () => {
      active = false; window.removeEventListener('dragenter', enter); window.removeEventListener('dragover', over)
      window.removeEventListener('dragleave', leave); window.removeEventListener('drop', drop); window.removeEventListener('dragend', reset)
      for (const sub of subs) void sub.then(stop => stop(), () => { })
    }
  }, [enabled, notify])
  return enabled && hover ? <div className="drop-overlay"><div><Icon name="upload" size={34} /><strong>松开以导入材料并创建草稿</strong></div></div> : null
}
