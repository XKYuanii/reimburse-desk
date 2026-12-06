import { MaterialPicker, type SlotRole } from './MaterialPicker'
import { RoleSelect } from './RoleSelect'
import { useMemo, useState } from 'react'
import { ProgressBadge } from './ExpenseMenu'
import { confirmedClaim, displayClaim, money, roleNames, type Expense, type Role, type SourceFile } from '../api'
import { MaterialRecognitionBanner, MaterialRecognitionControls, needsProductName, ProductNameAction, requiresProductNamePng, type ProductNameJobs } from '../materials'
import { CompareOriginals, Icon, OriginalPreview, WorkspaceEmpty } from '../ui'
import { ReasonPreviewButton } from '../ItineraryEditor'
import { expenseOriginals, firstOriginals, type LinkedOriginal } from '../expenseOriginals'

const general = ['payment','detail','invoice'] as const
const transport = ['invoice','itinerary','payment'] as const
function EvidenceGroups({item, originals, refresh, editReason, pick, detail}: {
  item: Expense; originals: LinkedOriginal[]; refresh: () => Promise<void>
  detail:boolean; editReason: (item: Expense) => void; pick: (role: SlotRole) => void
}) {
  const [expanded, setExpanded] = useState(false)
  const folded = firstOriginals(originals)
  const hidden = originals.length - folded.size
  const roles = new Set<Role | undefined>(item.category === 'transport' ? transport : general)
  for (const {file} of originals) if (file && file.role !== 'other') roles.add(file.role)
  if (originals.some(({file}) => file?.role === 'other')) roles.add('other')
  if (originals.some(({file}) => !file)) roles.add(undefined)
  return <div className="evidence-grid">
    {Array.from(roles, role => {
      const group = originals.filter(row => row.file?.role === role)
      const visible = expanded ? group : group.filter(({link}) => folded.has(link.sha256))
      return <section className="evidence-slot" key={role ?? 'missing'} data-role={role ?? 'missing'}
        data-wide={group.length > 1 || role === 'invoice'} data-single-invoice={role === 'invoice' && group.length === 1 || undefined}>
        <h4 className="evidence-title">{role ? roleNames[role] : '材料信息暂不可用'} <small>{group.length} 份</small></h4>
        {!group.length && role && role !== 'other' && <>{detail ? <small>未关联{roleNames[role]}</small> : <button type="button" className="evidence-missing"
          disabled={item.sealed} onClick={() => pick(role)}>关联{roleNames[role]}</button>}
          {item.category === 'transport' && role === 'payment' && <small>申报前需核对实付</small>}</>}
        {role === 'itinerary' && item.reason && <small className="itinerary-reason">{item.reason}</small>}
        <div className="evidence-cards">{visible.map(({link,file}) => {
          if (!file) return <div key={link.sha256} className="unavailable-original">
            <code title={link.sha256}>{link.sha256.slice(0, 12)}</code> <button type="button" className="text-button" onClick={() => void refresh()}>刷新</button></div>
          const name = file.original_name
          const dot = name.lastIndexOf('.')
          const tx = item.transactions?.findIndex(t => t.id === link.transaction_id) ?? -1
          return <div key={link.sha256} className="evidence-card">
            <OriginalPreview inline file={file} label={name} refresh={refresh} itemId={item.id} defer={!folded.has(link.sha256)}/>
            <small className="source-caption" title={name}><span>{dot > 0 ? name.slice(0,dot) : name}</span>{dot > 0 && name.slice(dot)}</small>
            {item.transactions?.length > 1 && <small>{link.transaction_id == null ? '本事项共用' : tx >= 0 ? '第 ' + (tx+1) + ' 笔' : '归属待核对'}</small>}
            {role === 'itinerary' && link.derived && <ReasonPreviewButton link={link}/>}
          </div>
        })}</div>
        {!detail && role === 'itinerary' && !item.sealed && (!item.reason || group.some(({link}) => !link.derived)) &&
          <button type="button" className="text-button" onClick={() => editReason(item)}>{item.reason ? '重新生成事由文件' : '补充出行事由'}</button>}
      </section>
    })}
    {hidden > 0 && <button type="button" className="text-button evidence-toggle" aria-expanded={expanded}
      onClick={() => setExpanded(!expanded)}>{expanded ? '收起' : '展开其余 ' + hidden + ' 份'}</button>}
  </div>
}
export function ReviewPane({ item, items, recognizing, detail, files, edit, editReason, manage, refresh, onDelete, titleJobs }: { editReason: (item: Expense) => void; items: Expense[]; recognizing?: ReadonlySet<string>; titleJobs: ProductNameJobs; onDelete: (item: Expense) => void; item?: Expense; detail: boolean; files: SourceFile[]; edit: () => void; manage: () => void; refresh: () => Promise<void> }) {
  const [picker, setPicker] = useState<{id: string; role: SlotRole} | null>(null)
  const protectedFiles = useMemo(() => new Set(items.filter(i=>i.sealed).flatMap(i=>i.attachments.map(a=>a.sha256))), [items])
  const claim = item && confirmedClaim(item)
  const previewAmount = claim == null ? '待核对' : money(claim)
  const originals = useMemo(() => item ? expenseOriginals(item, files) : [], [item, files])
  const linked = useMemo(() => originals.flatMap(({file}) => file ? [file] : []), [originals])
  return <aside className="review-pane card" id="expense-originals" aria-label="对比原件" tabIndex={-1}><div className="review-bar">
    <div className="heading-icon"><Icon name="panel" size={17}/><h2>对比原件 <small>· {originals.length} 份</small></h2></div>
    {item && linked.length>1 && <CompareOriginals key={item.id} files={linked} label="同时核对" className="text-button"/>}</div>
    {item ? <div className="review-body">
      {!detail && <div className="review-heading">
        <h3>{item.title}</h3><ProgressBadge item={item} />
        <div className="review-amount"><span>申报金额</span><strong className="amount">{money(displayClaim(item))}</strong>
          {!item.sealed && <button type="button" className="text-button" onClick={edit}>核对金额</button>}
        </div>
      </div>}
      <EvidenceGroups detail={detail} key={item.id} item={item} originals={originals} refresh={refresh} editReason={editReason}
        pick={role => setPicker({id: item.id, role})}/>
      {!detail && !!linked.length && <details className="review-roles"><summary>材料角色与识别 · {linked.length} 份</summary>
        {linked.map(f => <div key={f.sha256} className="review-role-item">
          <div className="review-role-row"><strong>{f.original_name}</strong><fieldset disabled={protectedFiles.has(f.sha256)}><RoleSelect file={f} refresh={refresh} />
            <MaterialRecognitionControls file={f} locked={protectedFiles.has(f.sha256) || Boolean(recognizing?.has(f.sha256))} refresh={refresh} />
            {needsProductName(f) && requiresProductNamePng(f) && <ProductNameAction file={f} locked={protectedFiles.has(f.sha256)} jobs={titleJobs} />}</fieldset></div>
          <MaterialRecognitionBanner file={f} refresh={refresh} locked={protectedFiles.has(f.sha256)} recognizing={Boolean(recognizing?.has(f.sha256))} />
        </div>)}</details>}
      <div className="excel-preview"><h3><Icon name="list" size={16} />本事项清单预览</h3><table><thead><tr><th>项目</th><th>申报金额</th></tr></thead>
        <tbody><tr><td>{item.excel_project || item.title}{claim == null ? '（待核对）' : ''}</td><td className="amount">{previewAmount}</td></tr></tbody>
      </table></div>
    </div> : <WorkspaceEmpty className="review-empty" icon="panel" description="选择报销事项后核对原件" />}
    {item && !detail && <footer className="review-footer"><div className="review-actions">
      <button type="button" className="btn secondary" onClick={manage}><Icon name="external" size={14} />事项详情</button>
      <button type="button" className="btn secondary danger" onClick={() => onDelete(item)}><Icon name="trash" size={14} />删除事项</button>
    </div></footer>}
    {picker && item?.id === picker.id && <MaterialPicker itemId={item.id} initialRole={picker.role}
      refresh={refresh} close={() => setPicker(null)} />}</aside>
}
