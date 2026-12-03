// Drive the built workspace in an isolated headless Chromium instance.
const [port, url] = process.argv.slice(2)
const tabs = await (await fetch('http://127.0.0.1:'+port+'/json/list')).json()
const ws = new WebSocket(tabs.find(t=>t.type==='page').webSocketDebuggerUrl)
await new Promise((resolve,reject)=>{ws.onopen=resolve;ws.onerror=reject})
let id = 0
async function command(method,params) {
  const next = ++id
  const reply = new Promise((resolve,reject)=>{
    function receive(event) {
      const msg=JSON.parse(event.data)
      if (msg.id!==next) return
      ws.removeEventListener('message',receive)
      if (msg.error) reject(Error(msg.error.message))
      else resolve(msg.result)
    }
    ws.addEventListener('message',receive)
  })
  ws.send(JSON.stringify({id:next,method,params}))
  return reply
}
async function measure() {
  const frame=()=>new Promise(resolve=>requestAnimationFrame(resolve))
  const until=async (test,label)=>{
    const deadline=performance.now()+6000
    while (!test()) {
      if (performance.now()>deadline) throw Error(label)
      await frame()
    }
  }
  const check=(ok,label)=>{if(!ok)throw Error(label)}
  const selector=s=>document.querySelector(s)
  const button=t=>[...document.querySelectorAll('dialog[open] button')].find(b=>b.textContent===t)
  const change=(el,value)=>{el.value=value;el.dispatchEvent(new Event('change',{bubbles:true}))}
  await until(()=>selector('.library-row'),'library')
  const filter=selector('select[aria-label="按材料类型筛选"]')
  change(filter,'payment')
  await until(()=>document.querySelectorAll('.library-row').length===1,'payment filter')
  const originalFetch=window.fetch.bind(window)
  let releaseImage, releaseDirection, releaseReplacement
  const imageGate=new Promise(ok=>{releaseImage=ok})
  const directionGate=new Promise(ok=>{releaseDirection=ok})
  const replacementGate=new Promise(ok=>{releaseReplacement=ok})
  let failOnce=true
  window.fetch=async (input,init)=>{
    const path=String(input)
    if (path.endsWith('/orientation') && !init?.method) await directionGate
    if (path.includes('/preview?')) {
      await (path.endsWith('=0')?imageGate:replacementGate)
      if (failOnce) {
        failOnce=false
        return new Response('{}',{status:503})
      }
    }
    return originalFetch(input,init)
  }
  selector('.library-row [aria-label="查看原件"]').click()
  await until(()=>selector('dialog[open]'),'open')
  const dialog=selector('dialog[open]')
  const elements=[dialog,dialog.querySelector('.original-lightbox'),dialog.querySelector('.original-foot')]
  const rects=()=>elements.flatMap(el=>{const r=el.getBoundingClientRect();return [r.x,r.y,r.width,r.height]})
  const baseline=rects()
  let maxShift=0, overflow=0, frames=0, sampling=true
  function sample() {
    if (!sampling) return
    frames++
    rects().forEach((n,i)=>{maxShift=Math.max(maxShift,Math.abs(n-baseline[i]))})
    const root=document.scrollingElement
    overflow=Math.max(overflow,dialog.scrollHeight-dialog.clientHeight,root.scrollHeight-root.clientHeight)
    requestAnimationFrame(sample)
  }
  sample()
  check(innerWidth===1240 && innerHeight===800,'viewport')
  check(button('向右旋转').matches(':disabled') && !selector('.original-lightbox img'),'cold frame')
  for(let n=0;n<5;n++) await frame()
  releaseImage()
  await until(()=>button('重试'),'preview error')
  button('重试').click()
  await until(()=>selector('.original-lightbox img')?.complete,'decode')
  check(button('向右旋转').matches(':disabled'),'slow metadata')
  for(let n=0;n<5;n++) await frame()
  releaseDirection()
  await until(()=>!button('向右旋转').matches(':disabled'),'rotation ready')
  button('向右旋转').click()
  await until(()=>selector('.quarter-turn')?.style.transform==='rotate(90deg)','rotate')
  const old=selector('.original-lightbox img').src
  button('保存当前方向').click()
  for(let n=0;n<8;n++) {await frame();check(selector('.original-lightbox img')?.src===old,'old frame lost')}
  releaseReplacement()
  await until(()=>selector('.original-lightbox img')?.src!==old,'new direction')
  const role=dialog.querySelector('.modal-head select')
  change(role,'detail')
  await until(()=>role.value==='detail' && !role.disabled && !selector('.library-row'),'role patch and list refresh')
  check(dialog.open,'dialog unmounted with its trigger')
  for(let n=0;n<3;n++) await frame()
  sampling=false
  check(maxShift===0 && overflow===0,'layout shift or overflow '+[maxShift,overflow])
  dialog.querySelector('[aria-label="关闭"]').click()
  change(filter,'invoice')
  await until(()=>selector('.library-row [aria-label="查看原件"]'),'PDF row')
  selector('.library-row [aria-label="查看原件"]').click()
  await until(()=>selector('dialog[open] iframe'),'PDF')
  check(selector('dialog .modal-head select').disabled,'protected PDF editable')
  return {viewport:[innerWidth,innerHeight],frames,maxShift,overflow,retry:true,rotated:true,roleChanged:true,protectedPdf:true}
}
try {
  await command('Emulation.setDeviceMetricsOverride',{width:1240,height:800,deviceScaleFactor:1,mobile:false})
  await command('Page.navigate',{url})
  let loaded=false
  for(let attempt=0;attempt<100 && !loaded;attempt++){
    await new Promise(ok=>setTimeout(ok,50))
    loaded=(await command('Runtime.evaluate',{expression:"Boolean(document.querySelector('.library-row'))"})).result.value
  }
  if(!loaded) throw Error('The materials view did not load')
  const answer=await command('Runtime.evaluate',{expression:'('+measure.toString()+')()',awaitPromise:true,returnByValue:true})
  if(answer.exceptionDetails) throw Error(answer.exceptionDetails.exception?.description)
  console.log(JSON.stringify(answer.result.value))
} finally {ws.close()}
