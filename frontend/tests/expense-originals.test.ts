import type { Expense, Role, SourceFile } from '../src/api'

const view = new URLSearchParams(location.search).get('view')
const pause = () => new Promise<void>(resolve => setTimeout(resolve, 20))
function check(ok: unknown, message: string): asserts ok {
  if (!ok) throw new Error(message)
}
async function until(predicate: () => unknown, message: string) {
  for (let i=0; i<150; i++) { if (predicate()) return; await pause() }
  throw new Error(message)
}
function button(label: string, parent: ParentNode = document) {
  const target = Array.from(parent.querySelectorAll('button')).find(b =>
    b.getAttribute('aria-label') === label || b.textContent?.trim() === label)
  check(target, '缺少按钮 ' + label)
  return target
}
function file(n: number, role: Role, original_name: string): SourceFile {
  return {sha256:n.toString().padStart(64,'0'), role, original_name, format:original_name.split('.').pop(),
    rotation_version:n, rotation:role === 'invoice' ? 90 : 0, status:'parsed'} as SourceFile
}
const payment = file(1,'payment','会议资料印制支付回单.png')
const installment = file(2,'payment','会议资料装订补款.png')
const deferred = file(3,'payment','印制尾款回单.pdf')
const invoice = file(4,'invoice','会议资料印制电子发票.png')
const order = file(5,'detail','印刷服务订单明细.xml')
const trip = file(6,'itinerary','送件行程单.png')
const other = file(7,'other','签收记录.ofd')
const records = [payment, installment, deferred, invoice, order, trip, other]
const missing = file(8,'detail','归档订单明细.xml')
function expense(id: string, title: string, sources: SourceFile[], category: Expense['category']='general') {
  return {id, title, category, progress:'unsubmitted', expense_date:'2026-11-25', claim_amount_cents:12800,
    amount_source:'payment', confirmed_amount_cents:12800, status:{light:'green', materials_complete:true, missing:[], conflicts:[]},
    transactions:[{id:'t1',source_hashes:sources.includes(payment) ? [payment.sha256] : []},
      {id:'t2',source_hashes:sources.includes(installment) ? [installment.sha256] : []}], attachments:sources.map(f=>({sha256:f.sha256,
      transaction_id:f===payment?'t1':f===installment?'t2':null}))} as Expense
}
const current = expense('print','会议资料印制与装订', records)
const six = expense('six','材料采购与配送',[trip,payment,installment,order,other,deferred])
const archived = {...expense('archive','已归档的送件交通费',[invoice,missing], 'transport'),
  sealed:true, progress:'submitted', submitted_amount_cents:9000}
const files = [...records].reverse() // The library order deliberately differs from the attachment order.
const items = [archived, six, current]
const reads: string[] = []
const writes: string[] = []
let revision = 1

