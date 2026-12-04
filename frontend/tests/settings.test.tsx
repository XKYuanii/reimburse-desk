import { createRoot } from 'react-dom/client'
import { flushSync } from 'react-dom'
import { readRoute, type SourceFile } from '../src/api'
import { SettingsView } from '../src/SettingsView'
import { RecognitionNotes } from '../src/materials'
import { Sidebar, TitleBar } from '../src/components/DesktopShell'
import { ThemeProvider } from '../src/theme/appearance'
import '../src/styles.css'
import '../src/theme/tokens.css'
import '../src/components/desktop.css'

function check(condition: unknown, message: string): asserts condition {
  if (!condition) throw new Error(message)
}

function input(selector: string) {
  const node = document.querySelector<HTMLInputElement>(selector)
  check(node, 'Missing input: ' + selector)
  return node
}

function fill(selector: string, value: string) {
  const node = input(selector)
  // Use the native setter so React observes the same value change as a keystroke.
  Object.getOwnPropertyDescriptor(HTMLInputElement.prototype, 'value')!.set!.call(node, value)
  flushSync(() => node.dispatchEvent(new Event('input', { bubbles: true })))
}

function button(label: string, scope = '') {
  const node = [...document.querySelectorAll<HTMLButtonElement>(scope + ' button')]
    .find(candidate => candidate.textContent?.trim() === label)
  check(node && !node.matches(':disabled'), 'Unavailable button: ' + label)
  flushSync(() => node.click())
}

async function waitFor(condition: () => boolean, message: string) {
  for (let attempt = 0; attempt < 200; attempt++) {
    if (condition()) return
    await new Promise(resolve => setTimeout(resolve, 20))
  }
  throw new Error(message + ' · ' + (document.querySelector('.setting-feedback.failure')?.textContent || ''))
}

function feedback(message: string) {
  return waitFor(() => [...document.querySelectorAll('[role=status]')].some(n => n.textContent === message), message)
}

async function tab(label: string, selector: string) {
  button(label, '.setting-tabs')
  await waitFor(() => !!document.querySelector(selector), 'Switch to ' + label)
}

const models = [
  { options: '#vision-options', card: 'section[aria-labelledby=model-title]', name: 'vision',
    save: '保存识别设置', saved: '识别设置已保存', test: '测试连通性', group: 'llm' },
  { options: '#text-model-options', card: 'section[aria-labelledby=text-model-title]', name: 'text',
    save: '保存纯文本设置', saved: '字段整理设置已保存', test: '测试连接', group: 'text_llm' },
] as const

function selectOption(node: HTMLSelectElement, value: string) {
  flushSync(() => { node.value = value; node.dispatchEvent(new Event('change', {bubbles: true})) })
}

function checkFieldGeometry(options: string) {
  const panel = document.querySelector(options)!
  const grid = panel.querySelector('.model-fields')!.getBoundingClientRect()
  const height = parseFloat(getComputedStyle(panel).getPropertyValue('--control-height'))
  for (const field of panel.querySelectorAll('.connection-field')) {
    const label = field.firstElementChild!.getBoundingClientRect()
    const control = field.lastElementChild!.getBoundingClientRect()
    check(control.top - label.bottom === 6 && control.left === label.left &&
      control.width === field.getBoundingClientRect().width && control.height === height,
      'Control bounds: ' + field.textContent)
  }
  for (const element of [panel.querySelector('select')!, panel.querySelector('output')!.parentElement!]) {
    const row = element.getBoundingClientRect()
    check(row.left === grid.left && row.right === grid.right && element.scrollWidth <= element.clientWidth,
      'Full-width protocol or URL')
  }
}

async function checkBackgroundControls() {
  await tab('外观与主题', '.background-controls')
  const [source, slot] = document.querySelectorAll<HTMLSelectElement>('.background-controls select')
  const [opacity, blur] = document.querySelectorAll<HTMLInputElement>('.background-controls input[type=range]')
  const clean = input('.appearance-toolbar [type=checkbox]')
  await waitFor(() => !source.matches(':disabled'), 'Load appearance settings')
  selectOption(source, 'builtin')
  selectOption(slot, 'canvas')
  fill('.background-controls input[max="45"]', '35')
  fill('.background-controls input[max="20"]', '11')
  function parameters(disabled: boolean) {
    check([slot, opacity, blur].every(e => e.matches(':disabled') === disabled) &&
      slot.value === 'canvas' && opacity.value === '35' && blur.value === '11', 'Background parameter preservation')
  }
  selectOption(source, 'none')
  parameters(true)
  selectOption(source, 'builtin')
  parameters(false)
  flushSync(() => clean.click())
  parameters(true)
  flushSync(() => clean.click())
  parameters(false)
  selectOption(source, 'none')
}

