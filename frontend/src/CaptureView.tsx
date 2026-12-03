import type { Notify } from './api'
import { useCallback, useEffect, useRef, useState, type ChangeEvent, type FormEvent } from 'react'
import {
  ApiError,
  categoryNames,
  deviceToken,
  errorText,
  expensePath,
  expenseProgress,
  friendlyMessage,
  findCapture,
  get,
  groupModeNames,
  jobStatusNames,
  localDateTime,
  mutate,
  redeemCode,
  request,
  roleNames,
  currentSessionGuard, uploadCapture,
  type CaptureReceipt,
  type Category,
  type Expense,
  type GroupMode,
  type SourceFile,
} from './api'
import {localWorkspace} from './desktop/bridge'
import { Icon, Modal } from './ui'
import { acknowledge, addPending, loadPending, reassignPending, type PendingCapture } from './captureQueue'
import { fileSha256 } from './sha256'
import { needsProductName, requiresProductNamePng } from './materials'

interface QueuedFile extends PendingCapture {
  status: 'pending' | 'uploading' | 'done' | 'error'
  receipt?: CaptureReceipt
  error?: string
  invalidGroup?: boolean
}

type CaptureList = {status:'loading'} | {status:'failed'; error:string} | {status:'ready'; rows:CaptureReceipt[]}

function PngUpload({ disabled, upload }: { disabled: boolean; upload: (file: File) => void }) {
  const input = useRef<HTMLInputElement>(null)
  return <><input type="file" hidden ref={input} accept="image/png" disabled={disabled}
    onChange={event => { const file = event.target.files?.[0]; event.target.value = ''; if (file) upload(file) }} />
    <button type="button" className="btn secondary" disabled={disabled} onClick={() => input.current?.click()}>
      <Icon name="upload" size={16} />补传识别图片（PNG）</button></>
}

function makeCaptureId() {
  if (typeof crypto !== 'undefined' && typeof crypto.randomUUID === 'function') {
    return 'web-' + crypto.randomUUID()
  }
  return 'web-' + Array.from(crypto.getRandomValues(new Uint8Array(16)), b => b.toString(16).padStart(2, '0')).join('')
}

export function PairingCard({ message, authorized }: { message: string; authorized: (token: string) => void }) {
  const [digits, setDigits] = useState('')
  const [draft, setDraft] = useState('')
  const [busy, setBusy] = useState(false)
  const [error, setError] = useState(message)
  async function submit(event: FormEvent, paste = false) {
    event.preventDefault()
    if (busy) return
    setBusy(true); setError('')
    try {
      let token = draft.trim()
      if (paste) await request('/session', { headers: { 'X-Device-Token': token } })
      else token = await redeemCode(digits)
      authorized(token)
    } catch (e) { setError(errorText(e)) } finally { setBusy(false) }
  }
  return <section className="card capture-card pairing-card">
    <div className="heading-icon"><Icon name="phone" size={20} /><h2>首次配对 / 换网络授权</h2></div>
    <p>在电脑的「设置与关于 → 手机与网络」生成 6 位配对码，然后在这里输入。</p>
    <form onSubmit={submit}>
      <label className="capture-field">6 位配对码
        <input className="pairing-input" inputMode="numeric" autoComplete="one-time-code" pattern="[0-9]{6}" placeholder="000000"
          required value={digits} onChange={e => setDigits(e.target.value.replace(/\s/g, ''))} />
      </label>
      <button className="btn primary" disabled={busy || !/^[0-9]{6}$/.test(digits)}>{busy ? '授权中…' : '立即授权'}</button>
    </form>
    <p className="hint">授权后，用同一浏览器打开这个地址或主屏幕图标即可。电脑 IP 或端口改变后，请在新地址重新配对。</p>
    <details><summary>使用已有设备凭据</summary><form className="token-bar" onSubmit={e => void submit(e, true)}>
      <input aria-label="设备凭据" type="password" placeholder="粘贴设备凭据" value={draft} onChange={e => setDraft(e.target.value)} />
      <button className="btn secondary" disabled={busy || !draft.trim()}>保存并授权</button>
    </form></details>
    {deviceToken() && ['localhost', '127.0.0.1', '[::1]'].includes(location.hostname) &&
      <button className="text-button" disabled={busy} onClick={() => authorized('')}>清除本浏览器凭据，返回本机管理</button>}
    {error && <p className="error" role="alert">{error}</p>}
  </section>
}

