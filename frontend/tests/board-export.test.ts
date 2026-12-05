// Single-page DOM regression with synthetic materials and in-memory API/native adapters.
import type { BundleSuggestion, Expense, SourceFile, Transaction } from '../src/api'
import { presets, type Appearance } from '../src/theme/appearance'
import { checkNavigation } from './navigation'

const wait = (ms=15) => new Promise<void>(resolve=>setTimeout(resolve,ms))
function check(condition: unknown, message: string): asserts condition {
  if (!condition) throw new Error(message)
}
async function until(checkReady: () => boolean, message: string) {
  for (let i=0; i<120; i++) { if (checkReady()) return; await wait() }
  throw new Error(message)
}
const dialog = () => document.querySelector<HTMLDialogElement>('dialog[open]')
function button(label: string, parent: ParentNode = document) {
  const target = [...parent.querySelectorAll('button')].find(b=>b.textContent?.trim()===label || b.getAttribute('aria-label')===label)
  check(target, '缺少按钮 '+label)
  return target
}
const header = () => document.querySelector('.page-heading .actions')!
const pick = (id: string) => document.querySelector<HTMLInputElement>('input[aria-label="选择样本'+id+'"]')!.click()
const phase = (progress: Expense['progress'], id: string, cents: number|null) => ({
  id:id==='丙' ? 'c' : id, title:'样本'+id, category:'general', claim_amount_cents:cents, progress, sealed:progress!=='unsubmitted',
  state_version:3, amount_version:7, amount_source:'payment', confirmed_amount_cents:cents, submitted_amount_cents:cents,
  attachments:[], transactions:[], status:{light:cents===null?'red':'green', missing:[], conflicts:[], materials_complete:cents!==null}
} as unknown as Expense)
const incomplete = phase('unsubmitted','乙',null)
incomplete.category = 'transport'
incomplete.status.missing = ['invoice', 'reason']
const conflictRow = phase('submitted','己',null)
conflictRow.status.conflicts = ['001']
conflictRow.status.missing = ['invoice_amount']
const reviewRow = phase('unsubmitted','辛',null)
reviewRow.status.materials_complete = true
const items = [phase('unsubmitted','甲',1200), incomplete, phase('submitted','丙',800), phase('reimbursed','丁',300),
  {...phase('unsubmitted','戊',0), legacy_sealed:true, sealed:true}, conflictRow, phase('unsubmitted','庚',0), reviewRow]
const files = ([['payment','png'],['payment','png'],['invoice','ofd'],['itinerary','pdf'],['detail','xml']] as const).map(([role,format],i)=>({
  role,format,sha256:'synthetic'+i,original_name:'材料'+i+'.'+format,amount_cents:100,status:'parsed'
} as SourceFile))
const members = files.map((f,i)=>({id:'t'+i, expense_id:'e'+i,source_hashes:[f.sha256], roles:[f.role],
  title:f.original_name,paid_cents:i<2?100:null,original_paid_cents:i<2?100:null,invoice_cents:i===2?200:null} as Transaction))
const cards = (['bind','trip','multi_order','multi_invoice'] as const).map((kind,i)=>{
  const parts = kind==='bind' ? [members[0], members[4]] : members
  return {kind,id:'c'+i,members:parts,left:parts[0],right:parts.at(-1),evidence:[],missing:[],
    source:kind==='multi_invoice'?'llm':undefined,payment_count:kind==='bind'?1:2} as BundleSuggestion
})

