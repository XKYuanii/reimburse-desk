import type { BundleSuggestion, Expense, Role, SourceFile, Transaction } from '../src/api'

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
const layoutPages = {
  board: {cards:'.board-list,.review-pane', rows:'.board-rows tbody tr', inner:'.board-rows,.review-body'},
  materials: {cards:'.library', rows:'.library-row', inner:'.panel-scroll'},
  inbox: {cards:'.inbox-panel', rows:'.inbox-row', inner:'.panel-scroll'}
}
type LayoutPage = keyof typeof layoutPages
const compactPage = view==='board-tall-review' ? 'board' :
  (Object.keys(layoutPages) as LayoutPage[]).find(route => view === route+'-empty')
const designView = ['board-header-d','bundle-compare','export-saved-toast'].includes(view ?? '')
const members = [invoice,payment,installment].map((file,index)=>({
  id:'line-'+index, expense_id:[archived.id,current.id,six.id][index], title:file.original_name, date:'2026-11-25',
  roles:[file.role], source_hashes:[file.sha256], paid_cents:[null,9000,3800][index],
  original_paid_cents:[null,9000,3800][index], invoice_cents:index===0 ? 12800 : null
} as Transaction))
const suggestion = {id:'print-bundle',kind:'multi_order',members,paid_cents:12800,invoice_cents:12800,delta_cents:0,
  payment_count:2,evidence:['支付合计与发票票面一致'],missing:[]} as BundleSuggestion
const suggestions = designView ? [suggestion] : []
if (designView) {
  current.attachments=current.attachments.filter(a=>a.sha256===payment.sha256)
  six.attachments=six.attachments.filter(a=>a.sha256===installment.sha256)
  current.confirmed_amount_cents=current.claim_amount_cents=9000
  six.confirmed_amount_cents=six.claim_amount_cents=3800
}
const native = window as unknown as {isTauri:boolean; __TAURI_INTERNALS__:{invoke:(cmd:string,args:{path?:string})=>Promise<unknown>}}
const savedFile = '会议资料报销.zip'
let revealed = ''

const scrollView=view==='board-page-scroll' || view==='page-scroll-wide'
if (scrollView) {
  for (let n=0;n<26;n++) {
    const f=file(20+n,'payment','采购支付记录 '+(n+1)+'.png')
    files.push(f)
    items.unshift(expense('purchase-'+n,'资料采购 '+(n+1),[f]))
  }
}
const firstReceipt={...file(51,'payment','支付回单.png'),payment_no:'PAY-1125',paid_amount_cents:12800}
const duplicateReceipt={...file(52,'payment','支付回单副本.png'),payment_no:'ＰＡＹ-1125',paid_amount_cents:12800}
const amountOnly={...file(53,'payment','待核对回单.png'),amount_cents:12800}
if (view==='compare-multi') {
  files.push(firstReceipt,duplicateReceipt,amountOnly)
  invoice.format='pdf'
  invoice.original_name='会议资料印制电子发票.pdf'
  for (const f of files) { f.merchant='青禾图文制作中心'; f.event_date='2026-11-25' }
  Object.assign(invoice,{invoice:{invoice_no:'00000000261125000018',amount_cents:12800,issue_date:'2026-11-25'}})
  Object.assign(payment,{paid_amount_cents:9000,order_no:'202611250018000002472310',payment_no:'QHP-01'})
  Object.assign(installment,{paid_amount_cents:3800,order_no:'202611250018000002472311',payment_no:'QHP-02'})
  Object.assign(deferred,{paid_amount_cents:1200,order_no:'QH1125-019',payment_no:'QHP-03'})
}
const reads: string[] = []
const writes: string[] = []
let revision = 1

