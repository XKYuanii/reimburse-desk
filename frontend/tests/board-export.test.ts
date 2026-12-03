// Single-page DOM regression with synthetic materials and in-memory API/native adapters.
import type { BundleSuggestion, Expense, SourceFile, Transaction } from '../src/api'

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
const items = [phase('unsubmitted','甲',1200), phase('unsubmitted','乙',null), phase('submitted','丙',800), phase('reimbursed','丁',300)]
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

function luminance(css:string) {
  return css.match(/\d+/g)!.slice(0,3).map(n=>Number(n)/255)
    .map(v=>v<=0.04045 ? v/12.92 : ((v+0.055)/1.055)**2.4)
    .reduce((sum,v,i)=>sum+v*[.2126,.7152,.0722][i],0)
}
function colors() {
  for (const preset of ['warm-craft','custom']) for (const dark of [false,true]) for (const accent of ['#FFFFFF','#000000']) {
    window.reimbursePaint({preset, custom_accent:accent} as Parameters<typeof window.reimbursePaint>[0],dark,false)
    const backgrounds = ['unsubmitted','submitted','reimbursed'].map(progress=>{
      const style = getComputedStyle(document.querySelector('.status-cell .progress-'+progress)!)
      const bg = luminance(style.backgroundColor), fg = luminance(style.color)
      check((Math.max(bg,fg)+.05)/(Math.min(bg,fg)+.05)>=4.5,'徽标对比度 '+progress)
      return bg
    })
    const [a,b,c] = backgrounds
    check(dark ? a>b && b>c : a<b && b<c, '进度色阶')
  }
}

async function run() {
  localStorage.setItem('reimburse_device_token','synthetic')
  const native = window as unknown as {isTauri:boolean; __TAURI_INTERNALS__:{invoke:(cmd:string)=>Promise<string|null>}}
  let save: 'browser'|'cancel'|'fail'|'saved' = 'browser'
  let saves = 0
  native.__TAURI_INTERNALS__ = {invoke:async cmd=>{
    native.isTauri=false
    check(cmd==='save_export_file','意外桌面命令 '+cmd)
    saves++
    if (save==='fail') throw new Error('合成保存失败')
    return save==='saved' ? 'sample.zip' : null
  }}
  const versions = (id:string)=>({id,expected_progress:'unsubmitted',expected_state_version:3,expected_amount_version:7})
  const exports: object[][] = [], submits: {items:{id:string}[]}[] = []
  let conflict = false
  let finishExport: (() => void)|undefined
  let hold = false
  window.fetch = async (input,init)=>{
    const path = String(input).replace(/^.*\/api/,'').split('?')[0]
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
    return Response.json(path==='/expenses'?items:path==='/files'?files:path==='/bundle/suggestions'?cards:[])
  }
  HTMLAnchorElement.prototype.click = function() { if (!this.download) HTMLElement.prototype.click.call(this) }
  await import('../src/main')
  await until(()=>!!header(),'工作台未加载')
  check([...header().querySelectorAll('button')].map(b=>b.textContent).join('|')==='导出报销包|到账核对|新建事项','页头顺序')
  check(button('导出报销包',header()).classList.contains('primary') && button('到账核对',header()).classList.contains('secondary')
    && button('新建事项',header()).classList.contains('text-button'),'页头层级')
  colors()
  button('到账核对',header()).click(); await wait()
  check(dialog()?.querySelector('h2')?.textContent==='到账核对','核对弹窗')
  button('关闭',dialog()!).click(); await wait()
  for (const card of cards) {
    const region = document.querySelector('.bundle-card')!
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
  button('导出报销包',header()).click(); await wait()
  check(dialog()?.textContent?.includes('当前筛选共 2 笔，可申报 1 笔') && dialog()!.textContent?.includes('¥12.00'),'筛选范围汇总')
  check(dialog()!.querySelectorAll('input:checked').length===1,'默认可申报项')
  button('确认导出',dialog()!).click(); await wait()
  check(dialog()?.textContent?.includes('已开始下载报销材料。是否将本次导出的 1 笔未提交事项'),'浏览器导出确认')
  button('暂不标记',dialog()!).click(); await wait()
  check(!submits.length,'暂不标记')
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
  check(dialog()?.textContent?.includes('报销材料已保存。是否将本次导出的 2 笔未提交事项') &&
    dialog()!.textContent?.includes('1 笔金额待核对') && !!button('打开所在目录',dialog()!),'桌面确认范围')
  button('标记为已提交',dialog()!).click(); await wait()
  const batch = [versions('甲'),versions('乙')]
  check(JSON.stringify(exports.at(-1))===JSON.stringify(batch) && JSON.stringify(submits)===JSON.stringify([
    {target_progress:'submitted',items:batch}]),'提交必须绑定导出快照')
  check(document.querySelectorAll('.status-cell .progress-submitted').length===3,'列表进度刷新')
  save='browser'
  button('导出所选（1）',header()).click(); await wait()
  check(!dialog() && document.querySelector('.toast')?.textContent?.includes('已开始下载报销材料'),'无未提交事项提示')
  await wait(5600)
  check(!document.querySelector('.toast'),'导出提示未自动消失')
  // Simulate a second window withdrawing a submission before the next export.
  items[2].progress='unsubmitted'; items[2].sealed=false; items[2].state_version++
  location.hash='expense/c'
  await until(()=>!!document.querySelector('.detail-main'), '单项详情')
  button('导出',document.querySelector('.detail-main')!).click(); await wait()
  conflict=true; items[2].amount_version++
  button('标记为已提交',dialog()!).click(); await wait()
  check(dialog()?.textContent?.includes('已变更事项：样本丙') && button('标记为已提交',dialog()!).disabled,'冲突后保留文件并指明事项')
}
run().then(()=>{document.body.textContent='board-regression-passed'}, error=>{document.body.textContent='board-regression-failed '+error.message})
