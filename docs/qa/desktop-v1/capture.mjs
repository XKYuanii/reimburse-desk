// node docs/qa/desktop-v1/capture.mjs (after building frontend/dist)
// Add --empty-states to capture only the desktop empty states, inbox error and appearance.
// Use --inbox-states for only the off, ready and read-error inbox screenshots.
// Use --about for the public About screenshot with its workspace path abbreviated.
// Use --workspace-layout for desktop geometry and only the board-1024, materials-empty, inbox-off and settings-about screenshots.
// Use --review-pane to check the editable, submitted and embedded review and refresh their screenshots.
import assert from 'node:assert/strict'
import {spawn} from 'node:child_process'
import {once} from 'node:events'
import {copyFile,mkdir,mkdtemp,readFile,realpath,rm,writeFile} from 'node:fs/promises'
import {basename,dirname,join,resolve} from 'node:path'
import {createInterface} from 'node:readline'
import {DatabaseSync} from 'node:sqlite'
import {fileURLToPath} from 'node:url'
import {setTimeout as delay} from 'node:timers/promises'

const out = dirname(fileURLToPath(import.meta.url))
const root = await realpath(resolve(out,'../../..'))
const emptyStatesOnly = process.argv.includes('--empty-states')
const inboxStatesOnly = process.argv.includes('--inbox-states')
const aboutOnly = process.argv.includes('--about')
const layoutOnly = process.argv.includes('--workspace-layout')
const reviewOnly = process.argv.includes('--review-pane')
const appearanceMaterialsOnly = process.argv.includes('--appearance-materials')
const focusedRun = emptyStatesOnly || inboxStatesOnly || aboutOnly || layoutOnly || reviewOnly || appearanceMaterialsOnly
const scratch = await mkdtemp(join(root,'.desktop-v1-'))
const profile = join(scratch,'browser')
const workspace = join(scratch,'报销工作区')
const chromePath = process.env.UI_AUDIT_BROWSER || join(process.env.ProgramFiles,'Google/Chrome/Application/chrome.exe')
let chrome, server, socket
const errors = []
const screenshots = []
const pending = new Map()
let sequence = 0
function cdp(method,params={}) {
  const id=++sequence
  return new Promise((resolve,reject)=>{
    pending.set(id,{resolve,reject})
    socket.send(JSON.stringify({id,method,params}))
  })
}
async function evaluate(expression) {
  const r=await cdp('Runtime.evaluate',{expression,returnByValue:true,awaitPromise:true})
  if(r.exceptionDetails)throw Error(r.exceptionDetails.exception?.description || expression)
  return r.result.value
}
async function wait(test, attempts=120) {
  for(let n=0;n<attempts;n++){if(await evaluate('(async()=>Boolean(await ('+test+')))()'))return;await delay(75)}
  throw Error('Timed out: '+test)
}
async function click(selector) {
  const node='document.querySelector('+JSON.stringify(selector)+')'
  await wait(node+' && !'+node+'.disabled')
  await evaluate(node+'.click()')
}
async function clickText(selector,label) {
  const button='[...document.querySelectorAll('+JSON.stringify(selector)+')].find(b=>b.textContent.trim()==='+JSON.stringify(label)+')'
  await wait(button+'?.matches(":enabled")')
  await evaluate(button+'.click()')
}
// Check the pixels of the actual saved frame: the embedded PDF surface can repaint
// independently of both the outer page and a separate clipped capture.
async function captureFrame() {
  const rect=await evaluate(`(() => {
    if (document.querySelector('dialog[open]')) return null
    const pdf=document.querySelector('.evidence-slot[data-role=invoice] iframe')
    if (!pdf) return null
    const {x,y,width,height}=pdf.getBoundingClientRect()
    const body=pdf.closest('.review-body').getBoundingClientRect()
    if (y < body.top || y + height > body.bottom) return null
    if (y < 0 || y + height > innerHeight) return null
    return [Math.ceil(x),Math.ceil(y),Math.floor(width*.85),Math.floor(height*.85)]
  })()`)
  for(let attempt=0;attempt<60;attempt++){
    const {data}=await cdp('Page.captureScreenshot',{format:'png',captureBeyondViewport:false})
    if(!rect) return data
    const painted=await evaluate(`(async()=>{
      const image=new Image();image.src='data:image/png;base64,'+${JSON.stringify(data)};await image.decode()
      const canvas=document.createElement('canvas');canvas.width=image.width;canvas.height=image.height
      const ctx=canvas.getContext('2d');ctx.drawImage(image,0,0)
      const px=ctx.getImageData(...${JSON.stringify(rect)}).data
      let ink=0,paper=0
      for(let i=0;i<px.length;i+=4){
        if(px[i]>95 && px[i]-px[i+1]>35 && px[i+1]-px[i+2]>5) ink++
        if(px[i]>225 && px[i+1]>220 && px[i+2]>210) paper++
      }
      return ink>35 && paper>px.length/12
    })()`)
    if(painted) return data
    await delay(125)
  }
  throw Error('发票预览尚未绘制')
}
async function shot(filename,width,height) {
  if (reviewOnly && !['board-invoice-1240.png','board-1024.png','board-transport.png','detail-invoice.png','board-submitted.png'].includes(filename)) return
  await evaluate(`(async()=>{
    await document.fonts.ready
    await new Promise(r=>requestAnimationFrame(()=>requestAnimationFrame(r)))
    await Promise.allSettled(document.getAnimations().filter(a=>a.effect.getTiming().iterations!==Infinity).map(a=>a.finished))
  })()`)
  const sizes=await evaluate('[innerWidth,innerHeight,document.documentElement.scrollWidth,document.querySelector(".workspace").scrollWidth,document.querySelector(".workspace").clientWidth]')
  assert.deepEqual(sizes.slice(0,3),[width,height,width]);assert.equal(sizes[3],sizes[4],filename)
  await writeFile(join(scratch,filename),Buffer.from(await captureFrame(),'base64'))
  screenshots.push(filename)
  console.log(filename+'  '+width+'x'+height+'  overflow=0')
}