// Distinct aspect ratios let the comparison check the rendered bytes as well as the filename.
function receipt(f: SourceFile) {
  const invoicePage = f === invoice
  const canvas = document.createElement('canvas')
  if ((view==='compare-multi' || view==='compare-fit-stability') && f.role==='payment') {
    canvas.width=1170; canvas.height=2532
    const ctx=canvas.getContext('2d')!
    ctx.scale(3,3)
    ctx.fillStyle='#fff'; ctx.fillRect(0,0,390,844)
    function label(value:string,x:number,y:number,size:number,color='#232722',weight=400) {
      ctx.font=weight+' '+size+'px sans-serif'; ctx.fillStyle=color; ctx.fillText(value,x,y)
    }
    label('09:41',24,28,15,'#232722',600)
    label('交易详情',154,76,19,'#232722',600)
    label('支付成功',155,180,19,'#286249',600)
    label(f===installment?'−38.00':'−90.00',109,245,46,'#202520',600)
    ctx.fillStyle='#e4e8e5'; ctx.fillRect(22,300,346,1)
    const fields=[
      ['收款方','青禾图文制作中心'],['商品说明','会议资料印制与装订'],
      ['支付时间','2026-11-25 09:38:16'],['支付方式','银行卡'],
      ['商户单号',f.order_no ?? '202611250018000002472310'],
    ]
    fields.forEach(([name,value],i)=>{
      label(name,22,355+i*64,15,'#667069')
      label(value,114,355+i*64,name==='商户单号'?15:17)
    })
    ctx.fillStyle='#e4e8e5'; ctx.fillRect(22,656,346,1)
    label('交易状态',22,706,15,'#667069'); label('已完成',114,706,17)
    return Uint8Array.from(atob(canvas.toDataURL().split(',')[1]),ch=>ch.charCodeAt(0))
  }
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
  line(f===installment?'¥ 38.00':(designView || view==='compare-multi') && invoicePage?'¥ 128.00':'¥ 90.00',203,36,accent)
  line(invoicePage?'价税合计':'交易金额',240,16)
  line('2026 年 11 月 25 日',309,18)
  line('核对样本  ·  '+f.rotation_version,353,15)
  return Uint8Array.from(atob(canvas.toDataURL().split(',')[1]),ch=>ch.charCodeAt(0))
}
const http = window.fetch.bind(window)
let holdPdf=false
let pendingPdf:AbortSignal|null=null
let rasterFixture=false
window.fetch = async (input, init) => {
  const path = String(input).replace(/^.*\/api/,'')
  if (path==='/comparison/payment') return view==='compare-multi' ? http(input,init) : Response.json({paid_cents:null})
  if (init?.method && init.method !== 'GET') writes.push(path)
  if (path.startsWith('/settings?section=network')) return Response.json({desktop:{listen_lan:false}})
  if (path==='/devices') return Response.json({devices:[],lan_ips:[]})
  if (path.startsWith('/captures?origin=device')) return Response.json(files.map(f=>({capture_id:f.sha256,sha256:f.sha256,
    original_name:f.original_name,received_at:'2026-11-25T09:00:00Z',job_status:'done'})))
  if (path==='/expenses') return Response.json(items, {headers:{'X-Workspace-Revision':String(revision)}})
  if (path==='/files') return Response.json(files, {headers:{'X-Workspace-Revision':String(revision)}})
  if (path==='/sync-state') return Response.json({revision,listen_lan:false,active_jobs:[]})
  if (path==='/theme') return Response.json({preset:'warm-craft',mode:'light',preset_backgrounds:{'warm-craft':{source:'none'}},recent_presets:[],saved_profiles:[]})
  if (path==='/bundle/suggestions') return Response.json(suggestions, {headers:{'X-Workspace-Revision':String(revision)}})
  if (path==='/bundle/suggestions/assist-state') return Response.json({available:designView && items.length>0,suggestions:[]})
  if (path==='/export' && view==='export-saved-toast') {
    native.isTauri=true
    native.__TAURI_INTERNALS__={invoke:async(cmd,args)=>{
      native.isTauri=false
      if (cmd==='save_export_file') return savedFile
      check(cmd==='reveal_path_in_explorer','只允许显示已保存文件')
      revealed=args.path ?? ''
    }}
    return new Response('zip')
  }
  const f = files.find(source=>path.startsWith('/files/'+source.sha256+'/'))
  if (!f) return Response.json([])
  reads.push(path)
  if (path.endsWith('/orientation')) return Response.json({rotation:f.rotation,rotation_version:f.rotation_version,supports_rotation:true})
  if (path.endsWith('/original')) return new Response(f.format==='xml'?'<order>印刷服务</order>':'OFD')
  if (f===deferred && holdPdf && path.endsWith('/pdf-pages/1') && init?.signal) {
    const signal=pendingPdf=init.signal
    return new Promise<Response>((_,reject)=>signal.addEventListener('abort',()=>reject(signal.reason),{once:true}))
  }
  if (path.endsWith('/pdf-pages')) {
    if (view!=='compare-multi' || (f!==invoice && f!==deferred)) return Response.json({available:false})
    const info=await (await http(f===invoice?'/invoice.json':'/payment.json',init)).json()
    rasterFixture=!!info.synthetic
    return Response.json(info)
  }
  if (path.includes('/pdf-pages/')) {
    if (rasterFixture) return new Response(receipt(f),{headers:{'Content-Type':'image/png'}})
    return http('/'+(f===invoice?'invoice':'payment')+'-'+path.split('/').at(-1)+'.png',init)
  }
  if (f.format==='pdf') return http(f===invoice?'/invoice.pdf':'/payment.pdf', {signal:init?.signal})
  return new Response(receipt(f), {headers:{'Content-Type':'image/png'}})
}
const pane = () => document.querySelector<HTMLElement>('.review-pane')!
const cards = () => Array.from(pane().querySelectorAll<HTMLButtonElement>('.inline-original'))
const toggle = () => pane().querySelector<HTMLButtonElement>('.evidence-toggle')
const dialog = () => document.querySelector<HTMLDialogElement>('dialog[open]')!
const cells=()=>[...dialog().querySelectorAll<HTMLElement>('.compare-cell')]
const choice=(f:SourceFile)=>dialog().querySelector<HTMLInputElement>('input[value="'+f.sha256+'"]')!
async function toggleFile(f:SourceFile) { choice(f).click(); await pause() }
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
async function pair(primary: SourceFile, left: SourceFile, right: SourceFile) {
  await show(primary)
  button('并排对比', dialog()).click()
  await until(()=>cells().length===2 && cells()[0].dataset.digest===left.sha256 &&
    cells()[1].dataset.digest===right.sha256,'默认配对 '+primary.role)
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
  pane().style.maxWidth='240px'
  const [details,remove]=Array.from(pane().querySelectorAll('.review-actions button'),el=>el.getBoundingClientRect())
  check(details.left===remove.left && details.width===remove.width && remove.top-details.bottom===8,'极窄面板底部按钮改为单列')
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
  await pair(payment,payment,order); await close()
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
  await pair(trip,invoice,trip); await close()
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
  await until(()=>cells()[0]?.dataset.digest===invoice.sha256 && cells()[1]?.dataset.digest===payment.sha256 && modal.querySelectorAll('img').length===2 &&
    Array.from(modal.querySelectorAll('img')).every(img=>img.naturalWidth>0),'支付配发票')
  const sides = Array.from(modal.querySelectorAll<HTMLElement>('.original-comparison section'))
  const images = sides.map(side=>side.querySelector('img')!)
  check(dialog()===modal && document.querySelectorAll('dialog[open]').length===1 && !modal.querySelector('.role-controls,.preview-controls'),
    '同一灯箱只读')
  check(images[0].naturalWidth===620 && images[1].naturalWidth===360 && images.every(img=>getComputedStyle(img).transform==='none') &&
    isRead(payment) && isRead(invoice), '左右文件与保存方向对应')
  check(sides[0].textContent?.includes('关联事项受保护') && !sides[1].querySelector('small'),'发票被其他已封板事项引用')
  check(dialog().querySelectorAll('.compare-choices input[value]').length===7 && choice(payment).checked && !choice(missing),'仅能选择本事项其他材料')
  const paymentUrl = images[1].src
  await toggleFile(invoice); await toggleFile(order)
  await until(()=>cells()[1]?.querySelector('pre')?.textContent?.includes('印刷服务'),'替换次件为 XML')
  check(cells()[0].dataset.digest===payment.sha256 && cells()[0].querySelector('img')?.src===paymentUrl &&
    !cells()[1].textContent?.includes('受保护'),'替换次件隔离内容与保护')
  modal.style.width='850px'
  check(cells()[0].getBoundingClientRect().bottom <= cells()[1].getBoundingClientRect().top,'按弹窗宽度上下排列')
  modal.style.removeProperty('width')
  check(cells()[0].getBoundingClientRect().right <= cells()[1].getBoundingClientRect().left,'宽弹窗左右排列')
  button('返回单件',modal).click()
  await until(()=>modal.querySelector<HTMLImageElement>('.original-lightbox img')?.naturalWidth,'按需恢复单件预览')
  check(dialog()===modal && modal.querySelector('img')?.style.transform==='rotate(90deg)','返回原件的临时方向')
  await close()
  check(document.activeElement===thumb && offsets.every(([node,top])=>node.scrollTop===top),'回原缩略卡和滚动位置')
  await pair(invoice,invoice,payment)
  await until(()=>dialog().querySelectorAll('img').length===2 && Array.from(dialog().querySelectorAll('img')).every(img=>img.naturalWidth>0),'发票配支付')
  const sections = dialog().querySelectorAll('section')
  check(sections[0].textContent?.includes('受保护') && !sections[1].textContent?.includes('受保护') &&
    sections[0].querySelector('img')!.naturalWidth===620 && sections[1].querySelector('img')!.naturalWidth===360 &&
    !writes.length, '交换主次后封板状态和方向随材料，查看未写入')
}

