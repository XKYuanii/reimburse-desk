import { useEffect, useState } from 'react'
import { errorText, get, jobStatusNames, type CaptureReceipt, type DeviceListResponse } from './api'
import { getDesktopRuntimeInfo, onWindowVisible } from './desktop/bridge'
import { Icon, WorkspaceEmpty } from './ui'

interface Reception { ready: boolean; message: string; action?: string; address?: string; stopping?: boolean }

async function reception(signal: AbortSignal): Promise<Reception> {
  const [runtime, saved, devices, desktop] = await Promise.all([
    get<{ listen_lan: boolean | null }>('/settings/runtime', signal),
    get<{ desktop: { listen_lan: boolean } }>('/settings?section=network', signal),
    get<DeviceListResponse>('/devices', signal), getDesktopRuntimeInfo(),
  ])
  if (runtime.listen_lan === null) throw new Error('无法确认局域网接收状态')
  if (!runtime.listen_lan) return saved.desktop.listen_lan
    ? { ready: false, message: '局域网接收已保存，重启后生效' }
    : { ready: false, message: '局域网接收未开启', action: '前往开启' }
  const active = devices.devices.filter(device => device.revoked_at === null)
  const paired = active.some(device => device.last_seen_at !== null)
  const url = new URL(desktop.backend_url)
  if (devices.lan_ips.length === 1) url.hostname = devices.lan_ips[0]
  return {
    ready: paired,
    message: paired ? '局域网接收已开启' : active.length ? '等待手机完成配对' : '尚未配对手机',
    action: paired ? undefined : active.length ? '继续配对' : '配对手机',
    address: devices.lan_ips.length === 1 ? url.origin + '/capture' : undefined,
    stopping: !saved.desktop.listen_lan,
  }
}

export function Inbox() {
  const [state, setState] = useState<Reception>()
  const [rows, setRows] = useState<CaptureReceipt[]>()
  const [error, setError] = useState('')
  const [attempt, setAttempt] = useState(0)
  useEffect(() => {
    let active = true
    let nativeVisible = false
    let timer: number | undefined
    let pending: AbortController | undefined
    const visible = () => active && nativeVisible && document.visibilityState === 'visible'
    const cancel = () => { clearTimeout(timer); pending?.abort(); pending = undefined }
    async function refresh() {
      clearTimeout(timer)
      if (!visible() || pending) return
      const request = new AbortController()
      pending = request
      let interval = 5000
      try {
        const [status, captures] = await Promise.all([
          reception(request.signal), get<CaptureReceipt[]>('/captures?origin=device', request.signal),
        ])
        if (request.signal.aborted) return
        setState(status); setRows(captures); setError('')
        if (captures.some(row => row.job_status === 'queued' || row.job_status === 'running')) interval = 1500
      } catch (e) {
        if (!request.signal.aborted) setError(errorText(e))
      } finally {
        if (pending === request) {
          pending = undefined
          if (visible()) timer = window.setTimeout(refresh, interval)
        }
      }
    }
    const sync = () => { if (visible()) void refresh(); else cancel() }
    const subscription = onWindowVisible(value => { nativeVisible = value; sync() })
    void subscription.catch(e => { if (active) setError(errorText(e)) })
    document.addEventListener('visibilitychange', sync)
    window.addEventListener('focus', sync)
    return () => {
      active = false; cancel()
      document.removeEventListener('visibilitychange', sync)
      window.removeEventListener('focus', sync)
      void subscription.then(stop => stop(), () => {})
    }
  }, [attempt])

  return <>
    <div className="inbox-status" role="status"><Icon name="network" size={16}/>
      {error ? <>{error}<button className="text-button" onClick={() => setAttempt(n => n + 1)}>重试</button></> :
        state ? <><span>{state.message}</span>{state.address && <span className="inbox-address">{state.address}</span>}
          {state.stopping && <span>重启后停止接收</span>}{state.action && <a className="text-button" href="#settings/phone">{state.action}</a>}</> :
          <span>正在读取接收状态…</span>}
    </div>
    <section className="card inbox-panel"><div className="section-head"><h2>最近收件</h2></div>
      <div className="panel-scroll">{rows?.length ? rows.map(row =>
        <div className="inbox-row" key={row.capture_id}><Icon name="file" size={18}/>
          <div><a href={'#materials?file=' + row.sha256}>{row.original_name}</a><small>{new Date(row.received_at).toLocaleString('zh-CN')}</small></div>
          <span title={row.job_error || undefined}>{jobStatusNames[row.job_status]}</span></div>) :
        error ? <WorkspaceEmpty icon="phone" title="暂时无法读取收件" /> :
        rows && state && <WorkspaceEmpty icon="phone" title="暂无手机来件"
          description={state.ready ? '手机上传的材料会自动显示在这里。' : '手机完成配对后，上传的材料会显示在这里。'} />}</div>
    </section>
  </>
}
