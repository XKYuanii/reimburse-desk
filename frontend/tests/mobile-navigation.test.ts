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
const nav = () => document.querySelector<HTMLElement>('.mobile-nav')
function current(hash: string) {
  const selected = nav()?.querySelectorAll<HTMLAnchorElement>('a[aria-current="page"]')
  return selected?.length === 1 && selected[0].hash === hash
}
async function clickLink(hash: string, selector: string) {
  const link = nav()?.querySelector<HTMLAnchorElement>(`a[href="${hash}"]`)
  check(link && link.getClientRects().length, '导航缺少可见入口 ' + hash)
  link.click()
  await until(() => current(hash) && document.querySelector(selector), '导航未切到 ' + hash)
}

async function run() {
  history.replaceState(null, '', '/capture')
  localStorage.setItem('reimburse_device_token', 'paired')
  let firstRead = true
  let finishRead!: (response: Response) => void
  let finishExchange!: (response: Response) => void
  let exchanges = 0
  let revoked = false
  window.fetch = async (input, init) => {
    const path = String(input).split('/api')[1]
    if (path === '/devices/exchange') {
      exchanges++
      return new Promise(resolve => { finishExchange = resolve })
    }
    if (path === '/settings') return Response.json({detail: '仅限本机'}, {status: 403})
    if (path === '/expenses') {
      check(new Headers(init?.headers).has('X-Device-Token'), '远程读未携带凭据')
      if (revoked) return Response.json({detail: '已吊销'}, {status: 401})
      if (firstRead) {
        firstRead = false
        return new Promise(resolve => { finishRead = resolve })
      }
    }
    return Response.json([], {headers: {'X-Workspace-Revision': '1'}})
  }
  await import('../src/main')
  await until(() => !firstRead && current('#capture'), '已存凭据直达 /capture 时应保留导航')
  finishRead(Response.json({}, {status: 503}))
  await until(() => document.querySelector('.retry'), '初次连接失败应提供重试')
  check(current('#capture'), '离线时丢失返回入口')
  document.querySelector<HTMLButtonElement>('.retry button')!.click()
  await until(() => document.querySelector('.capture-controls') && !document.querySelector('.retry'), '快传未恢复')

  const bar = nav()!
  const links = [...bar.querySelectorAll('a')].map(a => a.getBoundingClientRect())
  check(links.length === 4 && links.every(r => Math.abs(r.width - links[0].width) < 1 && r.width >= 44 && r.height >= 44),
    '四个导航入口应等宽且至少 44 × 44')
  check(links[0].left === 18 && innerWidth - links[3].right === 22 && links[0].top === 40, '导航未避开安全区')
  check(getComputedStyle(document.querySelector('main')!).paddingTop === '16px', '正文重复预留了顶部安全区')
  window.scrollTo(0, 100)
  check(scrollY > 0 && bar.getBoundingClientRect().top === 0 && document.elementFromPoint(55, 50)?.closest('nav') === bar,
    '滚动后导航未保持在顶部或被正文遮住')

  await clickLink('#board', '.board-list')
  await clickLink('#capture', '.capture-controls')
  await clickLink('#materials', '.library')
  await clickLink('#capture', '.capture-controls')
  await clickLink('#settings', '.local-only a[href="#capture"]')
  document.querySelector<HTMLAnchorElement>('.local-only a')!.click()
  await until(() => current('#capture') && document.querySelector('.capture-controls'), '设置内跳转后应可返回')
  await clickLink('#board', '.board-list')
  location.hash = 'expense/sample'
  await until(() => current('#board') && document.querySelector('.empty-state a[href="#board"]'), '详情应归属工作台')

  revoked = true
  window.dispatchEvent(new Event('focus'))
  await until(() => document.querySelector('.pairing-card') && !nav(), '未授权时应收起导航')
  check(getComputedStyle(document.querySelector('main')!).paddingTop === '50px', '配对页未预留顶部安全区')
  location.hash = 'capture?code=001234'
  await until(() => exchanges === 1, '未开始兑换配对码')
  check(!nav(), '兑换过程中暴露了工作区导航')
  revoked = false
  finishExchange(Response.json({token: 'new-paired'}))
  await until(() => current('#capture') && document.querySelector('.capture-controls'), '兑换完成后未恢复导航')
  check(exchanges === 1 && !location.href.includes('code='), '单次配对码应仅兑换一次并从地址移除')
}

run().then(() => 'mobile-navigation-passed', e => 'mobile-navigation-failed ' + e.message).then(result => {
  document.documentElement.dataset.fixtureResult = result
  navigator.sendBeacon('/test-result', result)
})
