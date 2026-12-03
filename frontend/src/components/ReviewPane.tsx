import { useState } from 'react'
import { ProgressControl } from './ProgressControl'
import { canPreview, confirmedClaim, displayClaim, money, roleNames, type Expense, type SourceFile } from '../api'
import { needsProductName, ProductNameAction, type ProductNameJobs, RoleSelect } from '../materials'
import { Icon, OriginalPreview, Status, WorkspaceEmpty } from '../ui'

const general = ['payment','detail','invoice'] as const
const transport = ['invoice','itinerary','payment'] as const
function EvidenceSlot({ role, files, optional, refresh, protectedFiles }: { protectedFiles: Set<string>; refresh: () => Promise<void>; role: typeof general[number] | 'itinerary'; optional: boolean; files: SourceFile[] }) {
  const [chosen, setChosen] = useState('')
  const group = files.filter(f => f.role === role)
  const file = group.find(f => f.sha256 === chosen) || group[0]
  return <div className="evidence-slot" data-role={role}><div className="evidence-title"><Icon name={role === 'payment' ? 'wallet' : 'receipt'} size={15} /><b>{role === 'invoice' ? '电子发票' : roleNames[role] + (optional?'（选填）':'')}</b></div>
    {group.length > 1 && <select aria-label={'切换' + roleNames[role]} value={file.sha256} onChange={e => setChosen(e.target.value)}>{group.map(f => <option key={f.sha256} value={f.sha256}>{f.original_name}</option>)}</select>}
    {file && canPreview(file) ? <OriginalPreview key={file.sha256} inline file={file} refresh={refresh} locked={protectedFiles.has(file.sha256)} label={file.original_name} /> :
      <div className="evidence-missing"><Icon name={role === 'payment' ? 'wallet' : 'file'} size={25} /><small>{file ? '此格式可随原件导出' : optional ? '未关联' : '待关联' + roleNames[role]}</small></div>}
    {file && <small className="source-caption" title={file.original_name}>{file.original_name}</small>}</div>
}
export function ReviewPane({ item, items, detail, files, edit, manage, refresh, onDelete, titleJobs }: { items: Expense[]; titleJobs: ProductNameJobs; onDelete: (item: Expense) => void; item?: Expense; detail: boolean; files: SourceFile[]; edit: () => void; manage: () => void; refresh: () => Promise<void> }) {
  const protectedFiles = new Set(items.filter(i=>i.sealed).flatMap(i=>i.attachments.map(a=>a.sha256)))
  const linked = files.filter(f => item?.attachments.some(a => a.sha256 === f.sha256))
  return <aside className="review-pane card" aria-label="原件核对"><div className="review-bar"><div className="heading-icon"><Icon name="panel" size={17} /><h2>原件核对</h2></div><div className="review-tools"><small>{linked.length} 份材料</small>
      {item && !detail && <ProgressControl items={[item]} refresh={refresh}/>}</div></div>
    {item ? <div className="review-body">{!detail && <div className="review-heading"><Status item={item} /><h3>{item.title}</h3><div className="review-amount"><span>申报金额</span><strong className="amount">{money(displayClaim(item))}</strong></div></div>}
      <div className="evidence-grid">{(item.category === 'transport' ? transport : general).map(role =>
        <EvidenceSlot key={role} role={role} files={linked} refresh={refresh} protectedFiles={protectedFiles} optional={item.category === 'transport' && role === 'payment'} />)}</div>
      <div className="excel-preview"><h3><Icon name="list" size={16} />报销清单.xlsx <small>导出预览</small></h3><table><thead><tr><th>项目</th><th>申报金额</th></tr></thead>
        <tbody><tr><td>{item.excel_project || item.title}{confirmedClaim(item) === null ? '（待核对）' : ''}</td><td className="amount">{money(confirmedClaim(item))}</td></tr></tbody>
        <tfoot><tr><th>申报合计</th><td className="amount">{money(confirmedClaim(item) ?? 0)}</td></tr></tfoot></table></div>
      <div className="review-actions"><button className="btn secondary" onClick={manage}><Icon name="link" size={14} />事项与材料</button><button className="btn secondary" disabled={item.sealed} onClick={edit}><Icon name="check" size={14} />核对金额</button>{!detail &&
        <button className="btn secondary danger" disabled={item.sealed} onClick={()=>onDelete(item)}>删除</button>}</div>
      {!!linked.length && <details className="review-roles"><summary>材料角色与商品名</summary>{linked.map(f => <div key={f.sha256}><strong>{f.original_name}</strong><fieldset disabled={protectedFiles.has(f.sha256)}><RoleSelect file={f} refresh={refresh} />
        {needsProductName(f) && <ProductNameAction file={f} locked={protectedFiles.has(f.sha256)} jobs={titleJobs} />}</fieldset></div>)}</details>}</div> :
      <WorkspaceEmpty className="review-empty" icon="panel" description="选择报销事项后核对原件" />}</aside>
}