function colors() {
  const ctx = document.createElement('canvas').getContext('2d', {willReadFrequently:true})!
  function luminance(...layers:string[]) {
    ctx.clearRect(0,0,1,1)
    for (const color of layers) { ctx.fillStyle=color; ctx.fillRect(0,0,1,1) }
    const rgb = Array.from(ctx.getImageData(0,0,1,1).data).slice(0,3).map(n=>n/255)
    return rgb.map(v=>v<=0.04045 ? v/12.92 : ((v+0.055)/1.055)**2.4)
      .reduce((sum,v,i)=>sum+v*[.2126,.7152,.0722][i],0)
  }
  const badges = document.querySelectorAll('.status-cell .badge')
  for (const preset of Object.keys(presets)) for (const dark of [false,true]) {
    for (const accent of preset==='custom' ? ['#FFFFFF','#000000'] : ['#175C4A']) {
      window.reimbursePaint({preset, custom_accent:accent} as Appearance,dark,false)
      for (const badge of badges) {
        const style = getComputedStyle(badge)
        const bg = luminance(getComputedStyle(badge.closest('.board-list')!).backgroundColor,
          getComputedStyle(badge.closest('tr')!).backgroundColor, getComputedStyle(badge.parentElement!).backgroundColor,
          style.backgroundColor)
        const fg = luminance(style.color)
        const label = [preset, dark?'暗':'浅', badge.textContent].join(' ')
        check((Math.max(bg,fg)+.05)/(Math.min(bg,fg)+.05)>=4.5, '胶囊文字对比度 '+label)
        check(dark ? bg<.15 && fg>bg : bg>.7 && fg<bg, '胶囊底色亮度 '+label)
      }
    }
  }
  window.reimbursePaint({preset:'warm-craft'} as Appearance,false,false)
}

