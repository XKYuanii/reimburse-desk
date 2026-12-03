import assert from 'node:assert/strict'
import {readFileSync} from 'node:fs'
import test from 'node:test'
import {runInNewContext} from 'node:vm'

const bootstrap = readFileSync(new URL('../public/appearance.js', import.meta.url), 'utf8')
const desktopCss = readFileSync(new URL('../src/components/desktop.css', import.meta.url), 'utf8')
const themeCss = readFileSync(new URL('../src/theme/tokens.css', import.meta.url), 'utf8')

test('scheduled first paint and live resolver agree at local minute boundaries', () => {
  for (const [start,end,boundaries] of [
    ['22:00','07:00', [['21:59',false],['22:00',true],['00:00',true],['06:59',true],['07:00',false]]],
    ['18:00','23:00', [['00:00',false],['17:59',false],['18:00',true],['22:59',true],['23:00',false]]],
  ]) {
    const cached = {version:2, mode:'schedule', dark_start:start, dark_end:end, preset:'custom', custom_accent:'#123456'}
    for (const [time,dark] of boundaries) {
      class Clock extends Date { constructor() { super('2026-12-03T'+time+':00') } }
      const colors = new Map()
      const root = {dataset:{}, style:{setProperty:(k,v)=>colors.set(k,v)}}
      const window = {}
      runInNewContext(bootstrap, {window, Date:Clock, document:{documentElement:root},
        localStorage:{getItem:()=>JSON.stringify(cached)}, matchMedia:()=>({matches:!dark})})
      assert.equal(root.dataset.mode, dark ? 'dark' : 'light', time)
      assert.equal(colors.get('--custom-color'), cached.custom_accent)
      assert.equal(window.reimburseDarkMode(cached,!dark,new Clock()),dark)
    }
  }
})

function paintSession(storage) {
  const colors = new Map()
  const root = {dataset:{}, style:{setProperty:(key,value)=>colors.set(key,value)}}
  const window = {}
  runInNewContext(bootstrap, {window, document:{documentElement:root}, localStorage:storage,
    matchMedia:()=>({matches:false})})
  return {colors, root, window}
}

function ratio(a,b) {
  function luminance(hex) {
    const [r,g,b] = hex.slice(1).match(/../g).map(v=>parseInt(v,16)/255)
      .map(v=>v<=.04045 ? v/12.92 : ((v+.055)/1.055)**2.4)
    return .2126*r+.7152*g+.0722*b
  }
  const values = [luminance(a), luminance(b)].sort((x,y)=>x-y)
  return (values[1]+.05)/(values[0]+.05)
}

test('custom controls, total gradient and tinted surfaces retain contrast across a cached restart', () => {
  const summary = desktopCss.match(/[^{}]*\[data-preset=custom\][^{}]*\.metric\.total\s*\{([^}]+)\}/)[1]
  const foreground = summary.match(/(?:^|;)\s*color:\s*([^;]+)/)[1]
  const gradientStops = summary.match(/linear-gradient\(\d+deg,([^;]+)\);/)[1].split(',')
  for (const color of ['#7AB3A6','#FFFF00','#63CCFF','#FF99AA','#8B5CF6','#000000','#FFFFFF','#757575']) {
    for (const dark of [false,true]) for (const clean of [false,true]) {
      let cached
      const storage = {getItem:()=>cached, setItem:(_,value)=>{cached=value}}
      const live = paintSession(storage)
      live.window.reimbursePaint({preset:'custom', mode:dark?'dark':'light', custom_accent:color,
        clean_office_mode:clean}, dark, true)
      const first = paintSession(storage)
      assert.deepEqual(first.colors,live.colors)
      assert.deepEqual(first.root.dataset,live.root.dataset)
      const token = name => first.colors.get('--custom-'+name)
      const modeSelector = dark ? '[data-mode=dark]' : ''
      const rule = selector => themeCss.split('}').find(block => block.trimStart().startsWith(':where(:root' + selector + ','))
      const muted = rule('[data-preset=custom]' + modeSelector).match(/--ink-muted:(#\w{6})/)[1]
      const warn = rule(modeSelector).match(/--status-warn-fg:(#\w{6})/)[1]
      assert.equal(token('color'),color)
      if (color === '#7AB3A6') assert.equal(token('fg'),'#000000')
      for (const surface of ['color','hover']) assert.ok(ratio(token('fg'),token(surface))>=4.5)
      const resolve = css => css.trim().replace(/var\(--accent(?:-(fg|hover))?\)/g, (_,key)=>token(key || 'color'))
      for (const stop of gradientStops) assert.ok(ratio(resolve(foreground),resolve(stop))>=4.5)
      for (const surface of ['card','canvas','soft','sidebar','titlebar','subtle']) {
        for (const ink of [token('ink'), muted, warn]) {
          assert.ok(ratio(ink,token(surface))>=4.5, [color,dark,clean,surface,ink].join('/'))
        }
      }
    }
  }
})

test('legacy custom cache waits for the saved source color', () => {
  const storage = {getItem:()=>JSON.stringify({preset:'custom', light:{color:'#527067'}})}
  const {window, colors, root} = paintSession(storage)
  assert.equal(root.dataset.awaitTheme,'true')
  assert.equal(colors.size,0)
  window.reimbursePaint({preset:'custom',custom_accent:'#7AB3A6'},false)
  assert.equal(root.dataset.awaitTheme,undefined)
  assert.equal(colors.get('--custom-color'),'#7AB3A6')
})