export function CaptureView({
  items,
  files,
  productNameDigest,
  refresh,
  notify,
  token,
  changeToken,
}: {
  items: Expense[]
  files: SourceFile[]
  productNameDigest: string | null
  refresh: () => Promise<void>
  notify: Notify
  token: string
  changeToken: (value: string) => void
}) {
  const [tokenDraft, setTokenDraft] = useState(token)
  const [groupMode, setGroupMode] = useState<GroupMode>('new')
  const [targetExpenseId, setTargetExpenseId] = useState('')
  const [title, setTitle] = useState('')
  const [category, setCategory] = useState<Category>('general')
  const [reason, setReason] = useState('')
  const [queue, setQueue] = useState<QueuedFile[]>([])
  const [removeTarget, setRemoveTarget] = useState<QueuedFile | null>(null)
  const [removing, setRemoving] = useState(false)
  const [removeError, setRemoveError] = useState('')
  const [uploading, setUploading] = useState(false)
  const [captures, setCaptures] = useState<CaptureList>({status:'loading'})
  const [processing, setProcessing] = useState<string | null>(null)
  const [quickReason, setQuickReason] = useState<Record<string, { value: string; original: string }>>({})
  const [savingReasonId, setSavingReasonId] = useState<string | null>(null)
  const fileInput = useRef<HTMLInputElement>(null)
  const [queueReady, setQueueReady] = useState(false)
  const [queueError, setQueueError] = useState('')
  useEffect(() => setTokenDraft(token), [token])
  useEffect(() => {
    let active = true
    loadPending().then(entries => {
      if (active) { setQueue(entries.map(q => ({ ...q, status: 'pending' }))); setQueueReady(true) }
    }).catch(e => { if (active) setQueueError('无法读取本机待传队列：' + errorText(e)) })
    return () => { active = false }
  }, [])

  const pageActive = useRef(false)
  const listRequest = useRef<AbortController | null>(null)
  const loadCaptures = useCallback(async (showLoading = false) => {
    if (!pageActive.current) return
    listRequest.current?.abort()
    const request = new AbortController()
    listRequest.current = request
    if (showLoading) setCaptures({status:'loading'})
    try {
      const rows = await get<CaptureReceipt[]>('/captures',request.signal)
      if (!request.signal.aborted) setCaptures({status:'ready',rows})
    } catch (e) {
      if (!request.signal.aborted) setCaptures({status:'failed',error:errorText(e)})
    }
  }, [])

  useEffect(() => {
    pageActive.current = true
    void loadCaptures(true)
    return () => { pageActive.current = false; listRequest.current?.abort() }
  }, [loadCaptures, token])
  // Auto-poll while background recognition jobs are active.
  useEffect(() => {
    const hasActive = captures.status === 'ready' && captures.rows.some(c => c.job_status === 'queued' || c.job_status === 'running')
    if (!hasActive) return
    const timer = window.setTimeout(() => {
      void loadCaptures()
      void refresh()
    }, 1500)
    return () => window.clearTimeout(timer)
  }, [captures, loadCaptures, refresh])

  function saveToken(event: FormEvent) {
    event.preventDefault()
    const cleaned = tokenDraft.trim()
    changeToken(cleaned)
    notify(cleaned ? '配对凭据已保存到本设备浏览器' : '已清除本设备凭据')
  }

  async function enqueueFiles(event: ChangeEvent<HTMLInputElement>) {
    const chosen = Array.from(event.target.files ?? [])
    event.target.value = ''
    if (!chosen.length) return
    const invalid = chosen.find(file => !file.size || file.size > 32 * 1024 * 1024)
    if (invalid) { notify(invalid.name + ' 为空或超过 32 MiB，请重新选择本批文件','error'); return }
    if (groupMode === 'expense' && !selectedExpense) { notify('请先选择可编辑的报销事项，再添加材料','error'); return }
    const first = makeCaptureId()
    const queuedAt = Date.now()
    const next = chosen.map((file, position) => ({
      captureId: position === 0 ? first : makeCaptureId(), file, queuedAt, position,
      parentId: position > 0 && (groupMode === 'new' || groupMode === 'recent') ? first : undefined,
      groupMode, expenseId: targetExpenseId, category, reason, title,
    }))
    try {
      await addPending(next)
      setQueue(prev => [...prev, ...next.map(q => ({ ...q, status: 'pending' as const }))])
      setQueueError('')
    } catch (e) { setQueueError('未能保存所选文件，请保留原件：' + errorText(e)) }
  }

  async function sendPending() {
    if (!token.trim()) {
      notify('请先填写或粘贴设备凭据','error')
      return
    }
    const targets = queue.filter(q => q.status === 'pending' || q.status === 'error')
    if (!targets.length) return
    const current = currentSessionGuard()
    setUploading(true)
    const groups = new Map<string, string | null>()
    const failedParents = new Set<string>()
    let okCount = 0
    for (const entry of targets) {
      if (!current()) return
      setQueue(prev => prev.map(q => q.captureId === entry.captureId ? { ...q, status: 'uploading', error: undefined } : q))
      const form = new FormData()
      form.append('file', entry.file, entry.file.name)
      form.append('capture_id', entry.captureId)
      form.append('expected_size', String(entry.file.size))
      let invalidGroup = false
      try {
        const digest = await fileSha256(entry.file)
        form.append('expected_sha256', digest)
        let expenseId = entry.expenseId
        let existingReceipt: CaptureReceipt | null = null
        if (entry.parentId) {
          if (failedParents.has(entry.parentId)) throw new Error('等待同批首件回执，材料已保留')
          if (!groups.has(entry.parentId)) {
            // After a reload the acknowledged first file may have left IndexedDB.
            const parent = await findCapture(entry.parentId)
            groups.set(entry.parentId, parent?.expense_id ?? null)
          }
          const target = groups.get(entry.parentId)
          if (target) expenseId = target
          else {
            // A prior upload might have committed before its response was lost.
            existingReceipt = await findCapture(entry.captureId)
            if (!existingReceipt) {
              invalidGroup = true
              throw new Error('首件或归属事项已不存在，请改派这份材料')
            }
          }
        }
        const mode = entry.parentId ? 'expense' : entry.groupMode
        form.append('group_mode', mode)
        if (mode === 'expense') form.append('expense_id', expenseId)
        form.append('title', entry.title)
        form.append('category', entry.category)
        form.append('reason', entry.reason)
        if (!current()) return
        const receipt = existingReceipt ?? await uploadCapture(form)
        if (!current()) return
        if (receipt.capture_id !== entry.captureId || receipt.size_bytes !== entry.file.size || receipt.sha256 !== digest) {
          throw new Error('电脑回执与待传文件不符，已保留原件，请重试')
        }
        groups.set(entry.captureId, receipt.expense_id)
        await acknowledge(entry.captureId)
        okCount += 1
        setQueue(prev => prev.map(q => q.captureId === entry.captureId ? { ...q, status: 'done', receipt, error: undefined } : q))
      } catch (e) {
        if (!current()) return
        failedParents.add(entry.captureId)
        if (e instanceof ApiError && (entry.parentId || entry.groupMode === 'expense')) {
          invalidGroup ||= e.status === 404 || (e.status === 409 && /事项已提交或已报销|事项已封板/.test(e.message))
        }
        setQueue(prev => prev.map(q => q.captureId === entry.captureId ? { ...q, status: 'error', invalidGroup, error: errorText(e) } : q))
      }
    }
    setUploading(false)
    if (okCount > 0) {
      notify(`已上传 ${okCount} 份材料，后台识别中`)
      await Promise.all([loadCaptures(), refresh()])
    }
  }

  async function removePending() {
    if (!removeTarget || removing) return
    setRemoving(true)
    try {
      await acknowledge(removeTarget.captureId)
      setQueue(prev => prev.filter(q => q.captureId !== removeTarget.captureId))
      setRemoveTarget(null)
      notify('已从本机待传队列移除')
    } catch (e) { setRemoveError(errorText(e)) } finally { setRemoving(false) }
  }

  async function changePending(entry: QueuedFile, mode: 'new' | 'none') {
    try {
      await reassignPending(entry.captureId, mode)
      setQueue(prev => prev.map(q => q.captureId === entry.captureId ? { ...q, groupMode: mode, expenseId: '',
        parentId: undefined, status: 'pending', error: undefined, invalidGroup: false } : q))
    } catch (e) { setQueueError(errorText(e)) }
  }

  async function reprocess(digest: string, png?: File, titleOnly = false) {
    setProcessing(digest)
    try {
      const form = new FormData()
      if (png) form.append('ocr_image', png, png.name)
      await request('/files/' + digest + '/reprocess' + (titleOnly ? '?title_only=true' : ''), { method: 'POST', body: form })
      await Promise.all([loadCaptures(), refresh()])
      notify(titleOnly ? '已提交商品名补识别，可稍后在材料库查看' : '已提交重新识别')
    } catch (e) { notify(errorText(e),'error') } finally { setProcessing(null) }
  }

  async function saveQuickReason(item: Expense) {
    const draft = quickReason[item.id]
    if (!draft) return
    setSavingReasonId(item.id)
    try {
      await mutate(expensePath(item.id), 'PATCH', { reason: draft.value.trim(), expected_reason: draft.original })
      setQuickReason(prev => { const next = { ...prev }; delete next[item.id]; return next })
      await refresh()
      notify('事由已保存')
    } catch (e) {
      notify(errorText(e),'error')
    } finally {
      setSavingReasonId(null)
    }
  }

  const pendingCount = queue.filter(q => q.status === 'pending' || q.status === 'error').length
  const failedCount = queue.filter(q => q.status === 'error').length
  const editableExpenses = items.filter(item => expenseProgress(item) === 'unsubmitted').reverse()
  const selectedExpense = editableExpenses.find(item => item.id === targetExpenseId)
  const recentExpenses = editableExpenses.slice(0, 5)
  const byDigest = new Map(files.map(file => [file.sha256, file]))
  const target = productNameDigest ? byDigest.get(productNameDigest) : undefined

  return <div className="capture-stack">
    {target && requiresProductNamePng(target) && needsProductName(target) &&
      !items.some(item => item.sealed && item.attachments.some(link => link.sha256 === target.sha256)) &&
      <section className="card capture-card"><h2>补传商品识别 PNG</h2><p>{target.original_name}</p>
        <PngUpload disabled={processing !== null} upload={png => void reprocess(target.sha256, png, true)} />
      </section>}
    {removeTarget && <Modal title="移除待传材料" busy={removing} onClose={() => setRemoveTarget(null)}>
      <div className="form-body"><p>从本机待传队列移除「{removeTarget.file.name}」？</p>
        {removeError && <p className="error" role="alert">{removeError}</p>}</div>
      <div className="modal-foot"><button type="button" className="btn secondary" data-initial-focus disabled={removing}
        onClick={() => setRemoveTarget(null)}>取消</button>
        <button type="button" className="btn danger" disabled={removing} onClick={removePending}>{removing ? '移除中…' : '确认移除'}</button></div>
    </Modal>}
    <section className="card capture-card">
      <div className="section-head">
        <div className="heading-icon"><Icon name="phone" size={19} /><h2>上传材料</h2></div>
        <span className={'badge ' + (token && captures.status !== 'failed' ? 'green' : 'red')}><i />{token ? (captures.status === 'failed' ? '请核对凭据或连接' : '已配对') : '未填凭据'}</span>
      </div>

      <details><summary>手动管理设备凭据</summary><form className="token-bar" onSubmit={saveToken}>
        <input
          type="password"
          aria-label="设备凭据"
          placeholder="粘贴电脑生成的设备凭据"
          value={tokenDraft}
          onChange={e => setTokenDraft(e.target.value)}
        />
        <button className="btn secondary" type="submit">保存凭据</button>
      </form></details>

      <div className="capture-controls">
        <div className="segments" aria-label="归属分组">
          {(['new', 'recent', 'expense', 'none'] as const).map(mode => (
            <button key={mode} type="button" aria-pressed={groupMode === mode} className={groupMode === mode ? 'active' : ''} onClick={() => setGroupMode(mode)}>
              {groupModeNames[mode]}
            </button>
          ))}
        </div>

        {groupMode === 'expense' && (
          <label className="capture-field">指定报销事项
            <select value={selectedExpense?.id ?? ''} onChange={e => setTargetExpenseId(e.target.value)}>
              <option value="">请选择事项…</option>
              {editableExpenses.map(it => <option key={it.id} value={it.id}>{it.title}</option>)}
            </select>
          </label>
        )}

        {(groupMode === 'new' || groupMode === 'recent') && (
          <div className="capture-grid">
            {groupMode === 'new' && (
              <>
                <label className="capture-field">事项名称（可选）
                  <input value={title} onChange={e => setTitle(e.target.value)} placeholder="留空自动按时间命名" maxLength={400} />
                </label>
                <label className="capture-field">分类
                  <select value={category} onChange={e => setCategory(e.target.value as Category)}>
                    {Object.entries(categoryNames).map(([k, v]) => <option key={k} value={k}>{v}</option>)}
                  </select>
                </label>
              </>
            )}
            <label className="capture-field wide">事由（可选）
              <input value={reason} onChange={e => setReason(e.target.value)} placeholder="例如：拜访客户、项目外出" maxLength={4000} />
            </label>
            <div className="tags">
              {['拜访客户', '项目外出', '加班打车'].map(tag => (
                <button key={tag} type="button" aria-pressed={reason === tag} onClick={() => setReason(tag)}>{tag}</button>
              ))}
            </div>
          </div>
        )}
      </div>

      <div className="capture-actions">
        <input
          ref={fileInput}
          type="file"
          multiple
          hidden
          accept=".pdf,.ofd,.xml,image/*,.heic,.heif"
          onChange={enqueueFiles}
        />
        <button type="button" className="btn secondary" onClick={() => fileInput.current?.click()} disabled={uploading || !queueReady || (groupMode === 'expense' && !selectedExpense)}>
          <Icon name="upload" size={16} />选择材料
        </button>
        <button type="button" className="btn primary" disabled={uploading || !pendingCount} onClick={() => void sendPending()}>
          {uploading ? '逐件上传中…' : `${failedCount ? '补传待传项' : '开始上传'}（${pendingCount}）`}
        </button>
        {queue.some(q => q.status === 'done') && (
          <button type="button" className="text-button" onClick={() => setQueue(prev => prev.filter(q => q.status !== 'done'))}>
            清理已完成
          </button>
        )}
      </div>

      {queueError && <p className="error" role="alert">{queueError}</p>}
      {queue.length > 0 && (
        <ul className="queue-list" aria-label="本次上传队列">
          {queue.map(entry => {
            const canReassign = (entry.status === 'pending' || entry.status === 'error') && (entry.invalidGroup ||
              (entry.groupMode === 'expense' && items.some(it => it.id === entry.expenseId && expenseProgress(it) !== 'unsubmitted')))
            return <li key={entry.captureId} className="queue-row" data-status={entry.status}>
              <div>
                <strong>{entry.file.name}</strong>
                <small>{groupModeNames[entry.groupMode]} · {(entry.file.size / 1024).toFixed(1)} KB</small>
                {entry.error && <p className="error">{entry.error}</p>}
                {(canReassign || entry.status === 'error') && <div className="actions">
                  {canReassign && <>
                    <button className="text-button" disabled={uploading} onClick={() => void changePending(entry, 'new')}>改派为新建</button>
                    <button className="text-button" disabled={uploading} onClick={() => void changePending(entry, 'none')}>改派为仅入库</button>
                  </>}
                  {entry.status === 'error' && <button className="text-button danger" disabled={uploading} onClick={() => { setRemoveError(''); setRemoveTarget(entry) }}>移除该待传项</button>}
                </div>}
              </div>
              <span className={'badge ' + (entry.status === 'done' ? 'green' : entry.status === 'error' ? 'red' : '')}>
                {entry.status === 'pending' ? '待上传'
                  : entry.status === 'uploading' ? '上传中…'
                    : entry.status === 'done' ? (entry.receipt?.deduplicated ? '已确认（防重）' : '已到电脑')
                      : '失败 · 可补传'}
              </span>
            </li>
          })}
        </ul>
      )}
    </section>

    <section className="card capture-card">
      <div className="section-head">
        <div className="heading-icon"><Icon name="clock" size={19} /><h2>最近上传与识别状态</h2></div>
        <button type="button" className="text-button" onClick={() => { void loadCaptures(true); void refresh() }}>
          <Icon name="refresh" size={14} />{captures.status === 'failed' ? '重试' : '刷新'}
        </button>
      </div>
      {captures.status === 'loading' ? <p className="empty-text" role="status">正在读取采集记录…</p> :
        captures.status === 'failed' ? <p className="error" role="alert">{captures.error}</p> :
        !captures.rows.length ? (
        <p className="empty-text">暂无上传记录。配对后可通过 iPhone 快捷指令或上方按钮一键传图。</p>
      ) : (
        <ul className="queue-list">
          {captures.rows.slice(0, 20).map(c => {
            const source = byDigest.get(c.sha256)
            const needsReview = c.job_status === 'done' && source && source.status !== 'parsed'
            return (
            <li key={c.capture_id} className="queue-row">
              <div>
                <strong>{source?.item_title || (source && roleNames[source.role]) || c.original_name}</strong>
                {source && <small>原文件 · {c.original_name}</small>}
                <small>
                  {c.format.toUpperCase()} · {groupModeNames[c.group_mode]} · {localDateTime(c.received_at)}
                  {c.expense_id && <> · <a href={'#expense/' + c.expense_id}>查看事项</a></>}
                </small>
                {c.job_error && <p className="error">{friendlyMessage(c.job_error, '请核对原件并重新识别')}</p>}
                {(needsReview || c.job_status === 'failed') && !source?.manually_verified && <div className="capture-actions">
                  <button className="text-button" disabled={processing !== null} onClick={() => void reprocess(c.sha256)}>重新识别</button>
                  <PngUpload disabled={processing !== null} upload={png => void reprocess(c.sha256, png)} />
                </div>}
              </div>
              <span className={'badge ' + (needsReview || c.job_status === 'failed' ? 'red' : c.job_status === 'done' ? 'green' : '')}>
                {needsReview ? '待人工核对' : jobStatusNames[c.job_status]}
              </span>
            </li>
          )})}
        </ul>
      )}
    </section>

    {recentExpenses.length > 0 && (
      <section className="card capture-card">
        <div className="section-head">
          <div className="heading-icon"><Icon name="edit" size={19} /><h2>快速补录事由</h2></div>
        </div>
        <ul className="queue-list">
          {recentExpenses.map(it => (
            <li key={it.id} className="reason-row">
              <div>
                <a href={'#expense/' + it.id}><strong>{it.title}</strong></a>
                <small>{categoryNames[it.category]} · {it.attachments.length} 份材料</small>
              </div>
              <div className="reason-inline">
                <input
                  value={quickReason[it.id]?.value ?? it.reason}
                  disabled={savingReasonId === it.id}
                  maxLength={4000}
                  onChange={e => {
                    const value = e.target.value
                    setQuickReason(prev => ({ ...prev, [it.id]: { value, original: prev[it.id]?.original ?? it.reason } }))
                  }}
                  aria-label={it.title + '的事由'} placeholder="补录事由…"
                />
                <button
                  type="button"
                  className="btn secondary"
                  disabled={savingReasonId === it.id || !quickReason[it.id]}
                  onClick={() => void saveQuickReason(it)}
                >
                  {savingReasonId === it.id ? '保存中…' : '保存'}
                </button>
              </div>
            </li>
          ))}
        </ul>
      </section>
    )}

    {localWorkspace() && <a className="capture-settings-link" href="#settings?tab=network"><Icon name="settings" size={16}/>手机与网络设置</a>}
  </div>
}