async function boardHeader() {
  const rows = items.splice(0)
  const removed = suggestions.splice(0)
  sync()
  await until(()=>document.querySelector('.board-list .empty-state'),'加载空工作台')
  check(button('导出报销包').disabled && !document.querySelector('.suggestions-toggle,.metric-bottom button'),'空工作台操作')
  window.dispatchEvent(new KeyboardEvent('keydown',{key:'e',ctrlKey:true,bubbles:true})); await pause()
  check(!dialog(),'空列表快捷键未弹出范围框')
  items.push(six,current); suggestions.push(...removed); sync()
  await until(()=>document.querySelectorAll('.expense-table tbody tr').length===2,'载入未提交事项')
  check(document.querySelector('.metric.pending .metric-value')?.textContent==='0笔' &&
    !!button('到账核对',document.querySelector('.metric.pending')!), '没有已提交项也可核对')
  button('全选可申报项').click()
  await until(()=>document.querySelector('.board-heading .primary')?.textContent==='导出所选（2）','原位导出所选')
  const actions = document.querySelector('.board-list .section-head')!
  check(button('新建事项',actions) && button('合并事项',actions),'多选操作并列')
  document.querySelector<HTMLInputElement>('.expense-table th input')!.click()
  items.splice(0,items.length,...rows); sync()
  await until(()=>document.querySelectorAll('.expense-table tbody tr').length===3 && pane()?.querySelector('img')?.naturalWidth,'恢复工作台')
  document.querySelector('.workspace')!.scrollTo(0,0)
}
async function bundleCompare() {
  button('归集建议 · 1').click()
  await until(()=>document.querySelector('.bundle-card'),'打开建议')
  check(!writes.length && document.querySelector('.bundle-analyze button'), '查看建议未发起大模型分析')
  const open = async () => {
    button('对比原件').click()
    await until(()=>dialog()?.querySelectorAll('img').length===3 && [...dialog().querySelectorAll('img')].every(i=>i.naturalWidth), '并排读取两份原件')
  }
  await open()
  const sections = dialog().querySelectorAll('section')
  check(sections[0].querySelector('img')?.alt===invoice.original_name && sections[0].textContent?.includes('受保护') &&
    sections[1].querySelector('img')?.alt===payment.original_name && !sections[1].textContent?.includes('受保护') &&
    dialog().querySelectorAll('.compare-choices input[value]').length===3 && !dialog().querySelector('.preview-controls,.role-controls'), '按建议跨事项配对并分别检查封板')
  await toggleFile(payment)
  await until(()=>cells()[1].querySelector('img')?.alt===installment.original_name,'切换第二笔支付')
  await toggleFile(invoice); await toggleFile(invoice)
  await until(()=>cells()[0]?.dataset.digest===invoice.sha256 && cells()[0].textContent?.includes('受保护') &&
    cells()[1]?.dataset.digest===installment.sha256 && !cells()[1].textContent?.includes('受保护'), '重新勾选后发票居左，保护随原件显示')
  suggestions.pop(); sync()
  await until(()=>!dialog() && !document.querySelector('.bundle-card'),'建议被处理后关闭灯箱')
  suggestions.push(suggestion); sync()
  await until(()=>document.querySelector('.bundle-card'),'重新载入建议')
  await open()
}

