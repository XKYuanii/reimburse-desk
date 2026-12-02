import { useEffect, useRef, useState } from 'react'
import { attachmentPath, errorText, expensePath, modeNames, mutate, request, type Attachment, type Copy, type Expense, type Mode, type SourceFile } from './api'
import { openDerivedCopy } from './desktop/bridge'
import { Icon, Modal, OpenPreviewFile } from './ui'

export function ItineraryEditor({ item, file, link, close }: {
  item: Expense; file: SourceFile; link: Attachment; close: () => void
}) {
  const [reason, setReason] = useState(item.reason)
  const [mode, setMode] = useState<Mode>(link.derived?.mode ?? 'overlay')
  const [retry, setRetry] = useState(0)
  const [phase, setPhase] = useState<'waiting' | 'working' | 'ready' | 'empty' | 'error'>('waiting')
  const [error, setError] = useState('')
  const [preview, setPreview] = useState<{ url: string; mode: Mode; hash: string } | null>(null)
  const saved = useRef({ reason: item.reason, requestedMode: mode, copy: link.derived })
  const queue = useRef(Promise.resolve())
  const path = attachmentPath(item.id, file.sha256)
  useEffect(() => {
    let current = true
    let blobUrl: string | undefined
    setPreview(null)
    setError('')
    setPhase('waiting')
    const timer = window.setTimeout(() => {
      // Serialize writes so a slow previous request cannot overwrite the newest reason or mode.
      queue.current = queue.current.then(async () => {
        if (!current) return
        setPhase('working')
        try {
          const text = reason.trim()
          if (saved.current.reason !== text) {
            await mutate(expensePath(item.id), 'PATCH', { reason: text, expected_reason: saved.current.reason })
            saved.current = { reason: text, requestedMode: mode, copy: null }
          }
          if (!current) return
          if (!text) { setPhase('empty'); return }
          let copy = saved.current.copy
          if (!copy || saved.current.requestedMode !== mode) {
            copy = await (await mutate(path + '/reason', 'POST', { mode, expected_reason: text })).json() as Copy
            saved.current = { reason: text, requestedMode: mode, copy }
          }
          if (!current) return
          const pdf = await (await request(path + '/preview?copy_hash=' + copy.sha256, { cache: 'no-store' })).blob()
          if (!current) return
          blobUrl = URL.createObjectURL(pdf)
          setPreview({ url: blobUrl, mode: copy.mode, hash: copy.sha256 })
          setPhase('ready')
        } catch (e) {
          if (current) { setPhase('error'); setError(errorText(e)); saved.current.copy = null }
        }
      })
    }, 450)
    return () => { current = false; clearTimeout(timer); if (blobUrl) URL.revokeObjectURL(blobUrl) }
  }, [item.id, path, reason, mode, retry])
  const busy = phase === 'waiting' || phase === 'working'
  return <Modal title="行程单事由" wide onClose={close} busy={busy}>
    <div className="editor-grid"><div className="editor-fields">
      <h3>{file.original_name}</h3><p className="muted">{item.title}</p>
      <label>出行事由<textarea maxLength={4000} rows={5} value={reason} onChange={e => setReason(e.target.value)} placeholder="填写本次出行的业务事由" /></label>
      <div className="tags">{['拜访客户', '项目外出', '加班打车'].map(text => <button type="button" key={text} aria-pressed={reason === text} onClick={() => setReason(text)}>{text}</button>)}</div>
      <fieldset className="modes"><legend>生成模式</legend>
        {(['overlay', 'appendix'] as const).map(m => <label key={m}><input type="radio" name="mode" checked={mode === m} onChange={() => setMode(m)} />
          <span><b>{modeNames[m]}模式</b><small>{m === 'overlay' ? '写在原页面的空白处' : '在文末新增事由页'}</small></span></label>)}</fieldset>
      <p className="hint">编辑后自动保存事项事由，并更新当前行程单副本。</p>
      {error && <div className="error" role="alert">{error} <button className="text-button" onClick={() => setRetry(n => n + 1)}>重试</button></div>}
    </div><div className="preview-panel"><div className="preview-head"><strong>事由副本预览</strong>
      {preview && <OpenPreviewFile url={preview.url} label="单独打开" open={()=>openDerivedCopy(item.id,file.sha256,preview.hash)}/>}</div>
      {preview ? <iframe title="带事由的行程单 PDF" src={preview.url + '#toolbar=0&navpanes=0&view=FitH'} /> :
        <div className="preview-placeholder" role="status"><Icon name="file" size={34} />
          {busy ? '正在更新预览…' : phase === 'error' ? '副本预览暂不可用' : '填写事由后即可预览副本'}</div>}
      {preview && <small role="status">{preview.mode !== mode ? '页面空间不足，已自动生成附页副本' : '已保存 · ' + modeNames[preview.mode] + '副本'}</small>}
    </div></div>
  </Modal>
}