// Generate synthetic originals. Only raster pixels and fixed sample text enter the temporary ledger.
function receipt(kind,title,price,index) {
  const canvas=document.createElement('canvas')
  canvas.width=600;canvas.height=kind==='invoice'?400:kind==='itinerary'?849:1266
  const ctx=canvas.getContext('2d')
  const invoice=kind==='invoice'
  ctx.fillStyle=invoice?'#fff9f4':'#fafbf8';ctx.fillRect(0,0,600,canvas.height)
  const ink=invoice?'#985748':'#32624e'
  function label(text,x,y,px=20,color='#353b37',bold=false){
    ctx.fillStyle=color;ctx.font=(bold?'600 ':'')+px+'px "Microsoft YaHei UI",sans-serif';ctx.fillText(text,x,y)
  }
  ctx.strokeStyle=ink;ctx.lineWidth=2;ctx.strokeRect(18,18,564,canvas.height-36)
  label(invoice?'电子发票（示例）':kind==='payment'?'支付成功':kind==='itinerary'?'交通行程单':'订单明细',42,72,34,ink,true)
  label('示例工作区  /  2026.12',42,109,17)
  ctx.fillStyle=ink;ctx.fillRect(42,132,516,2)
  label(title,42,185,27);label('¥ '+(price/100).toFixed(2),42,249,45,ink,true)
  label(invoice?'价税合计':'交易金额',42,286,19)
  label('校验样本  '+String(index).padStart(3,'0'),42,351,16)
  if (!invoice) {
    label(kind==='itinerary'?'行程日期':'交易时间',42,460,22,ink)
    label('2026-11-25   10:35',42,510,24)
    label(kind==='itinerary'?'出发地　示例车站':'交易状态　已完成',42,630,24)
    label(kind==='itinerary'?'目的地　示例会场':'订单摘要　'+title,42,710,24)
  }
  if (kind==='detail' && index===1) {
    // Phone upload used for the manual rotation check, photographed on its side.
    const side=document.createElement('canvas')
    side.width=canvas.height;side.height=canvas.width
    const paint=side.getContext('2d')
    paint.translate(0,side.height);paint.rotate(-Math.PI/2);paint.drawImage(canvas,0,0)
    return side.toDataURL('image/jpeg',.90).split(',')[1]
  }
  return canvas.toDataURL('image/jpeg',.90).split(',')[1]
}
const records=[
  ['会议资料装订',12800,['payment','detail','invoice']],
  ['市内调研交通费',8650,['invoice','itinerary']],
  ['实验耗材明细',24500,['detail','invoice']],
  ['实验耗材付款',24500,['payment']],
  ['项目文献印刷',16800,['payment','detail','invoice']],
]
const fileCount=records.reduce((count,[,,roles])=>count+roles.length,0)
const allLibraryRows='document.querySelectorAll(".library-row").length==='+fileCount
const bundleRows=[
  ['装订','payment',1300],['装订','payment',1700],['装订','invoice',3000],
  ['墨盒','payment',3000],['墨盒','payment',3000],['墨盒','payment',990],['墨盒','detail',7000],['墨盒','invoice',7000],
]
const fixture = String.raw`
import asyncio, io, json, os, socket, sys, threading
from pathlib import Path
import uvicorn
from pypdf import PdfWriter
from pypdf.generic import DecodedStreamObject, DictionaryObject, NameObject, NumberObject
from backend.main import create_app
from backend.core.models import ExpenseFields, ExpenseAttachment, SourceFile, InvoiceRecord
root = Path(os.environ["REIMBURSE_DATA"])
def model_reply(request, timeout):
    rows = json.loads(json.loads(request.data)["messages"][1]["content"])
    ids = [r["id"] for r in rows if "墨盒" in r["products"]]
    return json.dumps({"choices":[{"message":{"content":json.dumps({"groups":[
        {"kind":"multi_invoice", "ids":ids, "reason":"invoice_total"}]})}}]}).encode()
app = create_app(root, listen_lan=False, start_worker=False, llm_transport=model_reply)
service = app.state.service
service.initialize()
service.lan_addresses = lambda: ['192.0.2.8']
records = json.loads((root.parent / "records.json").read_text(encoding="utf8"))
def pdf_image(image, itinerary=False):
    pdf = PdfWriter()
    w,h = (595,842) if itinerary else (600,400)
    page = pdf.add_blank_page(width=w, height=h)
    picture = DecodedStreamObject()
    picture.set_data(image)
    for key, val in {"Type":"/XObject","Subtype":"/Image","ColorSpace":"/DeviceRGB","Filter":"/DCTDecode"}.items():
        picture[NameObject("/"+key)] = NameObject(val)
    for key, val in {"BitsPerComponent":8,"Width":600,"Height":849 if itinerary else 400}.items():
        picture[NameObject("/"+key)] = NumberObject(val)
    page[NameObject("/Resources")] = DictionaryObject({NameObject("/XObject"):DictionaryObject({NameObject("/Img"):pdf._add_object(picture)})})
    content=DecodedStreamObject()
    content.set_data(f"q {w} 0 0 {h} 0 0 cm /Img Do Q".encode())
    page[NameObject("/Contents")] = pdf._add_object(content)
    buf=io.BytesIO();pdf.write(buf);return buf.getvalue()
def seed():
    for i, (title, cents, roles) in enumerate(records):
        day = f"2026-11-{24+(1 if i==3 else max(0,i-1)):02d}"
        item = service.create(ExpenseFields(title=title,category='transport' if i==1 else 'general',claim_amount_cents=cents,expense_date=day))
        for role in roles:
            image=(root.parent/f"{i}-{role}.jpg").read_bytes()
            data=pdf_image(image, role=="itinerary") if role in ("invoice","itinerary") else image
            ext="pdf" if role in ("invoice","itinerary") else "jpg"
            digest=service.store.put(service.store.originals,data)
            name={"payment":"支付回单","invoice":"电子发票","detail":"订单详情","itinerary":"行程单"}[role]
            record=SourceFile(sha256=digest,role=role,format=ext,original_name=f"{title}－{name}.{ext}",
                item_title=title,merchant="示例采购服务",event_date=day,status="parsed",amount_cents=cents,
                order_no="QA-MATERIAL-24500" if i in (2,3) else None,
                paid_amount_cents=cents if role=="payment" else None,
                invoice=InvoiceRecord(invoice_no=f"{i+1:020d}",amount_cents=cents,issue_date=day) if role=="invoice" else None)
            with service.db.transaction(write=True) as db:
                db.execute("INSERT INTO sources VALUES (?, ?, ?)",(digest,role,record.model_dump_json()))
            service.attach(ExpenseAttachment(expense_id=item.id,sha256=digest))
def seed_bundles():
    rows = json.loads((root.parent / "bundles.json").read_text(encoding="utf8"))
    for i,(title,role,cents) in enumerate(rows):
        day = "2026-11-12"
        item = service.create(ExpenseFields(title=title, claim_amount_cents=cents, expense_date=day))
        image = (root.parent / f"bundle-{i}.jpg").read_bytes()
        data = pdf_image(image) if role == "invoice" else image
        digest = service.store.put(service.store.originals,data)
        merchant = ("示例办公采购" if title == "装订" else
                    "示例耗材销售" if role == "invoice" else "示例耗材店")
        ext = "pdf" if role == "invoice" else "jpg"
        f = SourceFile(sha256=digest, original_name=f"{title}-{i}.{ext}", role=role, format=ext, status="parsed",
                       item_title=title, merchant=merchant, amount_cents=cents, event_date=day,
                       order_no=f"QA-BUNDLE-{i:04d}" if role=="payment" else None,
                       invoice=InvoiceRecord(invoice_no=f"{i+100:020d}",amount_cents=cents,issue_date=day) if role=="invoice" else None,
                       paid_amount_cents=cents if role=="payment" else None)
        with service.db.transaction(write=True) as db:
            db.execute("INSERT INTO sources VALUES (?,?,?)",(digest,role,f.model_dump_json()))
        service.attach(ExpenseAttachment(expense_id=item.id,sha256=digest))
        if i == 2:
            (root.parent/"装订发票.pdf").write_bytes(data)
sock=socket.socket()
sock.bind(("127.0.0.1",0))
server=uvicorn.Server(uvicorn.Config(app,log_level="error",access_log=False,proxy_headers=False,timeout_graceful_shutdown=5))
def stop():
    for command in sys.stdin:
        if command.strip() == "seed":
            seed()
        elif command.strip() == "bundles":
            seed_bundles()
        elif command.strip() == "lan-on":
            app.state.listen_lan = True
        elif command.strip() in ("missing-title", "finish-without-title", "finish-title"):
            with service.db.transaction(write=True) as db:
                row = db.execute("SELECT sha256, parse_json FROM sources WHERE json_extract(parse_json, '$.original_name')=?",
                                 ("项目文献印刷－订单详情.jpg",)).fetchone()
                record = json.loads(row["parse_json"])
                record["item_title"] = "项目文献印刷" if command.strip() == "finish-title" else None
                db.execute("UPDATE sources SET parse_json=? WHERE sha256=?", (json.dumps(record), row["sha256"]))
                db.execute("UPDATE recognition_jobs SET status='done' WHERE sha256=? AND title_only AND status IN ('queued','running')",
                           (row["sha256"],))
        elif command.strip() in ("title-only", "recognize"):
            with service.db.transaction(write=True) as db:
                db.execute("UPDATE recognition_jobs SET title_only=? WHERE capture_id='qa-first-device'",
                           (int(command.strip()=="title-only"),))
        else:
            break
    server.should_exit=True
threading.Thread(target=stop,daemon=True).start()
print(sock.getsockname()[1],flush=True)
# Chromium aborts preview requests on route changes. Use a selector loop for this
# socket-only fixture so Windows delivers disconnects before graceful shutdown.
with asyncio.Runner(loop_factory=asyncio.SelectorEventLoop) as runner:
    runner.run(server.serve(sockets=[sock]))
`
function installNative(info) {
  const callbacks=new Map(), events=new Map();let id=0
  window.isTauri=true
  window.__TAURI_EVENT_PLUGIN_INTERNALS__={unregisterListener:(event,id)=>events.get(event)?.delete(id)}
  window.__TAURI_INTERNALS__={
    metadata:{currentWindow:{label:'main'}},
    transformCallback:fn=>{callbacks.set(++id,fn);return id},
    invoke:async(cmd,args)=>{
      if(cmd==='plugin:event|listen'){
        if(!events.has(args.event))events.set(args.event,new Set())
        events.get(args.event).add(args.handler);return args.handler
      }
      if(cmd==='get_export_dir')return window.qaExportDir ?? null
      if(cmd==='pick_export_dir')return window.qaExportDir='示例导出目录'
      if(cmd==='clear_export_dir'){window.qaExportDir=null;return}
      if(cmd==='save_export_file'){
        window.qaSaveCalls=(window.qaSaveCalls||0)+1
        if(window.qaSaveFailure) throw Error('未能保存文件')
        return window.qaSavePath ?? null
      }
      if(cmd==='open_upright_file'){window.qaUpright=args;return}
      if(cmd==='open_original_file'){window.qaOpened=args.digest;return}
      if(cmd==='reveal_path_in_explorer'){window.qaRevealed=args.path;return}
      if(cmd==='plugin:window|is_visible')return true
      if(cmd==='get_desktop_runtime_info')return info
    }
  }
  window.emitVisible=value=>{const name='desktop-window-visible';for(const id of events.get(name)||[])callbacks.get(id)({event:name,id,payload:value})}
}
async function capture() {
  await mkdir(profile)
  chrome=spawn(chromePath,['--headless=new','--disable-extensions','--disable-background-networking','--no-first-run','--no-default-browser-check',
    '--no-proxy-server','--host-resolver-rules=MAP capture.test 127.0.0.1','--remote-debugging-port=0','--user-data-dir='+profile,'about:blank'],{windowsHide:true,stdio:'ignore'})
  let port
  for(let n=0;n<100&&!port;n++){await delay(100);try{port=(await readFile(join(profile,'DevToolsActivePort'),'utf8')).split(/\r?\n/)[0]}catch{}}
  assert.ok(port,'Chromium startup failed')
  const targets=await (await fetch('http://127.0.0.1:'+port+'/json/list')).json()
  socket=new WebSocket(targets.find(t=>t.type==='page').webSocketDebuggerUrl);await once(socket,'open')
  socket.onmessage=({data})=>{
    const r=JSON.parse(data)
    if(r.method==='Runtime.exceptionThrown' || r.method==='Runtime.consoleAPICalled' && r.params.type==='error' || r.method==='Log.entryAdded' && r.params.entry.level==='error') errors.push(r.params)
    const handler=pending.get(r.id);if(!handler)return
    pending.delete(r.id);if(r.error)handler.reject(Error(r.error.message));else handler.resolve(r.result)
  }
  await cdp('Browser.setDownloadBehavior',{behavior:'allow',downloadPath:scratch});await cdp('Page.enable');await cdp('Runtime.enable');await cdp('Log.enable')
  await writeFile(join(scratch,'records.json'),JSON.stringify(records))
  await writeFile(join(scratch,'bundles.json'),JSON.stringify(bundleRows))
  for(const [index,[title,role,cents]] of bundleRows.entries()){
    const data=await evaluate('('+receipt.toString()+')('+[role,title,cents,index+100].map(x=>JSON.stringify(x)).join(',')+')')
    await writeFile(join(scratch,'bundle-'+index+'.jpg'),Buffer.from(data,'base64'))
  }
  for(const [index,[title,cents]] of records.entries()){
    for(const role of ['payment','detail','invoice','itinerary']){
      const data=await evaluate('('+receipt.toString()+')('+[role,title,cents,index].map(x=>JSON.stringify(x)).join(',')+')')
      await writeFile(join(scratch,index+'-'+role+'.jpg'),Buffer.from(data,'base64'))
    }
  }
  server=spawn(join(root,'.venv/Scripts/python.exe'),['-B','-u','-c',fixture],{cwd:root,windowsHide:true,
    env:{...process.env,REIMBURSE_DATA:workspace,PYTHONUTF8:'1'},stdio:['pipe','pipe','inherit']})
  let backendPort
  for await(const line of createInterface({input:server.stdout})){backendPort=Number(line);break}
  assert.ok(backendPort,'Backend startup failed')
  const origin='http://127.0.0.1:'+backendPort
  const localApi=async(path,init)=>{const r=await fetch(origin+'/api'+path,init);assert.ok(r.ok,path+' '+r.status);return r.json()}
  const afterLayout = () => evaluate('new Promise(r=>requestAnimationFrame(()=>requestAnimationFrame(r)))')
  async function nativeStub() {
    const health = await localApi('/health')
    const identity = await localApi('/health',{headers:{'X-Reimburse-Workspace':health.workspace_id}})
    return '(' + installNative.toString() + ')(' + JSON.stringify({backend_url:origin, workspace_id:identity.workspace_id, instance_token:identity.instance_token}) + ')'
  }
  async function viewport(width,height,mobile=false) {
    await cdp('Emulation.setDeviceMetricsOverride',{width,height,deviceScaleFactor:1,mobile})
    await afterLayout()
  }
  async function go(route,ready) {
    const url=origin+'/#'+route
    if (await evaluate('location.href')===url) await cdp('Page.reload')
    else await cdp('Page.navigate',{url})
    await wait(ready)
    await evaluate('Promise.all([document.fonts.ready,...document.getAnimations().map(a=>a.finished.catch(()=>{}))]).then(()=>new Promise(requestAnimationFrame))')
  }
  async function equalEdges(label,selector) {
    const boxes=await evaluate(`Array.from(document.querySelectorAll(${JSON.stringify(selector)}),e=>{
      const {top,bottom,height,width}=e.getBoundingClientRect();return {top,bottom,height,width}
    })`)
    assert.equal(boxes.length,2,label)
    const [a,b]=boxes
    assert.ok(a.height>0 && a.width>0 && b.width>0,label)
    assert.equal(a.top,b.top,label+' top');assert.equal(a.bottom,b.bottom,label+' bottom')
    console.log(label+'  top/bottom delta=0px; height='+a.height+'px')
  }
  async function toolbar(height) {
    const heights=await evaluate(`Array.from(document.querySelector('.library-toolbar').children,e=>e.getBoundingClientRect().height)`)
    assert.ok(heights.length>=3)
    assert.ok(heights.every(h=>h===height),'toolbar heights: '+heights)
    console.log('materials toolbar  '+heights.join('/')+'px')
  }
  async function change(selector,value) {
    await evaluate(`(() => {
      const input=document.querySelector(${JSON.stringify(selector)})
      Object.getOwnPropertyDescriptor(Object.getPrototypeOf(input),'value').set.call(input,${JSON.stringify(value)})
      input.dispatchEvent(new Event(input instanceof HTMLSelectElement?'change':'input',{bubbles:true}))
    })()`)
  }
  async function fonts(selector) {
    await evaluate(`(async()=>{
      document.querySelector(${JSON.stringify(selector)}).scrollIntoView({block:'nearest'})
      await document.fonts.ready
      await new Promise(r=>requestAnimationFrame(()=>requestAnimationFrame(r)))
    })()`)
    await cdp('DOM.enable');await cdp('CSS.enable')
    const {root:doc}=await cdp('DOM.getDocument')
    const {nodeId}=await cdp('DOM.querySelector',{nodeId:doc.nodeId,selector})
    const {fonts}=await cdp('CSS.getPlatformFontsForNode',{nodeId})
    const names=fonts.filter(f=>f.glyphCount).map(f=>f.familyName)
    assert.ok(names.length && !names.some(n=>/simsun|宋体/i.test(n)),selector+' '+names)
    console.log(selector+'  '+names.join(' / '))
  }
  async function pageEdges(panel, fits = false) {
    const geometry=await evaluate(`(() => {
      const workspace=document.querySelector('.workspace'), main=workspace.querySelector('main')
      const style=getComputedStyle(main), box=document.querySelector('${panel}')
      const last=main.lastElementChild.getBoundingClientRect().bottom
      const card=box.closest('.board-list,.review-pane,.library,.inbox-panel')
      return {bottom:card.getBoundingClientRect().bottom,engine:document.querySelector('.engine-card').getBoundingClientRect().bottom,
        overflow:workspace.scrollHeight-workspace.clientHeight, inset:style.paddingBottom,
        sidebarInset:getComputedStyle(document.querySelector('.sidebar')).paddingBottom,
        inner:box.scrollHeight-box.clientHeight, left:style.paddingLeft, right:style.paddingRight,
        extra:workspace.scrollHeight-(last-workspace.getBoundingClientRect().top+workspace.scrollTop+parseFloat(style.paddingBottom))}
    })()`)
    assert.ok(geometry.inner<=1,panel+' 内部无滚动条')
    assert.equal(geometry.left,geometry.right,panel+' 横向内距')
    assert.equal(geometry.inset,geometry.sidebarInset,panel+' 底部内距')
    assert.ok(Math.abs(geometry.extra)<=1,panel+' 页面底部空白')
    if (fits) assert.equal(geometry.overflow,0,panel+' 短内容整页高度')
    if (!geometry.overflow) assert.ok(Math.abs(geometry.bottom-geometry.engine)<=0.5,panel+' 与侧栏底边齐平')
    return geometry.bottom
  }
  async function clearMaterialFilter() {
    await change('[aria-label="搜索材料"]','无匹配材料')
    await wait('document.querySelector(".library-empty button")')
    await click('.library-empty button')
    await wait(allLibraryRows)
  }
  async function appearance() {
    await go('settings?tab=appearance','document.querySelector(".theme-fields:not([disabled]) .preset[aria-pressed=true]")')
    assert.ok(await evaluate('document.querySelector(".recent-presets [data-choice=classic-cobalt]")?.textContent.includes("经典钴蓝")'))
    if (!screenshots.includes('theme-settings.png')) await shot('theme-settings.png',1240,800)
  }
  async function checkScheduledAppearance() {
    const originalTheme = await localApi('/theme')
    const settings = 'document.querySelector(".theme-fields:not([disabled])")'
    const root = 'document.documentElement'
    const start = 'input[aria-label="开始时间"]', end = 'input[aria-label="结束时间"]'
    const stored = async condition => {
      // Observe the completed PUT before opening the theme file again on Windows.
      await wait("window.qaSavedThemes.some(t=>"+condition+")")
      assert.ok(await evaluate("fetch('/api/theme').then(r=>r.json()).then(t=>"+condition+")"))
    }
    await go('settings?tab=appearance',settings)
    const observeWrites=()=>evaluate(`(() => {
      const original=window.fetch;window.qaSavedThemes=[]
      window.fetch=async(url,init)=>{
        const r=await original(url,init)
        if(init?.method==='PUT' && String(url).endsWith('/api/theme') && r.ok) window.qaSavedThemes.push(JSON.parse(init.body))
        return r
      }
    })()`)
    await observeWrites()
    assert.deepEqual(await evaluate('[...document.querySelectorAll(".appearance-toolbar button")].map(b=>b.textContent)'),['浅色','黑夜','跟随系统','定时'])
    assert.equal(await evaluate('document.querySelector(".appearance-toolbar button:nth-child(3)").title'),'跟随 Windows 的浅色或深色外观')
    await click('.appearance-toolbar button:last-child')
    await stored("t.mode==='schedule'")
    await change(start,'')
    await change(end,'22:00')
    await change(start,'22:00')
    await wait('document.querySelector(".dark-period [role=alert]")?.textContent==="开始时间和结束时间须不同"')
    assert.equal((await localApi('/theme')).dark_end,'07:00')
    await change(start,'19:00')
    await stored("t.dark_start==='19:00' && t.dark_end==='22:00'")
    await change(end,'07:00')
    await change(start,'22:00')
    await click('.theme-head button')
    await click('.theme-picker [data-choice=custom]')
    await stored("t.preset==='custom' && t.dark_start==='22:00' && t.dark_end==='07:00'")
    const cache=await evaluate("JSON.parse(localStorage.getItem('reimburse.appearance'))")
    assert.equal(cache.dark_start,'22:00');assert.equal(cache.dark_end,'07:00')

    // Observe the bootstrap palette before the provider has its settings response.
    // Drive the local clock and native visibility independently of the machine running QA.
    function installClock() {
      const RealDate=Date, realFetch=window.fetch
      window.qaTime=[22,0,0,0]
      window.Date=class extends RealDate {
        constructor(...args) {super(...(args.length ? args : [2026,11,3,...window.qaTime]))}
      }
      window.qaThemeWrites=0
      window.fetch=(url,init)=>{
        if (new URL(url,location.href).pathname==='/api/theme') {
          if (init?.method==='PUT') window.qaThemeWrites++
          else window.qaFirstPaint ??= [document.documentElement.dataset.mode, document.documentElement.style.getPropertyValue('--custom-color')]
        }
        return realFetch(url,init)
      }
    }
    const {identifier}=await cdp('Page.addScriptToEvaluateOnNewDocument',{source:await nativeStub()+';('+installClock.toString()+')()'})
    await cdp('Page.reload')
    await wait('window.qaFirstPaint && '+settings)
    assert.deepEqual(await evaluate('window.qaFirstPaint'),['dark',cache.custom_accent])
    assert.deepEqual(await evaluate('['+root+'.dataset.mode,'+root+'.style.getPropertyValue("--custom-color")]'),['dark',cache.custom_accent])
    await evaluate("window.emitVisible(false);window.qaTime=[7,0,0,0];window.dispatchEvent(new Event('focus'))")
    await afterLayout()
    assert.equal(await evaluate(root+'.dataset.mode'),'dark')
    await evaluate('window.emitVisible(true)')
    await wait(root+'.dataset.mode==="light"')
    // A real one-shot timeout crosses 22:00 after a simulated local clock adjustment.
    await evaluate("window.qaTime=[21,59,59,850];window.dispatchEvent(new Event('focus'));window.qaTime=[22,0,0,0]")
    await wait(root+'.dataset.mode==="dark"')
    assert.equal(await evaluate('window.qaThemeWrites'),0)
    await evaluate("window.qaTime=[12,0,0,0];window.dispatchEvent(new Event('focus'))")
    await wait(root+'.dataset.mode==="light"')
    await observeWrites()
    await click('[data-choice=warm-craft]')
    await shot('theme-settings.png',1240,800)
    await evaluate("window.dispatchEvent(new KeyboardEvent('keydown',{key:'D',ctrlKey:true,shiftKey:true,bubbles:true}))")
    await stored("t.mode==='dark' && t.dark_start==='22:00' && t.dark_end==='07:00'")
    assert.equal(await evaluate('document.querySelector(".dark-period")'),null)
    await cdp('Page.removeScriptToEvaluateOnNewDocument',{identifier})
    await localApi('/theme',{method:'PUT',headers:{'Content-Type':'application/json'},body:JSON.stringify(originalTheme)})
    await cdp('Page.reload')
    await wait('!window.qaTime && '+settings)
    console.log('schedule: invalid draft preserved; cold/React dark palette identical; tray restore 07:00 light; minute boundary 22:00 dark; automatic theme writes=0')
  }
  async function checkLibraryTitles() {
    const file=(await localApi('/files')).find(f=>f.original_name==='项目文献印刷－订单详情.jpg')
    const source='/api/files/'+file.sha256+'?include_title_job=true'
    const snapshot=condition=>wait('fetch('+JSON.stringify(source)+').then(r=>r.json()).then(s=>'+condition+')')
    server.stdin.write('missing-title\n')
    await snapshot('s.file.item_title===null')
    await evaluate("window.dispatchEvent(new Event('workspace-sync'))")
    await go('materials','document.querySelector(".product-name-action") && '+allLibraryRows)
    for (const [width,height] of [[1240,800],[1024,768],[390,844]]) {
      await viewport(width,height,width===390)
      const rows=await evaluate(`[...document.querySelectorAll('.library-row')].map(row=>{
        const box=sel=>row.querySelector(sel).getBoundingClientRect()
        return {right:box('.file-meta b').right, actions:box('.actions').left, info:box('.file-info').left,
          check:box('.check-row').left, amount:box('.file-meta').right, overflow:row.scrollWidth-row.clientWidth,
          tracks:getComputedStyle(row).gridTemplateColumns.split(' ').length}
      })`)
      const edges=rows.map(row=>row.right)
      assert.equal(Math.max(...edges)-Math.min(...edges),0,'amount alignment @'+width)
      assert.ok(rows.every(row=>row.overflow===0 && row.tracks===(width===1240?4:3)))
      for (const row of rows) {
        if(width===1240) assert.ok(row.actions>row.amount)
        else assert.equal(row.actions,width===390?row.check:row.info)
      }
      if(width===390) assert.equal(await evaluate(`[...document.querySelectorAll('.library-row :is(button,select,a),.library-row>.check-row')].filter(e=>{
        const r=e.getBoundingClientRect();return r.width>0 && (r.width<44 || r.height<44)
      }).length`),0)
      await shot('materials-'+width+'.png',width,height)
      console.log(width+'px library: '+rows.length+' rows; amount right='+edges[0]+'px; delta=0px')
    }
    await viewport(1240,800)
    const action='.product-name-action'
    await evaluate(`(() => {
      const original=window.fetch;window.qaTitlePosts=0;window.qaFail=true
      window.fetch=async(url,init)=>{
        if (init?.method!=='POST' || !String(url).endsWith('/reprocess?title_only=true')) return original(url,init)
        window.qaTitlePosts++
        if (window.qaFail) throw new Error('simulated connection failure')
        const response=await original(url,init)
        if(window.qaHold) await new Promise(resolve=>window.qaRelease=resolve)
        return response
      }
    })()`)
    await click(action)
    await wait('document.querySelector(".toast") && !document.querySelector(".product-name-action").disabled')
    await click('.toast button')
    await evaluate('window.qaFail=false')
    await click(action)
    await snapshot('s.active')
    await wait('document.querySelector(".product-name-action:disabled")?.textContent==="识别中…"')
    server.stdin.write('finish-without-title\n')
    await wait('document.querySelector(".product-name-action:not(:disabled)")?.textContent==="补识别商品名"')
    await evaluate('window.qaTitlePosts=0;window.qaHold=true;{const b=document.querySelector(".product-name-action");b.click();b.click()}')
    await wait('window.qaRelease && document.querySelector(".product-name-action:disabled")')
    server.stdin.write('finish-title\n')
    await snapshot('!s.active && s.file.item_title==="项目文献印刷"')
    await evaluate('window.qaRelease()')
    await wait('!document.querySelector(".product-name-action") && [...document.querySelectorAll(".library-row")].some(row=>row.querySelector(".file-info strong").textContent==="项目文献印刷" && row.textContent.includes("订单详情"))')
    assert.equal(await evaluate('window.qaTitlePosts'),1)
    assert.equal(await evaluate('!!document.querySelector(".toast")'),false)
    console.log('title job: submission failure recovered, empty result retryable; fast completion updated row; double click POSTs=1')
  }
  async function seedLongList() {
    for(let i=0;i<24;i++){
      await localApi('/expenses',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({title:'差旅核对 '+(i+1),claim_amount_cents:1000+i})})
    }
    await evaluate("window.dispatchEvent(new Event('workspace-sync'))")
  }
  const setLan=listen_lan=>localApi('/settings',{method:'PATCH',headers:{'Content-Type':'application/json'},body:JSON.stringify({desktop:{listen_lan}})})
  const focusInbox=()=>evaluate("window.dispatchEvent(new Event('focus'))")
  const status=message=>wait('document.querySelector(".inbox-status")?.textContent.includes('+JSON.stringify(message)+')')
  const inboxEmptyText=()=>evaluate('document.querySelector(".inbox-panel .empty-state p")?.textContent')
  const beforePairing='手机完成配对后，上传的材料会显示在这里。'
  const afterPairing='手机上传的材料会自动显示在这里。'
  const inboxPanelTop=()=>evaluate('document.querySelector(".inbox-panel").getBoundingClientRect().top')
  async function inboxStateShot(name,offTop) {
    await pageEdges('.inbox-panel',true)
    const top=await inboxPanelTop()
    assert.equal(top,offTop,name+' panel top vs inbox-off')
    console.log(name+' top='+top+'px, inbox-off top='+offTop+'px')
    if (!inboxStatesOnly || name==='inbox-ready' || name==='inbox-error') await shot(name+'.png',1240,800)
  }
  async function inboxOff() {
    await go('inbox','document.querySelector(".inbox-status a")?.textContent==="前往开启"')
    await pageEdges('.inbox-panel',true)
    assert.equal(await evaluate('document.querySelector(".inbox-panel .empty-state strong")?.textContent'),'暂无手机来件')
    assert.equal(await inboxEmptyText(),beforePairing)
    assert.equal(await evaluate('getComputedStyle(document.querySelector(".inbox-panel>.section-head")).borderBottomWidth'),'1px')
    await shot('inbox-off.png',1240,800)
    assert.equal(await evaluate('document.querySelectorAll(".capture-controls,.capture-settings-link").length'),0)
    return inboxPanelTop()
  }
  async function pairedInbox(offTop) {
    await setLan(true)
    if (!emptyStatesOnly) {
      await focusInbox();await status('局域网接收已保存，重启后生效')
      assert.equal(await evaluate('document.querySelector(".inbox-status a")'),null)
      assert.equal(await inboxEmptyText(),beforePairing)
      await inboxStateShot('inbox-restart',offTop)
    }
    server.stdin.write('lan-on\n')
    await wait("fetch('/api/settings/runtime').then(r=>r.json()).then(r=>r.listen_lan)")
    if (!emptyStatesOnly) {
      await focusInbox();await status('配对手机')
      assert.equal(await inboxEmptyText(),beforePairing)
      await inboxStateShot('inbox-pair',offTop)
    }
    const device=await localApi('/devices',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({name:'快照测试设备'})})
    if (!emptyStatesOnly) {
      await focusInbox();await status('继续配对')
      assert.equal(await inboxEmptyText(),beforePairing)
      await inboxStateShot('inbox-continue',offTop)
    }
    await localApi('/expenses',{headers:{'X-Device-Token':device.token}})
    await focusInbox();await status('局域网接收已开启')
    assert.equal(await evaluate('document.querySelector(".inbox-status a")'),null)
    assert.equal(await evaluate('document.querySelector(".inbox-address").textContent'),'http://192.0.2.8:'+backendPort+'/capture')
    assert.equal(await inboxEmptyText(),afterPairing)
    await inboxStateShot('inbox-ready',offTop)
    return device
  }
  async function inboxReadError(offTop) {
    // Fail the next scheduled list read after the successful empty response.
    await evaluate(`(() => {
      const fetch=window.fetch
      window.fetch=(url,init)=>url==='/api/captures?origin=device'
        ? Promise.reject(new TypeError('Failed to fetch')) : fetch(url,init)
      window.restoreInboxFetch=()=>{window.fetch=fetch;delete window.restoreInboxFetch}
    })()`)
    try {
      await wait('document.querySelector(".inbox-status button")?.textContent==="重试"')
      await status('无法连接本地服务，请检查连接后重试')
      assert.equal(await evaluate('document.querySelector(".inbox-panel .empty-state strong")?.textContent'),'暂时无法读取收件')
      assert.equal(await evaluate('document.querySelectorAll(".inbox-panel :is(p,button,a),.inbox-status span,.inbox-status a").length'),0)
      await inboxStateShot('inbox-error',offTop)
    } finally {
      await evaluate('window.restoreInboxFetch()')
    }
    await click('.inbox-status button')
    await status('局域网接收已开启')
    assert.equal(await inboxEmptyText(),afterPairing)
  }
  async function about() {
    await go('settings?tab=about','document.querySelector(".data-path")?.textContent.endsWith("报销工作区")')
    assert.equal(await evaluate('document.querySelector(".data-path").textContent'),workspace)
    const settingsEdges=await evaluate(`(() => {
      const main=document.querySelector('main'), style=getComputedStyle(main), m=main.getBoundingClientRect()
      const card=document.querySelector('.about-card').getBoundingClientRect()
      const heading=document.querySelector('.settings-page .page-heading').getBoundingClientRect()
      return {left:card.left-(m.left+parseFloat(style.paddingLeft)), right:(m.right-parseFloat(style.paddingRight))-card.right, headingHeight:heading.height}
    })()`)
    assert.ok(Math.abs(settingsEdges.left)<=0.5 && Math.abs(settingsEdges.right)<=0.5, 'settings card aligns with main horizontal inset: '+JSON.stringify(settingsEdges))
    assert.ok(settingsEdges.headingHeight>=42, 'settings heading height matches workspace pages')
    await fonts('.data-path')
    await evaluate(`document.querySelector(".data-path").textContent = ${JSON.stringify('…\\' + basename(workspace))}`)
    await shot('settings-about.png',1240,800)
  }
  const boardCards='.workbench>.board-list,.workbench>.review-pane'
  async function longBoardLayout() {
    await seedLongList()
    await go('board','document.querySelectorAll(".board-rows tbody tr").length===29')
    for (const [width,height] of [[1240,800],[1024,768],[960,640],[960,720],[960,820]]) {
      await viewport(width,height)
      await pageEdges('.board-rows')
      assert.ok(await evaluate('document.querySelector(".workspace").scrollHeight>document.querySelector(".workspace").clientHeight'))
      if(width>=1024) await equalEdges('board at '+width,boardCards)
      else assert.equal(await evaluate('!!document.querySelector(".workbench .review-pane")'),false)
      if(width===960 && height===640 && !layoutOnly) await shot('board-960.png',960,640)
    }
  }
  await viewport(1240,800)
  await cdp('Emulation.setEmulatedMedia',{features:[{name:'prefers-color-scheme',value:'light'}]})
  if (aboutOnly) return about()
  await go('board','document.querySelector(".board-list .empty-state") && document.querySelector(".review-empty")')
  const headingButtons='.page-heading .actions button'
  assert.deepEqual(await evaluate('[...document.querySelectorAll('+JSON.stringify(headingButtons)+')].map(b=>b.textContent)'),
    ['导出报销包'])
  if (!inboxStatesOnly && !appearanceMaterialsOnly && !reviewOnly) {
    assert.equal(await evaluate('document.querySelector(".board-list .empty-state strong")?.textContent'),'暂无报销事项')
    assert.equal(await evaluate('document.querySelector(".board-list .empty-state p")?.textContent'),'拖入报销材料可自动创建草稿，也可点击「新建事项」。')
    assert.equal(await evaluate('document.querySelectorAll(".board-list :is(table,.table-foot,.list-tools,.export),.workspace-path").length'),0)
    await pageEdges('.board-list',true)
    await equalEdges('board empty',boardCards)
    if (!layoutOnly) await shot('board-empty.png',1240,800)
    await go('materials','document.querySelector(".library-empty strong")?.textContent==="暂无材料"')
    assert.equal(await evaluate('document.querySelector(".library-empty p")?.textContent'),'拖入或选择 PDF、OFD、XML 或图片后，可在这里查看原件。')
    assert.ok(await evaluate('document.querySelector(".library-empty").getBoundingClientRect().height>=180'))
    await toolbar(34)
    const libraryBottom=await pageEdges('.library',true)
    await shot('materials-empty.png',1240,800)
    if (layoutOnly) {
      await about()
      assert.equal(await evaluate('getComputedStyle(document.querySelector("main")).paddingBottom'),'32px')
      const engineBottom=await evaluate('document.querySelector(".engine-card").getBoundingClientRect().bottom')
      assert.ok(Math.abs(engineBottom-libraryBottom)<=0.5,'settings engine vs materials panel bottom')
      console.log(`1240x800 settings engine bottom=${engineBottom}px, main bottom padding=32px`)
    }
  }
  if (!focusedRun) {
    await viewport(390,844,true)
    await toolbar(44)
    assert.ok(await evaluate('document.documentElement.scrollWidth===innerWidth'))
    await viewport(1240,800)
  }

  server.stdin.write('seed\n')
  await wait(`fetch('/api/expenses').then(r=>r.json()).then(rows=>rows.length===${records.length})`)
  // The final original is attached after its expense is created.
  await wait("fetch('/api/files').then(r=>r.json()).then(files=>files.length==="+fileCount+")")
  await wait("fetch('/api/expenses').then(r=>r.json()).then(rows=>rows.at(-1)?.attachments.length===3)")
  await evaluate("window.dispatchEvent(new Event('workspace-sync'))")
  if (appearanceMaterialsOnly || !focusedRun) {
    await checkScheduledAppearance()
    await checkLibraryTitles()
    if (appearanceMaterialsOnly) return
  }
  if (emptyStatesOnly || inboxStatesOnly) {
    if (!inboxStatesOnly) {
      await appearance()
      await go('materials',allLibraryRows)
      await clearMaterialFilter()
    }
    await seedLongList()
    const offTop=await inboxOff()
    await pairedInbox(offTop)
    await inboxReadError(offTop)
    return
  }
  await go('board','document.querySelector(".inline-original img")?.naturalWidth && document.querySelector(".inline-original iframe")')
  await click('.suggestions-toggle')
  await wait('document.querySelector(".bundle-card .bundle-compare")')
  assert.equal(await evaluate('document.querySelector(".bundle-heading h3").textContent'),'同笔交易归集')
  const compare='.bundle-card .bundle-compare'
  assert.equal(await evaluate('document.querySelectorAll(".bundle-compare .bundle-evidence").length'),2)
  const previewButtons=compare+' .bundle-original button[aria-label="查看原件"]'
  const previewCount=await evaluate('document.querySelectorAll('+JSON.stringify(previewButtons)+').length')
  assert.equal(previewCount,3)
  for (let i=0;i<previewCount;i++) {
    const label=await evaluate(`(() => {
      const button=document.querySelectorAll(${JSON.stringify(previewButtons)})[${i}]
      button.click()
      return button.previousElementSibling.textContent.split(' · ')[1]
    })()`)
    await wait('document.querySelector("dialog[open] h2")?.textContent==='+JSON.stringify(label))
    await wait(label.endsWith('.pdf') ? 'document.querySelector("dialog iframe")?.src.endsWith("&view=FitH")'
      : 'document.querySelector("dialog img")?.naturalWidth>0')
    await click('dialog .modal-head button')
  }
  await afterLayout()
  await pageEdges('.board-rows')
  await equalEdges('board expanded suggestion',boardCards)
  if (!layoutOnly) await shot('board-suggestion.png',1240,800)
  while(await evaluate('!!document.querySelector(".bundle-card")')) {
    await clickText('.bundle-card button','不是同一组')
    await wait('!document.querySelector(".bundle-card button:disabled.btn")')
  }
  await afterLayout()
  await pageEdges('.board-rows')
  await pageEdges('.board-list')
  await equalEdges('board populated',boardCards)
  if (!layoutOnly) {
    await shot('warm-craft-light.png',1240,800)
    await click('[aria-label="切换明暗"]')
    await wait('document.documentElement.dataset.mode==="dark"')
    await shot('warm-craft-dark.png',1240,800)
    await click('[aria-label="切换明暗"]')
    await wait('document.documentElement.dataset.mode==="light"')
  }
  const deletionBody = `Array.from(document.querySelectorAll('dialog[open]')).find(d=>d.querySelector('h2')?.textContent==='删除报销事项')?.querySelector('.form-body')`
  async function checkSlots(transport=false) {
    const roles=transport?['invoice','itinerary','payment']:['payment','detail','invoice']
    await wait("document.querySelector('.evidence-slot')?.dataset.role==="+JSON.stringify(roles[0]))
    await wait("document.querySelector('.evidence-slot[data-role=invoice] iframe')?.src.endsWith('&view=Fit')")
    const slots=await evaluate(`Array.from(document.querySelectorAll('.evidence-slot'),slot=>{
      const {x,y,right}=slot.getBoundingClientRect()
      const frame=slot.querySelector('.inline-original,.evidence-missing')
      return {x,y,right,role:slot.dataset.role,height:frame.offsetHeight,missing:frame.matches('.evidence-missing')}
    })`)
    assert.deepEqual(slots.slice(0,3).map(s=>s.role),roles)
    const [invoice,left,right]=transport?slots:[slots[2],slots[0],slots[1]]
    assert.ok(left.right<right.x && left.y===right.y && left.x===invoice.x && right.right===invoice.right)
    assert.ok(transport?invoice.y<left.y:invoice.y>left.y)
    const wideBoard=await evaluate("!!document.querySelector('.workbench .review-pane') && innerWidth===1240")
    for(const s of slots) {
      if (s.missing) assert.ok(s.height>=32)
      else if (wideBoard) assert.equal(s.height,s.role==='invoice'?144:140)
      else assert.ok(s.height>=104 && s.height<=124)
    }
    if(transport)assert.ok(right.missing)
    console.log('review slots '+await evaluate('innerWidth')+'px '+roles.join('/')+' heights='+slots.map(s=>s.height))
  }
  async function invoiceFrame() {
    await evaluate("document.querySelector('[data-role=invoice] iframe').closest('.inline-original').scrollIntoView({block:'center'})")
    await afterLayout()
    assert.ok(await evaluate(`(() => {
      const f=document.querySelector('[data-role=invoice] iframe').getBoundingClientRect()
      const b=document.querySelector('.review-body').getBoundingClientRect()
      return f.top>=Math.max(0,b.top) && f.bottom<=Math.min(innerHeight,b.bottom)
    })()`))
    await captureFrame()
  }
  async function boardToolbar() {
    await equalEdges('review and selection footers','.workbench .table-foot,.review-actions')
    const [details,remove]=await evaluate(`Array.from(document.querySelectorAll('.review-actions button'),b=>{
      const {x,right,width,height}=b.getBoundingClientRect()
      return {x,right,width,height,label:b.textContent,disabled:b.disabled}
    })`)
    assert.deepEqual([details.label,remove.label],['事项详情','删除事项'])
    assert.ok(!details.disabled && !remove.disabled && Math.abs(details.width-remove.width)<=1/64)
    assert.deepEqual([details.height,remove.height,remove.x-details.right],[32,32,8])
    console.log('review actions '+details.width+'/'+remove.width+'px, height=32px, gap=8px')
    assert.ok(await evaluate(`(() => {
      const bar=document.querySelector('.review-bar'), count=bar.querySelector('small')
      return !bar.querySelector('select') && !!document.querySelector('.review-heading button[aria-haspopup=menu]') &&
        count.getBoundingClientRect().right<=bar.getBoundingClientRect().right && count.scrollWidth<=count.clientWidth
    })()`),'progress label and count must fit')
    assert.ok(await evaluate(`[...document.querySelectorAll('.board-list :is(.list-tools,.section-head,.table-foot)')].every(t=>
      t.scrollWidth<=t.clientWidth && [...t.children].every(c=>!c.getClientRects().length ||
        c.getBoundingClientRect().right<=t.getBoundingClientRect().right+1))`))
  }
  async function reviewShot(filename,width,height) {
    await viewport(width,height)
    await evaluate(`(() => {
      document.querySelector('.toast [aria-label="关闭提示"]')?.click()
      const workspace=document.querySelector('.workspace'), card=document.querySelector('.review-pane').getBoundingClientRect()
      workspace.scrollTop+=card.top-workspace.getBoundingClientRect().top-(workspace.clientHeight-card.height)/2
    })()`)
    await afterLayout()
    await shot(filename,width,height)
  }
  await checkSlots();await boardToolbar();await invoiceFrame()
  await reviewShot('board-invoice-1240.png',1240,860)
  await viewport(1024,768)
  await checkSlots();await boardToolbar();await invoiceFrame()
  await evaluate('document.querySelector(".review-body").scrollTop=0')
  await pageEdges('.board-list')
  await equalEdges('1024x768 board populated',boardCards)
  await reviewShot('board-1024.png',1024,768)
  await viewport(1240,800)
  await change('[aria-label="搜索事项"]',records[1][0])
  await checkSlots(true);await invoiceFrame()
  await clickText('.status-cell .reason-issue','缺出行事由')
  await wait('document.querySelector(".reason-form") && document.querySelector("dialog .primary").disabled')
  await change('.reason-form textarea','市内调研走访')
  await clickText('dialog .modal-foot button','保存')
  await wait('!document.querySelector("dialog[open],.status-cell .reason-issue") && Array.from(document.querySelectorAll(".evidence-slot[data-role=itinerary] button")).some(b=>b.textContent==="查看事由文件")')
  const trip=(await localApi('/expenses')).find(i=>i.title===records[1][0])
  assert.equal(trip.reason,'市内调研走访')
  assert.deepEqual(trip.status.missing,[])
  // The scanned itinerary fills the page, so its annotated copy needs an appendix.
  assert.equal(trip.attachments.filter(a=>a.derived?.mode==='appendix').length,1)
  assert.equal(await evaluate('document.querySelector(".status-cell .badge").textContent'),'待核对')
  await evaluate('document.querySelector(".review-body").scrollTop=0');await afterLayout()
  await reviewShot('board-transport.png',1240,860)
  await viewport(1024,768);await checkSlots(true);await boardToolbar()
  await viewport(1240,800)
  await change('[aria-label="搜索事项"]','')
  if (layoutOnly) {
    await go('materials',allLibraryRows)
    await pageEdges('.library')
    await viewport(1240,800)
    await longBoardLayout()
    await viewport(1240,800)
    await inboxOff()
    await viewport(1024,768)
    await pageEdges('.inbox-panel')
    return
  }
  await clickText(headingButtons,'导出报销包')
  await wait('document.querySelector("dialog .export-range")')
  assert.deepEqual(await evaluate('[...document.querySelectorAll(".export-range input:checked")].map(e=>e.parentElement.textContent.split(" · ")[0]).sort()'),
    [records[0][0],records.at(-1)[0]].sort())
  await clickText('dialog .modal-foot button','取消')
  await change('[aria-label="搜索事项"]',records.at(-1)[0])
  await wait('document.querySelectorAll(".expense-table tbody tr").length===1')
  await equalEdges('board one visible item',boardCards)
  await click('.expense-table tbody input')
  assert.equal(await evaluate('document.querySelector(".page-heading .primary").textContent'),'导出所选（1）')
  await change('[aria-label="搜索事项"]','无匹配事项')
  await wait('document.querySelector(".board-list .empty-state button") && document.querySelector(".table-foot > span")?.textContent==="已选 1 项，其中 1 项不在当前列表"')
  await click('.board-list .empty-state button')
  await wait('document.querySelectorAll(".expense-table tbody tr").length===5')
  await evaluate('window.dispatchEvent(new KeyboardEvent("keydown",{ctrlKey:true,key:"k",bubbles:true}))')
  await wait('document.activeElement===document.querySelector(".command-search input") && !!document.activeElement.closest("dialog")')
  await change('.command-search input','导出')
  assert.equal(await evaluate('document.querySelector(".command-results button span")?.textContent'),'导出所选')
  await change('.command-search input','00000000000000000005')
  await click('.command-results button')
  await wait('document.querySelectorAll(".library-row").length===1 && document.querySelector(".library-row .number")?.textContent==="00000000000000000005"')
  await click('.library-row input[type=checkbox]')
  await toolbar(34)
  await clearMaterialFilter()

  const [expense]=await localApi('/expenses')
  await go('expense/'+expense.id,'document.querySelector(".detail-workbench .evidence-grid")')
  assert.equal(await evaluate('document.querySelectorAll(".detail-workbench :is(.review-heading,.review-roles,.review-actions)").length'),0)
  await checkSlots();await invoiceFrame()
  await shot('detail-invoice.png',1240,800)
  await click('.evidence-slot[data-role=invoice] .inline-original')
  await wait("document.querySelector('dialog .original-lightbox iframe')?.src.endsWith('&view=FitH')")
  await click('dialog button[aria-label="关闭"]')
  assert.equal(await evaluate("document.querySelectorAll('.detail-main .page-heading .progress-control').length"),1)
  async function exportDialog() {
    await wait('document.querySelector("dialog[open] .modal-head h2")?.textContent==="标记为已提交？"')
    const copy=await evaluate('document.querySelector("dialog .form-body").textContent')
    assert.ok(copy.includes('1 笔未提交事项') && !copy.includes('打开所在目录'),copy)
    assert.equal(await evaluate('document.activeElement.textContent'),'暂不标记')
  }
  async function submitExport() {
    assert.equal((await localApi('/expenses/'+expense.id)).progress,'unsubmitted')
    await clickText('dialog .modal-foot button','标记为已提交')
    await wait("!document.querySelector('dialog[open]') && document.querySelector('.detail-summary .badge')?.textContent==='已提交' && document.querySelector('.toast')?.textContent.includes('已标记 1 笔为已提交')")
  }
  await click('.detail-main .page-heading .btn.primary')
  await exportDialog()
  await submitExport()
  await wait('!document.querySelector(".toast")')
  await go('board','document.querySelector(".board-list .list-tools")')
  await change('[aria-label="按报销进度筛选"]','submitted')
  await wait("document.querySelectorAll('.expense-table tbody tr').length===1 && document.querySelector('.table-foot > .text-button:last-child')?.disabled")
  await click('.expense-table tbody input')
  await boardToolbar()
  assert.equal(await evaluate('document.querySelector(".review-amount button")'),null)
  await reviewShot('board-submitted.png',1240,860)
  await click('.review-actions .danger')
  await wait(deletionBody+"?.textContent.includes('1 项已提交或已报销')")
  await clickText('dialog .modal-foot button','取消')
  if (reviewOnly) return
  await viewport(1240,800)
  await click('.evidence-slot[data-role=payment] .inline-original')
  await wait("document.querySelector('.preview-controls fieldset:enabled') && document.querySelector('.preview-status')?.textContent.includes('受保护')")
  await clickText('.preview-controls button','向左旋转')
  assert.deepEqual(await evaluate("[...document.querySelectorAll('.preview-controls button')].map(b=>b.textContent)"),['向左旋转','向右旋转'])
  await click('dialog button[aria-label="关闭"]')
  await change('.table-foot .progress-control','标记已报销')
  await click('dialog .modal-foot .primary')
  await wait("!document.querySelector('dialog[open]') && !!document.querySelector('.board-list .empty-state')")
  await go('expense/'+expense.id,'document.querySelector(".detail-summary .badge")?.textContent==="已报销"')
  async function transition(label,status) {
    await change('.detail-main .progress-control',label)
    await click('dialog .modal-foot .primary')
    await wait("!document.querySelector('dialog[open]') && document.querySelector('.detail-summary .badge')?.textContent==="+JSON.stringify(status))
  }
  await transition('撤销到账','已提交')
  await transition('撤回未提交','可申报')
  await go('settings/phone','document.querySelector(".setting-tabs button[aria-pressed=true]")?.textContent==="手机与网络" && document.querySelector(".capture-card")')
  await shot('settings-network.png',1240,800)
  await about()
  await go('settings?tab=backup','document.querySelector(".restore-guide")')
  await click('.restore-guide summary')
  await fonts('.restore-command code')
  await shot('settings-backup.png',1240,800)
  await go('settings?tab=models','document.querySelectorAll(".model-card").length===2')
  async function modelLayout(stacked) {
    const [a,b]=await evaluate(`Array.from(document.querySelectorAll('.settings-grid>.model-card'),card=>{
      const {top,bottom,left,right}=card.getBoundingClientRect();return {top,bottom,left,right}
    })`)
    if (stacked) assert.ok(a.left===b.left && b.top>=a.bottom,'stack model cards')
    else assert.ok(a.top===b.top && b.left>=a.right,'top-align model cards')
  }
  await modelLayout(false)
  await shot('settings-models.png',1240,800)
  const modelCards='.settings-grid>.model-card'
  for (const id of ['vision-options','text-model-options']) {
    const panel='#'+id
    await click('[aria-controls="'+id+'"]')
    assert.deepEqual(await evaluate(`[...document.querySelectorAll('${panel} [name=api_protocol] option')].map(o=>o.value)`),
      ['chat_completions','responses'])
    const base='https://model.example.test/v1'
    await change(panel+' [name=base_url]',base)
    for (const [protocol,path] of [['chat_completions','chat/completions'],['responses','responses']]) {
      await change(panel+' [name=api_protocol]',protocol)
      await wait(`document.querySelector('${panel} output')?.textContent===${JSON.stringify(base+'/'+path)}`)
    }
    await click(panel+' details summary')
    await change(panel+' [name=proxy_url]','http://127.0.0.1:8080')
    await click(panel+' details input[role=switch]')
    assert.ok(await evaluate(`document.querySelector('${panel} details input[role=switch]').checked`))
  }
  async function modelWidths() {
    assert.deepEqual(await evaluate(`[...document.querySelectorAll('${modelCards}')].map(card=>
      Math.max(...[card,...card.querySelectorAll('fieldset,.model-fields,details')].map(e=>e.scrollWidth-e.clientWidth)))`),[0,0])
  }
  await modelWidths()
  await modelLayout(false)
  await viewport(1024,768)
  await modelWidths()
  await modelLayout(true)
  await shot('settings-models-1024.png',1024,768)
  await viewport(1240,800)
  await appearance()

  const fixed=['warm-craft','classic-cobalt','slate-mist','graphite-gray']
  const cardOrder=()=>evaluate('Array.from(document.querySelectorAll(".recent-presets button"),e=>e.dataset.choice)')
  assert.deepEqual(await cardOrder(),fixed)
  await click('.theme-head button')
  const picker=await evaluate(`[...document.querySelectorAll('.theme-picker .preset')].map(b=>({
    id:b.dataset.choice,top:b.getBoundingClientRect().top,left:b.getBoundingClientRect().left
  }))`)
  assert.deepEqual(picker.map(c=>c.id),['tomori-mist','anon-sakura','rana-matcha','soyo-amber','taki-indigo','custom'])
  assert.equal(new Set(picker.map(c=>c.top)).size,2)
  assert.equal(new Set(picker.map(c=>c.left)).size,3)
  await shot('theme-more.png',1240,800)
  await click('.theme-picker [data-choice=custom]')
  await wait('document.querySelector(".theme-head button")?.textContent==="当前：自定义强调色" && document.querySelector(".custom-accent input[type=color]")?.value==="#7ab3a6"')
  await go('board','document.querySelector(".metric.total") && document.documentElement.dataset.preset==="custom"')
  const mint=await evaluate(`(() => {
    const style=sel=>getComputedStyle(document.querySelector(sel))
    const btn=style('.page-heading .btn.primary'), nav=style('.nav-item.selected'), total=style('.metric.total')
    return {button:[btn.color,btn.backgroundColor],nav:[nav.color,nav.backgroundColor],
      money:style('.big-money').color,gradient:total.backgroundImage}
  })()`)
  const luminance=rgb=>{
    const [r,g,b]=rgb.match(/[\d.]+/g).map(v=>Number(v)/255).map(v=>v<=.04045?v/12.92:((v+.055)/1.055)**2.4)
    return .2126*r+.7152*g+.0722*b
  }
  const ratio=(a,b)=>{const x=luminance(a),y=luminance(b);return (Math.max(x,y)+.05)/(Math.min(x,y)+.05)}
  assert.equal(mint.button[1],'rgb(122, 179, 166)')
  const stops=mint.gradient.match(/rgb\([^)]+\)/g)
  assert.ok(stops?.includes(mint.button[1]),mint.gradient)
  const ratios=[ratio(...mint.button),ratio(...mint.nav),...stops.map(color=>ratio(mint.money,color))]
  assert.ok(ratios.every(r=>r>=4.5),JSON.stringify(mint))
  console.log('mint rendered contrast (button/nav/amount gradient stops): '+ratios.map(r=>r.toFixed(2)).join('/'))
  await shot('theme-mint-board.png',1240,800)
  await go('settings?tab=appearance','document.querySelector(".custom-accent")')
  await click('.theme-head button')
  await click('.theme-picker [data-choice=anon-sakura]')
  await wait('document.querySelector(".theme-head button").textContent==="当前：千早爱音"')
  assert.deepEqual(await cardOrder(),fixed)
  assert.equal(await evaluate('document.querySelectorAll(".recent-presets [aria-pressed=true],.title-brand img").length'),0)
  assert.ok(await evaluate('document.querySelector(".title-brand svg").getBoundingClientRect().width===20 && !!document.querySelector(".app-icon-row img")'))
  await shot('theme-member.png',1240,800)
  await click('.recent-presets [data-choice=warm-craft]')

  await longBoardLayout()
  await viewport(1240,800)
  const offTop=await inboxOff()
  function pasteSamples(selector) {
    return evaluate(`(() => {
      const target=document.querySelector(${JSON.stringify(selector)})
      const paste=data=>target.dispatchEvent(new ClipboardEvent('paste',{clipboardData:data,bubbles:true,cancelable:true}))
      const text=new DataTransfer();text.setData('text/plain','手机快传')
      const image=new DataTransfer();image.items.add(new File(['sample'],'sample.png',{type:'image/png'}))
      const fileAccepted=paste(image)
      image.setData('text/html','<img alt="图片">')
      return [paste(text),fileAccepted,paste(image)]
    })()`)
  }
  await click('.command-trigger')
  assert.deepEqual(await pasteSamples('.command-search input'),[true,true,true])
  assert.equal(await evaluate('!!document.querySelector(".toast")'),false)
  await change('.command-search input','打开手机收件')
  await click('.command-results button')
  assert.deepEqual(await pasteSamples('body'),[true,false,false])
  await wait('document.querySelector(".toast")?.textContent.includes("手机收件页仅接收手机上传")')
  await click('.toast .icon-button')
  assert.ok(await evaluate(`(() => {
    const files=new DataTransfer();files.items.add(new File(['sample'],'sample.pdf'))
    return !document.body.dispatchEvent(new DragEvent('drop',{dataTransfer:files,bubbles:true,cancelable:true}))
  })()`))
  await wait('document.querySelector(".toast")?.textContent.includes("手机收件页仅接收手机上传")')
  await click('.toast .icon-button')
  const device=await pairedInbox(offTop)
  await inboxReadError(offTop)
  await setLan(false);await focusInbox();await status('重启后停止接收')
  await setLan(true);await focusInbox();await wait('!document.querySelector(".inbox-status").textContent.includes("重启后停止接收")')

  // Drive the real frontend Tauri subscription in Chromium. Only the native IPC boundary is simulated.
  await go('materials','document.querySelector(".library-toolbar")')
  const {identifier:desktopStubId}=await cdp('Page.addScriptToEvaluateOnNewDocument',{source:await nativeStub()})
  await cdp('Page.reload')
  await wait('document.querySelector(".library-toolbar")')
  const polls=[], probes=[], lists=[]
  await cdp('Network.enable')
  socket.addEventListener('message',({data})=>{
    const event=JSON.parse(data)
    if(event.method!=='Network.requestWillBeSent')return
    const {request,timestamp}=event.params
    if(request.url===origin+'/api/captures?origin=device')polls.push(timestamp)
    if(request.url===origin+'/api/sync-state')probes.push(timestamp)
    if(request.url===origin+'/api/expenses' && request.method==='GET')lists.push(timestamp)
  })
  await go('inbox','document.querySelector(".inbox-panel .empty-state") && document.querySelector(".inbox-status .inbox-address")')
  const form=new FormData()
  form.set('capture_id','qa-first-device')
  // A fresh original queues recognition and switches the inbox to its faster polling interval.
  form.set('file',new Blob([await readFile(join(scratch,'1-detail.jpg'))],{type:'image/jpeg'}),'手机收件样本.jpg')
  const received=await localApi('/capture',{method:'POST',headers:{'X-Device-Token':device.token},body:form})
  await wait('document.querySelector(".inbox-row a")?.textContent==="手机收件样本.jpg"')
  assert.equal(await evaluate('getComputedStyle(document.querySelector(".inbox-row")).borderTopWidth'),'0px')
  await pageEdges('.inbox-panel',true)
  await shot('inbox-received.png',1240,800)
  const nextPoll=async count=>{for(let i=0;i<90 && polls.length<count;i++)await delay(80);assert.ok(polls.length>=count)}
  await nextPoll(3)
  const [idle,working]=[polls[1]-polls[0],polls[2]-polls[1]]
  assert.ok(idle>=4.8 && idle<7 && working>=1.4 && working<3,'poll intervals '+[idle,working])
  await evaluate('emitVisible(false);window.dispatchEvent(new Event("focus"))')
  const hidden=polls.length, hiddenProbes=probes.length
  await delay(5400)
  assert.equal(polls.length,hidden)
  assert.equal(probes.length,hiddenProbes)
  await evaluate('emitVisible(true)')
  await delay(400)
  assert.equal(polls.length,hidden+1)
  assert.equal(probes.length,hiddenProbes+1)
  console.log('desktop-window-visible IPC: hidden 5400ms, 0 polls; restored 400ms, 1 poll; idle/active='+[idle,working].map(n=>n.toFixed(2)).join('/')+'s')
  await go('materials?file='+received.sha256,'document.querySelector(".library-row .file-info")?.textContent.includes("正在识别中…")')
  await pageEdges('.library',true)
  await shot('materials-recognizing.png',1240,800)
  server.stdin.write('title-only\n')
  await wait('!document.querySelector(".library-row .file-info").textContent.includes("正在识别中…")')
  const createExpense=title=>localApi('/expenses',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({title,claim_amount_cents:100})})
  const target=await createExpense('同步核对')
  await localApi('/expenses/'+target.id+'/attachments/'+received.sha256,{method:'PUT'})
  await go('expense/'+target.id,'document.querySelector("#linked-materials .file-info")')
  server.stdin.write('recognize\n')
  await wait('document.querySelector("#linked-materials .file-info")?.textContent.includes("正在识别中…")')
  await go('board','document.querySelector(".review-actions")')
  await change('[aria-label="搜索事项"]','同步核对')
  await wait('document.querySelector(".review-heading h3")?.textContent==="同步核对"')
  const unchanged=lists.length
  await delay(3200)
  assert.equal(lists.length,unchanged,'unchanged revision caused list reads')
  const otherExpense=await createExpense('同步核对二')
  await wait('document.querySelectorAll(".expense-table tbody tr").length===2')
  await click('.review-actions .danger')
  const modal='dialog[open]'
  await wait('document.activeElement.textContent==="取消"')
  const mouse=(type,x,y)=>cdp('Input.dispatchMouseEvent',{type,x,y,button:type==='mouseMoved'?'none':'left',clickCount:1})
  const backdropClick=async()=>{await mouse('mousePressed',4,4);await mouse('mouseReleased',4,4)}
  const [x,y]=await evaluate(`((r)=>[r.x+8,r.y+8])(${deletionBody}.getBoundingClientRect())`)
  await mouse('mousePressed',x,y);await mouse('mouseMoved',4,4);await mouse('mouseReleased',4,4)
  assert.ok(await evaluate('!!document.querySelector("dialog[open]")'),'drag closed dialog')
  await backdropClick()
  await wait('!document.querySelector("dialog[open]")')
  await click('.review-actions .danger')
  // Change the reviewed row during the open confirmation using a real committed edit.
  await localApi('/expenses/'+target.id,{method:'PATCH',headers:{'Content-Type':'application/json'},body:JSON.stringify({title:'已更名'})})
  await wait('document.querySelector(".review-heading h3")?.textContent==="同步核对二"')
  assert.match(await evaluate(deletionBody+'.textContent'),/「同步核对」/)
  await evaluate(`(() => {const original=window.fetch;window.fetch=async (url,init)=>{
    if (init?.method==='POST' && String(url).endsWith('/expenses/batch-delete')) {window.fetch=original;window.deletedBody=JSON.parse(init.body);await new Promise(resolve=>window.finishDelete=resolve)}
    return original(url,init)
  }})()`)
  await clickText(modal+' button','确认删除')
  await wait('document.querySelector("dialog[aria-busy=true]") && window.finishDelete')
  await backdropClick()
  assert.ok(await evaluate('!!document.querySelector("dialog[open]")'),'busy dialog closed')
  assert.deepEqual(await evaluate('window.deletedBody.items.map(i=>i.id)'),[target.id])
  await evaluate('window.finishDelete()')
  await wait('!document.querySelector("dialog[open]")')
  const survivors=await localApi('/expenses')
  assert.ok(!survivors.some(i=>i.id===target.id) && survivors.some(i=>i.id===otherExpense.id))
  console.log('revision refresh: board create/rename seen, stable revision 3200ms/0 list reads; normal vs title-only jobs verified in library/detail')
  console.log('modal: backdrop closes, inside drag stays, busy stays, initial focus cancel; deletion retained original ID after focus moved')
  await go('settings?tab=backup','document.querySelector(".setting-row .data-path")?.textContent==="每次导出询问位置"')
  await click('.setting-row .btn')
  await wait('document.querySelector(".setting-row .data-path").textContent==="示例导出目录"')
  await click('.setting-row .text-button')
  await wait('document.querySelector(".setting-row .data-path").textContent==="每次导出询问位置"')
  await shot('settings-export-directory.png',1240,800)
  await go('materials?file='+received.sha256,'document.querySelector(".library-row .actions .text-button")')
  await click('.library-row .actions .text-button')
  await click('dialog .preview-open button')
  assert.equal(await evaluate('window.qaOpened'),received.sha256)
  await click('dialog .modal-head button')
  const imageFile=(await localApi('/files')).find(f=>f.original_name===records[0][0]+'－订单详情.jpg')
  assert.equal(imageFile.status,'parsed');assert.equal(imageFile.role,'detail')
  const filePath='/files/'+imageFile.sha256
  const originals=()=>localApi(filePath)
  const orientation=()=>localApi(filePath+'/orientation')
  const jobCount=()=>{
    const db=new DatabaseSync(join(workspace,'reimburse.sqlite3'),{readOnly:true})
    try {return db.prepare('SELECT count(*) AS n FROM recognition_jobs WHERE sha256=?').get(imageFile.sha256).n}
    finally {db.close()}
  }
  const writes=[]
  const observeWrites=({data})=>{
    const event=JSON.parse(data)
    if(event.method==='Network.requestWillBeSent'){
      const {url,method}=event.params.request
      if(url.startsWith(origin+'/api') && !['GET','HEAD','OPTIONS'].includes(method)) writes.push([method,new URL(url).pathname])
    }
  }
  socket.addEventListener('message',observeWrites)
  const initial=await orientation(), jobsBefore=jobCount(), beforeExpense=await localApi('/expenses/'+expense.id)
  assert.equal(beforeExpense.status.light,'green')
  await go('materials?file='+imageFile.sha256,'document.querySelector(".library-row .file-info")?.textContent.includes("'+records[0][0]+'")')
  const openImage=async()=>{
    await click('.library-row .actions > .text-button')
    await wait("document.querySelector('.preview-controls fieldset:enabled') && document.querySelector('dialog img')?.naturalWidth>0")
  }
  const rotate=label=>clickText('.preview-controls button',label)
  const fits=()=>evaluate(`(() => {
    const d=document.querySelector('dialog[open]'), box=d.getBoundingClientRect()
    const light=d.querySelector('.original-lightbox').getBoundingClientRect()
    const inside=(r,b)=>r.top>=b.top-1 && r.bottom<=b.bottom+1 && r.left>=b.left-1 && r.right<=b.right+1
    return inside(box,{top:0,left:0,right:innerWidth,bottom:innerHeight}) && d.scrollHeight<=d.clientHeight+1 &&
      inside(d.querySelector('img').getBoundingClientRect(),light) &&
      [...d.querySelectorAll('.original-foot button')].every(e=>inside(e.getBoundingClientRect(),box))
  })()`)
  // Hold only the cold image read to observe the actual loading frame.
  await evaluate(`window.qaFetch=window.fetch;window.fetch=async(...args)=>{
    if(String(args[0]).includes('/preview?')) await new Promise(r=>window.releaseCold=r)
    return window.qaFetch(...args)
  }`)
  await click('.library-row .actions > .text-button')
  await wait("window.releaseCold && document.querySelector('dialog .modal-head select') && !document.querySelector('dialog img')")
  await evaluate(`window.previewBoxes=()=>['dialog[open]','.modal-head','.original-lightbox','.original-foot'].flatMap(s=>{
    const {x,y,width,height}=document.querySelector(s).getBoundingClientRect();return [x,y,width,height]})
    window.coldBoxes=previewBoxes();window.previewShift=0;window.samplePreview=true;
    function sample(){if(!window.samplePreview)return;previewBoxes().forEach((v,i)=>{
      window.previewShift=Math.max(window.previewShift,Math.abs(v-coldBoxes[i]))});requestAnimationFrame(sample)}sample()`)
  await shot('original-cold-role.png',1240,800)
  await evaluate('window.fetch=window.qaFetch;window.releaseCold()')
  await wait("document.querySelector('.preview-controls fieldset:enabled') && document.querySelector('dialog img')?.naturalWidth>0")
  await rotate('向左旋转')
  assert.ok(await fits())
  await rotate('向右旋转')
  await afterLayout()
  assert.equal(await evaluate('window.samplePreview=false;window.previewShift'),0)
  console.log('lightbox cold open and rotation: title, viewport and footer displacement=0px')
  assert.equal(await evaluate("document.querySelector('dialog img').style.transform"),'rotate(0deg)')
  await rotate('向右旋转')
  await click('dialog .modal-head button')
  await openImage()
  assert.equal(await evaluate("document.querySelector('dialog img').style.transform"),'rotate(0deg)')
  assert.deepEqual(await orientation(),initial);assert.deepEqual(await originals(),imageFile)
  assert.deepEqual(writes,[]);assert.equal(jobCount(),jobsBefore)
  await rotate('向右旋转')
  assert.ok(await fits())
  await shot('original-rotation.png',1240,800)
  await rotate('保存当前方向')
  await wait("document.querySelectorAll('dialog .preview-open button').length===2 && document.querySelector('dialog img')?.naturalWidth===1266")
  const changed=await orientation(), saved=await originals()
  assert.equal(changed.rotation_version,initial.rotation_version+1)
  assert.equal(changed.rotation,(initial.rotation+90)%360)
  assert.deepEqual(writes,[['PUT','/api'+filePath+'/orientation']]);assert.equal(jobCount(),jobsBefore)
  const evidence=({rotation,rotation_source,rotation_version,auto_rotation,...rest})=>rest
  assert.deepEqual(evidence(saved),evidence(imageFile))
  await click('dialog .preview-open .btn')
  assert.deepEqual(await evaluate('window.qaUpright'),{digest:imageFile.sha256,copyHash:changed.copy_hash,rotationVersion:changed.rotation_version})
  await click('dialog .preview-open button:last-child')
  assert.equal(await evaluate('window.qaOpened'),imageFile.sha256)
  await rotate('按当前方向重新识别')
  await wait("document.querySelector('.preview-status')?.textContent.includes('已保留原识别结果')",800)
  assert.deepEqual(writes,[['PUT','/api'+filePath+'/orientation'],['POST','/api'+filePath+'/reprocess-orientation']])
  assert.equal(jobCount(),jobsBefore+1)
  assert.deepEqual(await originals(),saved)
  const afterExpense=await localApi('/expenses/'+expense.id)
  assert.deepEqual(afterExpense.status,beforeExpense.status)
  assert.equal(afterExpense.amount_version,beforeExpense.amount_version)
  assert.ok(await fits())
  await shot('original-recognition-retained.png',1240,800)
  await rotate('恢复自动方向')
  await wait("document.querySelector('dialog img')?.naturalWidth===600 && document.querySelectorAll('.preview-controls fieldset button').length===3")
  await click('dialog .modal-head button')
  socket.removeEventListener('message',observeWrites)
  console.log('rotation: preview writes/jobs=0/0; save PUT/jobs=1/0; explicit local reread retained parsed evidence, readiness and amount version')
  await go('expense/'+expense.id,'document.querySelector(".detail-main .page-heading .btn.primary")')
  const save='.detail-main .page-heading .btn.primary'
  await click(save)
  await wait("window.qaSaveCalls===1 && !document.querySelector('.detail-main .page-heading .btn.primary').disabled")
  assert.equal(await evaluate("!!document.querySelector('dialog[open],.toast .reveal')"),false)
  await evaluate("window.qaSaveFailure=true")
  await click(save)
  await wait("document.querySelector('.toast')?.textContent.includes('未能保存文件')")
  assert.equal(await evaluate("!!document.querySelector('dialog[open],.toast .reveal')"),false)
  await evaluate("window.qaSaveFailure=false;window.qaSavePath='示例导出目录/报销材料.zip'")
  await click(save)
  await exportDialog()
  await submitExport()
  await clickText('.toast button','打开所在目录')
  assert.equal(await evaluate('window.qaRevealed'),await evaluate('window.qaSavePath'))
  // Exporting the submitted snapshot again only displays the timed save notification.
  await click(save)
  await wait("document.querySelector('.toast')?.textContent.includes('报销包已保存') && document.querySelector('.toast .reveal')")
  assert.equal(await evaluate('!!document.querySelector("dialog[open]")'),false)
  await wait('!document.querySelector(".toast")')
  assert.equal((await localApi('/expenses/'+expense.id)).progress,'submitted')
  console.log('progress and orientation: browser download, desktop cancel/failure/save, frozen submission, undo, rotation and original/copy IPC verified')
  await go('board','document.querySelector(".board-list")')
  await clickText('.metric.pending button','到账核对')
  await wait("document.querySelector('.payout-candidates')?.children.length===1")
  const actual='.payout-inputs input', scope='.payout-inputs select'
  await change(actual,'128.00')
  await wait("document.querySelector('.payout-columns h4')?.textContent.includes('本次未匹配') && !document.querySelector('dialog .modal-foot .primary').disabled")
  await change(scope,'unreimbursed')
  await wait("document.querySelectorAll('.payout-candidates label').length>1")
  await change('[aria-label="会议资料装订的匹配约束"]','required')
  await wait("document.querySelector('.payout-columns h4')?.textContent.includes('未匹配')")
  await shot('payout-reconcile.png',1240,800)
  await change(scope,'submitted')
  await change(actual,'127.99')
  await wait("document.querySelector('.payout-columns')?.textContent.includes('实到少 ¥0.01')")
  await click('.payout-plan input')
  assert.ok(await evaluate("document.querySelector('dialog .modal-foot .primary').disabled"))
  await click('.payout-options input')
  await click('dialog .modal-foot .primary')
  await wait("!document.querySelector('dialog[open]') && document.querySelector('.toast')?.textContent.includes('已登记到账')")
  const settled=await localApi('/expenses/'+expense.id)
  assert.equal(settled.progress,'reimbursed')
  await clickText('.metric.pending button','到账核对')
  await wait("document.querySelector('.payout-body')?.textContent.includes('没有已提交事项') && !!document.querySelector('.payout-candidates')")
  assert.equal(await evaluate("!!document.querySelector('[aria-label=\"会议资料装订的匹配约束\"]')"),false)
  await click('dialog .modal-head button')
  console.log('payout: scope, constraints, exact result, explicit difference and settled item removal verified')
  const prefix='资料采购'
  const paper=await createExpense(prefix+' · 打印纸'), ink=await createExpense(prefix+' · 墨盒'), folder=await createExpense(prefix+' · 文件夹')
  const row=i=>'.expense-table tr:has(a[href="#expense/'+i.id+'"])'
  const shortcut=i=>'.quick-list a[href="#expense/'+i.id+'"]'
  const q=selector=>'document.querySelector('+JSON.stringify(selector)+')'
  const menu='.expense-menu', actions=menu+' button'
  const choose=label=>clickText(actions,label)
  const key=(value,shift=false)=>evaluate("document.activeElement.dispatchEvent(new KeyboardEvent('keydown',{bubbles:true,cancelable:true,key:"+JSON.stringify(value)+",shiftKey:"+shift+"}))")
  async function rightClick(selector,edge=false) {
    const target=q(selector)
    const canceled=await evaluate(`(() => {
      const el=${target};el.scrollIntoView({block:'nearest'})
      const r=el.getBoundingClientRect()
      return !el.dispatchEvent(new MouseEvent('contextmenu',{button:2,bubbles:true,cancelable:true,
        clientX:${edge?'innerWidth-1':'r.left+r.width/2'},clientY:${edge?'innerHeight-1':'r.top+r.height/2'}}))
    })()`)
    assert.ok(canceled);await wait(q(menu))
    assert.ok(await evaluate(`(() => {
      const e=${q(menu)}, r=e.getBoundingClientRect()
      return e.parentElement===document.body && r.top>=0 && r.left>=0 && r.right<=innerWidth && r.bottom<=innerHeight
    })()`))
  }
  const dismissToast=async()=>{if(await evaluate('!!'+q('.toast .icon-button'))) await click('.toast .icon-button')}
  const selected=()=>evaluate("[...document.querySelectorAll('.expense-table tbody input:checked')].map(e=>e.getAttribute('aria-label')).sort()")
  const waitState=(i,status)=>wait(q(row(i)+' .badge')+'?.textContent==='+JSON.stringify(status)+' && !document.querySelector("dialog[open],.expense-menu")')
  await change('[aria-label="搜索事项"]',prefix)
  await wait('document.querySelectorAll(".expense-table tbody tr").length===3')
  await click(row(paper)+' .claim')
  await wait('document.querySelector(".review-heading h3")?.textContent==='+JSON.stringify(paper.title))
  await click(row(paper)+' input');await click(row(ink)+' input')
  const checked=['选择'+paper.title,'选择'+ink.title].sort()
  assert.deepEqual(await selected(),checked)
  await dismissToast()
  await click(row(paper)+' .progress-badge')
  await wait(q(menu))
  assert.equal(await evaluate(q(menu+' [aria-checked=true]')+'.textContent'),'未提交✓')
  await key('ArrowDown')
  assert.equal(await evaluate('document.activeElement.textContent'),'标记已报销')
  await shot('progress-menu.png',1240,800)
  await choose('标记已提交');await waitState(paper,'已提交')
  await click('.review-heading .progress-badge')
  await choose('撤回到未提交');await waitState(paper,'待补齐')
  assert.equal(await evaluate("location.hash"),'#board')
  assert.ok(await evaluate(`(() => {
    const context=el=>el.dispatchEvent(new MouseEvent('contextmenu',{bubbles:true,cancelable:true,button:2}))
    const nativeInput=context(document.querySelector('.search input')), selected=getSelection(), r=document.createRange()
    const amount=document.querySelector('.expense-table .claim');r.selectNodeContents(amount)
    selected.removeAllRanges();selected.addRange(r)
    const nativeText=!!selected.toString() && context(amount);selected.removeAllRanges()
    return nativeInput && nativeText && !document.querySelector('.expense-menu')
  })()`),'native menu remains available to inputs and selected text')
  await dismissToast()
  await rightClick(shortcut(paper))
  await shot('sidebar-context-menu.png',1240,800)
  await key('Escape')
  assert.ok(await evaluate('document.activeElement==='+q(shortcut(paper))+' && !'+q(menu)))
  await key('F10',true)
  await choose('标记已提交');await waitState(paper,'已提交')
  await rightClick(row(paper),true)
  assert.deepEqual(await evaluate("[...document.querySelectorAll('.expense-menu button')].map(b=>b.textContent)"),
    ['查看详情','撤回到未提交','标记已报销','导出','删除'])
  await key('Escape')
  await dismissToast()
  await rightClick(row(paper))
  await shot('board-context-menu.png',1240,800)
  await backdropClick()
  await wait('!'+q(menu))
  assert.deepEqual(await selected(),checked)
  await rightClick(row(folder))
  const exportedFolder=await localApi('/expenses/'+folder.id)
  const exports=[]
  const watchExport=({data})=>{const e=JSON.parse(data);if(e.method==='Network.requestWillBeSent'){
    const request=e.params.request
    if(new URL(request.url).pathname==='/api/export') exports.push([request.method,JSON.parse(request.postData)])
  }}
  socket.addEventListener('message',watchExport)
  await choose('导出')
  await exportDialog()
  socket.removeEventListener('message',watchExport)
  assert.deepEqual(exports,[['POST',[{id:folder.id,expected_progress:exportedFolder.progress,
    expected_state_version:exportedFolder.state_version,expected_amount_version:exportedFolder.amount_version}]]])
  await clickText('dialog .modal-foot button','暂不标记')
  assert.equal((await localApi('/expenses/'+folder.id)).progress,'unsubmitted')
  await rightClick(row(folder))
  await choose('删除')
  await wait('document.activeElement.textContent==="取消"')
  assert.match(await evaluate(deletionBody+'.textContent'),/将删除 1 项「资料采购 · 文件夹」/)
  await clickText('dialog[open] button','确认删除')
  await wait('!'+q(row(folder))+' && !document.querySelector("dialog[open]")')
  assert.deepEqual(await selected(),checked)
  for(const [w,h] of [[1024,768],[1240,800]]) {
    await viewport(w,h);await boardToolbar()
    await evaluate("document.querySelector('.table-foot .danger').scrollIntoView({block:'end'})")
    await afterLayout()
    assert.ok(await evaluate(`(() => {
      const button=document.querySelector('.table-foot .danger'), r=button.getBoundingClientRect()
      return button.contains(document.elementFromPoint(r.x+r.width/2,r.y+r.height/2))
    })()`),'delete selection remains clickable with a toast at '+w+'px')
  }
  await dismissToast()
  await viewport(1024,768)
  await evaluate("document.querySelector('.table-foot').scrollIntoView({block:'end'})")
  await afterLayout()
  await shot('board-selection-1024.png',1024,768)
  await viewport(1240,800)
  await click('.table-foot .danger')
  await wait('document.activeElement.textContent==="取消"')
  assert.match(await evaluate(deletionBody+'.textContent'),/将删除 2 项，其中 1 项已提交或已报销、0 项为历史封板/)
  await shot('batch-delete-protected.png',1240,800)
  await clickText('dialog[open] button','确认删除')
  await wait("!document.querySelector('dialog[open],.table-foot .danger,.review-heading,.expense-table tbody tr') && document.querySelector('.board-list .empty-state')")
  assert.deepEqual(await selected(),[])
  const remaining=await localApi('/expenses')
  assert.ok([paper,ink,folder].every(i=>!remaining.some(r=>r.id===i.id)) && remaining.some(i=>i.id===expense.id))
  await change('[aria-label="搜索事项"]','')
  await wait('document.querySelector(".review-heading h3") && document.querySelector(".table-foot b")?.textContent==="0"')
  const focusedTitle=await evaluate('document.querySelector(".review-heading h3").textContent')
  assert.ok(remaining.some(i=>i.title===focusedTitle))
  console.log('expense menus: row/review one-step progress, sidebar/row context, keyboard/edge dismissal, scoped export/delete and protected batch verified')
  server.stdin.write('bundles\n')
  await wait("fetch('/api/files').then(r=>r.json()).then(fs=>fs.some(f=>f.original_name==='墨盒-7.pdf'))")
  await go('board','document.querySelector(".dropzone")')
  assert.equal(await evaluate('!!document.querySelector(".bundle-analyze")'),false)
  const {root:uploadDoc}=await cdp('DOM.getDocument')
  const {nodeId:uploadInput}=await cdp('DOM.querySelector',{nodeId:uploadDoc.nodeId,selector:'.import-section input[type=file]'})
  await cdp('DOM.setFileInputFiles',{nodeId:uploadInput,files:[join(scratch,'装订发票.pdf')]})
  await wait("document.querySelector('.batch-bundles')?.textContent.includes('待确认归集建议')")
  await click('.suggestions-toggle[aria-expanded=false]')
  await wait("document.querySelector('.suggestions-section .bundle-group') && document.querySelector('.batch-bundles')?.textContent.includes('待确认归集建议')")
  assert.ok(await evaluate(`(()=>{const r=document.querySelector('.batch-bundles').getBoundingClientRect();
    return r.top>=0 && r.bottom<=innerHeight && r.bottom<=document.querySelector('.results .material-row').getBoundingClientRect().top})()`))
  await shot('import-batch-suggestions.png',1240,800)
  await clickText('.suggestions-section .bundle-card button','不是同一组')
  await wait("!document.querySelector('.suggestions-section .bundle-group')")
  await clickText('.results button','收起结果')
  const textCard='section[aria-labelledby=text-model-title]'
  await go('settings?tab=models','document.querySelector("#text-model-title")')
  await click(textCard+' .toggle-row input')
  await click(textCard+' .toggle-row:nth-of-type(2) input')
  await change('#text-model-options [name=base_url]','https://text.example.com/v1')
  await change('#text-model-options [name=model]','synthetic-text')
  await clickText(textCard+' button','保存纯文本设置')
  await wait("document.querySelector('[aria-labelledby=text-model-title] .setting-feedback.success')")
  await clickText(textCard+' button','收起连接配置')
  await shot('settings-bundle-assist.png',1240,800)
  await go('board','document.querySelector(".suggestions-toggle")')
  await click('.suggestions-toggle')
  await click('.bundle-analyze button')
  await wait("document.querySelector('.bundle-source')?.textContent==='大模型辅助建议'")
  assert.match(await evaluate('document.querySelector(".bundle-proof").textContent'),/69\.90.*70\.00.*0\.10/)
  await evaluate('document.querySelector(".bundle-card").scrollIntoView({block:"center"})')
  await shot('board-llm-suggestion.png',1240,800)
  await clickText('.bundle-card button','确认归集')
  await wait("!document.querySelector('.bundle-source') && document.querySelector('.toast')?.textContent.includes('已确认归集')")
  const assisted=(await localApi('/expenses')).find(i=>i.transactions.length===3 && i.confirmed_amount_cents===6990)
  assert.equal(assisted?.status.light,'green')
  console.log('bundle assist: opted in, validated multi-member card, confirmed 69.90 / 70.00, green')
  await cdp('Page.removeScriptToEvaluateOnNewDocument',{identifier:desktopStubId})
  const {code}=await localApi('/devices/'+device.device.device_id+'/pairing-code',{method:'POST'})
  await cdp('Emulation.setDeviceMetricsOverride',{width:390,height:844,deviceScaleFactor:1,mobile:true})
  await cdp('Page.navigate',{url:'http://capture.test:'+backendPort+'/capture?code='+encodeURIComponent(code)})
  await wait('document.querySelector(".capture-controls") && !location.search && !document.querySelector(".capture-actions .secondary")?.disabled')
  assert.ok(await evaluate('!document.querySelector(".sidebar").getClientRects().length && !document.querySelector(".titlebar").getClientRects().length'))
  assert.equal(await evaluate('document.querySelector(".mobile-nav a[aria-current=page]")?.textContent'),'手机快传')
  assert.equal(await evaluate('[...document.querySelectorAll("main input,main select,main textarea")].filter(e=>e.getClientRects().length && parseFloat(getComputedStyle(e).fontSize)<16).length'),0)
  assert.equal(await evaluate('[...document.querySelectorAll(".mobile-nav a,main button,main input,main select,main a,main summary")].filter(e=>{const r=e.getBoundingClientRect();return r.width && (r.height<44 || r.width<44)}).length'),0)
  await shot('capture-390.png',390,844)
}
try {
  await capture()
  assert.deepEqual(errors,[])
  for (const filename of screenshots) await copyFile(join(scratch,filename),join(out,filename))
  console.log(screenshots.length+' screenshots; console errors=0'+(focusedRun?'':'; mobile controls >=44px; mobile fields >=16px'))
} finally {
  if(server && server.exitCode===null){const stopped=once(server,'exit');server.stdin.end('\n');await stopped}
  if(socket?.readyState===WebSocket.OPEN){socket.send(JSON.stringify({id:++sequence,method:'Browser.close'}));await delay(300);socket.close()}
  if(chrome && chrome.exitCode===null){const stopped=once(chrome,'exit');chrome.kill();await stopped}
  const checked=await realpath(scratch)
  assert.equal(dirname(checked),root);assert.match(basename(checked),/^\.desktop-v1-/)
  await rm(checked,{recursive:true,force:true,maxRetries:8,retryDelay:200})
}