async function savedToast() {
  document.querySelector<HTMLInputElement>('input[aria-label="选择'+current.title+'"]')!.click()
  await until(()=>document.querySelector('.board-heading .primary')?.textContent==='导出所选（1）','选择导出事项')
  button('导出所选（1）').click()
  await until(()=>dialog()?.querySelector('h2')?.textContent==='标记为已提交？','等待保存确认')
  check(!dialog().textContent?.includes('打开所在目录') && !document.querySelector('.export-receipt'),'确认仅处理进度')
  button('暂不标记',dialog()).click()
  await until(()=>document.querySelector('.export-receipt .reveal'),'关闭后显示保存通知')
  const toast=document.querySelector('.export-receipt')!
  check(toast.textContent?.includes('报销包已保存') && toast.getBoundingClientRect().top > innerHeight/2 && !writes.includes('/expenses/progress'),'底部保存回执保留进度')
  native.isTauri=true
  button('打开所在目录',toast).click()
  await until(()=>revealed===savedFile,'打开本批次的实际保存目录')
  document.querySelector('.workspace')!.scrollTo(0,0)
}

function near(actual: number, expected: number, label: string, tolerance = 0.5) {
  check(Math.abs(actual-expected)<=tolerance, label+' '+actual+' vs '+expected+'px')
}

function checkAlignedPage(route: LayoutPage, empty: boolean) {
  const workspace = document.querySelector<HTMLElement>('.workspace')!
  const engine = document.querySelector('.engine-card')!.getBoundingClientRect()
  const panels = [...workspace.querySelectorAll<HTMLElement>(layoutPages[route].cards)]
  check(panels.length === (route==='board' && innerWidth>=1024 ? 2 : 1), route+'面板数量')
  near(workspace.scrollHeight,workspace.clientHeight,route+'短内容整页高度')
  near(workspace.getBoundingClientRect().bottom-engine.bottom,
    parseFloat(getComputedStyle(workspace.querySelector('main')!).paddingBottom),route+'底部内距')
  for (const panel of panels) {
    const box = panel.getBoundingClientRect()
    const bottom = box.bottom-parseFloat(getComputedStyle(panel).borderBottomWidth)
    near(box.bottom,engine.bottom,panel.className+'与侧栏底边')
    if (empty) {
      const message = panel.querySelector('.workspace-empty')!
      const body = message.closest('.panel-scroll') ?? message
      const top = body.previousElementSibling!.getBoundingClientRect().bottom
      const first = message.firstElementChild!.getBoundingClientRect()
      const last = message.lastElementChild!.getBoundingClientRect()
      near((first.top+last.bottom)/2,(top+bottom)/2,panel.className+'空态图文中心')
    } else if (panel.matches('.board-list')) {
      near(panel.querySelector('.table-foot')!.getBoundingClientRect().bottom,bottom,'短列表页脚')
    }
    console.info('layout',route,empty?'empty':'short',panel.className,'bottom',box.bottom,'engine',engine.bottom)
  }
}

async function compactLayout(route: LayoutPage) {
  const rows = layoutPages[route].rows
  await until(()=>document.querySelector(rows),route+'短列表')
  if (view==='board-tall-review') {
    await until(()=>cards().length===6,'一条事项的多份原件')
    check(document.querySelectorAll(rows).length===1,'只有一条报销事项')
    checkPageScroll(route)
  } else checkAlignedPage(route,false)
  files.length = items.length = 0
  sync()
  await until(()=>document.querySelector('.workspace-page .workspace-empty') && !document.querySelector(rows),route+'空态')
  checkAlignedPage(route,true)
}

