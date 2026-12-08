import { createRoot } from 'react-dom/client'
import { DeviceManager } from '../src/components/DeviceManager'
import type { DeviceRecord } from '../src/api'
import '../src/styles.css'
import '../src/theme/tokens.css'
import '../src/components/desktop.css'

function check(condition: unknown, message: string): asserts condition {
  if (!condition) throw Error(message)
}
async function until(ready: () => unknown, message: string) {
  for (let i = 0; i < 200; i++) {
    if (ready()) return
    await new Promise(resolve => setTimeout(resolve, 15))
  }
  throw Error(message)
}
function device(id: string, name: string): DeviceRecord {
  return {device_id: id, name, created_at: '2026-12-05T01:00:00Z', revoked_at: null, last_seen_at: null}
}
function row(name: string) {
  return [...document.querySelectorAll<HTMLElement>('.device-item')].find(item => item.querySelector('strong')?.textContent === name)
}
function click(scope: ParentNode, label: string) {
  const button = [...scope.querySelectorAll('button')].find(el => el.textContent === label)
  check(button && !button.disabled && button.getClientRects().length, '按钮不可用 ' + label)
  button.click()
}

async function run() {
  const original = device('original', '外勤手机')
  const devices = [original, {...device('revoked', '旧设备'), revoked_at: original.created_at}]
  const expires = Math.floor(Date.now() / 1000) + 600
  const secret = 'test-shortcut-credential'
  const copied: string[] = []
  let issues = 0
  let mdnsActive = true
  let refreshNetwork: (() => void) | undefined
  const schedule = window.setInterval.bind(window)
  window.setInterval = (callback, delay, ...args) => {
    if (delay === 15000 && typeof callback === 'function') refreshNetwork = () => callback(...args)
    return schedule(callback, delay, ...args)
  }
  const direct = 'http://192.168.1.42:' + location.port
  const stable = 'http://reimburse-pc.local:' + location.port
  Object.defineProperty(navigator, 'clipboard', { configurable: true, value: {writeText: async (s: string) => { copied.push(s) }} })
  window.fetch = async (input, init) => {
    const path = String(input).split('/api')[1]
    if (path === '/devices' && init?.method === 'POST') {
      const created = device('new', JSON.parse(String(init.body)).name)
      devices.unshift(created)
      return Response.json({device: created, token: secret}, {status: 201})
    }
    if (path === '/devices') return Response.json({devices, lan_ips: ['192.168.1.42', '192.168.240.1'],
      mdns_active: mdnsActive, mdns_host: 'reimburse-pc.local', mdns_ip: mdnsActive ? '192.168.1.42' : null})
    if (path === '/devices/original/pairing-code') return Response.json({code: 'one+time'})
    if (path === '/devices/original/pairing-code?numeric=true') {
      issues++
      return Response.json({code: '001234', expires_at: issues === 2 ? expires - 601 : expires})
    }
    if (path === '/devices/new/pairing-code?numeric=true') return Response.json({code: '000056', expires_at: expires})
    throw Error('意外请求 ' + path)
  }
  createRoot(document.getElementById('root')!).render(
    <main><div className="settings-page"><DeviceManager notify={() => {}}/></div></main>)
  await until(() => row('外勤手机'), '未读取设备')
  const existing = row('外勤手机')!
  const address = document.querySelector<HTMLInputElement>('input[aria-label="手机日常访问地址"]')!
  check(address.value === stable && document.body.textContent?.includes(stable + '/api/capture'), '日常地址和快捷指令应使用专属域名')
  const daily = address.closest('.pairing-section')!
  check(daily.textContent?.includes('打开此 .local 地址，输入 6 位配对码'), '固定域名未说明六位码的授权来源')
  const backup = [...document.querySelectorAll('.pairing-section')].find(section => section.querySelector('h3')?.textContent === '直连 IP 备选')
  check(backup?.textContent?.includes(direct + '/capture') && backup.textContent.includes('使用 IP 配对后请收藏此 IP 地址'), '未说明直连配对后的访问地址')
  click(document, '复制访问地址')
  await until(() => copied.at(-1) === stable + '/capture', '未复制固定访问地址')
  click(backup, '复制 IP 地址')
  await until(() => copied.at(-1) === direct + '/capture', '未复制主网卡地址')
  click(existing, '复制直连 IP 配对链接')
  await until(() => copied.at(-1) === direct + '/capture?code=one%2Btime', '一次性配对应默认直连 IP')
  click(existing, '生成 6 位配对码')
  await until(() => existing.querySelector('.pairing-digits')?.textContent === '001234', '配对码不在所属设备下')
  click(existing, '复制配对码')
  await until(() => copied.at(-1) === '001234', '剪贴板应保留六位数字和前导零')
  const time = new Date(expires * 1000).toLocaleTimeString('zh-CN', {hour: '2-digit', minute: '2-digit', hour12: false})
  check(existing.querySelector('.device-pairing-code small')?.textContent?.includes(time), '未显示服务器给出的到期时间')
  click(existing, '生成 6 位配对码')
  await until(() => issues === 2 && !existing.querySelector('.pairing-digits'), '到期码仍可见')
  click(existing, '生成 6 位配对码')
  await until(() => issues === 3 && existing.querySelector('.pairing-digits'), '过期后无法重新生成')

  const name = document.querySelector<HTMLInputElement>('input[aria-label="设备名称"]')!.value
  click(document, '添加设备并生成 6 位配对码')
  await until(() => row(name)?.querySelector('.pairing-digits')?.textContent === '000056', '新设备没有配对码')
  const created = row(name)!
  mdnsActive = false
  await until(() => refreshNetwork, '缺少连接状态刷新')
  refreshNetwork!()
  await until(() => address.value === direct, '域名退让后打开的设置页仍显示旧地址')
  click(document, '复制访问地址')
  await until(() => copied.at(-1) === direct + '/capture', '广播关闭后应回落主网卡 IP')
  mdnsActive = true
  refreshNetwork!()
  await until(() => address.value === stable, '域名恢复后仍显示直连地址')
  const setter = Object.getOwnPropertyDescriptor(HTMLInputElement.prototype, 'value')!.set!
  setter.call(address, 'http://192.168.1.7:8123/')
  address.dispatchEvent(new Event('input', {bubbles: true}))
  await until(() => document.body.textContent?.includes('http://192.168.1.7:8123/api/capture'), '手动地址未生效')
  click(document, '复制访问地址')
  await until(() => copied.at(-1) === 'http://192.168.1.7:8123/capture', '日常访问未使用自定义来源')
  click(existing, '复制自定义地址配对链接')
  await until(() => copied.at(-1) === 'http://192.168.1.7:8123/capture?code=one%2Btime', '配对链接未使用手动地址')
  const details = created.querySelector<HTMLDetailsElement>('details.device-secret')
  check(details && !details.open && !details.querySelector('code')!.checkVisibility(), '创建后的凭据应默认折叠')
  check(document.querySelectorAll('.device-secret').length === 1 && !existing.querySelector('.pairing-digits'), '其他设备行显示了新设备的信息')
  check(!row('旧设备')?.querySelector('.pairing-digits, .device-secret') && row('旧设备')?.querySelector('button')?.textContent === '删除',
    '已吊销设备仍提供配对操作')
  details.querySelector('summary')!.click()
  check(details.open && details.querySelector('code')?.textContent === secret, '无法查看此设备的快捷指令凭据')
  click(details, '复制设备凭据')
  await until(() => copied.at(-1) === secret, '复制了错误的设备凭据')
  details.querySelector('summary')!.click()
}

run().then(() => 'device-manager-passed', e => 'device-manager-failed ' + e.message).then(result => {
  document.documentElement.dataset.fixtureResult = result
  navigator.sendBeacon('/test-result', result)
})
