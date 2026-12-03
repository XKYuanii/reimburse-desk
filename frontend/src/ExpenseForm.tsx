import { useState, type FormEvent } from 'react'
import { categoryNames, errorText, expensePath, inputCents, money, mutate, type Category, type Expense, type ExpenseFields } from './api'
import { useFormProblem, Modal } from './ui'

type TextLocks = Pick<Expense, 'title_locked' | 'category_locked' | 'reason_locked'>

export function expensePatch(item: Expense, fields: ExpenseFields, locks: TextLocks, amountLocked: boolean, reviewed = false) {
  const patch: Partial<ExpenseFields & TextLocks & { amount_locked: boolean; expected_reason: string }> = {}
  for (const key of ['title', 'category', 'reason'] as const) {
    const lock = `${key}_locked` as const
    if (fields[key] !== item[key]) Object.assign(patch, { [key]: fields[key] })
    if (fields[key] !== item[key] || locks[lock] !== item[lock]) patch[lock] = locks[lock]
  }
  if ('reason_locked' in patch) patch.expected_reason = item.reason
  if (fields.expense_date !== item.expense_date) patch.expense_date = fields.expense_date
  if (fields.claim_amount_cents !== item.claim_amount_cents) patch.claim_amount_cents = fields.claim_amount_cents
  if (amountLocked !== item.amount_locked || (amountLocked && reviewed)) patch.amount_locked = amountLocked
  return patch
}

export function ExpenseForm({ item, close, saved }: { item?: Expense; close: () => void; saved: () => Promise<void> }) {
  const [title, setTitle] = useState(item?.title ?? '')
  const [category, setCategory] = useState<Category>(item?.category ?? 'general')
  const [amount, setAmount] = useState(item ? (item.claim_amount_cents / 100).toFixed(2) : '')
  const [locked, setLocked] = useState(item?.amount_locked ?? false)
  const [reviewed, setReviewed] = useState(false)
  const [locks, setLocks] = useState({ title_locked: !!item?.title_locked,
    category_locked: !!item?.category_locked, reason_locked: !!item?.reason_locked })
  const [date, setDate] = useState(item?.expense_date ?? '')
  const [reason, setReason] = useState(item?.reason ?? '')
  const [busy, setBusy] = useState(false)
  const [error, setError] = useState('')
  const {formProblem,fieldProblem,errorId} = useFormProblem(error)
  async function submit(event: FormEvent<HTMLFormElement>) {
    event.preventDefault()
    const problem = formProblem(event.currentTarget)
    if (problem) { setError(problem); return }
    if (!title.trim()) { setError(fieldProblem(event.currentTarget.elements.namedItem('title') as HTMLInputElement,'请填写事项标题')); return }
    const cents = inputCents(amount)
    if (cents === null) { setError(fieldProblem(event.currentTarget.elements.namedItem('amount') as HTMLInputElement,'请输入有效金额，最多保留两位小数')); return }
    const fields: ExpenseFields = { title: title.trim(), category, reason: reason.trim(), expense_date: date || null,
      claim_amount_cents: cents }
    setBusy(true); setError('')
    try {
      await mutate(item ? expensePath(item.id) : '/expenses', item ? 'PATCH' : 'POST',
        item ? expensePatch(item, fields, locks, locked, reviewed) : fields)
      await saved()
      close()
    } catch (e) { setError(errorText(e)) } finally { setBusy(false) }
  }
  return <Modal title={item ? '编辑报销事项' : '新建报销事项'} onClose={close} busy={busy}>
    <form noValidate onSubmit={submit}><fieldset disabled={busy} className="form-body">
      <label>事项标题<input name="title" data-initial-focus required maxLength={400} value={title} onChange={e => { setTitle(e.target.value); setLocks({...locks, title_locked: true}) }} placeholder="例如，客户现场交通费" /></label>
      <div className="form-grid"><label>事项分类<select value={category} onChange={e => { setCategory(e.target.value as Category); setLocks({...locks, category_locked: true}) }}>
        {Object.entries(categoryNames).map(([v, name]) => <option key={v} value={v}>{name}</option>)}</select></label>
        <label>申报金额（元）<input name="amount" required inputMode="decimal" placeholder="0.00" value={amount} onChange={e => setAmount(e.target.value)} /></label></div>
      {item && <label className="check-row"><input type="checkbox" checked={locked} disabled={!locked && item.payment_state === 'missing'}
        onChange={e => { setReviewed(true); setLocked(e.target.checked) }} />已核对关联支付记录，锁定此金额</label>}
      <label>发生日期<input type="date" value={date} onChange={e => setDate(e.target.value)} /><small>用于推荐同日、同金额的材料。</small></label>
      <label>报销事由<textarea rows={3} maxLength={4000} placeholder="填写本次报销的用途" value={reason} onChange={e => { setReason(e.target.value); setLocks({...locks, reason_locked: true}) }} /></label>
      {item && <div className="field-locks">{([['title_locked','标题'],['category_locked','分类'],['reason_locked','事由']] as const).map(([key, name]) =>
        <label key={key} className="check-row"><input type="checkbox" checked={locks[key]} onChange={e => setLocks({...locks, [key]: e.target.checked})} />锁定{name}</label>)}</div>}
      {error && <p id={errorId} className="error" role="alert">{error}</p>}
    </fieldset><div className="modal-foot"><button type="button" className="btn secondary" disabled={busy} onClick={close}>取消</button>
      <button className="btn primary" disabled={busy}>{busy ? '保存中…' : '保存事项'}</button></div></form>
  </Modal>
}