function checkPageScroll(route: LayoutPage) {
  const {cards,inner} = layoutPages[route]
  const workspace = document.querySelector<HTMLElement>('.workspace')!
  const boxes = [...workspace.querySelectorAll<HTMLElement>(inner+','+cards+',.expense-table')]
  check(boxes.length===(route==='board'?5:2) && boxes.every(e=>e.scrollHeight<=e.clientHeight+1),
    route+'内部高度 '+boxes.map(e=>[e.className,e.scrollHeight,e.clientHeight]))
  for (const node of workspace.querySelectorAll(inner)) {
    check(!['auto','scroll'].includes(getComputedStyle(node).overflowY),route+'列表内部纵向滚动')
  }
  check(workspace.scrollHeight>workspace.clientHeight,route+'整页可滚动')
  workspace.scrollTop=workspace.scrollHeight
  const inset=parseFloat(getComputedStyle(document.querySelector('.sidebar')!).paddingBottom)
  const end=workspace.getBoundingClientRect().bottom
  for (const panel of workspace.querySelectorAll(cards)) {
    near(end-panel.getBoundingClientRect().bottom,inset,route+'滚到底部留白',1)
  }
  check(workspace.scrollTop>0 && !document.scrollingElement!.scrollTop,route+'仅工作区整页滚动')
  console.info('layout',route,'scrollHeight',workspace.scrollHeight,'clientHeight',workspace.clientHeight,
    'scrollTop',workspace.scrollTop,'bottom gap',end-workspace.querySelector(cards)!.getBoundingClientRect().bottom)
}

async function pageScroll() {
  const workspace=document.querySelector<HTMLElement>('.workspace')!
  const search=document.querySelector('.list-tools .search')!.getBoundingClientRect()
  const progress=document.querySelector('.list-tools select')!.getBoundingClientRect()
  check(search.top<progress.bottom && search.bottom>progress.top && search.width>=48,'搜索与进度同一行且可用')
  for (const route of Object.keys(layoutPages) as LayoutPage[]) {
    location.hash=route
    await until(()=>document.querySelectorAll(layoutPages[route].rows).length>20,route+'长列表')
    checkPageScroll(route)
  }
  location.hash='board'
  await until(()=>!!pane()?.querySelector('.review-heading'),'返回工作台')
  const content=document.querySelector('.workbench')!.getBoundingClientRect()
  workspace.scrollTop+=content.top-workspace.getBoundingClientRect().top+40
  check(workspace.scrollTop>100 && workspace.scrollTop<workspace.scrollHeight-workspace.clientHeight,'工作台实际滚到中部')
}

async function primaryPdfLifecycle() {
  toggle()!.click()
  await until(()=>cards().length===7,'展开主 PDF')
  const trigger=button(deferred.original_name,pane())
  trigger.scrollIntoView({block:'center'})
  const pdfUrl=(root:ParentNode)=>root.querySelector('iframe')?.src.split('#')[0]
  await until(()=>pdfUrl(trigger),'PDF 缩略图')
  const thumbnail=pdfUrl(trigger)!
  const revoked=new Set<string>()
  const revoke=URL.revokeObjectURL
  URL.revokeObjectURL=url=>{revoked.add(url);revoke(url)}
  try {
    await show(deferred)
    await until(()=>pdfUrl(dialog()) && pdfUrl(dialog())!==thumbnail,'单件 PDF 预览')
    const single=pdfUrl(dialog())!
    button('并排对比',dialog()).click()
    const primary=()=>cells().find(cell=>cell.dataset.digest===deferred.sha256)
    const pageUrl=()=>primary()?.querySelector<HTMLImageElement>('.compare-pdf-page img')?.src
    await until(()=>pageUrl(),'对比格 PDF 页面')
    const compared=pageUrl()!
    await toggleFile(deferred)
    await until(()=>revoked.has(single) && revoked.has(compared),'隐藏主 PDF 后回收单件与对比预览 URL')
    check(!revoked.has(thumbnail) && pdfUrl(trigger)===thumbnail,'保留仍在使用的缩略图')
    holdPdf=true
    await toggleFile(deferred)
    await until(()=>pendingPdf,'重新勾选发起请求')
    await toggleFile(deferred)
    check(pendingPdf?.aborted,'取消主 PDF 的未完成请求')
    holdPdf=false
    await toggleFile(deferred)
    await until(()=>pageUrl() && pageUrl()!==compared,'重新勾选后恢复 PDF')
    await toggleFile(deferred)
    button('返回单件',dialog()).click()
    await until(()=>pdfUrl(dialog()) && pdfUrl(dialog())!==single,'从隐藏状态返回单件')
    await close()
  } finally { holdPdf=false; URL.revokeObjectURL=revoke }
}

