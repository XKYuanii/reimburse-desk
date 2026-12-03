import { useState } from 'react'
import { errorText, money, mutate, roleNames, type BundleSuggestion, type SourceFile, type Transaction } from '../api'
import { CompareOriginals, Icon, OriginalPreview } from '../ui'

type EvidenceFiles = { files: SourceFile[]; refresh: () => Promise<void> }
function Originals({ files, refresh }: EvidenceFiles) {
  return <>{files.map(f=><div className="bundle-original" key={f.sha256}><span>{roleNames[f.role]} · {f.original_name}</span>
    <OriginalPreview file={f} refresh={refresh} locked label="查看原件"/></div>)}</>
}

function Evidence({ tx, files, refresh }: EvidenceFiles & { tx: Transaction }) {
  const detail = files.find(f => f.amount_cents !== null)
  return <div className="bundle-evidence"><small>{tx.roles.map(r => roleNames[r]).join(' / ')} · {tx.date || '日期未知'}</small>
    <b>{tx.title}</b>{tx.merchant && <span>{tx.merchant}</span>}
    <div>{tx.paid_cents !== null && <strong>本笔计入实付 {money(tx.paid_cents)}</strong>}
      {tx.original_paid_cents !== tx.paid_cents && <span>原凭证实付 {money(tx.original_paid_cents)}</span>}
      {tx.invoice_cents !== null && <strong>票面 {money(tx.invoice_cents)}</strong>}
      {tx.paid_cents === null && tx.invoice_cents === null && detail && <strong>明细 {money(detail.amount_cents)}</strong>}</div>
    <Originals files={files} refresh={refresh}/></div>
}

function GroupEvidence({card, files, refresh}: {
  card: BundleSuggestion; files: SourceFile[]; refresh: () => Promise<void>
}) {
  const rows = new Map(card.rows?.map(r=>[r.transaction_id, r]))
  const hashes = new Set(card.members.flatMap(t=>t.source_hashes))
  const supporting = files.filter(f=>hashes.has(f.sha256) && f.role!=='payment')
  const trip = card.kind === 'trip'
  return <div className="bundle-group">
    <table><thead><tr><th>{card.kind==='trip' ? '行程日期' : '支付日期'}</th><th>支付明细</th>
      {card.kind==='trip' && <th>行程金额</th>}<th>实付</th></tr></thead>
      <tbody>{card.members.filter(t=>t.roles.includes('payment')).map(t=>{
        const row=rows.get(t.id)
        const payments=files.filter(f=>t.source_hashes.includes(f.sha256) && f.role==='payment')
        const title = trip && payments.some(f => f.original_name === t.title) ? '支付记录' : t.title
        return <tr key={t.id}><td>{row?.date || t.date || '日期未知'}</td><td>{t.merchant || title}
          {!trip && <Originals files={payments} refresh={refresh}/>}</td>
          {card.kind==='trip' && <td>{money(row?.amount_cents ?? null)}</td>}<td>{money(t.paid_cents)}</td></tr>
      })}</tbody></table>
    {trip ? <div className="trip-materials"><h4>材料明细</h4>
      <Originals files={files.filter(f => hashes.has(f.sha256))} refresh={refresh}/></div> :
      <Originals files={supporting} refresh={refresh}/>}
  </div>
}

export function suggestionMembers(card: BundleSuggestion) {
  return card.kind === 'combine' ? [...card.left_transactions, ...card.right_transactions] : card.members
}

export function mergeSuggestions(local: BundleSuggestion[], assisted: BundleSuggestion[]) {
  function identity(card: BundleSuggestion) {
    const kind = card.kind === 'multi_invoice' ? 'multi_order' : card.kind
    return JSON.stringify([kind, suggestionMembers(card).map(tx => tx.id).sort()])
  }
  const seen = new Set(local.map(identity))
  const extra = assisted.filter(card => {
    const key = identity(card)
    if (seen.has(key)) return false
    seen.add(key)
    return true
  })
  return [...extra, ...local]
}