// Distinct aspect ratios let the comparison check the rendered bytes as well as the filename.
function receipt(f: SourceFile) {
  const invoicePage = f === invoice
  const canvas = document.createElement('canvas')
  canvas.width = invoicePage ? 620 : 360
  canvas.height = invoicePage ? 410 : 500
  const ctx = canvas.getContext('2d')!
  const accent = invoicePage ? '#945044' : '#23634c'
  ctx.fillStyle='#fffdf8'; ctx.fillRect(0,0,canvas.width,canvas.height)
  ctx.strokeStyle=accent; ctx.strokeRect(12,12,canvas.width-24,canvas.height-24)
  function line(text: string, y: number, size: number, color='#373934') {
    ctx.fillStyle=color; ctx.font=size+'px sans-serif'; ctx.fillText(text,28,y)
  }
  line(invoicePage?'电子发票':f===trip?'送件行程单':'支付成功',66,30,accent)
  line('会议资料印制与装订',111,20)
  ctx.fillStyle=accent;ctx.fillRect(28,133,canvas.width-56,2)
  line(f===installment?'¥ 38.00':'¥ 90.00',203,36,accent)
  line(invoicePage?'价税合计':'交易金额',240,16)
  line('2026 年 11 月 25 日',309,18)
  line('核对样本  ·  '+f.rotation_version,353,15)
  return Uint8Array.from(atob(canvas.toDataURL().split(',')[1]),ch=>ch.charCodeAt(0))
}
const http = window.fetch.bind(window)
window.fetch = async (input, init) => {
  const path = String(input).replace(/^.*\/api/,'')
  if (init?.method && init.method !== 'GET') writes.push(path)
  if (path==='/expenses') return Response.json(items)
  if (path==='/files') return Response.json(files)
  if (path==='/sync-state') return Response.json({revision,listen_lan:false,active_jobs:[]})
  if (path==='/theme') return Response.json({preset:'warm-craft',mode:'light',preset_backgrounds:{'warm-craft':{source:'none'}},recent_presets:[],saved_profiles:[]})
  if (path==='/bundle/suggestions/assist-state') return Response.json({available:false,suggestions:[]})
  const f = files.find(source=>path.startsWith('/files/'+source.sha256+'/'))
  if (!f) return Response.json([])
  reads.push(path)
  if (path.endsWith('/orientation')) return Response.json({rotation:f.rotation,rotation_version:f.rotation_version,supports_rotation:true})
  if (path.endsWith('/original')) return new Response(f.format==='xml'?'<order>印刷服务</order>':'OFD')
  if (f===deferred) return http('/payment.pdf', {signal:init?.signal})
  return new Response(receipt(f), {headers:{'Content-Type':'image/png'}})
}
const pane = () => document.querySelector<HTMLElement>('.review-pane')!
const cards = () => Array.from(pane().querySelectorAll<HTMLButtonElement>('.inline-original'))
const toggle = () => pane().querySelector<HTMLButtonElement>('.evidence-toggle')
const dialog = () => document.querySelector<HTMLDialogElement>('dialog[open]')!
const partner = () => dialog().querySelector<HTMLSelectElement>('[aria-label="选择对比材料"]')!
async function selectItem(id: string) {
  document.querySelector('.item-name a[href="#expense/'+id+'"]')!.closest('tr')!.querySelector<HTMLElement>('.claim')!.click()
  await until(()=>pane().querySelector('.review-heading h3')?.textContent===items.find(i=>i.id===id)!.title,'切换事项 '+id)
}
async function show(file: SourceFile) {
  const trigger = button(file.original_name,pane())
  trigger.scrollIntoView({block:'center'})
  trigger.click()
  await until(()=>dialog(),'打开原件')
  return trigger
}
async function pair(primary: SourceFile, expected: SourceFile) {
  await show(primary)
  button('并排对比', dialog()).click()
  await until(()=>partner()?.value===expected.sha256,'默认配对 '+primary.role)
}
async function close() {
  button('关闭',dialog()).click()
  await until(()=>!dialog(),'关闭灯箱')
}
function sync() { revision++; window.dispatchEvent(new Event('workspace-sync')) }
const isRead = (f: SourceFile) => reads.some(p=>p.includes(f.sha256+'/preview?rotation_version='+f.rotation_version))

async function panel() {
  check(cards().map(c=>c.ariaLabel).join('|')===[payment,installment,order,invoice,trip,other].map(f=>f.original_name).join('|'),
    '七份材料按附件顺序保留六份，覆盖五种实际角色')
  check(toggle()?.ariaExpanded==='false' && !isRead(deferred),'折叠的 PDF 没有预览请求')
  check(cards()[0].parentElement?.textContent?.includes('第 1 笔') && cards()[1].parentElement?.textContent?.includes('第 2 笔') &&
    cards()[3].parentElement?.textContent?.includes('本事项共用'), '归属来自对应附件')
  const a=cards()[0].getBoundingClientRect(), b=cards()[1].getBoundingClientRect()
  check(innerWidth===1024 && pane().offsetWidth>=283 && pane().offsetWidth<=292 && a.top===b.top && Math.abs(b.left-a.right-8)<1 &&
    a.height>=104 && a.height<=124, '1024 工作台双栏和缩略卡几何 '+[innerWidth,pane().offsetWidth,a.width,a.height,b.left-a.right])
  pane().style.maxWidth='250px'
  check(cards()[0].getBoundingClientRect().bottom < cards()[1].getBoundingClientRect().top,'窄面板改为单列')
  pane().style.removeProperty('max-width')
  toggle()!.click()
  await until(()=>cards().length===7,'展开挂载')
  button(deferred.original_name,pane()).scrollIntoView({block:'center'})
  await until(()=>isRead(deferred) && button(deferred.original_name,pane()).querySelector('iframe'),'展开后读取 PDF')
  installment.role='other'; sync()
  await until(()=>button(installment.original_name,pane()).closest('[data-role]')?.getAttribute('data-role')==='other','同事项刷新更新角色')
  check(toggle()?.ariaExpanded==='true' && cards().length===7,'后台刷新保留展开')
  installment.role='payment'; sync()
  await selectItem('six')
  check(cards().length===6 && !toggle() && !cards().some(c=>c.ariaLabel===invoice.original_name),'六份边界且无上个事项的发票')
  await pair(payment,order); await close()
  await selectItem('archive')
  check(cards().length===1 && pane().textContent?.includes('申报前需核对实付') && pane().textContent?.includes('材料信息暂不可用'),
    '交通支付缺件和暂缺引用')
  check(!reads.some(p=>p.includes(missing.sha256)), '缺失引用不请求预览')
  files.push(missing); button('刷新',pane()).click()
  await until(()=>cards().length===2 && !pane().textContent?.includes('材料信息暂不可用'),'刷新恢复引用')
  await selectItem('print')
  check(cards().length===6 && toggle()?.ariaExpanded==='false','回到事项恢复默认折叠')
  check(!reads.some(p=>[order,other].some(f=>p.includes(f.sha256+'/preview'))),'格式卡不请求缩略图')
  document.querySelector('.workbench')!.scrollIntoView({block:'start'})
  await until(()=>cards().filter(card=>card.querySelector('img')?.naturalWidth).length===4,'折叠面板可见原件已就绪')
}