async function run() {
  localStorage.setItem('reimburse_device_token','synthetic')
  const native = window as unknown as {isTauri:boolean; __TAURI_INTERNALS__:{invoke:(cmd:string)=>Promise<unknown>}}
  let save: 'browser'|'cancel'|'fail'|'saved' = 'browser'
  let saves = 0, downloads = 0
  let pendingSave:((path:string)=>void)|undefined
  let holdSave = false
  native.__TAURI_INTERNALS__ = {invoke:async cmd=>{
    native.isTauri=false
    check(cmd==='save_export_file','意外桌面命令 '+cmd)
    saves++
    if (holdSave) return new Promise<string>(resolve=>{pendingSave=resolve})
    if (save==='fail') throw new Error('合成保存失败')
    return save==='saved' ? 'sample.zip' : null
  }}
  const versions = (id:string)=>({id,expected_progress:'unsubmitted',expected_state_version:3,expected_amount_version:7})
  const exports: object[][] = [], submits: {items:{id:string}[]}[] = []
  let conflict = false
  let finishExport: (() => void)|undefined
  let hold = false
  let revision = 1
  window.fetch = async (input,init)=>{
    const path = String(input).replace(/^.*\/api/,'').split('?')[0]
    if (path==='/sync-state') return Response.json({revision,listen_lan:true,active_jobs:[]})
    if (path==='/bundle/suggestions/assist-state') return Response.json({available:false,suggestions:[]})
    if (path==='/theme') return Response.json({preset:'warm-craft',mode:'light',preset_backgrounds:{'warm-craft':{source:'none',slot:'sidebar'}},recent_presets:[],saved_profiles:[]})
    if (path==='/export') {
      exports.push(JSON.parse(String(init!.body)))
      if (hold) await new Promise<void>(resolve=>{finishExport=resolve})
      native.isTauri = save!=='browser'
      return new Response('synthetic zip')
    }
    if (path==='/expenses/progress') {
      const body = JSON.parse(String(init!.body))
      submits.push(body)
      if (conflict) return Response.json({detail:'事项进度已变更'}, {status:409})
      for (const i of items.filter(row=>body.items.some((v:{id:string})=>v.id===row.id))) {
        i.progress='submitted'; i.state_version++; i.sealed=true
      }
      return Response.json({})
    }
    if (path.endsWith('/original')) return new Response('<sample/>')
    if (path.endsWith('/preview')) return new Response('',{headers:{'Content-Type':'application/pdf'}})
    if (path.endsWith('/orientation')) return Response.json({supports_rotation:false})
    const revHeaders = {'X-Workspace-Revision': String(revision)}
    return Response.json(path==='/expenses'?items:path==='/files'?files:path==='/bundle/suggestions'?cards:[], {headers: revHeaders})
  }
  HTMLAnchorElement.prototype.click = function() { if (this.download) downloads++; else HTMLElement.prototype.click.call(this) }
  await import('../src/main')
  await until(()=>!!header(),'工作台未加载')
  await until(()=>document.querySelector('.engine-card small')?.textContent==='局域网接收已开启','监听状态')
  await checkNavigation()
  check([...header().querySelectorAll('button')].map(b=>b.textContent).join('|')==='导出报销包','页头顺序')
  check(header().matches('[role="group"][aria-label]') && header().querySelectorAll('.primary').length===1 &&
    button('导出报销包',header()).matches('.btn.primary') && button('到账核对',document.querySelector('.metric.pending')!).matches('.text-button') &&
    button('新建事项',document.querySelector('.board-list .section-head')!).matches('.text-button'),'页头层级')
  const cell = (title:string) => document.querySelector('input[aria-label="选择'+title+'"]')!.closest('tr')!.querySelector('.status-cell')!
  const states = ['可申报','待补齐','已提交','已报销','历史封板，进度待确认','已提交','可申报','待核对']
  for (const [i, row] of items.entries()) {
    const badge = cell(row.title).querySelector('.progress-badge')!
    check(badge.querySelector('.badge')?.textContent===states[i] && badge.textContent?.includes(row.title),'状态按钮 '+row.title)
  }
  check(cell('样本乙').querySelectorAll('.reason-issue,small').length===1 && !!button('缺出行事由',cell('样本乙')), '缺事由操作优先')
  check(cell('样本己').querySelector('small.conflict')?.textContent==='票面金额冲突' &&
    cell('样本己').querySelectorAll('small').length===1, '冲突优先')
  check(cell('样本辛').querySelector('small')?.textContent==='实付待核对', '缺少实付依据')
  const legacyBadge = cell('样本戊').querySelector<HTMLButtonElement>('.progress-badge')!
  legacyBadge.click(); await wait()
  const menu = document.querySelector('[role="menu"]')
  check(menu?.contains(document.activeElement) && legacyBadge.getAttribute('aria-expanded')==='true','胶囊展开菜单并移入焦点')
  document.activeElement!.dispatchEvent(new KeyboardEvent('keydown',{key:'Escape',bubbles:true})); await wait()
  check(document.activeElement===legacyBadge && legacyBadge.getAttribute('aria-expanded')==='false','关闭进度菜单回到原胶囊')
  const draftCard = document.querySelector('.metric.complete')!
  check(draftCard.querySelector('.metric-value')?.textContent==='4笔' && draftCard.textContent?.includes('可申报 2 笔 · 需处理 2 笔'),'未提交统计')
  check(document.querySelector('.metric.total .big-money')?.textContent==='¥23.00' &&
    document.querySelector('.metric.total .metric-foot')?.textContent==='已核定 5 笔 · 金额待核对 3 笔','混合金额合计')
  const tabs = document.querySelector('.board-list .segments')!
  button('已通过核对5',tabs).click(); await wait()
  check(document.querySelectorAll('.status-cell').length===5 && !!cell('样本戊') && !!cell('样本丙'),'跨进度齐套筛选')
  button('全选可申报项').click(); await wait()
  const selected = [...document.querySelectorAll('.expense-table tbody input:checked')].map(el=>el.getAttribute('aria-label')).sort()
  check(selected.join('|')===['选择样本甲','选择样本庚'].sort().join('|'), '全选只包含可申报行，含零元项')
  pick('甲'); await wait(); pick('庚'); await wait()
  button('全部8',tabs).click(); await wait()
  colors()
  button('到账核对',document.querySelector('.metric.pending')!).click(); await wait()
  check(dialog()?.querySelector('h2')?.textContent==='到账核对','核对弹窗')
  button('关闭',dialog()!).click(); await wait()
  check(!document.querySelector('.bundle-card'), '归集建议初始收起')
  button('归集建议 · '+cards.length).click(); await wait()
  for (const card of cards) {
    const region = document.querySelector('.bundle-card')!
    if (card.kind === 'trip') {
      const materials = region.querySelector<HTMLElement>('.trip-materials')!
      check(materials.offsetHeight>0 && !region.querySelector('table .bundle-original'), '行程材料明细直接显示')
    }
    button('对比原件',region).click(); await wait()
    const cells=dialog()!.querySelectorAll<HTMLElement>('.compare-cell')
    const scope=[...dialog()!.querySelectorAll<HTMLInputElement>('.compare-choices input[value]')].map(input=>input.value)
    const [payment, installment, invoice, itinerary, detail] = files
    const expected = card.kind==='bind' ? [payment,detail] : [invoice,itinerary,payment,installment,detail]
    check(expected.every((f,i)=>scope[i]===f.sha256) &&
      expected.slice(0,4).every((f,i)=>cells[i]?.dataset.digest===f.sha256) &&
      cells.length===Math.min(4,card.members.length) && scope.length===card.members.length &&
      card.members.every(t=>scope.includes(t.source_hashes[0])), '建议范围与默认原件 '+card.kind)
    button('关闭',dialog()!).click(); await wait()
    const links = [...region.querySelectorAll<HTMLButtonElement>('button[aria-label="查看原件"]')]
    check(links.length===card.members.length,'建议原件数 '+card.kind)
    for (const link of links) {
      const row = link.closest('.bundle-original')!
      const name = files.find(f=>row.textContent?.includes(f.original_name))!.original_name
      link.focus()
      const workspace = document.querySelector('.workspace')!
      const top = workspace.scrollTop
      link.click(); await wait()
      check(dialog()?.querySelector('h2')?.textContent===name,'原件不匹配 '+name)
      if (/ofd|xml/.test(name)) await until(()=>dialog()?.querySelector('a[download]')?.getAttribute('download')===name,'下载原件 '+name)
      else check(!!dialog()!.querySelector('.original-lightbox') && dialog()!.querySelector('select')?.disabled,'只读预览')
      button('关闭',dialog()!).click(); await wait()
      check(document.activeElement===link && workspace.scrollTop===top && region.contains(link),'预览返回位置')
    }
    if (card!==cards.at(-1)) { button('下一条建议',region).click(); await wait() }
  }
  const progressFilter = document.querySelector<HTMLSelectElement>('[aria-label="按报销进度筛选"]')!
  progressFilter.value='unsubmitted'; progressFilter.dispatchEvent(new Event('change',{bubbles:true})); await wait()
  check(button('已通过核对2',tabs) && button('需处理2',tabs) && document.querySelectorAll('.status-cell').length===4,'未提交筛选与卡片一致')
  window.dispatchEvent(new KeyboardEvent('keydown',{key:'e',ctrlKey:true,bubbles:true})); await wait()
  check(dialog()?.textContent?.includes('当前筛选共 4 笔，可申报 2 笔') && dialog()!.textContent?.includes('¥12.00'),'筛选范围汇总')
  const preselected = [...dialog()!.querySelectorAll('input:checked')].map(el=>el.parentElement!.textContent)
  check(preselected.length===2 && preselected.includes('样本庚 · ¥0.00') && preselected.includes('样本甲 · ¥12.00'),'默认可申报项')
  function toggleRange(title:string) {
    const label=[...dialog()!.querySelectorAll('label')].find(el=>el.textContent?.startsWith('样本'+title))!
    label.querySelector('input')!.click()
  }
  toggleRange('甲'); await wait()
  check(dialog()!.querySelector('strong')?.textContent?.endsWith('¥0.00'),'导出范围真实零元')
  toggleRange('庚'); await wait(); toggleRange('乙'); await wait()
  check(dialog()!.querySelector('strong')?.textContent?.endsWith('—'),'导出范围全未知')
  toggleRange('乙'); await wait(); toggleRange('庚'); await wait(); toggleRange('甲'); await wait()
  button('确认导出',dialog()!).click(); await wait()
  check(dialog()?.textContent?.includes('是否将本次导出的 2 笔未提交事项'),'浏览器导出确认')
  button('暂不标记',dialog()!).click(); await wait()
  check(!submits.length && document.querySelector('.toast')?.textContent?.includes('已发起下载') &&
    !document.querySelector('.toast .reveal'),'浏览器暂不标记后的下载回执')
  for (const [id,value] of [['乙','—'],['庚','¥0.00']]) {
    pick(id); await wait()
    const select=document.querySelector<HTMLSelectElement>('.progress-control')!
    select.value='标记已提交'; select.dispatchEvent(new Event('change',{bubbles:true})); await wait()
    check(dialog()!.querySelector('.form-body p')?.textContent?.endsWith(value),'更改进度金额 '+id)
    button('取消',dialog()!).click(); await wait(); pick(id); await wait()
  }
  pick('甲'); await wait()
  for (const mode of ['cancel','fail'] as const) {
    save=mode
    button('导出所选（1）',header()).click(); await wait()
    native.isTauri=false
    check(!dialog() && !submits.length,'取消或保存失败弹出确认')
  }
  check(saves===2,'桌面保存回调')
  save='saved'; hold=true
  pick('乙'); await wait()
  button('导出所选（2）',header()).click(); await until(()=>!!finishExport,'导出未开始')
  pick('甲'); await wait(); pick('乙'); await wait()
  progressFilter.value='all'; progressFilter.dispatchEvent(new Event('change',{bubbles:true})); await wait()
  pick('丙'); await wait()
  finishExport!(); await wait(); native.isTauri=false; hold=false
  check(dialog()?.textContent?.includes('是否将本次导出的 2 笔未提交事项') &&
    dialog()!.textContent?.includes('1 笔金额待核对') && !dialog()!.textContent?.includes('打开所在目录'),'桌面确认范围')
  button('标记为已提交',dialog()!).click(); await wait()
  check(document.querySelector('.toast')?.textContent?.includes('报销包已保存 · 已标记 2 笔为已提交') &&
    !!document.querySelector('.toast .reveal'), '标记后仍可打开所在目录')
  const batch = [versions('甲'),versions('乙')]
  check(JSON.stringify(exports.at(-1))===JSON.stringify(batch) && JSON.stringify(submits)===JSON.stringify([
    {target_progress:'submitted',items:batch}]),'提交必须绑定导出快照')
  check(document.querySelectorAll('.status-cell .progress-submitted').length===4,'列表进度刷新')
  save='browser'
  button('导出所选（1）',header()).click(); await wait()
  check(!dialog() && document.querySelector('.toast')?.textContent?.includes('已发起下载'),'无未提交事项提示')
  await wait(5600)
  check(!document.querySelector('.toast'),'导出提示未自动消失')
  // Simulate a second window withdrawing a submission before the next export.
  items[2].progress='unsubmitted'; items[2].sealed=false; items[2].state_version++
  revision++
  window.dispatchEvent(new Event('workspace-sync'))
  await until(()=>document.querySelector('input[aria-label="选择样本丙"]')?.closest('tr')?.querySelector('.badge')?.textContent==='可申报','同步另一窗口撤回的事项')
  location.hash='expense/c'
  await until(()=>!!document.querySelector('.detail-main'), '单项详情')
  button('导出',document.querySelector('.detail-main')!).click(); await wait()
  conflict=true; items[2].amount_version++
  button('标记为已提交',dialog()!).click(); await wait()
  check(dialog()?.textContent?.includes('已变更事项：样本丙') && button('标记为已提交',dialog()!).disabled,'冲突后保留文件并指明事项')
  button('暂不标记',dialog()!).click(); await wait()
  for (const stage of ['response','save']) {
    const before = downloads, written = submits.length
    hold = stage==='response'; holdSave = stage==='save'; save=holdSave?'saved':'browser'
    finishExport=undefined; pendingSave=undefined
    button('导出',document.querySelector('.detail-main')!).click()
    await until(()=>hold ? !!finishExport : !!pendingSave,'等待旧导出 '+stage)
    location.hash='capture'
    await until(()=>!document.querySelector('.detail-main'),'离开导出会话')
    location.hash='expense/c'
    await until(()=>!!document.querySelector('.detail-main'),'打开新工作台会话')
    if (finishExport) finishExport()
    if (pendingSave) pendingSave('过期.zip')
    await wait()
    check(!dialog() && downloads===before && submits.length===written,'旧导出会话发起下载或重开提交确认 '+stage)
  }
  const {get,ApiError,isWorkspaceExpired} = await import('../src/api')
  native.isTauri=true
  native.__TAURI_INTERNALS__.invoke=async cmd=>{
    check(cmd==='get_desktop_runtime_info','工作区校验命令')
    return {backend_url:location.origin,workspace_id:'test-workspace',instance_token:'test-instance'}
  }
  let reads=0
  window.fetch=async (_url,init)=>{
    reads++
    check(new Headers(init?.headers).get('X-Reimburse-Instance')==='test-instance','缺少实例标识')
    return Response.json({code:'workspace_instance_changed'},{status:409})
  }
  for (let i=0;i<2;i++) {
    const failure = await get('/expenses').then(()=>null,e=>e)
    check(failure instanceof ApiError && failure.status===409 && isWorkspaceExpired(),'实例变更未停止读取')
  }
  check(reads===1,'实例失效后仍然发送请求')
}
run().then(()=>'board-regression-passed', error=>'board-regression-failed '+error.message).then(result=>{
  document.body.textContent=result
  navigator.sendBeacon('/test-result', result)
})