function checkCollapsedGeometry() {
  const [left,right] = models.map(m=>document.querySelector(m.card)!.getBoundingClientRect())
  const [a,b] = models.map(m=>document.querySelector(m.card+' .disclosure[aria-expanded=false]')!.getBoundingClientRect())
  check(left.top===right.top && left.height===right.height && a.top===b.top && a.bottom===b.bottom,
    'Collapsed model cards and configuration controls align')
}

async function checkResponsiveDisclosure() {
  const frame=document.createElement('iframe')
  frame.style.cssText='position:fixed;inset:0;width:1240px;height:100vh;border:0'
  frame.src=location.pathname+'?geometry#settings?tab=models&virtual_ip=text'
  document.body.append(frame)
  try {
    const doc=()=>frame.contentDocument!
    await waitFor(()=>!!doc()?.querySelector('#text-model-options details[open]'),'Direct entry to text settings')
    const [left,right]=models.map(m=>doc().querySelector<HTMLElement>(m.card)!)
    const rect=(el:Element)=>el.getBoundingClientRect()
    const toggle=right.querySelector<HTMLButtonElement>('.disclosure')!
    const introAligned=()=>left.querySelector('.disclosure')!.getBoundingClientRect().top===
      toggle.getBoundingClientRect().top
    const change=async()=>{
      const expanded=toggle.ariaExpanded
      toggle.click()
      await waitFor(()=>toggle.ariaExpanded!==expanded,'Toggle configuration')
    }
    const stableCollapse=async()=>{
      const before=rect(left)
      const top=before.top-rect(left.parentElement!).top
      await change()
      const after=rect(left)
      check(before.height===after.height && before.x===after.x && after.top-rect(left.parentElement!).top===top &&
        after.height===rect(right).height,'First collapse preserves sibling bounds')
      await change()
    }
    await stableCollapse()
    const initialHeight=rect(left).height
    frame.style.width='780px'
    await waitFor(()=>rect(right).top>=rect(left).bottom,'Narrow viewport stacks model cards')
    await change()
    check(rect(left).height<rect(right).height,'Stacked cards keep their intrinsic heights')
    await change()
    frame.style.width='1240px'
    await waitFor(()=>rect(left).top===rect(right).top && rect(left).height===initialHeight && introAligned(),
      'Restore the two-column resting height while expanded')
    // A change in font metrics must update the resting height even when neither card is toggled.
    const description=right.querySelector<HTMLElement>('.model-description')!
    description.style.fontSize='38px'
    await doc().fonts.ready
    await waitFor(()=>rect(left).height>initialHeight+20,'Sibling tracks new line wrapping')
    await stableCollapse()
    description.style.removeProperty('font-size')
    // ResizeObserver delivers after layout, even if the test clock has advanced through several timers.
    const nextPaint=()=>new Promise<void>(resolve=>frame.contentWindow!.requestAnimationFrame(()=>resolve()))
    await nextPaint()
    await nextPaint()
    check(rect(left).height===initialHeight && introAligned(),
      'Resting height after reflow: '+rect(left).height+' / '+initialHeight)
  } finally { frame.remove() }
}