async function comparison() {
  await pair(trip,invoice); await close()
  for (const f of [order,other]) {
    await show(f)
    await until(()=>dialog().querySelector('a[download]')?.getAttribute('download')===f.original_name,'格式卡原件下载')
    if (f===order) check(dialog().querySelector('pre')?.textContent?.includes('印刷服务'),'XML 原文')
    await close()
  }
  const thumb = button(payment.original_name,pane())
  thumb.scrollIntoView({block:'center'})
  const offsets = ['.workspace','.review-body'].map(s=>[document.querySelector(s)!,document.querySelector(s)!.scrollTop] as const)
  await show(payment)
  const modal = dialog()
  await until(()=>!button('向右旋转',modal).matches(':disabled'),'单件旋转可用')
  button('向右旋转',modal).click(); await pause()
  check(modal.querySelector('img')?.style.transform==='rotate(90deg)','单件临时方向')
  button('并排对比',modal).click()
  await until(()=>partner()?.value===invoice.sha256 && modal.querySelectorAll('img').length===2 &&
    Array.from(modal.querySelectorAll('img')).every(img=>img.naturalWidth>0),'支付配发票')
  const sides = Array.from(modal.querySelectorAll<HTMLElement>('.original-comparison section'))
  const images = sides.map(side=>side.querySelector('img')!)
  check(dialog()===modal && document.querySelectorAll('dialog[open]').length===1 && !modal.querySelector('.role-controls,.preview-controls'),
    '同一灯箱只读')
  check(images[0].naturalWidth===360 && images[1].naturalWidth===620 && images.every(img=>img.style.transform==='rotate(0deg)') &&
    isRead(payment) && isRead(invoice), '左右文件与保存方向对应')
  check(!sides[0].querySelector('small') && sides[1].textContent?.includes('关联事项受保护'),'次件被其他已封板事项引用')
  check(partner().options.length===6 && !Array.from(partner().options).some(o=>o.value===payment.sha256 || o.value===missing.sha256),'仅能选择本事项其他材料')
  const left = images[0].src
  partner().value=order.sha256;partner().dispatchEvent(new Event('change',{bubbles:true}))
  await until(()=>sides[1].querySelector('pre')?.textContent?.includes('印刷服务'),'替换次件为 XML')
  check(sides[0].querySelector('img')?.src===left && !sides[1].textContent?.includes('受保护'),'替换次件隔离内容与保护')
  modal.style.width='850px'
  check(sides[0].getBoundingClientRect().bottom <= sides[1].getBoundingClientRect().top,'按弹窗宽度上下排列')
  modal.style.removeProperty('width')
  check(sides[0].getBoundingClientRect().right <= sides[1].getBoundingClientRect().left,'宽弹窗左右排列')
  button('返回单件',modal).click(); await pause()
  check(dialog()===modal && modal.querySelector('img')?.style.transform==='rotate(90deg)','返回原件的临时方向')
  await close()
  check(document.activeElement===thumb && offsets.every(([node,top])=>node.scrollTop===top),'回原缩略卡和滚动位置')
  await pair(invoice,payment)
  await until(()=>dialog().querySelectorAll('img').length===2 && Array.from(dialog().querySelectorAll('img')).every(img=>img.naturalWidth>0),'发票配支付')
  const sections = dialog().querySelectorAll('section')
  check(sections[0].textContent?.includes('受保护') && !sections[1].textContent?.includes('受保护') &&
    sections[0].querySelector('img')!.naturalWidth===620 && sections[1].querySelector('img')!.naturalWidth===360 &&
    !writes.length, '交换主次后封板状态和方向随材料，查看未写入')
}

async function run() {
  await import('../src/main')
  await until(()=>pane()?.querySelector('.review-heading h3')?.textContent===current.title,'加载工作台七份材料')
  if (view==='panel') await panel()
  else await comparison()
}
run().then(()=>view+'-passed',error=>view+'-failed '+error.message).then(result=>{
  document.documentElement.dataset.fixtureResult=result
  navigator.sendBeacon('/test-result',result)
})