async function fitScrollbarStability() {
  // Classic scrollbars consume layout space even on hosts that normally use overlay scrollbars.
  const style=document.createElement('style')
  style.textContent='.compare-viewport {scrollbar-color:auto;scrollbar-width:auto} .compare-viewport::-webkit-scrollbar {width:15px;height:15px}'
  document.head.append(style)
  button('同时核对',pane()).click()
  await until(()=>dialog()?.querySelectorAll('.compare-cell').length===4,'打开四格对比')
  for (const criticalScale of [150,200]) {
    if (criticalScale===200) await toggleFile(trip)
    const grid=dialog().querySelector<HTMLElement>('.original-comparison')!
    const targets=cells().filter(c=>c.dataset.digest===payment.sha256 || (criticalScale===150 && c.dataset.digest===installment.sha256))
    check(targets.length===(criticalScale===150 ? 2 : 1),'定位账单格')
    const viewport=(cell:HTMLElement)=>cell.querySelector<HTMLElement>('.compare-viewport')!
    const first=viewport(targets[0])
    await until(()=>targets.every(cell=>viewport(cell).querySelector('img')?.naturalWidth),'载入竖版支付记录')
    const img=first.querySelector('img')!
    // At the target zoom the page should overflow by 4px. Losing 15px of height would make it fit again.
    const ratio=img.naturalWidth/img.naturalHeight
    const targetWidth=first.clientHeight*criticalScale/100*ratio-4
    grid.style.width=grid.getBoundingClientRect().width+(targetWidth-first.clientWidth)*cells().length+'px'
    await new Promise(requestAnimationFrame)
    const bases=targets.map(cell=>{
      const pane=viewport(cell)
      const excess=pane.clientHeight*criticalScale/100*ratio-pane.clientWidth
      check(excess>0 && excess<14 && excess<15*ratio*criticalScale/100,'图片落在横向滚动条临界区 '+excess)
      return {width:pane.clientWidth,height:pane.clientHeight}
    })
    for (const scale of [100,125,150,200,300]) {
      if (scale!==100) for (const cell of targets) button('放大',cell).click()
      await until(()=>targets.every(cell=>cell.textContent?.includes(scale+'%')),'切换适应 '+scale+'%')
      let previous=''
      for (let frame=0;frame<12;frame++) {
        await new Promise(requestAnimationFrame)
        const state=targets.map((cell,index)=>{
          const pane=viewport(cell)
          const css=getComputedStyle(pane)
          const page=pane.querySelector('.compare-page')!.getBoundingClientRect()
          const {width,height}=bases[index]
          check(css.getPropertyValue('--pane-width')===width+'px' && css.getPropertyValue('--pane-height')===height+'px',
            criticalScale+'% 临界样本在 '+scale+'% 缩放基准改变')
          near(page.width, Math.min(width,height*ratio)*scale/100, '适应宽度')
          near(page.height, Math.min(width/ratio,height)*scale/100, '适应高度')
          return [page.width,page.height,pane.clientWidth,pane.clientHeight,
            pane.scrollWidth>pane.clientWidth,pane.scrollHeight>pane.clientHeight]
        })
        const sample=JSON.stringify(state)
        check(!previous || previous===sample,criticalScale+'% 临界样本在 '+scale+'% 第 '+frame+' 帧振荡 '+previous+' → '+sample)
        previous=sample
        if (frame===11 && scale===criticalScale) {
          check(targets.every(cell=>viewport(cell).offsetHeight-viewport(cell).clientHeight===15 &&
            viewport(cell).scrollWidth>viewport(cell).clientWidth),'临界档位持续出现真实横向滚动条')
        }
      }
    }
    for (const cell of targets) button('适应',cell).click()
    grid.style.removeProperty('width')
    await pause()
  }
  await close()
}

