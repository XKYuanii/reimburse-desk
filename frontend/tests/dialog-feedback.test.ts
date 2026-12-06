import type { Expense, PayoutPreview, SourceFile } from '../src/api'

const tick = () => new Promise<void>(resolve=>setTimeout(resolve,20))
function check(ok:unknown, message:string):asserts ok { if (!ok) throw Error(message) }
async function until(test:()=>unknown, message:string) {
  for (let i=0;i<180;i++) { if (test()) return; await tick() }
  throw Error(message)
}
const dialogs = () => Array.from(document.querySelectorAll<HTMLDialogElement>('dialog[open]'))
const modal = () => dialogs().at(-1)!
function button(name:string, scope:ParentNode=document) {
  const b = Array.from(scope.querySelectorAll('button')).find(el=>el.textContent?.trim()===name || el.ariaLabel===name)
  check(b && !b.disabled,'按钮不可用 '+name)
  return b
}
function input(field:HTMLInputElement,value:string) {
  Object.getOwnPropertyDescriptor(HTMLInputElement.prototype,'value')!.set!.call(field,value)
  field.dispatchEvent(new Event('input',{bubbles:true}))
}
function key(target:EventTarget,k:string,extra:KeyboardEventInit={}) {
  target.dispatchEvent(new KeyboardEvent('keydown',{key:k,bubbles:true,cancelable:true,...extra}))
}
function row(id:string) { return document.querySelector('.item-name a[href="#expense/'+id+'"]')!.closest('tr')! }
const xml = {sha256:'order',role:'detail',original_name:'办公用品订单.xml',format:'xml',status:'parsed',amount_cents:10000} as SourceFile
const invoice = {...xml,role:'invoice',sha256:'invoice',original_name:'会议资料印制与装订项目电子发票'.repeat(9)+'.xml'} as SourceFile
function draft(id:string,title:string):Expense {
  return {id,title,progress:'unsubmitted',category:'general',transactions:[],attachments:id==='a'?[{sha256:xml.sha256,transaction_id:null}]:[],
    confirmed_amount_cents:10000,claim_amount_cents:10000,amount_source:'manual',state_version:1,amount_version:1,
    status:{missing:[],conflicts:[],light:'green',materials_complete:true},sealed:false} as Expense
}
async function run() {
  const payout:Record<string,PayoutPreview> = await (await fetch('/payout.json')).json()
  const candidate = {...invoice,format:'png',sha256:'candidate',original_name:'候选发票.png'}
  const payVoucher = {
    sha256:'c'.repeat(64), role:'payment', original_name:'支付截图.xml', format:'xml', status:'parsed',
    paid_amount_cents:5284, amount_cents:5284, role_version:2, extracted_facts:[],
  } as unknown as SourceFile
  const billVoucher = {
    sha256:'d'.repeat(64), role:'invoice', original_name:'电子发票.xml', format:'xml', status:'parsed',
    amount_cents:5254, role_version:1, invoice:{invoice_no:'3'.repeat(20), amount_cents:5254, issue_date:'2026-11-25'}, extracted_facts:[],
  } as unknown as SourceFile
  const items = [draft('a','办公用品'), {
    ...draft('b','会议资料'),
    confirmed_amount_cents:null, claim_amount_cents:5254, review_amount_cents:null, invoice_total_cents:5254,
    payment_warning:'实付高于票面，请核对',
    transactions:[{id:'tx-b', expense_id:'b', title:'会议资料', roles:['payment'], source_hashes:[payVoucher.sha256],
      paid_cents:null, original_paid_cents:5284, invoice_cents:5254}],
    attachments:[{sha256:payVoucher.sha256, transaction_id:'tx-b'}, {sha256:billVoucher.sha256, transaction_id:null}],
  } as unknown as Expense]
  const device = {device_id:'phone',name:'收件手机',created_at:'2026-11-25T03:00:00Z',revoked_at:null as string|null}
  const revisions:number[] = []
  const exportIds:string[][] = []
  let options=0, revokeCount=0, confirmCount=0
  let reads=0
  let failExport=true
  const clickLink=HTMLAnchorElement.prototype.click
  HTMLAnchorElement.prototype.click=function() { if (!this.download) clickLink.call(this) }
  const failure = (detail:string,status:number)=>Response.json({detail},{status})
  window.fetch = async (url,init)=>{
    const path = String(url).split('/api')[1]
    if (path==='/files') return Response.json([xml,invoice,candidate,payVoucher,billVoucher], {headers:{'X-Workspace-Revision':'1'}})
    if (path==='/expenses') return Response.json(items, {headers:{'X-Workspace-Revision':'1'}})
    if (path==='/sync-state') return Response.json({revision:1,listen_lan:false,active_jobs:[]})
    if (path==='/theme') return Response.json({preset:'warm-craft',mode:'light',preset_backgrounds:{'warm-craft':{source:'none'}},recent_presets:[],saved_profiles:[]})
    if (path==='/bundle/suggestions/assist-state') return Response.json({available:false,suggestions:[]})
    if (path==='/export') {
      exportIds.push(JSON.parse(String(init!.body)).map((i:{id:string})=>i.id))
      return failExport ? failure('保存导出文件失败',503) : new Response('zip')
    }
    if (path==='/expenses/progress') {
      const version=JSON.parse(String(init!.body)).items[0].expected_state_version
      revisions.push(version)
      if (revisions.length===1) return failure('服务暂不可用',503)
      if (revisions.length===2) {items[0].state_version++;items[0].confirmed_amount_cents=12500; return failure('事项已更新',409)}
      return Response.json({})
    }
    if (path==='/expenses/b/confirm-amount' && init?.method==='PUT') {
      const body = JSON.parse(String(init.body))
      check(body.paid_cents===5254 && body.payments?.[0]?.sha256===payVoucher.sha256 && body.payments?.[0]?.paid_amount_cents===5254,
        '核对金额提交修正后的凭证实付')
      payVoucher.paid_amount_cents = payVoucher.amount_cents = 5254
      items[1].confirmed_amount_cents = items[1].claim_amount_cents = items[1].review_amount_cents = 5254
      items[1].payment_warning = ''
      items[1].transactions[0].paid_cents = items[1].transactions[0].original_paid_cents = 5254
      return Response.json(items[1])
    }
    if (path==='/expenses/a' && init?.method==='PATCH') {
      const body = JSON.parse(String(init.body))
      items[0].claim_amount_cents = body.claim_amount_cents
      items[0].confirmed_amount_cents = body.claim_amount_cents
      return Response.json(items[0])
    }
    if (path==='/expenses/a/material-options') {
      options++
      return options===1 ? failure('无法读取候选材料',503) : Response.json([{file:invoice,draft_title:null},{file:candidate,draft_title:null}])
    }
    if (path?.endsWith('/original')) return ++reads===1 ? failure('读取原件失败，请稍后重试。'.repeat(20),503) : new Response('<invoice/>')
    if (path==='/settings') return Response.json({desktop:{port:8000,listen_lan:false},storage:{font:{compliant:true}}})
    if (path==='/devices') return Response.json({devices:[device],lan_ips:[]})
    if (path==='/devices/phone' && init?.method==='DELETE') {
      revokeCount++;device.revoked_at='2026-11-27T03:00:00Z';return Response.json({})
    }
    if (path==='/reconcile/payout/preview') return Response.json(payout[JSON.parse(String(init!.body)).received_amount_cents])
    if (path==='/reconcile/payout/confirm') { confirmCount++;return failure('候选事项已变更',409) }
    return Response.json([], {headers:{'X-Workspace-Revision':'1'}})
  }
  await import('../src/main')
  await until(()=>document.querySelectorAll('.expense-table tbody tr').length===2,'加载工作台')
  row('a').focus();key(row('a'),'Enter')
  await until(()=>document.querySelector('.review-heading h3')?.textContent===items[0].title,'键盘选择右栏事项')
  button('核对金额',document.querySelector('.review-amount')!).click()
  await until(()=>modal()?.querySelector('h2')?.textContent==='核对金额','在金额旁打开核对窗口')
  const claimField=modal().querySelector<HTMLInputElement>('input[aria-label="申报金额（元）"]')!
  check(claimField && claimField.value==='100.00','无支付记录时显示可编辑申报金额')
  input(claimField,'96.50');await tick()
  button('保存申报金额 ¥96.50',modal()).click()
  await until(()=>!dialogs().length && document.querySelector('.review-amount .amount')?.textContent==='¥96.50','核对金额直接修改并保存申报额')
  items[0].claim_amount_cents=items[0].confirmed_amount_cents=10000
  row('b').focus();key(row('b'),'Enter')
  await until(()=>document.querySelector('.review-heading h3')?.textContent===items[1].title,'切换到带支付记录事项')
  button('核对金额',document.querySelector('.review-amount')!).click()
  await until(()=>modal()?.querySelector('input[aria-label="第1笔凭证实付（元）"]'),'打开带支付凭证的核对窗口')
  const payField=modal().querySelector<HTMLInputElement>('input[aria-label="第1笔凭证实付（元）"]')!
  check(payField.value==='52.84' && modal().textContent?.includes('实付合计高于发票票面合计'),'展示原识别实付与超票面警告')
  input(payField,'52.54');await tick()
  button('保存修改并核定 ¥52.54',modal()).click()
  await until(()=>!dialogs().length && items[1].confirmed_amount_cents===5254,'就地修改实付并完成核定')
  row('a').focus();key(row('a'),'Enter')
  await until(()=>document.querySelector('.review-heading h3')?.textContent===items[0].title,'切回首笔事项')
  button('事项详情',document.querySelector('.review-actions')!).click()
  await until(()=>location.hash==='#expense/a' && document.querySelector('.detail-main'),'从右栏进入当前事项详情')
  location.hash='board'
  await until(()=>document.querySelector('.expense-table tbody tr'),'返回工作台')
  row('a').querySelector('input')!.click(); await tick()
  const search=document.querySelector<HTMLInputElement>('input[aria-label="搜索事项"]')!
  input(search,'会议资料');await tick()
  row('b').querySelector('input')!.click();await tick()
  check(document.querySelector('.table-foot')!.textContent!.includes('已选 2 项，其中 1 项不在当前列表'),'隐藏勾选对象计数')
  check(document.querySelector('.table-foot')!.getBoundingClientRect().top===
    document.querySelector('.review-actions')!.getBoundingClientRect().top,'批量操作仍与右栏底部分隔线对齐')
  button('删除所选').click();await tick()
  function inspectBoth() {
    const detail=modal().querySelector('details')!
    detail.querySelector('summary')!.click()
    check(detail.open && items.every(i=>detail.textContent!.includes(i.title)),'核对两项含隐藏对象')
  }
  inspectBoth(); button('取消',modal()).click();await tick()
  key(window,'e',{ctrlKey:true});await tick();inspectBoth()
  button('确认导出',modal()).click()
  await until(()=>modal()?.querySelector('[role=alert]')?.textContent?.includes('保存导出文件失败'),'导出故障留在确认框')
  failExport=false
  button('确认导出',modal()).click()
  await until(()=>modal()?.querySelector('h2')?.textContent==='标记为已提交？','浏览器重试导出')
  check(exportIds.length===2 && exportIds.every(ids=>ids.join(',')==='a,b'),'重试保留完整选择')
  button('暂不标记',modal()).click();await tick()
  input(search,'');await tick()
  row('b').querySelector('input')!.click();await tick()
  failExport=true;button('导出所选（1）').click()
  await until(()=>document.querySelector('.toast[data-kind=error][role=alert]'),'错误通知')
  check(document.querySelector('.board-list [role=alert]')?.textContent?.includes('保存导出文件失败'),'工作台保留导出错误')
  const leftFoot=document.querySelector('.table-foot')!.getBoundingClientRect()
  const rightFoot=document.querySelector('.review-actions')!.getBoundingClientRect()
  check(leftFoot.top===rightFoot.top && leftFoot.bottom===rightFoot.bottom,'显示操作错误时两侧底栏仍齐平')
  const errorIcon=document.querySelector('.toast svg path')!.getAttribute('d')
  const progress=document.querySelector<HTMLSelectElement>('.table-foot .progress-control')!
  progress.value='标记已提交';progress.dispatchEvent(new Event('change',{bubbles:true}));await tick()
  button('确认标记已提交',modal()).click()
  await until(()=>modal().querySelector('[role=alert]'),'临时错误允许重试')
  button('确认标记已提交',modal()).click()
  await until(()=>modal().querySelector('details[open]')?.textContent?.includes('¥125.00'),'409 重读金额并展示对象')
  check(revisions.join(',')==='1,1' && modal().textContent?.includes('重新确认'),'冲突后等待用户')
  button('确认标记已提交',modal()).click()
  await until(()=>!modal(),'再次确认成功');check(revisions.join(',')==='1,1,2','使用新的版本')
  const link=row('a').querySelector<HTMLAnchorElement>('.item-name a')!
  check(getComputedStyle(row('a').querySelector('.row-link')!).display==='none','隐藏详情图标的宽度')
  link.click()
  await until(()=>document.querySelector('.detail-main'),'事项名称进入详情')
  check(document.querySelectorAll('.detail-main .material-row .role-controls').length===1 &&
    !document.querySelector('.review-pane :is(.review-heading,.review-roles,.review-actions,.evidence-missing)'),'详情材料管理入口')
  button('从材料库关联').click()
  await until(()=>modal()?.querySelector('[role=alert]'),'材料选择器读取失败')
  check(!modal().textContent?.includes('没有可关联的材料') && !modal().querySelector('.picker-row'),'加载失败与空态互斥')
  button('重试',modal()).click()
  await until(()=>options===2 && !modal().querySelector('[role=alert]') && modal().querySelectorAll('.picker-row').length===2,'重新读取后直接显示全部可关联材料')
  const pickerSearch=modal().querySelector<HTMLInputElement>('input[placeholder*="搜文件名"]')!
  input(pickerSearch,'不存在的材料名');await tick()
  check(modal().textContent?.includes('没有可关联的材料') && !modal().querySelector('.picker-row'),'搜索无匹配时显示空态')
  input(pickerSearch,'');await tick()
  const role=modal().querySelector('select')!
  role.value='invoice';role.dispatchEvent(new Event('change',{bubbles:true}));await tick()
  const trigger=button('查看原件',modal());trigger.focus();trigger.click()
  await until(()=>dialogs().length===2 && modal().querySelector('.preview-failure details'),'嵌套原件加载失败')
  const failed=modal().querySelector<HTMLDetailsElement>('.preview-failure details')!
  failed.querySelector('summary')!.click()
  check(failed.open && failed.textContent?.includes('请稍后重试') && modal().querySelector('h2')!.title===invoice.original_name,'完整原因与原文件名')
  button('重试',modal()).click()
  await until(()=>modal()?.querySelector('pre')?.textContent==='<invoice/>','原件就地重试')
  button('关闭',modal()).click()
  await until(()=>dialogs().length===1 && document.activeElement===trigger,'回到上层弹窗触发按钮')
  const candidateRow = Array.from(modal().querySelectorAll('.picker-row')).find(el=>el.textContent?.includes(candidate.original_name))!
  button('查看原件',candidateRow).click()
  await until(()=>dialogs().length===2 && modal().querySelector('h2')?.textContent===candidate.original_name,'未关联候选材料可查看')
  location.hash='expense/b'
  await until(()=>!dialogs().length && document.querySelector('.detail-main h1')?.textContent===items[1].title,'切换事项关闭候选灯箱')
  key(window,'k',{ctrlKey:true})
  await until(()=>modal()?.querySelector('[role=combobox]'),'打开命令面板')
  const combo=modal().querySelector<HTMLInputElement>('[role=combobox]')!
  const active=()=>document.getElementById(combo.getAttribute('aria-activedescendant')!)
  const first=active()
  key(combo,'ArrowDown',{isComposing:true});await tick();check(active()===first,'合成期不改变候选')
  key(combo,'ArrowDown');await tick()
  check(active()!==first && active()?.matches('[role=option][aria-selected=true]') && document.activeElement===combo &&
    document.getElementById(combo.getAttribute('aria-controls')!)!.contains(active()),'键盘高亮与候选列表关联')
  input(combo,'没有这样的命令');await tick();check(!combo.hasAttribute('aria-activedescendant'),'空列表清除活动候选')
  button('关闭',modal()).click();location.hash='settings?tab=network'
  await until(()=>document.querySelector('.device-list'),'加载设备')
  button('吊销').click();await tick()
  check(document.activeElement===button('取消',modal()) && modal().textContent?.includes(device.name) && modal().textContent?.includes('重新配对'),'吊销后果和默认焦点')
  button('取消',modal()).click();await tick();check(!revokeCount,'取消未发请求')
  button('吊销').click();await tick();button('确认吊销',modal()).click()
  await until(()=>revokeCount===1 && document.querySelector('.toast[data-kind=success]'),'确认后吊销')
  check(document.querySelector('.toast svg path')!.getAttribute('d')!==errorIcon,'成功与失败显示不同图标')
  location.hash='board';await until(()=>document.querySelector('.board-heading'),'返回工作台')
  button('新建事项').click();await tick()
  const form=modal().querySelector('form')!
  const title=form.querySelector<HTMLInputElement>('[name=title]')!
  const amount=form.querySelector<HTMLInputElement>('[name=amount]')!
  input(title,'现场核对');input(amount,'17.20');await tick()
  const date=form.querySelector<HTMLInputElement>('input[type=date]')!
  date.setCustomValidity('invalid date')
  button('保存事项',form).click();await tick()
  check(document.activeElement===date && document.getElementById(date.getAttribute('aria-describedby')!)?.textContent==='请检查发生日期的格式',
    '校验错误关联到输入框且字段名不含帮助文字')
  button('取消',modal()).click();await tick()
  button('到账核对').click();await tick()
  input(modal().querySelector<HTMLInputElement>('input[inputmode=decimal]')!,'115.00')
  await until(()=>modal().querySelectorAll('.payout-plan').length===2,'精确两组方案')
  const groups=Array.from(modal().querySelectorAll('.payout-columns section:nth-child(2) p'))
  for (const [label,expected] of [
    ['所有匹配方案均包含',['会议资料印制']],['所有匹配方案均不包含',['专业书籍']],
    ['随方案变化',['样品配送','资料邮寄']],['零元项，无法凭到账金额判断',['免费补寄']],
  ] as const) {
    const group=groups.find(p=>p.querySelector('b')?.textContent?.startsWith(label+'（'))
    check(group && payout['11500'].candidates.every(i=>group.textContent!.includes(i.title)===expected.some(name=>name===i.title)),label+'集合映射')
  }
  modal().querySelector<HTMLInputElement>('.payout-plan input')!.click();await tick()
  button('将匹配的 2 项标记为已报销',modal()).click()
  await until(()=>confirmCount===1 && modal().querySelectorAll('.payout-plan').length===2 && !modal().querySelector('.payout-plan input:checked'),'409 重新试算后撤销确认')
  check(modal().querySelector<HTMLButtonElement>('.modal-foot .primary')!.disabled,'用户重新选择前不可登记')
  // Leave the initial multi-solution preview open for the review snapshot.
  button('关闭',modal()).click();await tick();button('到账核对').click();await tick()
  input(modal().querySelector<HTMLInputElement>('input[inputmode=decimal]')!,'115.00')
  await until(()=>modal().querySelectorAll('.payout-plan').length===2,'快照试算完成')
  await document.fonts.ready
}
run().then(()=>'dialogs-passed',error=>'dialogs-failed '+error.message).then(result=>{
  document.documentElement.dataset.fixtureResult=result
  navigator.sendBeacon('/test-result',result)
})
