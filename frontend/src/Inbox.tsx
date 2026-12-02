import { useLayoutEffect, useState, type RefObject } from 'react'
import { errorText, get, jobStatusNames, type CaptureReceipt, type DeviceListResponse } from './api'
import { getDesktopRuntimeInfo } from './desktop/bridge'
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

export type PollReader = (signal: AbortSignal) => Promise<void>
export function Inbox({ reader }: { reader: RefObject<PollReader | null> }) {
  const [state, setState] = useState<Reception>()
  const [rows, setRows] = useState<CaptureReceipt[]>()
  const [error, setError] = useState('')
  useLayoutEffect(() => {
    reader.current = async signal => {
      try {
        const [status, captures] = await Promise.all([
          reception(signal), get<CaptureReceipt[]>('/captures?origin=device', signal),
        ])
        if (!signal.aborted) { setState(status); setRows(captures); setError('') }
      } catch (e) { if (!signal.aborted) setError(errorText(e)) }
    }
    return () => { reader.current = null }
  }, [reader])

  return <>
    <div className="inbox-status" role="status"><Icon name="network" size={16}/>
      {error ? <>{error}<button className="text-button" onClick={() => window.dispatchEvent(new Event('workspace-sync'))}>重试</button></> :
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
