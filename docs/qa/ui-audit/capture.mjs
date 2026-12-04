// Run after the frontend build. Uses the project's Python environment, Node and an installed Chromium browser.
import assert from 'node:assert/strict'
import { spawn } from 'node:child_process'
import { once } from 'node:events'
import { mkdtemp, readFile, realpath, rm, writeFile } from 'node:fs/promises'
import { basename, dirname, join, resolve } from 'node:path'
import { createInterface } from 'node:readline'
import { fileURLToPath } from 'node:url'
import { setTimeout as delay } from 'node:timers/promises'

const output = dirname(fileURLToPath(import.meta.url))
const root = await realpath(resolve(output, '../../..'))
const profile = await mkdtemp(join(root, '.ui-audit-browser-'))
const windows = process.platform === 'win32'
const python = join(root, windows ? '.venv/Scripts/python.exe' : '.venv/bin/python')
const browser = process.env.UI_AUDIT_BROWSER || (windows
  ? join(process.env.ProgramFiles, 'Google/Chrome/Application/chrome.exe') : 'chromium')
const fixture = spawn(python, ['-B', '-u', join(output, 'fixture.py')], { cwd: root, windowsHide: true })
fixture.stderr.pipe(process.stderr)
let chrome, socket, origin
const measurements = []
try {
  const lines = createInterface({input: fixture.stdout})
  origin = (await once(lines, 'line'))[0]
  assert.match(origin, /^http:\/\/127\.0\.0\.1:\d+$/)
  chrome = spawn(browser, ['--headless=new', '--disable-extensions', '--no-first-run', '--no-default-browser-check',
    '--disable-background-networking', '--remote-debugging-port=0', '--user-data-dir=' + profile, 'about:blank'],
    { cwd: root, windowsHide: true, stdio: 'ignore' })
  let port
  for (let i = 0; i < 100 && !port; i++) {
    await delay(100)
    try { port = (await readFile(join(profile, 'DevToolsActivePort'), 'utf8')).split(/\r?\n/)[0] } catch { /* starting */ }
  }
  assert.ok(port, '浏览器未启动')
  const targets = await (await fetch('http://127.0.0.1:' + port + '/json/list')).json()
  socket = new WebSocket(targets.find(target => target.type === 'page').webSocketDebuggerUrl)
  await once(socket, 'open')
  let sequence = 0
  const pending = new Map()
  socket.onmessage = ({data}) => {
    const reply = JSON.parse(data)
    const handler = pending.get(reply.id)
    if (!handler) return
    pending.delete(reply.id)
    if (reply.error) handler.reject(new Error(reply.error.message))
    else handler.resolve(reply.result)
  }
  function cdp(method, params = {}) {
    const id = ++sequence
    return new Promise((resolve, reject) => {
      pending.set(id, {resolve, reject})
      socket.send(JSON.stringify({id, method, params}))
    })
  }
  async function evaluate(expression) {
    const reply = await cdp('Runtime.evaluate', {expression, awaitPromise: true, returnByValue: true})
    if (reply.exceptionDetails) throw new Error(reply.exceptionDetails.exception?.description || expression)
    return reply.result.value
  }
  async function wait(test) {
    for (let i = 0; i < 100; i++) {
      if (await evaluate(test)) return
      await delay(70)
    }
    throw new Error('等待界面超时 ' + test)
  }
  async function go(hash, ready) {
    await evaluate('location.hash=' + JSON.stringify(hash))
    await wait(ready)
    await evaluate('scrollTo(0,0)')
  }
  async function click(selector, caption) {
    await evaluate(`(() => {
      const el = [...document.querySelectorAll(${JSON.stringify(selector)})]
        .find(e => e.getClientRects().length && (${JSON.stringify(caption ?? '')} === '' || e.textContent.trim() === ${JSON.stringify(caption ?? '')}))
      if (!el || el.disabled) throw new Error('控件不可用 ' + ${JSON.stringify(caption || selector)})
      el.focus({preventScroll:true})
      el.click()
    })()`)
  }
  async function escape(expectClosed = true) {
    for (const type of ['keyDown', 'keyUp']) await cdp('Input.dispatchKeyEvent', {type, key:'Escape', code:'Escape', windowsVirtualKeyCode:27})
    if (expectClosed) await wait('!document.querySelector("dialog[open]")')
  }
  async function waitForPdf(selector) {
    const iframe = 'document.querySelector(' + JSON.stringify(selector) + ')'
    await wait(iframe + '?.src.startsWith("blob:")')
    const header = await evaluate(`(async () => {
      const response = await fetch(${iframe}.src)
      const blob = await response.blob()
      return [blob.type, await blob.slice(0,5).text()]
    })()`)
    assert.deepEqual(header, ['application/pdf','%PDF-'])
    await delay(1300)
  }
  async function choose(selector, name) {
    await evaluate(`(() => {
      const el = document.querySelector(${JSON.stringify(selector)})
      const transfer = new DataTransfer()
      transfer.items.add(new File(['synthetic fixture'], ${JSON.stringify(name)}))
      el.files = transfer.files
      el.dispatchEvent(new Event('change', {bubbles:true}))
    })()`)
  }
  await cdp('Page.enable')
  await cdp('Page.navigate', {url: origin + '/#board'})
  await wait('Boolean(document.querySelector(".bundle-compare"))')
  await evaluate("localStorage.setItem('reimburse_device_token','synthetic-audit-only')")

  for (const width of [1440, 390]) {
    const mobile = width === 390
    const height = mobile ? 844 : 960
    const prefix = mobile ? '390' : 'desktop'
    await cdp('Emulation.setDeviceMetricsOverride', {width, height, deviceScaleFactor:1, mobile})
    async function shot(state, scroll) {
      if (scroll) await evaluate('document.querySelector(' + JSON.stringify(scroll) + ').scrollIntoView({block:"start"})')
      await evaluate('new Promise(resolve => requestAnimationFrame(() => requestAnimationFrame(resolve)))')
      const measured = await evaluate(`(() => {
        const page = document.documentElement
        const scope = document.querySelector('dialog[open]') || document
        const visible = selector => [...scope.querySelectorAll(selector)].filter(e => e.getClientRects().length)
        const boxes = visible('dialog,.card,.form-body,.form-grid,.material-row,.actions,.transaction-row,.manual,.comparison,.bundle-compare,.editor-grid,.preview-panel,.batch-preview,.queue-row,.reason-row,.model-fields,.secret-field,.list-tools,.expense-table tr')
        const fields = visible('select,textarea,input:not([type=checkbox],[type=radio],[type=file])')
        const targets = visible('button,select,textarea,input,summary').map(e => {
          if (e.matches('input[type=checkbox],input[type=radio],.search input')) return e.closest('label') || e
          return e
        })
        return {width:innerWidth, pageOverflow:page.scrollWidth-page.clientWidth,
          boxOverflow:Math.max(0,...boxes.map(e => e.scrollWidth-e.clientWidth)),
          smallFields:fields.filter(e => parseFloat(getComputedStyle(e).fontSize)<16).length,
          smallControls:targets.filter(e => {const r=e.getBoundingClientRect();return r.width<43.99 || r.height<43.99}).length}
      })()`)
      assert.equal(measured.width, width, state)
      assert.equal(measured.pageOverflow, 0, state)
      assert.equal(measured.boxOverflow, 0, state)
      if (mobile) { assert.equal(measured.smallFields, 0, state); assert.equal(measured.smallControls, 0, state) }
      const {data} = await cdp('Page.captureScreenshot', {format:'png'})
      const file = prefix + '-' + state + '.png'
      await writeFile(join(output,file), Buffer.from(data,'base64'))
      measurements.push({file, ...measured})
    }
    await go('board','Boolean(document.querySelector(".bundle-compare"))')
    await shot('board')
    await click('tbody .check-cell input')
    await wait('[...document.querySelectorAll(".list-tools input,.check-cell input")].some(e=>e.indeterminate)')
    await shot('board-list','.board-list')
    if (mobile) {
      await click('.mobile-selection input')
      assert.ok(await evaluate('[...document.querySelectorAll("tbody input")].every(e=>e.checked)'))
    }
    await click('.page-heading button','新建事项')
    await shot('new')
    await escape()
    await go('materials','Boolean(document.querySelector(".library-row"))')
    await click('.library-row input[type=checkbox]')
    await wait('document.querySelector(".library-tools input").indeterminate')
    await shot('materials')
    await click('.library-tools button')
    assert.equal(await evaluate('document.activeElement.textContent'), '取消')
    await shot('delete-material')
    await escape()
    assert.ok(await evaluate('document.activeElement===document.querySelector(".library-tools button")'))
    await click('.library-row button','核定发票')
    await shot('invoice')
    await escape()
    await go('expense/trip','Boolean(document.querySelector(".comparison"))')
    await shot('detail')
    await shot('attachments','.manual')
    await click('.page-heading button','编辑事项')
    await shot('edit')
    assert.ok(await evaluate(`[...document.querySelectorAll('dialog label.check-row')].every(e=>{
      const a=e.getBoundingClientRect(), b=e.querySelector('input').getBoundingClientRect()
      return getComputedStyle(e).flexDirection==='row' && Math.abs(a.top+a.height/2-b.top-b.height/2)<1
    })`))
    await escape()
    await click('.page-heading button','删除')
    assert.equal(await evaluate('document.activeElement.textContent'), '取消')
    await shot('delete-expense')
    await click('.modal-foot .danger')
    await wait('document.querySelector("dialog")?.getAttribute("aria-busy")==="true"')
    await escape(false)
    const busyDialog = await evaluate(`(() => { const dialog = document.querySelector('dialog');return {
      open:dialog?.open,busy:dialog?.getAttribute('aria-busy'),disabled:dialog?.querySelector('.icon-button')?.disabled,
      title:document.title,buttons:[...document.querySelectorAll('.modal-foot button')].map(e=>e.textContent)} })()`)
    assert.deepEqual([busyDialog.open,busyDialog.busy,busyDialog.disabled],[true,'true',true],JSON.stringify(busyDialog))
    await wait('Boolean(document.querySelector("dialog .error"))')
    await escape()
    await click('.attachment-actions button','编辑行程事由')
    await waitForPdf('.preview-panel iframe')
    await shot('itinerary')
    if (mobile) await shot('itinerary-preview','.preview-panel')
    await escape()
    await click('.bundle-foot button','统一写事由并预览')
    await waitForPdf('.batch-preview iframe')
    await shot('batch-preview')
    await escape()
    await go('settings?tab=network','Boolean(document.querySelector(".device-item"))')
    await click('.device-item button','生成 6 位配对码')
    await wait('Boolean(document.querySelector(".pairing-digits"))')
    await shot('devices','.device-item:has(.pairing-digits)')
    await go('capture','Boolean(document.querySelector(".capture-controls"))')
    await click('.capture-card summary')
    await shot('capture')
    await choose('.capture-actions input[multiple]', '外勤交通收据（补传示例）.pdf')
    await wait('Boolean(document.querySelector(".queue-row[data-status=pending]"))')
    await click('.capture-actions .primary')
    await wait('Boolean(document.querySelector(".queue-row[data-status=error]"))')
    await shot('queue','.queue-list')
    await click('.queue-row button','移除该待传项')
    assert.equal(await evaluate('document.activeElement.textContent'),'取消')
    await shot('remove-pending')
    await escape()
    assert.equal(await evaluate('document.activeElement.textContent'),'移除该待传项')
    await click('.queue-row button','移除该待传项')
    await click('.modal-foot .danger')
    await wait('!document.querySelector("dialog[open],.queue-row[data-status=error]")')
    if (mobile) assert.ok(await evaluate('document.querySelector("nav").getBoundingClientRect().top>=document.querySelector(".toast").getBoundingClientRect().bottom'))
    await click('.toast button')
    await go('settings','Boolean(document.querySelector(".model-card"))')
    await shot('settings')
    await shot('model','.model-card')
    await choose('.verify-area input','合成备份.zip')
    await wait('document.querySelector(".verify-report")?.textContent.includes("数据库完整、文件校验通过")')
    await shot('verify','.backup-card')
    await evaluate("document.cookie='audit_unpaired=1; path=/'")
    await go('capture','Boolean(document.querySelector(".pairing-card"))')
    await shot('pairing')
    await evaluate("document.cookie='audit_unpaired=; max-age=0; path=/'")
    console.log(prefix + ' visual checks passed')
  }
  await evaluate("document.cookie='audit_wait=1; path=/'; location.hash='board'")
  await wait('document.querySelector(".connection.connecting")?.textContent==="正在连接"')
  await wait('document.querySelector(".connection.online")?.textContent==="本地服务已连接"')
  await go('materials','Boolean(document.querySelector(".name-action"))')
  await click('.name-action button','补识别商品名')
  await wait('Boolean(document.querySelector(".name-action [role=status]"))')
  await click('.name-action button','刷新')
  await wait('!document.querySelector(".name-action")')
  assert.ok(await evaluate('document.querySelector("main").textContent.includes("项目资料装订（深绿色封面）")'))
  await writeFile(join(output, 'measurements.json'), JSON.stringify(measurements,null,2) + '\n')
  console.log(measurements.length + ' screenshots verified')
} finally {
  if (socket?.readyState === WebSocket.OPEN) {
    socket.send(JSON.stringify({id:1000000,method:'Browser.close'}))
    await delay(300)
    socket.close()
  }
  if (chrome && chrome.exitCode === null) { const stopped = once(chrome,'exit'); chrome.kill(); await stopped }
  if (fixture.exitCode === null) {
    const stopped = once(fixture,'exit')
    if (origin) await fetch(origin + '/end-audit', {method:'POST'}).catch(() => fixture.kill())
    else fixture.kill()
    await stopped
  }
  const checked = await realpath(profile)
  if (dirname(checked) === root && basename(checked).startsWith('.ui-audit-browser-')) {
    await rm(checked, {recursive:true, force:true, maxRetries:8, retryDelay:150})
  }
}