async function multiple() {
  check(!dialog() && !document.querySelector('.compare-fields'),'对比按需开启')
  const summary=()=>dialog()?.querySelector('.compare-fields-head span')?.textContent
  if (view==='compare-multi') {
    location.hash='materials'
    await until(()=>document.querySelector('.library-row'), '打开材料库')
    const selectRow=(f:SourceFile)=>document.querySelector<HTMLInputElement>('input[aria-label="选择 '+f.original_name+'"]')!.click()
    check(!document.querySelector('.library-selection')?.textContent?.includes('对比所选'),'未选时保持材料库布局')
    selectRow(payment); await pause(); selectRow(invoice); await pause()
    const entries=[...document.querySelectorAll('button')].filter(b=>b.textContent==='对比所选')
    check(entries.length===1 && entries[0].closest('.library-selection') && !entries[0].matches(':disabled'),
      '含封板材料的多选只有一个可用的批量对比入口')
    button('对比所选').click()
    await until(()=>dialog()?.querySelectorAll('.compare-cell').length===2,'材料库对比所选')
    await until(()=>summary()?.includes('差额 ¥38.00'),'取得核定实付')
    check(dialog().querySelectorAll('.compare-fields tbody tr:first-child .field-difference').length===2,'单发票与单支付逐笔核对')
    await close()
    selectRow(payment); await pause()
    selectRow(firstReceipt); await pause(); selectRow(duplicateReceipt); await pause()
    button('对比所选').click()
    await until(()=>summary()==='发票票面 ¥128.00 · 支付合计 ¥128.00','同一流水的两份回单只计一笔')
    check(cells()[0].dataset.digest===invoice.sha256 && cells().length===3,'发票居左，重复回单仍可逐份核对')
    await toggleFile(firstReceipt); await toggleFile(duplicateReceipt)
    check(cells().length===1 && summary()==='发票票面 ¥128.00 · 支付合计 ¥128.00','隐藏全部支付回单仍沿用完整范围')
    await close()
    selectRow(firstReceipt); await pause(); selectRow(duplicateReceipt); await pause()
    selectRow(amountOnly); await pause()
    button('对比所选').click()
    await until(()=>summary()==='发票票面 ¥128.00 · 实付 待核对','只有识别金额的回单待核对')
    check(dialog().querySelector('.compare-fields tbody td:last-child')?.textContent==='¥128.00','待核对材料保留识别原值')
    await close()
    selectRow(amountOnly); await pause(); selectRow(invoice); await pause()
    const pdfs=Array.from({length:5},(_,i)=>file(61+i,'payment','归档支付凭证 '+i+'.pdf'))
    files.push(...pdfs); sync()
    await until(()=>document.querySelector('input[aria-label="选择 '+pdfs[4].original_name+'"]'), '更新 PDF 候选')
    for (const f of pdfs) { selectRow(f); await pause() }
    button('对比所选').click()
    await until(()=>dialog()?.querySelectorAll('iframe').length===4,'最多读取四份 PDF')
    const hidden=pdfs.find(f=>!choice(f).checked)!
    check(!isRead(hidden) && pdfs.filter(isRead).length===4,'未勾选 PDF 没有预览请求')
    await toggleFile(pdfs.find(f=>choice(f).checked)!)
    await toggleFile(hidden)
    await until(()=>isRead(hidden) && dialog().querySelectorAll('iframe').length===4,'释放格位后才读新 PDF')
    location.hash='board'
    await until(()=>!dialog() && pane()?.querySelector('.review-heading h3')?.textContent===current.title,'离开材料库关闭对比')
    await primaryPdfLifecycle()
  }
  button('同时核对',pane()).click()
  await until(()=>dialog()?.querySelectorAll('.compare-cell').length===4,'显示前四份')
  check([invoice,trip,payment,installment].every((f,i)=>choice(f).checked && cells()[i].dataset.digest===f.sha256) &&
    [deferred,order].every(f=>choice(f).disabled && !choice(f).checked), '按角色默认取前四份与延迟挂载')
  const amountRow=()=>dialog().querySelector('.compare-fields tbody tr')!
  await until(()=>summary()==='发票票面 ¥128.00 · 支付合计 待核对','完整范围内实付高于票面，待核对')
  check(!amountRow().querySelector('.field-difference'),'未核定前不标金额差额')
  check([...dialog().querySelectorAll('.compare-caption b,.compare-fields td')].every(el=>getComputedStyle(el).userSelect==='text'),
    '文件名与识别字段均能选中复制')
  await toggleFile(trip); await toggleFile(deferred)
  check([invoice,payment,installment,deferred].every((f,i)=>choice(f).checked && cells()[i].dataset.digest===f.sha256),
    '一票三笔支付按角色和原始次序排列')
  check(dialog().querySelector('.compare-fields tr:last-child td.field-difference')?.textContent?.includes('不一致'),'订单号不一致')
  button('放大',cells()[0]).click(); await pause()
  check(cells()[0].textContent?.includes('125%') && !cells()[1].textContent?.includes('125%'),'独立缩放')
  dialog().querySelector<HTMLInputElement>('.sync-zoom input')!.click(); await pause()
  button('放大',cells()[2]).click(); await pause()
  check(cells().every(cell=>cell.textContent?.includes('150%')),'同步缩放')
  const viewport=(i:number)=>cells()[i].querySelector<HTMLElement>('.compare-viewport')!
  const image=(i:number)=>viewport(i).querySelector('img')!
  const loaded=()=>cells().every((_,i)=>image(i)?.naturalWidth)
  await until(loaded,'加载 PDF 高清页与长截图')
  check(!cells().some(cell=>cell.textContent?.includes('浏览 PDF')) && cells()[0].textContent?.includes('共 2 页'),'直接浏览多页 PDF')
  button('铺宽',cells()[1]).click(); await pause()
  check(cells().every(cell=>button('铺宽',cell).getAttribute('aria-pressed')==='true'),'铺宽同步')
  const width=image(1).getBoundingClientRect().width
  check(Math.abs(width-viewport(1).clientWidth)<2 && viewport(1).scrollHeight>viewport(1).clientHeight,
    `长图实际铺满宽度 ${width}/${viewport(1).clientWidth}，高度 ${viewport(1).scrollHeight}/${viewport(1).clientHeight}`)
  const base=image(0).getBoundingClientRect()
  for (const step of [125,150,200,300,400,500,600]) {
    button('放大',cells()[0]).click(); await pause()
    if (step===400 || step===600) {
      const size=image(0).getBoundingClientRect()
      check(Math.abs(size.width/base.width-step/100)<0.1 && Math.abs(size.height/base.height-step/100)<0.1 &&
        Math.abs(image(1).clientWidth/width-step/100)<0.1 && cells().every(cell=>cell.textContent?.includes(step+'%')),
        '真实布局尺寸达到 '+step+'%')
    }
  }
  for (const img of [image(0),image(1)]) {
    for (let el:HTMLElement|null=img;el && !el.matches('.compare-cell');el=el.parentElement) {
      check(getComputedStyle(el).transform==='none','图像及祖先均未使用缩放变换')
    }
  }
  check(button('放大',cells()[0]).disabled,'600% 为上限')
  // The CDP driver sends hardware-style input so the browser performs its default wheel scrolling
  // and assigns the real pointer ID needed for setPointerCapture.
  async function gesture(action:string,i:number,dy=0) {
    const vp=viewport(i)
    vp.scrollIntoView({block:'nearest'})
    const box=vp.getBoundingClientRect()
    document.documentElement.dataset.fixtureGesture=JSON.stringify({action,x:Math.round(box.left+80),y:Math.round(box.top+85),dy})
    await until(()=>!document.documentElement.dataset.fixtureGesture,action)
  }
  await gesture('wheel',0,Math.ceil(image(0).getBoundingClientRect().height+6))
  await until(()=>viewport(0).scrollTop>image(0).clientHeight-10 && viewport(0).querySelectorAll('img')[1]?.naturalWidth,'滚轮进入第二页')
  await gesture('drag',1)
  check(viewport(1).scrollLeft>=34 && viewport(1).scrollTop>=44,'左键抓手滚动两个方向')
  const before=viewport(1).scrollLeft
  viewport(1).dispatchEvent(new KeyboardEvent('keydown',{key:'ArrowRight',bubbles:true}))
  check(viewport(1).scrollLeft>before,'方向键平移')
  const widthBefore=image(1).clientWidth
  const pointBefore=(viewport(1).scrollLeft+80)/widthBefore
  await gesture('ctrl-wheel',1,100)
  await until(()=>image(1).clientWidth<widthBefore,'Ctrl 滚轮缩放')
  check(Math.abs((viewport(1).scrollLeft+80)/image(1).clientWidth-pointBefore)<0.003,'缩放保持鼠标下的内容')
  const prior=image(1).getBoundingClientRect()
  button('顺时针旋转',cells()[1]).click(); await pause()
  const turned=image(1).getBoundingClientRect()
  check(Math.abs(turned.width/turned.height-prior.height/prior.width)<0.01 && !writes.length,'旋转后按真实纵横比重新铺宽')
  const expandedHeight=viewport(0).clientHeight
  button('收起字段',dialog()).click(); await pause()
  check(!amountRow().getClientRects().length && viewport(0).clientHeight>expandedHeight+70 && summary()?.includes('发票票面'),'收起字段释放高度并保留汇总')
  button('展开字段',dialog()).click(); await pause()
  check(amountRow().getClientRects().length && viewport(0).clientHeight===expandedHeight,'展开字段恢复对齐表格')
  await toggleFile(deferred)
  check(!cells().some(c=>c.dataset.digest===deferred.sha256) && !choice(order).disabled,'取消勾选释放格位')
  await toggleFile(deferred)
  dialog().querySelector<HTMLInputElement>('.sync-zoom input')!.click(); await pause()
  for (const cell of cells()) { button('铺宽',cell).click(); await pause() }
  for (let i=0;i<4;i++) { button('放大',cells()[0]).click(); await pause() }
  await until(loaded,'显示电子发票与支付记录')
  // Open on the invoice number and the payment details for visual inspection.
  button('放大',cells()[1]).click(); await pause()
  viewport(0).scrollTo(0,57)
  viewport(1).scrollTo(15,166)
  button('铺宽',cells()[1]).focus({preventScroll:true})
  dialog().querySelector('.multi-comparison')!.scrollTop=0
}

async function run() {
  if (compactPage) {
    if (view==='board-tall-review') items.splice(0,items.length,current)
    else {
      items.splice(0,items.length,expense('draft','资料采购',[]))
      files.splice(0,files.length,payment)
    }
    location.hash=compactPage
    await import('../src/main')
    await compactLayout(compactPage)
    return
  }
  if (view==='compare-multi') {
    const setup=await http('/test-sources',{method:'POST',body:JSON.stringify(files)})
    check(setup.ok,'载入后端支付证据样本')
  }
  await import('../src/main')
  await until(()=>pane()?.querySelector('.review-heading h3')?.textContent===current.title,'加载工作台七份材料')
  if (scrollView) await pageScroll()
  else if (view==='compare-fit-stability') await fitScrollbarStability()
  else if (view==='compare-multi') await multiple()
  else if (view==='board-header-d') await boardHeader()
  else if (view==='bundle-compare') await bundleCompare()
  else if (view==='export-saved-toast') await savedToast()
  else if (view==='panel') await panel()
  else await comparison()
}
run().then(()=>view+'-passed',error=>view+'-failed '+error.message).then(result=>{
  document.documentElement.dataset.fixtureResult=result
  navigator.sendBeacon('/test-result',result)
})
