import { acknowledge, addPending, loadPending } from '../src/captureQueue'

const tick = () => new Promise<void>(resolve => setTimeout(resolve, 15))
function check(value: unknown, message: string): asserts value {
  if (!value) throw new Error(message)
}
async function until(condition: () => unknown, message: string) {
  for (let i=0; i<120; i++) {
    if (condition()) return
    await tick()
  }
  throw new Error(message)
}
async function go(hash:string, selector:string) {
  location.hash = hash
  await until(() => document.querySelector(selector), '未加载 '+hash)
}
function click(label:string, parent:ParentNode=document) {
  const btn = Array.from(parent.querySelectorAll('button')).find(b => b.textContent?.trim()===label || b.getAttribute('aria-label')===label)
  check(btn && !btn.disabled, '无法操作 '+label)
  btn.click()
}
function deferred<T>() {
  let resolve!: (value:T) => void
  const promise = new Promise<T>(done => { resolve=done })
  return {promise,resolve}
}

export async function checkNavigation() {
  const originalFetch = window.fetch
  const calls: string[] = []
  const lateSettings = deferred<Response>(), lateInbox = deferred<Response>(), firstCapture = deferred<Response>()
  const exchange = deferred<Response>(), otherExchange = deferred<Response>(), upload = deferred<Response>()
  const codes:string[] = []
  let inboxReads = 0, captures = 0, inboxFailed = false, revoked = false
  const receipt = {capture_id:'demo',original_name:'收件样本.pdf',sha256:'sample',format:'pdf',group_mode:'none',
    received_at:'2026-12-03T16:30:00Z',job_status:'failed',job_error:'图片模糊，请核对原件'}
  window.fetch = async (url,init) => {
    const path = String(url).split('/api')[1]
    calls.push((init?.method ?? 'GET')+' '+path)
    if (path==='/settings') return lateSettings.promise
    if (path==='/captures?origin=device') {
      if (++inboxReads===1) return lateInbox.promise
      if (inboxFailed) return Response.json({detail:'无法读取收件样本'},{status:503})
      return Response.json([receipt])
    }
    if (path==='/settings?section=network') return Response.json({desktop:{listen_lan:true}})
    if (path==='/devices') return Response.json({devices:[],lan_ips:[]})
    if (path==='/capture') return upload.promise
    if (path==='/devices/exchange') {
      const code = JSON.parse(String(init?.body)).code
      codes.push(code)
      return code==='123456' ? exchange.promise : otherExchange.promise
    }
    if (path==='/captures' && revoked) return Response.json({detail:'设备凭据已失效'},{status:401})
    if (path==='/captures') return ++captures===1 ? firstCapture.promise : Response.json([])
    return originalFetch(url,init)
  }
  let reconnects=0
  const observer=new MutationObserver(records=>{
    for (const record of records) for (const node of record.type==='characterData' ? [record.target] : record.addedNodes) {
      if (node.textContent?.includes('正在连接工作区…') || node.textContent==='正在连接') reconnects++
    }
  })
  observer.observe(document.querySelector('.app-shell')!,{childList:true,characterData:true,subtree:true})
  try {
    await go('materials','.library')
    await go('settings','.settings-page')
    await until(()=>calls.includes('GET /settings'),'设置页未发起读取')
    await go('board','.board-list')
    lateSettings.resolve(Response.json({detail:'过期的设置读取'},{status:401}))
    await tick()
    check(document.querySelector('.board-list') && !document.querySelector('.pairing-card'),'慢设置响应断开了工作台')
    check(!calls.some(s=>s==='GET /sync-state' || s==='GET /expenses' || s==='GET /settings/runtime'), '普通切页重启了同步')
    await go('inbox','.inbox-panel')
    check(document.querySelector('.mobile-nav [aria-current="page"]')?.getAttribute('href') === '#inbox',
      '本机窄屏导航应指向手机收件')
    await until(()=>inboxReads===1, '收件页没有请求初始数据')
    check(!document.querySelector('.inbox-panel .empty-state'), '收件加载中显示空态')
    await go('materials','.library')
    await go('inbox','.inbox-row')
    lateInbox.resolve(Response.json({detail:'旧页面请求失效'},{status:401}))
    await tick()
    check(document.querySelector('.inbox-row a')?.textContent===receipt.original_name && !document.querySelector('.pairing-card'), '旧页面回复覆盖了当前会话')
    const reason = document.querySelector<HTMLElement>('.inbox-row summary')!
    reason.focus(); reason.click()
    check(document.activeElement===reason && reason.closest('details[open]')?.textContent?.includes(receipt.job_error),'收件记录的识别失败原因无法展开')
    inboxFailed=true
    window.dispatchEvent(new Event('workspace-sync'))
    await until(()=>document.querySelector('.inbox-status details'), '收件错误未显示')
    check(!document.querySelector('.inbox-row') && !document.querySelector('.inbox-panel')?.textContent?.includes('暂无手机来件'),'收件错误与旧数据或空态并存')
    const summary=document.querySelector<HTMLElement>('.inbox-status summary')!
    summary.focus(); summary.click()
    check(document.activeElement===summary && summary.closest('details')?.open,'失败原因无法聚焦或展开')
    inboxFailed=false
    click('重试',document.querySelector('.inbox-status')!)
    await until(()=>document.querySelector('.inbox-row'), '重试未恢复收件')
    await go('board','.board-list')
    check(reconnects===0 && !calls.includes('GET /settings/runtime') && !calls.includes('GET /expenses'), '切页重连或重复读取工作区')
    observer.disconnect()

    click('新建事项',document.querySelector('.board-list .section-head')!)
    await until(()=>document.querySelector('dialog[open] input'), '新建弹窗未打开')
    const modal=document.querySelector('dialog[open]')!
    const clipboard = new DataTransfer()
    clipboard.items.add(new File(['demo'],'样本.png',{type:'image/png'}))
    modal.querySelector('button')!.dispatchEvent(new ClipboardEvent('paste',{bubbles:true,cancelable:true,clipboardData:clipboard}))
    const plain=new DataTransfer()
    plain.setData('text/plain','样本事由')
    const paste=new ClipboardEvent('paste',{bubbles:true,cancelable:true,clipboardData:plain})
    modal.querySelector('input')!.dispatchEvent(paste)
    await tick()
    check(!paste.defaultPrevented && !calls.some(call=>call.startsWith('POST ')), '弹窗内粘贴触发导入或拦截了文本')
    click('关闭',modal)

    await addPending([{captureId:'sealed-queue',queuedAt:1,position:0,file:new File(['demo'],'封板前已入队.pdf'),
      groupMode:'expense',expenseId:'戊',title:'',category:'general',reason:''}])
    await go('capture','.capture-stack')
    check(document.querySelector('.mobile-nav [aria-current="page"]')?.getAttribute('href') === '#inbox',
      '本机直接打开快传仍应选中手机入口')
    await until(()=>captures===1, '采集列表没有加载')
    const list=Array.from(document.querySelectorAll('.capture-card')).find(card=>card.querySelector('h2')?.textContent==='最近上传与识别状态')!
    check(list.textContent?.includes('正在读取采集记录') && !list.textContent.includes('暂无上传记录'), '采集加载中显示空态')
    firstCapture.resolve(Response.json({detail:'采集列表读取失败'},{status:503}))
    await until(()=>list.querySelector('[role="alert"]'), '采集错误未显示')
    check(!list.textContent?.includes('暂无上传记录'), '采集错误同时显示空态')
    click('重试',list)
    await until(()=>list.textContent?.includes('暂无上传记录') && !list.querySelector('[role="alert"]'), '采集重试未恢复空态')
    click('指定事项')
    await until(()=>document.querySelector('.capture-field select option[value="甲"]'), '缺少归属选择')
    const options=Array.from(document.querySelectorAll('.capture-field select option')).slice(1).map(el=>el.textContent)
    const shortcuts=Array.from(document.querySelectorAll('.reason-row strong')).map(el=>el.textContent)
    check(options.join('|')==='样本辛|样本庚|样本乙|样本甲' && shortcuts.join('|')===options.join('|'), '归属与快速事由应仅列可编辑事项')
    await until(()=>document.querySelector('.queue-row[data-status="pending"]'), '已封板的待传项丢失')
    click('改派为仅入库')
    await until(()=>document.querySelector('.queue-row[data-status="pending"] small')?.textContent?.includes('仅入材料库'), '队列项未改派')
    check((await loadPending()).find(row=>row.captureId==='sealed-queue')?.groupMode==='none','改派未持久保存')
    click('开始上传（1）')
    await until(()=>calls.includes('POST /capture'),'待传文件已发出')
    await go('board','.board-list')
    await until(()=>document.querySelector('.engine-card small'), '返回管理会话未恢复监听状态')

    const storedToken = localStorage.getItem('reimburse_device_token')
    upload.resolve(Response.json({detail:'旧上传凭据失效'},{status:401}))
    await tick()
    check(document.querySelector('.board-list') && !document.querySelector('.pairing-card') &&
      storedToken && localStorage.getItem('reimburse_device_token')===storedToken,'旧上传 401 清除了工作台或凭据')
    localStorage.removeItem('reimburse_device_token')
    location.hash='capture?code=123456'
    await until(()=>calls.includes('POST /devices/exchange'), '配对码未兑换')
    location.hash='capture?code=654321'
    await until(()=>codes.length===2,'B 未开始兑换')
    history.back()
    await until(()=>location.hash.includes('123456'),'未返回 A')
    await tick()
    location.hash='capture'
    await tick()
    otherExchange.resolve(Response.json({token:'wrong-token'}))
    await tick()
    check(!localStorage.getItem('reimburse_device_token'),'迟到的 B 被采用')
    exchange.resolve(Response.json({token:'paired-sample'}))
    await until(()=>document.querySelector('.capture-stack') && localStorage.getItem('reimburse_device_token')==='paired-sample','切页丢失配对结果')
    check(codes.join(',')==='123456,654321','重复兑换单次配对码')
    revoked=true
    click('刷新',document.querySelector('.capture-stack')!)
    await until(()=>document.querySelector('.pairing-card'),'当前凭据收到 401 后未返回配对')
    check(!document.querySelector('.mobile-nav'), '配对时仍显示了手机导航')
    check(!localStorage.getItem('reimburse_device_token'),'当前 401 未清除失效凭据')
    check(!document.querySelector('.quick-list>a, .capture-stack'), '401 后仍显示前一会话数据')
    await go('board','.board-list')
    await until(()=>document.querySelector('.engine-card small'), '切回本机后未恢复管理会话')
  } finally {
    observer.disconnect()
    window.fetch=originalFetch
    await acknowledge('sealed-queue')
  }
}
