import {readFile, writeFile} from 'node:fs/promises'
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
try {
  const [width,height] = size.split(',').map(Number)
  await command('Emulation.setDeviceMetricsOverride',{width,height,deviceScaleFactor:1,mobile:false})
  await command('Page.navigate',{url})
  // Keep the viewport override active through the assertions. Chrome clears it on disconnect.
  let done
  while (!done) {
    await delay(50)
    done = (await command('Runtime.evaluate',{expression:'document.documentElement?.dataset.fixtureResult'})).result.value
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
    if (view==='compare-multi') {
      // Chrome paints embedded PDFs in a separate compositor after the iframe is attached.
      await delay(1000)
    }
    const {data} = await command('Page.captureScreenshot',{format:'png',captureBeyondViewport:false})
    await writeFile(snapshot,Buffer.from(data,'base64'))
  }
  process.stdout.write(done)
} finally { socket.close() }
