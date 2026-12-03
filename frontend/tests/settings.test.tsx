import { createRoot } from 'react-dom/client'
import { flushSync } from 'react-dom'
import { readRoute } from '../src/api'
import { SettingsView } from '../src/SettingsView'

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
    const error = document.querySelector('.setting-feedback.failure')
    check(!error, error?.textContent || message)
    await new Promise(resolve => setTimeout(resolve, 20))
  }
  throw new Error(message)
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

async function run() {
  const requests: {group: string; expected: string; method: string; hasKey: boolean}[] = []
  let settingsReads = 0
  const fetchApi = window.fetch.bind(window)
  window.fetch = (url, init) => {
    if (url === '/api/settings' && !init?.method) settingsReads++
    if (init?.body && typeof init.body === 'string') {
      const body = JSON.parse(init.body)
      for (const [group, path] of [['llm', 'llm'], ['text_llm', 'text-llm']]) {
        const draft = body[group] ?? (url === '/api/settings/' + path + '/test' ? body : null)
        if (draft) requests.push({group, expected: draft.expected_base_url, method: init.method!, hasKey: 'api_key' in draft})
      }
    }
    return fetchApi(url, init)
  }
  const root = createRoot(document.getElementById('root')!)
  function render() {
    root.render(<SettingsView section={readRoute().settingsTab} notify={() => {}} />)
  }
  window.addEventListener('hashchange', render)
  render()
  await waitFor(() => !!document.querySelector('#vision-options'), 'Load model settings')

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
}

run().then(() => { document.body.textContent = 'settings-regression-passed' })
  .catch(error => { document.body.textContent = 'settings-regression-failed: ' + error.message })
