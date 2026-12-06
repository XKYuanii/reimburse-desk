import type { BundleSuggestion, CaptureReceipt, Expense, SourceFile, Transaction } from '../src/api'

const tick = () => new Promise<void>(resolve => setTimeout(resolve, 15))
function check(condition: unknown, message: string): asserts condition {
  if (!condition) throw new Error(message)
}
async function until(ready: () => unknown, message: string) {
  for (let i=0; i<160; i++) { if (ready()) return; await tick() }
  throw new Error(message)
}
function button(label: string, scope: ParentNode = document) {
  const target = [...scope.querySelectorAll('button')].find(b => b.textContent?.trim() === label || b.getAttribute('aria-label') === label)
  check(target, '缺少按钮 ' + label)
  return target
}
function file(id: number, role: SourceFile['role'], format: string, title: string, cents: number): SourceFile {
  return {sha256: String(id).padStart(64,'0'), role, format, original_name: title + '.' + format,
    item_title: title, event_date: '2026-10-13', amount_cents: cents, status: 'parsed'} as SourceFile
}
function transfer(record: SourceFile) {
  const data = new DataTransfer()
  data.items.add(new File(['sample'], record.original_name))
  return data
}

async function run() {
  location.hash = 'materials'
  const invoice = file(1,'invoice','ofd','电子发票',1890)
  const order = file(2,'detail','xml','办公用品订单',1890)
  const itinerary = file(3,'itinerary','pdf','出行行程单',1890)
  const payment = file(4,'payment','png','出行支付记录',1890)
  const pdf = file(5,'detail','pdf','订单',1600)
  const image = file(6,'detail','png','订单截图',1600)
  const tripImage = file(7,'itinerary','png','行程截图',1600)
  const files = [invoice, order, pdf, image, tripImage]
  const items = [{id:'protected', title:'已归档的办公用品', progress:'submitted', sealed:true,
    attachments:[{sha256:invoice.sha256}], transactions:[]}] as Expense[]
  const member = (f: SourceFile) => ({id:f.sha256,expense_id:'draft', source_hashes:[f.sha256], roles:[f.role],
    title:f.original_name, merchant:f.role === 'payment' ? '出行服务' : null, date:f.event_date,
    paid_cents:f.role === 'payment' ? f.amount_cents : null, original_paid_cents:f.role === 'payment' ? f.amount_cents : null} as Transaction)
  const members = [payment, itinerary, invoice].map(member)
  const suggestions = ['bind','trip'].map((kind,i) => ({kind, id: 'proposal-'+i, members, evidence:[], missing:[],
    rows:[{transaction_id:members[0].id,date:'2026-10-13',amount_cents:1890}], paid_cents:1890, delta_cents:0} as BundleSuggestion))
  const receipts = new Map<string,CaptureReceipt>()
  const uploads: string[] = []
  const writes: string[] = []
  let recognitionCount = 0
  const dismissals: {decision:string; expected_updated_at:string}[] = []
  const reason = '端点解析到虚拟地址，请在高级连接设置开启虚拟地址兼容，或改用真实 DNS 解析后直连或使用本机代理'
  let revision = 1
  window.fetch = async (input, init) => {
    const path = String(input).split('/api')[1]
    if (init?.method && init.method !== 'GET') writes.push(init.method + ' ' + path)
    if (path === '/files/' + image.sha256 + '/recognize') {
      recognitionCount++
      const outcome = recognitionCount === 2 ? 'empty' : 'unchanged'
      image.last_recognition = {channel:'local', outcome, summary:outcome === 'empty' ? '未检出字段' : '识别结果与当前记录一致',
        updated_at:'2026-12-06T00:00:0' + recognitionCount + 'Z'}
      revision++
      return Response.json(image)
    }
    if (path === '/files/' + image.sha256 + '/recognition-proposal') {
      dismissals.push(JSON.parse(String(init?.body)))
      image.last_recognition = null
      revision++
      return Response.json(image)
    }
    if (path?.startsWith('/files') && init?.body instanceof FormData) {
      const name = (init.body.get('file') as File).name
      const record = [invoice,order,itinerary,payment].find(f => f.original_name === name)!
      uploads.push(name + ' ' + path)
      if (!files.includes(record)) files.push(record)
      revision++
      if (path === '/files') return Response.json(record, {status:201})
      const capture = {capture_id:'capture-'+record.format, original_name:name, sha256:record.sha256,
        job_status: record === payment ? 'queued' : 'done', file_reused:false} as CaptureReceipt
      receipts.set(capture.capture_id, capture)
      return Response.json(capture, {status:201})
    }
    if (path === '/files') return Response.json(files, {headers:{'X-Workspace-Revision':String(revision)}})
    if (path === '/expenses') return Response.json(items, {headers:{'X-Workspace-Revision':String(revision)}})
    if (path === '/sync-state') return Response.json({revision,listen_lan:false,active_jobs:[]})
    if (path === '/bundle/suggestions') return Response.json(files.includes(payment) ? suggestions : [], {headers:{'X-Workspace-Revision':String(revision)}})
    if (path === '/bundle/suggestions/assist-state') return Response.json({available:false,suggestions:[]})
    if (path?.startsWith('/captures/')) return Response.json(receipts.get(path.slice('/captures/'.length)))
    if (path?.endsWith('/original')) return new Response('<invoice/>')
    if (path === '/theme') return Response.json({preset:'warm-craft',mode:'light',preset_backgrounds:{'warm-craft':{source:'none'}},saved_profiles:[],recent_presets:[]})
    return Response.json({})
  }
  await import('../src/main')
  await until(() => document.querySelectorAll('.library-row').length === files.length, '加载识别菜单')
  function rowFor(f: SourceFile) {
    const row = [...document.querySelectorAll('.library-row')].find(row =>
      row.querySelector('input[type=checkbox]')?.getAttribute('aria-label')?.includes(f.original_name))
    check(row, '缺少材料行 ' + f.original_name)
    return row
  }
  async function openMenu(f: SourceFile) {
    const row = rowFor(f)
    const trigger = row.querySelector<HTMLButtonElement>('button[aria-haspopup="menu"].recognition-menu-btn')!
    check(trigger.getAttribute('aria-expanded') === 'false', '识别菜单默认收起')
    trigger.click()
    await until(() => trigger.getAttribute('aria-expanded') === 'true', '展开识别菜单')
    return [...row.querySelectorAll<HTMLButtonElement>('[role="menu"] [role="menuitem"]')]
  }
  for (const f of [pdf, image, tripImage]) {
    const choices = await openMenu(f)
    const labels = choices.map(b => b.querySelector('b')?.textContent)
    check(labels.join('/') === (f === image ? '本地识别/大模型识图/文本整理' : '本地识别/文本整理'), '识别方式 ' + f.original_name)
    window.dispatchEvent(new KeyboardEvent('keydown', {key:'Escape'}))
    await tick()
    check(!rowFor(f).querySelector('[role="menu"]'), '退出识别菜单')
  }

  const autoClose: (() => void)[] = []
  const originalTimeout = window.setTimeout
  window.setTimeout = (handler, delay, ...args) => {
    if (delay === 4200 && typeof handler === 'function') {
      autoClose.push(() => handler(...args))
      return 0
    }
    return originalTimeout(handler, delay, ...args)
  }
  try {
    const strip = () => rowFor(image).querySelector('.recognition-strip')
    ;(await openMenu(image))[0].click()
    await until(() => autoClose.length === 1 && strip()?.textContent?.includes('当前记录一致'), '首次识别一致')
    ;(await openMenu(image))[0].click()
    await until(() => strip()?.textContent?.includes('未检出字段'), '再次识别为空')
    autoClose[0]()
    await tick()
    check(!dismissals.length && strip()?.textContent?.includes('未检出字段'), '旧定时器须保留后续结果')
    ;(await openMenu(image))[0].click()
    await until(() => autoClose.length === 2 && strip()?.textContent?.includes('当前记录一致'), '再次识别一致')
    const stamp = image.last_recognition!.updated_at
    autoClose[1]()
    await until(() => !strip() && dismissals.length === 1, '自动关闭当前一致结果')
    check(dismissals[0].decision === 'dismiss' && dismissals[0].expected_updated_at === stamp, '仅关闭匹配时间戳的结果')
  } finally {
    window.setTimeout = originalTimeout
  }
  files.splice(files.indexOf(pdf), 3)
  revision++
  window.dispatchEvent(new Event('workspace-sync'))
  await until(() => document.querySelectorAll('.library-row').length === 2, '加载材料库')
  const all = document.querySelector<HTMLInputElement>('.library-selection input')!
  const checks = () => [...document.querySelectorAll<HTMLInputElement>('.library-row input[type=checkbox]')]
  const bulk = document.querySelector<HTMLButtonElement>('.library-selection button')!
  const title = () => document.querySelector('.results h3')?.textContent
  check(!all.disabled && !all.checked && !all.indeterminate && bulk.disabled, '初始勾选状态')
  check(all.getBoundingClientRect().left === checks()[0].getBoundingClientRect().left, '全选与首列对齐')
  all.click(); await tick()
  check(all.checked && checks().every(c => c.checked) && bulk.disabled &&
    document.getElementById(bulk.getAttribute('aria-describedby')!)?.textContent?.includes('1 份被已封板事项引用'), '混选保留封板材料并解释删除限制')
  bulk.click()
  check(!document.querySelector('dialog[open]') && !writes.some(s => s.startsWith('DELETE')), '禁止部分删除')
  checks().find(c => c.getAttribute('aria-label')?.includes(invoice.original_name))!.click(); await tick()
  check(all.indeterminate && !all.checked && !bulk.disabled, '单选可删除材料')
  all.click(); await tick()
  check(all.checked && !all.indeterminate && checks().every(c => c.checked), '半选变全选')
  const search = document.querySelector<HTMLInputElement>('[aria-label="搜索材料"]')!
  function searchFor(value: string) {
    Object.getOwnPropertyDescriptor(HTMLInputElement.prototype,'value')!.set!.call(search,value)
    search.dispatchEvent(new Event('input',{bubbles:true}))
  }
  searchFor('办公'); await tick()
  check(checks().length===1 && !all.checked && !checks()[0].checked && all.getAttribute('aria-label')==='全选搜索结果','搜索清选')
  all.click(); await tick()
  check(!bulk.disabled && bulk.textContent==='删除选中（1）','仅选中搜索结果')
  searchFor('没有匹配'); await tick()
  check(!checks().length && all.disabled && !all.checked && bulk.disabled,'空结果禁用全选')
  searchFor(''); await tick()
  for (const [label,value] of [['按材料类型筛选','detail'],['按文件格式筛选','xml']]) {
    all.click(); await tick()
    const select = document.querySelector<HTMLSelectElement>('select[aria-label="'+label+'"]')!
    select.value=value; select.dispatchEvent(new Event('change',{bubbles:true})); await tick()
    check(checks().length===1 && !all.checked && !all.indeterminate && bulk.disabled, label+'清选')
    select.value=''; select.dispatchEvent(new Event('change',{bubbles:true})); await tick()
  }
  for (const f of [order,invoice]) {
    const row = checks().find(c=>c.getAttribute('aria-label')?.includes(f.original_name))!.closest('.library-row')!
    button('查看原件',row).click()
    await until(() => document.querySelector('dialog[open] a[download]')?.getAttribute('download') === f.original_name,'原件回退 '+f.format)
    button('关闭',document.querySelector('dialog[open]')!).click(); await tick()
  }

  const drop = document.querySelector('.dropzone')!
  for (const [label,f] of [['选择文件',invoice],['选择文件夹',order]] as const) {
    const picker = (event: MouseEvent) => {
      if (!(event.target instanceof HTMLInputElement) || event.target.type !== 'file') return
      event.preventDefault()
      check(event.target.hasAttribute('webkitdirectory') === (label === '选择文件夹'), '选择器类型')
      event.target.files = transfer(f).files
      event.target.dispatchEvent(new Event('change',{bubbles:true}))
    }
    document.addEventListener('click',picker,true)
    try { button(label,drop).click() } finally { document.removeEventListener('click',picker,true) }
    await until(() => document.querySelector('.results .file-info')?.textContent?.includes(f.original_name),label+'回执')
  }
  drop.dispatchEvent(new DragEvent('drop',{bubbles:true,cancelable:true,dataTransfer:transfer(itinerary)}))
  await until(() => document.querySelector('.results .file-info')?.textContent?.includes(itinerary.original_name), '拖入回执')
  window.dispatchEvent(new ClipboardEvent('paste',{bubbles:true,cancelable:true,clipboardData:transfer(payment)}))
  await until(() => document.querySelector('.results .batch-bundles')?.textContent?.includes('待确认归集建议 2 条'), '粘贴回执与建议')
  check(JSON.stringify(uploads) === JSON.stringify([invoice.original_name+' /files',order.original_name+' /files',
    itinerary.original_name+' /files?group_mode=auto',payment.original_name+' /files?group_mode=auto']), '每次操作只调用对应归集模式一次')
  const results = document.querySelector('.results')!
  button('下一条建议',results).click(); await tick()
  const trip = results.querySelector<HTMLElement>('.trip-materials')!
  check(trip.offsetHeight > 0 && !results.querySelector('.bundle-group table')?.textContent?.includes(payment.original_name) &&
    results.querySelector('.bundle-group table')?.textContent?.includes('2026-10-13') &&
    results.querySelector('.bundle-proof')?.textContent?.includes('差额 ¥0.00'), '行程表保留金额与日期，文件名在材料明细')
  check(trip.textContent?.includes(payment.original_name) && button('查看原件',trip).offsetHeight > 0, '直接查看完整材料名与原件')
  button('收起结果',results).click(); await tick()
  check(title()==='本次导入 1 份 · 待确认 2 条' && !trip.getClientRects().length, '折叠本批')
  const capture = receipts.get('capture-png')!
  capture.job_status='failed'; capture.job_error=reason
  payment.llm_error=reason; payment.llm_error_code='model_endpoint_virtual_ip'; revision++
  window.dispatchEvent(new Event('workspace-sync'))
  await until(() => document.querySelector('.library-row .material-diagnostic'), '收起时仍接收后台识别失败')
  button('展开结果',results).click(); await tick()
  check(results.querySelector('.bundle-heading h3')?.textContent==='行程逐行对账' &&
    results.querySelector('.pager + small')?.textContent==='2 / 2' && results.querySelector('.file-info')?.textContent?.includes(payment.original_name),
    '恢复原建议页和回执')
  const diagnostic = document.querySelector<HTMLDetailsElement>('.library-row .material-diagnostic')!
  check(!diagnostic.open && diagnostic.querySelector('summary')?.textContent?.includes('已保留本地结果') &&
    document.querySelector('main')!.textContent!.split(reason).length===2, '同屏诊断仅保留一个原因')
  diagnostic.querySelector('summary')!.click()
  check(diagnostic.open && diagnostic.querySelector('a')?.hash.endsWith('virtual_ip=vision') &&
    !button('重新识别',diagnostic).disabled, '详情提供重试和模型设置')
  payment.llm_error = null; payment.llm_error_code = null; payment.text_llm_notice = '字段整理暂不可用'; revision++
  window.dispatchEvent(new Event('workspace-sync'))
  await until(()=>diagnostic.textContent?.includes('重试字段整理'),'本地结果支持字段整理重试')
  const fetchBefore=window.fetch
  let textRetry=false
  window.fetch=(input,init)=>{
    if (String(input).endsWith('/files/'+payment.sha256+'/reprocess?text_only=true') && init?.method==='POST') {
      textRetry=true; return Promise.resolve(Response.json({job_status:'queued'}))
    }
    return fetchBefore(input,init)
  }
  button('重试字段整理',diagnostic).click()
  await until(()=>textRetry,'字段整理使用专用重试')
  window.fetch=fetchBefore
  diagnostic.querySelector('summary')!.click()
  button('收起结果',results).click(); await tick()
  const toast = document.querySelector('.toast')
  if (toast) button('关闭提示',toast).click()
  document.querySelector('.workspace')!.scrollTo(0,0)

  // Verify real React 19 <Library /> unmount in desktop Tauri mode cancels in-flight batch delete before fetch!
  const wAny = window as unknown as Record<string, unknown>
  wAny.isTauri = true
  wAny.__TAURI_INTERNALS__ = {
    invoke: async (cmd: string) => {
      if (cmd === 'get_desktop_runtime_info') {
        return { backend_url: location.origin, app_version: '1.0.0', data_dir: null, is_portable: true, is_tauri: true, workspace_id: 'ws-dom', instance_token: 'inst-dom' }
      }
      return null
    },
  }
  const origFetch = window.fetch
  const unmountDeleteCalls: string[] = []
  window.fetch = async (input, init) => {
    if (init?.method === 'DELETE') unmountDeleteCalls.push(String(input))
    return origFetch(input, init)
  }
  try {
    // Pre-warm desktop runtime cache
    const { request: apiRequest } = await import('../src/api')
    await apiRequest('/sync-state')
    const orderBox = checks().find(c => c.getAttribute('aria-label')?.includes(order.original_name))!
    if (!orderBox.checked) { orderBox.click(); await tick() }
    bulk.click(); await tick()
    const confirmDialog = document.querySelector('dialog[open]')!
    check(confirmDialog, '删除确认弹窗已打开')
    const confirmBtn = button('确认删除', confirmDialog)
    // Click confirm and immediately unmount <Library /> by switching route synchronously via hashchange!
    confirmBtn.click()
    location.hash = 'board'
    window.dispatchEvent(new HashChangeEvent('hashchange'))
    await tick(); await tick()
    check(unmountDeleteCalls.length === 0, '卸载材料库后不应发出任何 DELETE 请求: ' + unmountDeleteCalls.join(','))
  } finally {
    delete wAny.isTauri
    delete wAny.__TAURI_INTERNALS__
    window.fetch = origFetch
  }
}

run().then(()=>'material-library-passed', error=>'material-library-failed '+error.message)
  .then(result=>navigator.sendBeacon('/test-result',result))