export function BundleSuggestions({ cards, files, refresh, notify, selectedId, onSelect }: {
  selectedId?: string | null; onSelect?: (id: string) => void
  cards: BundleSuggestion[]; files: SourceFile[]; refresh: () => Promise<void>; notify?: (message: string) => void
}) {
  const [page, setPage] = useState(0)
  const [busy, setBusy] = useState(false)
  const [error, setError] = useState('')
  const selected = selectedId ? cards.findIndex(card => card.id === selectedId) : -1
  const index = selected >= 0 ? selected : Math.min(page, cards.length - 1)
  const card = cards[index]
  function select(next: number) {
    setPage(next)
    onSelect?.(cards[next].id)
  }
  if (!card) return null
  const grouped = card.kind === 'trip' || card.kind === 'multi_order' || card.kind === 'multi_invoice'
  const members = suggestionMembers(card)
  const byHash = new Map(files.map(f=>[f.sha256,f]))
  const hashes = [...new Set(members.flatMap(tx=>tx.source_hashes))]
  const originals = hashes.flatMap(hash=>byHash.get(hash) ?? [])
  const primary = (card.kind === 'trip' && originals.find(f=>f.role === 'itinerary'))
    || originals.find(f=>f.role === 'invoice') || originals.find(f=>f.role === 'detail') || originals[0]
  const others = originals.filter(f=>f!==primary)
  const secondary = others.find(f=>f.role === 'payment') ?? others[0]
  const title = {trip:'行程逐行对账',multi_order:'一票多单合报',multi_invoice:'一票多单合报',bind:'同笔交易归集',combine:'多笔交易合报'}[card.kind]
  async function decide(accept: boolean) {
    setBusy(true); setError('')
    try {
      await mutate('/bundle/suggestions/' + card.id + '/' + (accept ? 'confirm' : 'reject'), 'POST')
      await refresh()
      notify?.(accept ? '已确认归集' : '已忽略该建议')
    } catch (e) { setError(errorText(e)); await refresh() }
    finally { setBusy(false) }
  }
  return <section className="bundle-card card" aria-label="归集建议">
    <div className="section-head"><div className="bundle-heading"><h3>{title}</h3>{card.source === 'llm' &&
      <span className="bundle-source">大模型辅助建议</span>}</div>{cards.length > 1 && <div className="actions">
      <button className="icon-button pager" disabled={busy || !index} aria-label="上一条建议" onClick={()=>select(index-1)}><Icon name="back"/></button>
      <small>{index+1} / {cards.length}</small>
      <button className="icon-button pager" disabled={busy || index+1>=cards.length} aria-label="下一条建议" onClick={()=>select(index+1)}><Icon name="chevron"/></button></div>}</div>
    {grouped ? <GroupEvidence card={card} files={files} refresh={refresh}/> :
      <div className="bundle-compare">{members.map(tx=><Evidence key={tx.id} tx={tx} files={files.filter(f=>tx.source_hashes.includes(f.sha256))} refresh={refresh}/>)}</div>}
    <div className="bundle-proof">
      {(grouped || card.source === 'llm') && <strong>实付合计 {money(card.paid_cents ?? null)}
        {card.invoice_cents != null && ' · 发票票面 ' + money(card.invoice_cents)}</strong>}
      {card.delta_cents !== undefined && <span>差额 {money(card.delta_cents)}{card.delta_cents > 0 && ' · 按实付申报'}</span>}
      <small>{card.evidence.join(' · ')}</small>{card.missing.length > 0 && <small>{card.missing.join(' · ')}</small>}</div>
    <div className="bundle-foot"><small>确认归集涉及 {card.payment_count ?? members.filter(t=>t.roles.includes('payment')).length} 笔支付、{new Set(members.map(t=>t.expense_id)).size} 个事项</small>
      {error && <span role="alert" className="error">{error}</span>}<div className="actions">
      <CompareOriginals key={JSON.stringify([card.id,...originals.map(f=>f.sha256)])} files={originals} primary={primary} secondary={secondary}/>
      <button className="btn secondary" disabled={busy} onClick={()=>void decide(false)}>不是同一组</button>
      <button className="btn primary" disabled={busy} onClick={()=>void decide(true)}>确认归集</button></div></div>
  </section>
}