async function run() {
  const requests: {group: string; expected: string; method: string; hasKey: boolean; payload: string}[] = []
  let settingsReads = 0
  const fetchApi = window.fetch.bind(window)
  window.fetch = (url, init) => {
    if (url === '/api/settings' && !init?.method) settingsReads++
    if (init?.body && typeof init.body === 'string') {
      const body = JSON.parse(init.body)
      for (const [group, path] of [['llm', 'llm'], ['text_llm', 'text-llm']]) {
        const draft = body[group] ?? (url === '/api/settings/' + path + '/test' ? body : null)
        if (draft) requests.push({group, expected: draft.expected_base_url, method: init.method!, hasKey: 'api_key' in draft, payload: JSON.stringify(draft)})
      }
    }
    return fetchApi(url, init)
  }
  const root = createRoot(document.getElementById('root')!)
  const historical = '端点解析到虚拟地址，请在高级连接设置开启虚拟地址兼容，或改用真实 DNS 解析后直连或使用本机代理'
  const material = { llm_error: historical, text_llm_notice: '请检查模型地址', text_llm_notice_code: 'model_endpoint_virtual_ip' } as SourceFile
  const noop = () => {}
  function render() {
    const { page, settingsTab, modelFocus } = readRoute()
    root.render(<ThemeProvider><div className="app-shell"><TitleBar search={noop} notify={noop}/>
      <Sidebar route={page} items={[]} count={0} connection="online" network={false} notify={noop}/>
      <div className="workspace"><main>{page === 'materials' ? <RecognitionNotes file={material}/> :
        <SettingsView section={settingsTab} modelFocus={modelFocus} notify={noop}/>}</main></div></div></ThemeProvider>)
  }
  window.addEventListener('hashchange', render)
  render()
  if (location.search==='?geometry') return
  await waitFor(() => !!document.querySelector('#vision-options'), 'Load model settings')
  checkCollapsedGeometry()
  await checkResponsiveDisclosure()
  for (const m of models) {
    const other=document.querySelector(models.find(card=>card!==m)!.card)!
    const before=JSON.stringify(other.getBoundingClientRect())
    button('展开连接配置',m.card)
    check(JSON.stringify(other.getBoundingClientRect())===before,'Sibling geometry unchanged on expand '+m.name)
    button('收起连接配置',m.card)
    check(JSON.stringify(other.getBoundingClientRect())===before,'Sibling geometry unchanged on collapse '+m.name)
  }

  for (const m of models) {
    const assist = m.name === 'text' ? input(m.card + ' .toggle-row:nth-of-type(2) input') : null
    if (assist) check(!assist.checked && assist.disabled, 'Default assist gate')
    flushSync(() => input(m.card + ' [role=switch]').click())
    if (assist) flushSync(() => assist.click())
    const base = 'https://' + m.name + '.example.com'
    fill(m.options + ' [type=url]', base)
    const protocol = document.querySelector<HTMLSelectElement>(m.options + ' [name=api_protocol]')!
    const preview = () => document.querySelector(m.options + ' output')?.textContent
    check(preview() === base + '/v1/chat/completions', 'Default endpoint preview')
    flushSync(() => { protocol.value = 'responses'; protocol.dispatchEvent(new Event('change', {bubbles: true})) })
    check(preview() === base + '/v1/responses', 'Responses endpoint preview')
    fill(m.options + ' [type=url]', base + ':443/gateway/./v1/chat/completions/')
    check(preview() === base + '/gateway/./v1/responses', 'Keep custom gateway path and replace protocol suffix')
    fill(m.options + ' [type=url]', base)
    flushSync(() => document.querySelector<HTMLElement>(m.options + ' summary')!.click())
    fill(m.options + ' [name=proxy_url]', 'http://localhost:8080')
    flushSync(() => input(m.options + ' details [role=switch]').click())
    fill(m.options + ' [placeholder="服务商提供的模型名"]', m.name)
    fill(m.options + ' [type=password]', 'test-only-' + m.name)
    button(m.save, m.card)
    await feedback(m.saved)
    check(input(m.options + ' [type=password]').value === '', 'Clear saved secret: ' + m.name)
  }

  await tab('手机与网络', '#desktop-port')
  flushSync(() => input('.listen-option:last-child input').click())
  fill('#desktop-port', '9001')
  button('保存网络设置')
  await feedback('网络设置已保存，重启桌面客户端后生效')
  await tab('关于', '.about-card')
  input('.about-card [role=switch]').click()
  await feedback('已更新自启动设置')
  await tab('识别与模型', '#vision-options')

  for (const m of models) {
    button('展开连接配置', m.card)
    const url = 'https://' + m.name + '.example.com/v1'
    check(input(m.options + ' [type=url]').value === url, 'Restore canonical endpoint: ' + m.name)
    check(document.querySelector(m.options + ' output')?.textContent === url + '/responses' &&
      input(m.options + ' [name=proxy_url]').value === 'http://localhost:8080' &&
      input(m.options + ' details [role=switch]').checked, 'Restore protocol and advanced connection options')
    check(input(m.options + ' [placeholder="服务商提供的模型名"]').value === m.name, 'Restore model: ' + m.name)
    check(input(m.card + ' [role=switch]').checked, 'Restore enabled: ' + m.name)
    if (m.name === 'text') check(input(m.card + ' .toggle-row:nth-of-type(2) input').checked, 'Restore bundle assist')
    check(input(m.options + ' [type=password]').placeholder === '输入新密钥以替换', 'Restore configured key: ' + m.name)
    button(m.test, m.card)
    await waitFor(() => document.querySelector(m.card + ' [role=status]')?.textContent === '已连接到模型服务' &&
      !document.querySelector(m.card + ' fieldset:disabled'), 'Test saved endpoint: ' + m.name)
    fill(m.options + ' [placeholder="服务商提供的模型名"]', m.name + '-2')
    button(m.save, m.card)
    await feedback(m.saved)
    check(input(m.options + ' [placeholder="服务商提供的模型名"]').value === m.name + '-2' &&
      input(m.options + ' [type=password]').value === '', 'Same-endpoint save should retain the edited model and clear the key: ' + m.name)
    const sent = requests.filter(request => request.group === m.group)
    check(sent.length === 3 && sent[0].expected === '' && sent[0].hasKey &&
      sent.slice(1).every(request => request.expected === url && !request.hasKey) &&
      sent[1].method === 'POST' && sent[2].method === 'PATCH', 'Endpoint guard and key reuse: ' + m.name)
  }

  // A test updates the budget even with an unsaved draft. Navigating away discards only the draft.
  fill('#text-model-options [name=model]', 'unsaved')
  button('清除密钥', models[1].card)
  button('测试连接', models[1].card)
  await waitFor(() => !!document.querySelector(models[1].card + ' .field-hint')?.textContent?.includes('本月 2 /'), 'Refresh usage')
  check(input('#text-model-options [name=model]').value === 'unsaved', 'Usage refresh discarded draft')
  await tab('手机与网络', '#desktop-port')
  check(input('.listen-option:last-child input').checked && input('#desktop-port').value === '9001', 'Restore network settings')
  await tab('关于', '.about-card')
  check(input('.about-card [role=switch]').checked, 'Restore autostart')
  await tab('识别与模型', '#text-model-options')
  button('展开连接配置', models[1].card)
  check(input('#text-model-options [name=model]').value === 'text-2', 'Restore saved model after testing draft')
  check(document.querySelector(models[1].card + ' .masked-key')?.textContent === '已配置', 'Discard unsaved clear-key flag')
  check(document.querySelector(models[1].card + ' .field-hint')?.textContent?.includes('本月 2 /'), 'Restore updated usage')
  check(settingsReads === 3, 'Expected an initial settings read and two usage refreshes')
  await checkBackgroundControls()

  for (const m of models) {
    location.hash = 'materials'
    const selector = '.recognition-notes a[href$="=' + m.name + '"]'
    await waitFor(() => !!document.querySelector(selector), 'Material diagnostic link')
    document.querySelector<HTMLAnchorElement>(selector)!.click()
    await waitFor(() => document.activeElement?.matches(m.options + ' details [role=switch]') === true, 'Focus from material ' + m.name)
    const toggle = input(m.options + ' details [role=switch]')
    const advanced = toggle.closest('details')!
    const other = models.find(other => other !== m)!
    check(advanced.open && document.querySelector<HTMLElement>(other.options)!.hidden && toggle.checked, 'Open only the source model')
    checkFieldGeometry(m.options)
    const [first, second] = models.map(model => document.querySelector(model.card)!.getBoundingClientRect())
    check(first.top === second.top && first.height !== second.height, 'Model cards use independent heights')
    const page = document.querySelector<HTMLElement>('.settings-page')!
    page.style.width = '775px'
    check(document.querySelector(models[1].card)!.getBoundingClientRect().top >= document.querySelector(models[0].card)!.getBoundingClientRect().bottom, 'Stack at narrower content width')
    page.style.removeProperty('width')
    flushSync(() => toggle.click())
    advanced.open = false
    const modelInput = m.options + ' [placeholder="服务商提供的模型名"]'
    fill(modelInput, 'virtual-' + m.name)
    fill(m.options + ' [type=password]', 'unsaved-' + m.name)
    const url = input(m.options + ' [type=url]').value
    async function testFailure(detail: string) {
      button(m.test, m.card)
      await waitFor(() => !!document.querySelector(m.card + ' .failure')?.textContent?.includes(detail) &&
        !document.querySelector(m.card + ' fieldset:disabled'), 'Wait for ' + detail)
    }
    await testFailure('模型地址解析为虚拟 IP')
    const count = requests.length
    button('收起连接配置', m.card)
    button('前往设置', m.card)
    check(advanced.open && document.activeElement === toggle && !toggle.checked &&
      input(modelInput).value === 'virtual-' + m.name && input(m.options + ' [type=password]').value === 'unsaved-' + m.name &&
      document.querySelector<HTMLElement>(other.options)!.hidden && requests.length === count, 'Locate without changing either draft')
    const feedbackDetails = document.querySelector<HTMLDetailsElement>(m.card + ' .failure details')!
    check(!feedbackDetails.open && feedbackDetails.querySelector('p')!.textContent === historical, 'Keep reason available on demand')
    await testFailure('模型地址解析为虚拟 IP')
    check(requests.length === count + 1 && requests[count].payload === requests[count - 1].payload &&
      requests[count].hasKey && requests[count].expected === url, 'Identical guarded retry after locating the switch')
    if (m.name === 'vision') {
      for (const [model, detail] of [['dns','DNS'], ['auth','鉴权失败'], ['private','非公网']]) {
        fill(modelInput, model)
        await testFailure(detail)
        check(!document.querySelector(m.card + ' .failure button'), 'Unexpected shortcut: ' + model)
      }
    }
  }
  await tab('关于', '.about-card')
  await tab('识别与模型', '#vision-options')
  checkCollapsedGeometry()
  document.querySelector('.workspace')!.scrollTo(0, 0)
  window.scrollTo(0, 0)
}

run().then(() => 'settings-passed', error => 'settings-regression-failed: ' + error.message)
  .then(result => { document.documentElement.dataset.fixtureResult=result })
