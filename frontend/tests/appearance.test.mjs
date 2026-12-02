import assert from 'node:assert/strict'
import {readFileSync} from 'node:fs'
import test from 'node:test'
import {runInNewContext} from 'node:vm'

const bootstrap = readFileSync(new URL('../public/appearance.js', import.meta.url), 'utf8')

test('scheduled first paint and live resolver agree at local minute boundaries', () => {
  for (const [start,end,boundaries] of [
    ['22:00','07:00', [['21:59',false],['22:00',true],['00:00',true],['06:59',true],['07:00',false]]],
    ['18:00','23:00', [['00:00',false],['17:59',false],['18:00',true],['22:59',true],['23:00',false]]],
  ]) {
    const cached = {mode:'schedule', dark_start:start, dark_end:end, preset:'custom',
      light:{color:'#123456'}, dark:{color:'#abcdef'}}
    for (const [time,dark] of boundaries) {
      class Clock extends Date { constructor() { super('2026-12-03T'+time+':00') } }
      const colors = new Map()
      const root = {dataset:{}, style:{setProperty:(k,v)=>colors.set(k,v)}}
      const window = {}
      runInNewContext(bootstrap, {window, Date:Clock, document:{documentElement:root},
        localStorage:{getItem:()=>JSON.stringify(cached)}, matchMedia:()=>({matches:!dark})})
      assert.equal(root.dataset.mode, dark ? 'dark' : 'light', time)
      assert.equal(colors.get('--custom-color'), dark ? cached.dark.color : cached.light.color)
      assert.equal(window.reimburseDarkMode(cached,!dark,new Clock()),dark)
    }
  }
})
