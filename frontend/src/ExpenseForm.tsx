import { useState, type FormEvent } from 'react'
import { canPreview, categoryNames, displayClaim, errorText, expensePath, inputCents, isReadyForSubmission, money, mutate, type Category, type Expense, type ExpenseFields, type SourceFile, type Transaction } from './api'
import { useFormProblem, Modal, OriginalPreview } from './ui'

type AttachmentLink = Expense['attachments'][number]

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

interface PaymentGroup {
  key: string
  txIndex: number
  tx: Transaction
  files: SourceFile[]
  links: AttachmentLink[]
  initialPaidCents: number | null
  initialAllocCents: number | null
  rawLocked: boolean
  showAllocation: boolean
}

interface InvoiceEntry {
  file: SourceFile
  initialAmountCents: number | null
  initialNo: string
  initialDate: string
  rawLocked: boolean
}

function normalizePaymentKey(value: string) {
  return value.normalize('NFKC').replace(/\s+/g, '').toUpperCase()
}

function formatInputCents(cents: number | null | undefined) {
  return cents == null ? '' : (cents / 100).toFixed(2)
}

export function AmountReview({
  item, files = [], items = [], refresh = async () => {}, close, saved,
}: {
  item: Expense
  files?: SourceFile[]
  items?: Expense[]
  refresh?: () => Promise<void>
  close: () => void
  saved: (message?: string) => Promise<void>
}) {
  const byHash = new Map(files.map(f => [f.sha256, f]))
  const lockedSharedFiles = new Set(
    items.filter(other => other.id !== item.id && (other.sealed || isReadyForSubmission(other)))
      .flatMap(other => other.attachments.map(a => a.sha256)),
  )
  const sharedFiles = new Set(
    items.filter(other => other.id !== item.id).flatMap(other => other.attachments.map(a => a.sha256)),
  )
  const paymentGroups: PaymentGroup[] = []
  item.transactions.forEach((tx, txIndex) => {
    const grouped = new Map<string, { files: SourceFile[]; links: AttachmentLink[] }>()
    for (const link of item.attachments ?? []) {
      if (link.transaction_id !== tx.id) continue
      const file = byHash.get(link.sha256)
      if (!file || file.role !== 'payment') continue
      const key = file.payment_no ? `${tx.id}:pay:${normalizePaymentKey(file.payment_no)}` : `${tx.id}:file:${file.sha256}`
      const bucket = grouped.get(key) ?? { files: [], links: [] }
      bucket.files.push(file)
      bucket.links.push(link)
      grouped.set(key, bucket)
    }
    for (const [key, bucket] of grouped) {
      const primary = bucket.files[0]
      paymentGroups.push({
        key,
        txIndex,
        tx,
        files: bucket.files,
        links: bucket.links,
        initialPaidCents: primary.paid_amount_cents ?? primary.amount_cents ?? tx.original_paid_cents,
        initialAllocCents: bucket.links[0]?.allocation_cents ?? null,
        rawLocked: bucket.files.some(f => lockedSharedFiles.has(f.sha256)),
        showAllocation: bucket.links.some(l => l.allocation_cents != null) || bucket.files.some(f => sharedFiles.has(f.sha256)),
      })
    }
  })

  const seenInvoices = new Set<string>()
  const invoiceEntries: InvoiceEntry[] = []
  for (const link of item.attachments ?? []) {
    if (seenInvoices.has(link.sha256)) continue
    const file = byHash.get(link.sha256)
    if (!file || file.role !== 'invoice') continue
    seenInvoices.add(link.sha256)
    invoiceEntries.push({
      file,
      initialAmountCents: file.invoice?.amount_cents ?? file.amount_cents ?? null,
      initialNo: file.invoice?.invoice_no ?? '',
      initialDate: file.invoice?.issue_date ?? file.event_date ?? '',
      rawLocked: lockedSharedFiles.has(file.sha256),
    })
  }

  const hasSyntheticTransactions = item.transactions.length > 0 && paymentGroups.length === 0 && !(item.attachments?.length)
  const noPaymentMode = paymentGroups.length === 0 && !hasSyntheticTransactions

  const [paymentInputs, setPaymentInputs] = useState<Record<string, string>>(() =>
    Object.fromEntries(paymentGroups.map(g => [g.key, formatInputCents(g.initialPaidCents)])))
  const [allocInputs, setAllocInputs] = useState<Record<string, string>>(() =>
    Object.fromEntries(paymentGroups.map(g => [g.key, formatInputCents(g.initialAllocCents)])))
  const [invoiceInputs, setInvoiceInputs] = useState<Record<string, { amount: string; no: string; date: string }>>(() =>
    Object.fromEntries(invoiceEntries.map(inv => [inv.file.sha256, {
      amount: formatInputCents(inv.initialAmountCents),
      no: inv.initialNo,
      date: inv.initialDate,
    }])))
  const [claimInput, setClaimInput] = useState(() => formatInputCents(displayClaim(item)))
  const [busy, setBusy] = useState(false)
  const [error, setError] = useState('')

  const basePaid = item.transactions.length && item.transactions.every(t => t.paid_cents !== null)
    ? item.transactions.reduce((sum, t) => sum + t.paid_cents!, 0) : null
  const baseFace = item.invoice_total_cents

  const hasPaymentEdits = paymentGroups.some(g =>
    (paymentInputs[g.key] ?? '').trim() !== formatInputCents(g.initialPaidCents)
    || (g.showAllocation && (allocInputs[g.key] ?? '').trim() !== formatInputCents(g.initialAllocCents)),
  )
  const hasInvoiceEdits = invoiceEntries.some(inv => {
    const draft = invoiceInputs[inv.file.sha256]
    return draft && (
      draft.amount.trim() !== formatInputCents(inv.initialAmountCents)
      || draft.no.trim() !== inv.initialNo
      || draft.date !== inv.initialDate
    )
  })
  const needsUnverifiedPaymentSave = paymentGroups.some(g =>
    g.tx.paid_cents === null || g.files.some(f => f.status !== 'parsed' || f.role_review_required || f.paid_amount_cents === null),
  )
  const hasEdits = hasPaymentEdits || hasInvoiceEdits || (needsUnverifiedPaymentSave && paymentGroups.some(g => inputCents(paymentInputs[g.key] ?? '') !== null))

  let validationIssue = ''
  let livePaid: number | null = basePaid
  let liveFace: number | null = baseFace
  let liveTotal: number | null = item.review_amount_cents

  if (paymentGroups.length > 0) {
    let sumPaid = 0
    let allValid = true
    const coveredTx = new Set<string>()
    for (const g of paymentGroups) {
      coveredTx.add(g.tx.id)
      const pCents = inputCents(paymentInputs[g.key] ?? '')
      if (pCents === null) { allValid = false; continue }
      const rawAlloc = (allocInputs[g.key] ?? '').trim()
      const aCents = g.showAllocation && rawAlloc !== '' ? inputCents(rawAlloc) : null
      if (g.showAllocation && rawAlloc !== '' && (aCents === null || aCents > pCents)) {
        allValid = false
        validationIssue = aCents === null ? '分摊金额格式无效，最多保留两位小数' : '本事项分摊金额不能高于凭证实付'
        continue
      }
      sumPaid += aCents ?? pCents
    }
    for (const tx of item.transactions) {
      if (!coveredTx.has(tx.id)) {
        if (tx.paid_cents === null) allValid = false
        else sumPaid += tx.paid_cents
      }
    }
    livePaid = allValid ? sumPaid : null

    if (invoiceEntries.length > 0 && (hasInvoiceEdits || baseFace === null)) {
      const byNo = new Map<string, number>()
      let invValid = true
      for (const inv of invoiceEntries) {
        const draft = invoiceInputs[inv.file.sha256]
        const amountChanged = draft.amount.trim() !== formatInputCents(inv.initialAmountCents)
          || draft.no.trim() !== inv.initialNo || draft.date !== inv.initialDate
        if (!amountChanged && inv.file.status !== 'parsed' && !draft.amount.trim()) {
          invValid = false
          continue
        }
        const iCents = inputCents(draft.amount)
        const no = draft.no.trim()
        if (iCents === null || !/^[0-9]{20}$/.test(no)) {
          invValid = false
          if (amountChanged) {
            validationIssue ||= iCents === null ? '请输入有效的发票票面金额' : '核定发票需填写完整的 20 位数字发票号码'
          }
          continue
        }
        const prev = byNo.get(no)
        if (prev !== undefined && prev !== iCents) {
          invValid = false
          validationIssue ||= '同发票号码的票面金额不一致'
          continue
        }
        byNo.set(no, iCents)
      }
      liveFace = invValid ? Array.from(byNo.values()).reduce((a, b) => a + b, 0) : null
    }

    if (livePaid !== null && liveFace !== null && livePaid > liveFace) {
      validationIssue ||= '实付合计高于发票票面合计，请核对实付或票面金额'
      liveTotal = null
    } else if (!hasEdits && basePaid !== null && item.review_amount_cents !== null) {
      liveTotal = item.review_amount_cents
    } else if (!validationIssue && livePaid !== null) {
      liveTotal = livePaid
    } else {
      liveTotal = null
    }
  }

  const claimCents = noPaymentMode ? inputCents(claimInput) : null

  async function submitNoPayment() {
    if (claimCents === null) {
      setError('请输入有效的申报金额，最多保留两位小数')
      return
    }
    setBusy(true); setError('')
    try {
      for (const inv of invoiceEntries) {
        const draft = invoiceInputs[inv.file.sha256]
        const changed = draft.amount.trim() !== formatInputCents(inv.initialAmountCents)
          || draft.no.trim() !== inv.initialNo || draft.date !== inv.initialDate
        if (!changed) continue
        const iCents = inputCents(draft.amount)
        const no = draft.no.trim()
        if (iCents === null) throw new Error('请输入有效的发票票面金额')
        if (!/^[0-9]{20}$/.test(no)) throw new Error('核定发票需填写完整的 20 位数字发票号码')
        await mutate('/files/' + inv.file.sha256 + '/invoice', 'PATCH', {
          invoice_no: no, amount_cents: iCents, issue_date: draft.date || null,
        })
      }
      await mutate(expensePath(item.id), 'PATCH', { claim_amount_cents: claimCents })
      await saved('已保存申报金额')
      close()
    } catch (e) { setError(errorText(e)) } finally { setBusy(false) }
  }

  async function confirm() {
    if (noPaymentMode) { await submitNoPayment(); return }
    if (liveTotal == null || validationIssue) return
    setBusy(true); setError('')
    try {
      const payments = paymentGroups.flatMap(g => {
        const pCents = inputCents(paymentInputs[g.key] ?? '')
        if (pCents === null || g.rawLocked) return []
        const changed = (paymentInputs[g.key] ?? '').trim() !== formatInputCents(g.initialPaidCents)
          || g.tx.paid_cents === null
          || g.files.some(f => f.status !== 'parsed' || f.role_review_required || f.paid_amount_cents !== pCents)
        return changed ? g.files.map(f => ({
          sha256: f.sha256,
          paid_amount_cents: pCents,
          ...(f.role_version !== undefined ? { expected_role_version: f.role_version } : {}),
        })) : []
      })
      const invoices = invoiceEntries.flatMap(inv => {
        if (inv.rawLocked) return []
        const draft = invoiceInputs[inv.file.sha256]
        const changed = draft.amount.trim() !== formatInputCents(inv.initialAmountCents)
          || draft.no.trim() !== inv.initialNo || draft.date !== inv.initialDate
        if (!changed) return []
        const iCents = inputCents(draft.amount)
        if (iCents === null) return []
        return [{
          sha256: inv.file.sha256,
          invoice_no: draft.no.trim(),
          amount_cents: iCents,
          issue_date: draft.date || null,
          ...(inv.file.role_version !== undefined ? { expected_role_version: inv.file.role_version } : {}),
        }]
      })
      const allocations = paymentGroups.flatMap(g => {
        if (!g.showAllocation) return []
        const rawAlloc = (allocInputs[g.key] ?? '').trim()
        const aCents = rawAlloc !== '' ? inputCents(rawAlloc) : null
        if (aCents === g.initialAllocCents) return []
        return g.links.map(l => ({ sha256: l.sha256, allocation_cents: aCents }))
      })
      const payload: Record<string, unknown> = {
        paid_cents: liveTotal,
        expected_amount_version: item.amount_version,
      }
      if (item.attachments?.length) payload.expected_attachments = item.attachments.map(a => a.sha256)
      if (payments.length) payload.payments = payments
      if (invoices.length) payload.invoices = invoices
      if (allocations.length) payload.allocations = allocations

      await mutate(expensePath(item.id) + '/confirm-amount', 'PUT', payload)
      await saved(payments.length || invoices.length || allocations.length ? '已保存修改并核定金额' : '已按实付合计确认金额')
      close()
    } catch (e) { setError(errorText(e)) } finally { setBusy(false) }
  }

  return <Modal title="核对金额" onClose={close} busy={busy}><div className="form-body">
    <strong>{item.title}</strong>
    {hasSyntheticTransactions && item.transactions.map((t, i) => <div className="amount-review-row" key={t.id}>
      <div><b>第{i + 1}笔 · {t.title}</b><small>凭证实付 {money(t.original_paid_cents)} · 本笔票面 {money(t.invoice_cents)}</small>
        {t.payment_warning && <small className="error">{t.payment_warning}</small>}</div>
      <span>{t.paid_cents == null ? '待核对' : money(t.paid_cents)}</span></div>)}

    {paymentGroups.map(g => {
      const primary = g.files[0]
      return <div className="amount-review-row amount-review-editable" key={g.key}>
        <div>
          <b>第{g.txIndex + 1}笔 · {g.tx.title || primary.original_name}</b>
          <small>
            原识别实付 {money(g.initialPaidCents)}
            {g.tx.invoice_cents != null && ` · 本笔票面 ${money(g.tx.invoice_cents)}`}
          </small>
          <div className="amount-review-meta">
            <small>{primary.original_name}{g.files.length > 1 ? ` 等 ${g.files.length} 份同流水凭证` : ''}</small>
            {canPreview(primary) && <OriginalPreview file={primary} refresh={refresh} locked={g.rawLocked} itemId={item.id} label="查看原件" />}
          </div>
          {g.rawLocked && <small className="hint">关联已锁定或已提交事项，原件金额受保护</small>}
          {!hasEdits && g.tx.payment_warning && <small className="error">{g.tx.payment_warning}</small>}
        </div>
        <div className="amount-review-controls">
          <label className="amount-review-field">
            <span>实付（元）</span>
            <input
              aria-label={`第${g.txIndex + 1}笔凭证实付（元）`}
              inputMode="decimal"
              placeholder="0.00"
              disabled={busy || item.sealed || g.rawLocked}
              value={paymentInputs[g.key] ?? ''}
              onChange={e => setPaymentInputs(prev => ({ ...prev, [g.key]: e.target.value }))}
            />
          </label>
          {g.showAllocation && <label className="amount-review-field">
            <span>本事项分摊（元）</span>
            <input
              aria-label={`第${g.txIndex + 1}笔本事项分摊（元）`}
              inputMode="decimal"
              placeholder="留空计全额"
              disabled={busy || item.sealed}
              value={allocInputs[g.key] ?? ''}
              onChange={e => setAllocInputs(prev => ({ ...prev, [g.key]: e.target.value }))}
            />
          </label>}
        </div>
      </div>
    })}

    {!hasSyntheticTransactions && item.transactions.filter(tx => !paymentGroups.some(g => g.tx.id === tx.id)).map(tx => {
      const idx = item.transactions.indexOf(tx)
      return <div className="amount-review-row" key={tx.id}>
        <div><b>第{idx + 1}笔 · {tx.title}</b><small>尚未关联支付记录{tx.invoice_cents != null ? ` · 本笔票面 ${money(tx.invoice_cents)}` : ''}</small>
          {tx.payment_warning && <small className="error">{tx.payment_warning}</small>}</div>
        <span>待关联</span>
      </div>
    })}

    {invoiceEntries.map((inv, idx) => {
      const draft = invoiceInputs[inv.file.sha256] ?? { amount: '', no: '', date: '' }
      const needInvoiceMeta = !inv.initialNo || draft.no.trim() !== inv.initialNo
      return <div className="amount-review-row amount-review-editable" key={inv.file.sha256}>
        <div>
          <b>发票{invoiceEntries.length > 1 ? ` ${idx + 1}` : ''} · {inv.file.item_title || inv.file.original_name}</b>
          <div className="amount-review-meta">
            <small>{inv.initialNo ? `票号 ${inv.initialNo}${inv.initialDate ? ' · ' + inv.initialDate : ''}` : inv.file.original_name}</small>
            {canPreview(inv.file) && <OriginalPreview file={inv.file} refresh={refresh} locked={inv.rawLocked} itemId={item.id} label="查看原件" />}
          </div>
          {inv.rawLocked && <small className="hint">关联已锁定或已提交事项，原件金额受保护</small>}
          {needInvoiceMeta && !inv.rawLocked && <div className="amount-review-invoice-meta">
            <label className="amount-review-field">
              <span>20 位发票号码</span>
              <input
                aria-label={`发票${idx + 1}号码`}
                inputMode="numeric"
                maxLength={20}
                placeholder="20 位数字票号"
                disabled={busy || item.sealed}
                value={draft.no}
                onChange={e => setInvoiceInputs(prev => ({ ...prev, [inv.file.sha256]: { ...draft, no: e.target.value.replace(/\s+/g, '') } }))}
              />
            </label>
            <label className="amount-review-field">
              <span>开票日期</span>
              <input
                aria-label={`发票${idx + 1}开票日期`}
                type="date"
                disabled={busy || item.sealed}
                value={draft.date}
                onChange={e => setInvoiceInputs(prev => ({ ...prev, [inv.file.sha256]: { ...draft, date: e.target.value } }))}
              />
            </label>
          </div>}
        </div>
        <div className="amount-review-controls">
          <label className="amount-review-field">
            <span>票面（元）</span>
            <input
              aria-label={`发票${idx + 1}票面金额（元）`}
              inputMode="decimal"
              placeholder="0.00"
              disabled={busy || item.sealed || inv.rawLocked}
              value={draft.amount}
              onChange={e => setInvoiceInputs(prev => ({ ...prev, [inv.file.sha256]: { ...draft, amount: e.target.value } }))}
            />
          </label>
        </div>
      </div>
    })}

    {noPaymentMode ? <>
      <div className="amount-review-row amount-review-editable">
        <div>
          <b>申报金额</b>
          <small>当前未关联支付记录；保存后将更新申报金额，关联支付记录后可核定为可申报。</small>
        </div>
        <div className="amount-review-controls">
          <label className="amount-review-field">
            <span>申报（元）</span>
            <input
              aria-label="申报金额（元）"
              inputMode="decimal"
              placeholder="0.00"
              disabled={busy || item.sealed}
              value={claimInput}
              onChange={e => setClaimInput(e.target.value)}
            />
          </label>
        </div>
      </div>
    </> : <>
      <dl className="amount-review-totals"><dt>实付合计</dt><dd>{money(livePaid)}</dd>
        <dt>发票票面合计</dt><dd>{money(liveFace)}</dd><dt>票面与实付差额</dt><dd>{money(liveFace == null || livePaid == null ? null : liveFace - livePaid)}</dd>
        <dt>可计入金额</dt><dd><strong>{liveTotal == null ? '待核对' : money(liveTotal)}</strong></dd></dl>
      {(validationIssue || (!hasEdits && item.payment_warning)) && <p className="issue">{validationIssue || item.payment_warning}</p>}
    </>}
    {error && <p className="error" role="alert">{error}</p>}
  </div><div className="modal-foot"><button type="button" className="btn secondary" disabled={busy} onClick={close}>关闭</button>
    {noPaymentMode ? (
      <button type="button" className="btn primary" disabled={claimCents === null || busy || item.sealed} onClick={() => void confirm()}>
        {claimCents === null ? '请输入申报金额' : '保存申报金额 ' + money(claimCents)}
      </button>
    ) : (
      <button type="button" className="btn primary" disabled={liveTotal == null || !!validationIssue || busy || item.sealed} onClick={() => void confirm()}>
        {liveTotal == null ? '实付待核对' : (hasEdits ? '保存修改并核定 ' : '按实付合计 ') + money(liveTotal) + (hasEdits ? '' : ' 确认')}
      </button>
    )}</div></Modal>
}
