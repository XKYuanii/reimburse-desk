import { MaterialPicker, type SlotRole } from './MaterialPicker'
import { RoleSelect } from './RoleSelect'
import { useState } from 'react'
import { ProgressBadge } from './ExpenseMenu'
import { canPreview, confirmedClaim, displayClaim, money, roleNames, type Expense, type SourceFile } from '../api'
import { needsProductName, ProductNameAction, type ProductNameJobs } from '../materials'
import { Icon, OriginalPreview, WorkspaceEmpty } from '../ui'
import { ReasonPreviewButton } from '../ItineraryEditor'

const general = ['payment','detail','invoice'] as const
const transport = ['invoice','itinerary','payment'] as const
function EvidenceSlot({ role, files, item, editReason, optional, refresh, protectedFiles, pick, locked }: { item: Expense; editReason: (item: Expense) => void; pick: () => void; locked: boolean; protectedFiles: Set<string>; refresh: () => Promise<void>; role: typeof general[number] | 'itinerary'; optional: boolean; files: SourceFile[] }) {
  const [chosen, setChosen] = useState('')
  const group = files.filter(f => f.role === role)
  const file = group.find(f => f.sha256 === chosen) || group[0]
  const link = item.attachments.find(a => a.sha256 === file?.sha256)
  return <div className="evidence-slot" data-role={role}><div className="evidence-title"><Icon name={role === 'payment' ? 'wallet' : 'receipt'} size={15} /><b>{role === 'invoice' ? '电子发票' : roleNames[role] + (optional?'（选填）':'')}</b></div>
    {group.length > 1 && <select aria-label={'切换' + roleNames[role]} value={file.sha256} onChange={e => setChosen(e.target.value)}>{group.map(f => <option key={f.sha256} value={f.sha256}>{f.original_name}</option>)}</select>}
    {file && canPreview(file) ? <OriginalPreview key={file.sha256} inline file={file} refresh={refresh} locked={protectedFiles.has(file.sha256)} label={file.original_name} /> :
      file ? <div className="evidence-missing"><small>此格式可随原件导出</small></div> :
      <button type="button" className="evidence-missing" disabled={locked} onClick={pick}><Icon name={role === 'payment' ? 'wallet' : 'file'} size={25} />
        <small>待关联{role === 'invoice' ? '电子发票' : roleNames[role]}</small></button>}

    {file && <small className="source-caption" title={file.original_name}>{file.original_name}</small>}
    {role === 'itinerary' && <div className="slot-reason">
      {item.reason && <small title={item.reason}>{item.reason}</small>}
      {link?.derived && <ReasonPreviewButton link={link} />}
      {!item.sealed && (!item.reason || (file && !link?.derived)) && <button type="button" className="text-button"
        onClick={() => editReason(item)}>{item.reason ? '重新生成事由文件' : '补充出行事由'}</button>}
    </div>}</div>
}
export function ReviewPane({ item, items, detail, files, edit, editReason, manage, refresh, onDelete, titleJobs }: { editReason: (item: Expense) => void; items: Expense[]; titleJobs: ProductNameJobs; onDelete: (item: Expense) => void; item?: Expense; detail: boolean; files: SourceFile[]; edit: () => void; manage: () => void; refresh: () => Promise<void> }) {
  const [picker, setPicker] = useState<{id: string; role: SlotRole} | null>(null)
  const protectedFiles = new Set(items.filter(i=>i.sealed).flatMap(i=>i.attachments.map(a=>a.sha256)))
  const claim = item && confirmedClaim(item)
  const previewAmount = claim == null ? '待核对' : money(claim)
  const linked = files.filter(f => item?.attachments.some(a => a.sha256 === f.sha256))
  return <aside className="review-pane card" aria-label="原件核对"><div className="review-bar"><div className="heading-icon"><Icon name="panel" size={17} /><h2>原件核对</h2></div><div className="review-tools"><small>{linked.length} 份材料</small>
      </div></div>
    {item ? <div className="review-body">{!detail && <div className="review-heading"><ProgressBadge item={item} /><h3>{item.title}</h3><div className="review-amount"><span>申报金额</span><strong className="amount">{money(displayClaim(item))}</strong></div></div>}
      <div className="evidence-grid">{(item.category === 'transport' ? transport : general).map(role =>
        <EvidenceSlot key={role} role={role} item={item} editReason={editReason} locked={item.sealed} pick={() => setPicker({id: item.id, role})} files={linked} refresh={refresh} protectedFiles={protectedFiles} optional={item.category === 'transport' && role === 'payment'} />)}</div>
      <div className="excel-preview"><h3><Icon name="list" size={16} />报销清单.xlsx <small>导出预览</small></h3><table><thead><tr><th>项目</th><th>申报金额</th></tr></thead>
        <tbody><tr><td>{item.excel_project || item.title}{claim == null ? '（待核对）' : ''}</td><td className="amount">{previewAmount}</td></tr></tbody>
        <tfoot><tr><th>申报合计</th><td className="amount">{previewAmount}</td></tr></tfoot></table></div>
      <div className="review-actions"><button className="btn secondary" onClick={manage}><Icon name="link" size={14} />事项与材料</button><button className="btn secondary" disabled={item.sealed} onClick={edit}><Icon name="check" size={14} />核对金额</button>{!detail &&
        <button className="btn secondary danger" onClick={()=>onDelete(item)}>删除</button>}</div>
      {!!linked.length && <details className="review-roles"><summary>材料角色与商品名</summary>{linked.map(f => <div key={f.sha256}><strong>{f.original_name}</strong><fieldset disabled={protectedFiles.has(f.sha256)}><RoleSelect file={f} refresh={refresh} />
        {needsProductName(f) && <ProductNameAction file={f} locked={protectedFiles.has(f.sha256)} jobs={titleJobs} />}</fieldset></div>)}</details>}</div> :
      <WorkspaceEmpty className="review-empty" icon="panel" description="选择报销事项后核对原件" />}{picker && item?.id === picker.id && <MaterialPicker itemId={item.id} initialRole={picker.role}
      refresh={refresh} close={() => setPicker(null)} />}</aside>
}
