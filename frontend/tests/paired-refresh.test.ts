const tick = () => new Promise<void>(resolve=>setTimeout(resolve,15))
async function until(condition:()=>unknown,message:string) {
  for (let i=0;i<150;i++) { if (condition()) return; await tick() }
  throw Error(message)
}
async function run() {
  localStorage.setItem('reimburse_device_token','paired')
  let reads=0, revoked=false, managedReads=0
  const clock=Date.now
  let offset=0
  Date.now=()=>clock()+offset
  window.fetch=async (input,init)=>{
    const path=String(input).split('/api')[1]
    if (path==='/expenses') {
      reads++
      if (new Headers(init?.headers).get('X-Device-Token')!=='paired') throw Error('缺少设备凭据')
      if (revoked) return Response.json({detail:'配对已吊销'},{status:401})
      return Response.json([{id:'a',title:'现场核对'+reads,progress:'unsubmitted',category:'general',transactions:[],
        attachments:[],confirmed_amount_cents:0,claim_amount_cents:0,status:{light:'green',missing:[],conflicts:[]}}],
        {headers:{'X-Workspace-Revision':String(reads)}})
    }
    if (path==='/sync-state' || path==='/settings/runtime') managedReads++
    return Response.json([], {headers:{'X-Workspace-Revision':String(Math.max(1, reads))}})
  }
  await import('../src/main')
  const title=()=>document.querySelector('.item-name a')?.textContent
  await until(()=>title()==='现场核对1','初次加载')
  let flashes=0
  const observer=new MutationObserver(records=>{
    for (const r of records) for (const n of r.addedNodes) if (n.textContent?.includes('正在连接工作区…')) flashes++
  })
  observer.observe(document.querySelector('main')!,{childList:true,subtree:true})
  location.hash='materials'; await until(()=>document.querySelector('.library'),'材料库')
  location.hash='board'; await until(()=>title()==='现场核对1','复用已加载数据')
  window.dispatchEvent(new Event('focus'))
  await until(()=>title()==='现场核对2','重新获得焦点读取最新事项')
  offset+=31_000
  location.hash='materials'; await until(()=>document.querySelector('.library') && reads===3,'缓存过期时刷新')
  location.hash='board'; await until(()=>title()==='现场核对3','读取过期后的新数据')
  if (flashes || managedReads) throw Error('配对浏览器切页闪烁或读取了管理接口')
  revoked=true; window.dispatchEvent(new Event('focus'))
  await until(()=>document.querySelector('.pairing-card') && !localStorage.getItem('reimburse_device_token'),'刷新发现设备已吊销')
  observer.disconnect(); Date.now=clock
}
run().then(()=>'paired-refresh-passed', e=>'paired-refresh-failed '+e.message).then(result=>navigator.sendBeacon('/test-result',result))