export function AmountReview({ item, close, saved }: { item: Expense; close: () => void; saved: () => Promise<void> }) {
  const [busy, setBusy] = useState(false)
  const [error, setError] = useState('')
  const paid = item.transactions.length && item.transactions.every(t => t.paid_cents !== null)
    ? item.transactions.reduce((sum, t) => sum + t.paid_cents!, 0) : null
  const face = item.invoice_total_cents
  const total = item.review_amount_cents
  async function confirm() {
    if (total == null) return
    setBusy(true); setError('')
    try {
      await mutate(expensePath(item.id) + '/confirm-amount', 'PUT', {paid_cents: total, expected_amount_version: item.amount_version})
      await saved(); close()
    } catch (e) { setError(errorText(e)) } finally { setBusy(false) }
  }
  return <Modal title="核对金额" onClose={close} busy={busy}><div className="form-body">
    <strong>{item.title}</strong>
    {item.transactions.map((t, i) => <div className="amount-review-row" key={t.id}>
      <div><b>第{i + 1}笔 · {t.title}</b><small>凭证实付 {money(t.original_paid_cents)} · 本笔票面 {money(t.invoice_cents)}</small>
        {t.payment_warning && <small className="error">{t.payment_warning}</small>}</div>
      <span>{t.paid_cents == null ? '待核对' : money(t.paid_cents)}</span></div>)}
    <dl className="amount-review-totals"><dt>实付合计</dt><dd>{money(paid)}</dd>
      <dt>发票票面合计</dt><dd>{money(face)}</dd><dt>票面与实付差额</dt><dd>{money(face == null || paid == null ? null : face - paid)}</dd>
      <dt>可计入金额</dt><dd><strong>{total == null ? '待核对' : money(total)}</strong></dd></dl>
    {item.payment_warning && <p className="issue">{item.payment_warning}</p>}
    {!item.transactions.length && <p className="hint">请先关联支付记录</p>}
    {error && <p className="error" role="alert">{error}</p>}
  </div><div className="modal-foot"><button className="btn secondary" disabled={busy} onClick={close}>关闭</button>
    <button className="btn primary" disabled={total == null || busy || item.sealed} onClick={() => void confirm()}>
      {total == null ? '实付待核对' : '按实付合计 ' + money(total) + ' 确认'}</button></div></Modal>
}
