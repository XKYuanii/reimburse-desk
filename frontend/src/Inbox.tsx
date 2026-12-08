import { useLayoutEffect, useState, type RefObject } from 'react'
import { errorText, friendlyMessage, get, jobStatusNames, localDateTime, type CaptureReceipt, type DeviceListResponse, type SyncState } from './api'
import { getDesktopRuntimeInfo } from './desktop/bridge'
import { Icon, WorkspaceEmpty } from './ui'

interface Reception { ready: boolean; message: string; action?: string; address?: string; stopping?: boolean }

async function reception(signal: AbortSignal, sync: Promise<SyncState>): Promise<Reception> {
  const [runtime, saved, devices, desktop] = await Promise.all([
    sync,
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
  const host = (devices.mdns_active && devices.mdns_host) || devices.lan_ips[0]
  if (host) url.hostname = host
  return {
    ready: paired,
    message: paired ? '局域网接收已开启' : active.length ? '等待手机完成配对' : '尚未配对手机',
    action: paired ? undefined : active.length ? '继续配对' : '配对手机',
    address: host ? url.origin + '/capture' : undefined,
    stopping: !saved.desktop.listen_lan,
  }
}

export type InboxReader = (signal: AbortSignal, sync: Promise<SyncState>) => Promise<void>
type InboxState = {status:'loading'} | {status:'failed'; error:string} | {status:'ready'; reception:Reception; rows:CaptureReceipt[]}
export function Inbox({ reader }: { reader: RefObject<InboxReader | null> }) {
  const [result, setResult] = useState<InboxState>({status:'loading'})
  useLayoutEffect(() => {
    const page = new AbortController()
    let inFlight: AbortSignal | undefined
    reader.current = async (poll, sync) => {
      if (inFlight && !inFlight.aborted) return
      const signal = AbortSignal.any([page.signal,poll])
      inFlight = signal
      try {
        const [status, rows] = await Promise.all([
          reception(signal,sync), get<CaptureReceipt[]>('/captures?origin=device', signal),
        ])
        if (!signal.aborted) setResult({status:'ready',reception:status,rows})
      } catch (e) { if (!signal.aborted) setResult({status:'failed',error:errorText(e)}) }
      finally { if (inFlight === signal) inFlight = undefined }
    }
    window.dispatchEvent(new Event('inbox-read'))
    return () => { page.abort(); reader.current = null }
  }, [reader])

  const state = result.status === 'ready' ? result.reception : undefined
  function retry() {
    setResult({status:'loading'})
    window.dispatchEvent(new Event('inbox-read'))
  }
  return <>
    <div className="inbox-status" role="status"><Icon name="network" size={16}/>
      {result.status === 'failed' ? <><details><summary>失败原因</summary><p>{result.error}</p></details>
        <button className="text-button" onClick={retry}>重试</button></> :
        state ? <><span>{state.message}</span>{state.address && <span className="inbox-address">{state.address}</span>}
          {state.stopping && <span>重启后停止接收</span>}{state.action && <a className="text-button" href="#settings/phone">{state.action}</a>}</> :
          <span>正在读取接收状态…</span>}
    </div>
    <section className="card inbox-panel"><div className="section-head"><h2>最近收件</h2></div>
      <div className="panel-scroll">{result.status === 'ready' && result.rows.length ? result.rows.map(row =>
        <div className="inbox-row" key={row.capture_id}><Icon name="file" size={18}/>
          <div><a href={'#materials?file=' + row.sha256}>{row.original_name}</a><small>{localDateTime(row.received_at)}</small></div>
          {row.job_status === 'failed' ? <details><summary>识别失败</summary>
            <p>{friendlyMessage(row.job_error, '请核对原件并重新识别')}</p></details> :
            <span>{jobStatusNames[row.job_status]}</span>}</div>) :
        result.status === 'failed' ? <WorkspaceEmpty icon="phone" title="暂时无法读取收件" /> :
        state && <WorkspaceEmpty icon="phone" title="暂无手机来件"
          description={state.ready ? '手机上传的材料会自动显示在这里。' : '手机完成配对后，上传的材料会显示在这里。'} />}</div>
    </section>
  </>
}
