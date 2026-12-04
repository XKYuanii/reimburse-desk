import {readFile, writeFile} from 'node:fs/promises'
import {dirname,join} from 'node:path'
import {setTimeout as delay} from 'node:timers/promises'

const [portFile, url, size, snapshot] = process.argv.slice(2)
let port
for (let attempt=0; !port && attempt<100; attempt++) {
  port = (await readFile(portFile,'utf8').catch(()=>'' )).split(/\r?\n/)[0]
  if (!port) await delay(50)
}
const pages = await (await fetch('http://127.0.0.1:'+port+'/json/list')).json()
const socket = new WebSocket(pages.find(page=>page.type==='page').webSocketDebuggerUrl)
await new Promise((resolve,reject)=>{socket.onopen=resolve; socket.onerror=reject})
let id = 0
async function command(method, params = {}) {
  const requestId = ++id
  const reply = new Promise((resolve,reject)=>{
    function receive(event) {
      const message = JSON.parse(event.data)
      if (message.id!==requestId) return
      socket.removeEventListener('message',receive)
      if (message.error) reject(Error(message.error.message))
      else resolve(message.result)
    }
    socket.addEventListener('message',receive)
  })
  socket.send(JSON.stringify({id:requestId,method,params}))
  return reply
}
async function capture(path) {
  const {data}=await command('Page.captureScreenshot',{format:'png',captureBeyondViewport:false})
  await writeFile(path,Buffer.from(data,'base64'))
}
async function gesture({action,x,y,dy}) {
  const mouse=params=>command('Input.dispatchMouseEvent',{x,y,...params})
  if (action==='drag') {
    await mouse({type:'mouseMoved'})
    await mouse({type:'mousePressed',button:'left',buttons:1,clickCount:1})
    await mouse({type:'mouseMoved',x:x-35,y:y-45,button:'left',buttons:1})
    await mouse({type:'mouseReleased',x:x-35,y:y-45,button:'left',buttons:0,clickCount:1})
  } else {
    await mouse({type:'mouseWheel',deltaX:0,deltaY:dy,modifiers:action==='ctrl-wheel'?2:0})
  }
  await command('Runtime.evaluate',{expression:'delete document.documentElement.dataset.fixtureGesture'})
}
try {
  const [width,height] = size.split(',').map(Number)
  socket.addEventListener('message',event=>{
    const {method,params}=JSON.parse(event.data)
    if (method==='Runtime.consoleAPICalled' && params.args[0]?.value==='layout') console.log(...params.args.map(arg=>arg.value))
  })
  await command('Runtime.enable')
  const mobileNavigation = new URL(url).searchParams.get('view') === 'mobile-navigation'
  await command('Emulation.setDeviceMetricsOverride',{width,height,deviceScaleFactor:1,mobile:mobileNavigation})
  if (mobileNavigation) await command('Emulation.setSafeAreaInsetsOverride',{insets:{top:34,left:18,right:22}})
  await command('Page.navigate',{url})
  // Keep the viewport override active through the assertions. Chrome clears it on disconnect.
  let done
  while (!done) {
    await delay(50)
    const state=(await command('Runtime.evaluate',{expression:'({...document.documentElement?.dataset})',returnByValue:true})).result.value
    if (state?.fixtureGesture) await gesture(JSON.parse(state.fixtureGesture))
    done=state?.fixtureResult
  }
  if (snapshot && done.endsWith('-passed')) {
    const view=new URL(url).searchParams.get('view')
    if (view==='board-page-scroll') {
      await command('Runtime.evaluate',{awaitPromise:true,expression:`(async()=>{
        const page=document.querySelector('.workspace')
        page.scrollTop=(page.scrollHeight-page.clientHeight)/2
        await new Promise(requestAnimationFrame)
      })()`})
    }
    await capture(snapshot)
    if (view==='compare-multi') {
      await command('Runtime.evaluate',{awaitPromise:true,expression:`(async()=>{
        document.querySelector('.compare-fields-head button').click()
        await new Promise(requestAnimationFrame)
        await new Promise(requestAnimationFrame)
      })()`})
      await capture(join(dirname(snapshot),'compare-fields-collapsed.png'))
    }
  }
  process.stdout.write(done)
} finally { socket.close() }
