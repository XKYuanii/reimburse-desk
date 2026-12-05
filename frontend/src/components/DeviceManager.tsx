import type { Notify } from '../api'
import { useCallback, useEffect, useState, type FormEvent } from 'react'
import { currentSessionGuard, get, mutate, errorText, localDateTime, type DeviceRecord, type DeviceListResponse } from '../api'
import { getDesktopRuntimeInfo } from '../desktop/bridge'
import { copyText, Icon, Modal } from '../ui'

export function DeviceManager({ notify }: { notify: Notify }) {
  const [port, setPort] = useState<string | null>(null)
  const [devices, setDevices] = useState<DeviceRecord[] | null>(null)
  const [lanIps, setLanIps] = useState<string[]>([])
  const [deviceName, setDeviceName] = useState('我的 iPhone')
  const [minted, setMinted] = useState<{ device: DeviceRecord; token: string } | null>(null)
  const [deviceError, setDeviceError] = useState('')
  const [customBase, setCustomBase] = useState<string | null>(null)
  const [pairLink, setPairLink] = useState<{ deviceId: string; url: string } | null>(null)
  const [shortCode, setShortCode] = useState<{ deviceId: string; code: string; expires: number } | null>(null)
  const [issuing, setIssuing] = useState(false)
  const [revoking,setRevoking] = useState<DeviceRecord|null>(null)
  const [revokeError,setRevokeError] = useState('')
  const [revokeBusy,setRevokeBusy] = useState(false)
  const [deletingDevices, setDeletingDevices] = useState(false)
  useEffect(() => {
    if (!shortCode) return
    const timer = window.setTimeout(() => setShortCode(null), shortCode.expires * 1000 - Date.now())
    return () => window.clearTimeout(timer)
  }, [shortCode])
  const loadDevices = useCallback(async () => {
    const current = currentSessionGuard()
    try {
      const [res, runtime] = await Promise.all([get<DeviceListResponse>('/devices'), getDesktopRuntimeInfo()])
      if (!current()) return
      setPort(new URL(runtime.backend_url).port)
      setDevices(res.devices)
      setLanIps(res.lan_ips)
      setDeviceError('')
    } catch (e) {
      if (!current() || (e instanceof DOMException && e.name === 'AbortError')) return
      setDeviceError('无法读取配对设备，请重新加载')
      setDevices(null)
    }
  }, [])

  useEffect(() => {
    void loadDevices()
  }, [loadDevices])

  async function createDevice(event: FormEvent) {
    event.preventDefault()
    if (!deviceName.trim()) return
    const current = currentSessionGuard()
    setDeviceError('')
    setIssuing(true)
    try {
      const res = await (await mutate('/devices', 'POST', { name: deviceName.trim() })).json() as {
        device: DeviceRecord
        token: string
      }
      if (!current()) return
      setMinted(res)
      await loadDevices()
      if (!current()) return
      await generateShortCode(res.device.device_id)
    } catch (e) {
      if (current() && !(e instanceof DOMException && e.name === 'AbortError')) setDeviceError(errorText(e))
    } finally {
      if (current()) setIssuing(false)
    }
  }

  async function revoke(id: string) {
    if (revokeBusy) return
    const current = currentSessionGuard()
    setRevokeBusy(true); setRevokeError('')
    try {
      await mutate('/devices/' + encodeURIComponent(id), 'DELETE')
      if (!current()) return
      setPairLink(null)
      if (shortCode?.deviceId === id) setShortCode(null)
      if (minted?.device.device_id === id) setMinted(null)
      await loadDevices()
      if (!current()) return
      setRevoking(null); notify('已吊销该设备凭据')
    } catch (e) {
      if (current() && !(e instanceof DOMException && e.name === 'AbortError')) setRevokeError(errorText(e))
    } finally {
      if (current()) setRevokeBusy(false)
    }
  }

  async function deleteRevoked(id?: string) {
    const current = currentSessionGuard()
    setDeletingDevices(true)
    setDeviceError('')
    try {
      const path = id ? '/devices/' + encodeURIComponent(id) + '/record' : '/devices/revoked'
      const { deleted } = await (await mutate(path, 'DELETE')).json()
      if (!current()) return
      await loadDevices()
      if (!current()) return
      notify(id ? '已删除设备记录' : `已清理 ${deleted} 条已吊销设备记录`)
    } catch (e) {
      if (current() && !(e instanceof DOMException && e.name === 'AbortError')) setDeviceError(errorText(e))
    } finally {
      if (current()) setDeletingDevices(false)
    }
  }

  const revokedCount = devices?.filter(d => d.revoked_at).length ?? 0
  const baseLanUrl = lanIps[0] && port !== null ? 'http://' + lanIps[0] + (port ? ':' + port : '') : ''
  function dailyAddress() {
    const base = new URL((customBase ?? baseLanUrl).trim())
    if (!['http:', 'https:'].includes(base.protocol) || base.username || base.password || base.pathname !== '/' || base.search || base.hash) {
      throw new Error('请填写完整的 HTTP 或 HTTPS 服务根地址')
    }
    return base.origin + '/capture'
  }
  async function generateShortCode(id: string) {
    const current = currentSessionGuard()
    setIssuing(true)
    try {
      const res = await (await mutate('/devices/' + encodeURIComponent(id) + '/pairing-code?numeric=true', 'POST')).json()
      if (!current()) return
      setShortCode({ deviceId: id, code: res.code, expires: res.expires_at })
      setDeviceError('')
    } catch (e) {
      if (current() && !(e instanceof DOMException && e.name === 'AbortError')) setDeviceError(errorText(e))
    } finally {
      if (current()) setIssuing(false)
    }
  }
  async function copyPairingLink(id: string) {
    const current = currentSessionGuard()
    setPairLink(null)
    try {
      const base = dailyAddress()
      const result = await (await mutate('/devices/' + encodeURIComponent(id) + '/pairing-code', 'POST')).json()
      if (!current()) return
      const link = base + '?code=' + encodeURIComponent(result.code)
      const copied = await copyText(link)
      if (!current()) return
      if (copied) notify('已复制配对链接，5 分钟内可兑换一次')
      else { setPairLink({deviceId: id, url: link}); notify('请选中并复制配对链接','error') }
      setDeviceError('')
    } catch (e) {
      if (current() && !(e instanceof DOMException && e.name === 'AbortError')) setDeviceError(errorText(e))
    }
  }
  async function copyValue(value: string, label: string) {
    const copied = await copyText(value)
    notify(copied ? '已复制' + label : '复制失败，请手动选中' + label, copied ? 'success' : 'error')
  }

  if (!devices) return <p className="hint">{deviceError || '正在读取设备…'} <button className="text-button" onClick={() => void loadDevices()}>刷新</button></p>
  return <section className="card capture-card">
    <div className="section-head">
      <div className="heading-icon"><Icon name="shield" size={19} /><h2>设备配对管理</h2></div>
      {revokedCount > 0 && <button type="button" className="text-button" disabled={deletingDevices}
        onClick={() => void deleteRevoked()}>清理已吊销（{revokedCount}）</button>}
    </div>
    <p className="hint">
      在电脑的设置中开启局域网访问并重启报销台，让手机连接同一网络后打开下方地址。
    </p>
    <div className="pairing-section">
      <h3>手机日常访问地址</h3>
      <p className="hint">配对后可收藏此地址或添加到手机主屏幕。电脑 IP 或端口变化时，请使用新地址。</p>
      <div className="token-bar"><input aria-label="手机日常访问地址" type="url" placeholder="http://电脑局域网IP:8000"
        value={customBase ?? baseLanUrl} onFocus={e => e.target.select()} onChange={e => { setCustomBase(e.target.value); setPairLink(null) }} />
        <button className="btn secondary" onClick={async () => {
          try {
            const copied = await copyText(dailyAddress())
            notify(copied ? '已复制手机日常访问地址' : '请选中地址并手动复制',copied ? 'success' : 'error')
            setDeviceError('')
          } catch { setDeviceError('请先填写有效的服务根地址') }
        }}>复制访问地址</button></div>
    </div>
    <div className="pairing-section"><h3>添加设备</h3>
      <p className="hint">在手机上打开日常访问地址，输入 6 位配对码。浏览器授权持续到设备被吊销。</p>
      <form className="token-bar" onSubmit={createDevice}>
        <input aria-label="设备名称" value={deviceName} onChange={e => setDeviceName(e.target.value)} placeholder="设备名称，例如：我的 iPhone" maxLength={120} />
        <button className="btn primary" type="submit" disabled={issuing}>添加设备并生成 6 位配对码</button>
      </form>
    </div>
    {deviceError && <p className="error">{deviceError}</p>}
    {devices.length > 0 && (
      <ul className="device-list" aria-label="配对设备">
        {devices.map(d => (
          <li key={d.device_id} className="device-item">
            <div className="device-main">
              <div className="device-info">
                <strong>{d.name}</strong>
                <small>创建：{localDateTime(d.created_at)} · 最近活跃：{d.last_seen_at ? localDateTime(d.last_seen_at) : '尚未使用'}</small>
              </div>
              <div className="device-actions">
                {d.revoked_at ? <>
                  <span className="badge revoked">已吊销</span>
                  <button type="button" className="text-button danger" disabled={deletingDevices}
                    aria-label={'删除设备记录：' + d.name} onClick={() => void deleteRevoked(d.device_id)}>删除</button>
                </> : <>
                  <button type="button" className="btn secondary" disabled={issuing} onClick={() => void generateShortCode(d.device_id)}>生成 6 位配对码</button>
                  <button type="button" className="text-button" onClick={() => void copyPairingLink(d.device_id)}>复制配对链接</button>
                  <button type="button" className="text-button danger" onClick={() => { setRevokeError(''); setRevoking(d) }}>吊销</button>
                </>}
              </div>
            </div>
            {!d.revoked_at && shortCode?.deviceId === d.device_id && <div className="device-pairing-code">
              <output className="pairing-digits" aria-label="6 位配对码">{shortCode.code.slice(0, 3)}<span>{shortCode.code.slice(3)}</span></output>
              <button type="button" className="text-button" onClick={() => void copyValue(shortCode.code, '配对码')}>复制配对码</button>
              <small>{new Date(shortCode.expires * 1000).toLocaleTimeString('zh-CN', {hour: '2-digit', minute: '2-digit', hour12: false})} 前有效 · 10 分钟内单次可用</small>
            </div>}
            {!d.revoked_at && pairLink?.deviceId === d.device_id && <label className="capture-field">配对链接（5 分钟内单次有效）
              <input readOnly value={pairLink.url} onFocus={e => e.target.select()} /></label>}
            {!d.revoked_at && minted?.device.device_id === d.device_id && <details className="device-secret">
              <summary>快捷指令设备凭据 · 仅本次创建时可复制</summary>
              <div><code>{minted.token}</code>
                <button type="button" className="btn secondary" onClick={() => void copyValue(minted.token, '设备凭据')}>复制设备凭据</button>
              </div>
            </details>}
          </li>
        ))}
      </ul>
    )}
    {revoking && <Modal title="吊销设备凭据" busy={revokeBusy} onClose={()=>setRevoking(null)}>
      <div className="form-body"><p>吊销「{revoking.name}」后，此设备需重新配对才能上传材料。</p>
        {revokeError && <p className="error" role="alert">{revokeError}</p>}</div>
      <div className="modal-foot"><button className="btn secondary" data-initial-focus disabled={revokeBusy} onClick={()=>setRevoking(null)}>取消</button>
        <button className="btn danger" disabled={revokeBusy} onClick={()=>void revoke(revoking.device_id)}>确认吊销</button></div>
    </Modal>}
  </section>
}
