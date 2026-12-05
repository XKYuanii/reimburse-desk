import type { Notify } from './api'
import { useEffect, useEffectEvent, useLayoutEffect, useRef, useState, type FormEvent, type ReactNode, type RefObject } from 'react'
import { VirtualEndpointNotice, virtualEndpointCode } from './VirtualEndpointNotice'
import { ApiError, currentSessionGuard, downloadZip, errorText, friendlyMessage, get, mutate, readRoute, request, type ModelConnection, type TextModelSettings } from './api'
import { ThemeSettings } from './theme/ThemeSettings'
import { DeviceManager } from './components/DeviceManager'
import { getExportDir,pickExportDir,clearExportDir,getAutostart,getDesktopRuntimeInfo,isDesktop,onFileDrop,openDataDir,readSelectedFile,setAutostart } from './desktop/bridge'
import { copyText, useFormProblem, Icon, type IconName } from './ui'

interface NetworkSettings { listen_lan: boolean; port: number }
interface ModelOptions extends ModelConnection {
  enabled: boolean
  model: string
  timeout_seconds: number
  send_payment_images: boolean
  send_detail_images: boolean
  send_invoice_images: boolean
}
interface ModelSettings extends ModelOptions { has_api_key: boolean; api_key_mask: string }
interface Preferences { desktop: NetworkSettings; autostart: boolean; llm: ModelSettings; text_llm: TextModelSettings }
interface StorageStats {
  original_count: number
  expense_count: number
  total_bytes: number
  font: { compliant: boolean; detail: string }
}
interface Settings extends Preferences { storage: StorageStats }
type Verification = { ok: true; counts: { originals: number; derived: number; ocr_staging: number } }
  | { ok: false; errors: string[] }
type Feedback = { ok: boolean; message: string; code?: string } | null
type DescribeError = (error: unknown) => string

function FeedbackLine({ result, model, locate, id }: { id?:string; result: Feedback; model?: 'vision' | 'text'; locate?: () => void }) {
  if (result?.code === virtualEndpointCode && model && locate) {
    return <div className="setting-feedback failure" role="status">
      <VirtualEndpointNotice model={model} detail={result.message} locate={locate}/></div>
  }
  return result && <p id={id} className={'setting-feedback ' + (result.ok ? 'success' : 'failure')} role="status">
    <Icon name={result.ok ? 'circleCheck' : 'info'} size={15} />{result.message}</p>
}

function CardTitle({ icon, title, id }: { icon: IconName; title: string; id?: string }) {
  return <div className="setting-heading"><span className="setting-symbol"><Icon name={icon} size={20} /></span>
    <h2 id={id}>{title}</h2></div>
}

function Toggle({ label, hint, checked, change, disabled = false }: {
  label: string; hint: string; checked: boolean; change: (value: boolean) => void; disabled?: boolean
}) {
  return <label className="toggle-row">
    <span><strong>{label}</strong><small>{hint}</small></span>
    <input type="checkbox" role="switch" checked={checked} disabled={disabled} onChange={e => change(e.target.checked)} />
  </label>
}

async function patch(body: object): Promise<Preferences> {
  return (await mutate('/settings', 'PATCH', body)).json()
}

function DesktopCard({ saved, storage, onSaved, describe }: {
  saved: NetworkSettings; storage: StorageStats; onSaved: (value: NetworkSettings) => void; describe: DescribeError
}) {
  const [lanDraft, setLan] = useState<boolean>()
  const [portDraft, setPort] = useState<string>()
  const lan = lanDraft ?? saved.listen_lan
  const port = portDraft ?? String(saved.port)
  const [busy, setBusy] = useState(false)
  const [feedback, setFeedback] = useState<Feedback>(null)
  const {formProblem,errorId} = useFormProblem(feedback?.message)
  const dirty = lan !== saved.listen_lan || Number(port) !== saved.port
  async function save(event: FormEvent<HTMLFormElement>) {
    event.preventDefault()
    const problem = formProblem(event.currentTarget)
    if (problem) { setFeedback({ ok: false, message: problem }); return }
    setBusy(true); setFeedback(null)
    try {
      const desktop = { ...(lan !== saved.listen_lan && { listen_lan: lan }),
        ...(Number(port) !== saved.port && { port: Number(port) }) }
      const result = await patch({ desktop })
      onSaved(result.desktop); setPort(undefined); setLan(undefined)
      setFeedback({ ok: true, message: '网络设置已保存，重启桌面客户端后生效' })
    } catch (e) { setFeedback({ ok: false, message: describe(e) }) }
    finally { setBusy(false) }
  }
  return <section className="card setting-card desktop-card" aria-labelledby="desktop-title">
    <CardTitle icon="monitor" title="桌面运行与网络" id="desktop-title" />
    <form noValidate onSubmit={save}><fieldset className="settings-fields" disabled={busy} onChange={() => setFeedback(null)}>
      <legend className="field-title">监听模式</legend>
      <div className="listen-options">{[false, true].map(value => <label key={String(value)} className="listen-option">
        <input type="radio" name="listen" checked={lan === value} onChange={() => setLan(value)} />
        <span><strong>{value ? '局域网' : '仅本机'}</strong><small>{value ? '0.0.0.0' : '127.0.0.1'}</small></span>
        <Icon name={value ? 'network' : 'monitor'} size={17} />
      </label>)}</div>
      <div className="port-row"><label className="field-title" htmlFor="desktop-port">服务端口</label>
        <input id="desktop-port" type="number" min="1" max="65535" required inputMode="numeric"
          value={port} onChange={e => setPort(e.target.value)} /></div>
      <p className="field-hint">{lan ? '允许同一网络内已配对的 iPhone 上传材料。' : '仅此电脑可访问；iPhone 传图需启用局域网。'}</p>
      {dirty && <p className="restart-note"><Icon name="refresh" size={14} />重启桌面客户端后生效</p>}
      <div className="desktop-footer"><div className="system-badges">
        <span><Icon name="storage" size={13} />本机存储</span>
        <span className={storage.font.compliant ? 'font-ok' : 'font-warning'} title={storage.font.detail}>
          <Icon name={storage.font.compliant ? 'circleCheck' : 'info'} size={13} />
          {storage.font.compliant ? 'OFL 字体可用' : 'OFL 字体待配置'}</span></div>
        <button className="btn secondary" disabled={!dirty || busy}>保存网络设置</button></div>
    </fieldset></form>
    {!storage.font.compliant && <p className="field-hint">{storage.font.detail}</p>}
    <FeedbackLine id={errorId} result={feedback} />
  </section>
}

const privacyOptions = [
  { key: 'send_payment_images', label: '支付截图', hint: '含付款金额和收款方信息' },
  { key: 'send_detail_images', label: '商品详情截图', hint: '含商品名称、数量与订单明细' },
  { key: 'send_invoice_images', label: '图片发票', hint: '含票号、购销方及税额' },
] as const

function connectionOptions({base_url, api_protocol, proxy_url, allow_virtual_ip}: ModelConnection): ModelConnection {
  return {base_url, api_protocol, proxy_url, allow_virtual_ip}
}

function requestAddress(connection: ModelConnection, savedBase: string) {
  try {
    const value = connection.base_url
    const parts = /^https:\/\/([^/@]+)(\/.*)?$/i.exec(value)
    if (!parts || /[^\x21-\x7e]|[\\?#%]/.test(value)) return ''
    const url = new URL(value)
    // Keep the literal gateway path, including dot segments, as sent by the backend.
    const host = parts[1].replace(/:\d*$/, '').toLowerCase()
    let path = (parts[2] || '').replace(/\/+$/, '')
    if (!path && connection.base_url.replace(/\/+$/, '') !== savedBase) path = '/v1'
    path = path.replace(/\/(chat\/completions|responses)$/, '')
    return 'https://' + host + (url.port ? ':' + url.port : '') + path
      + (connection.api_protocol === 'responses' ? '/responses' : '/chat/completions')
  } catch { return '' }
}

function useConnectionDisclosure(focused: boolean) {
  const [expanded, setExpanded] = useState(focused)
  const [focusRequest, requestFocus] = useState(0)
  const advanced = useRef<HTMLDetailsElement>(null)
  function locate() {
    setExpanded(true)
    requestFocus(n => n + 1)
  }
  useLayoutEffect(() => { if (focused) locate() }, [focused])
  useLayoutEffect(() => {
    if (!focusRequest || !advanced.current) return
    advanced.current.open = true
    const toggle = advanced.current.querySelector<HTMLInputElement>('[role=switch]')
    toggle?.focus({ preventScroll: true })
    toggle?.scrollIntoView({ block: 'center' })
  }, [focusRequest])
  return { expanded, setExpanded, advanced, locate }
}

function ConnectionField({ title, hint, full, children }: {
  title: string; hint?: string; full?: boolean; children: ReactNode
}) {
  return <label className={'connection-field' + (full ? ' full-field' : '')}>
    <span>{title}{hint && <small>{hint}</small>}</span>{children}</label>
}

function ConnectionFields({draft, savedBase, change, required, advanced}: {
  draft: ModelConnection; savedBase: string; required?: boolean
  advanced: RefObject<HTMLDetailsElement | null>
  change: (patch: Partial<ModelConnection>) => void
}) {
  const address = requestAddress(draft, savedBase)
  return <>
    <ConnectionField title="服务地址" hint="仅支持 HTTPS" full>
      <input type="url" name="base_url" pattern="https://.+" title="请输入 https:// 开头的服务地址" required={required}
        placeholder="https://api.example.com/v1" maxLength={2048} spellCheck={false} autoCapitalize="none"
        value={draft.base_url} onChange={e => change({base_url: e.target.value})} /></ConnectionField>
    <ConnectionField title="接口协议" full><select name="api_protocol" value={draft.api_protocol}
      onChange={e => change({api_protocol: e.target.value as ModelConnection['api_protocol']})}>
      <option value="chat_completions">Chat Completions</option><option value="responses">Responses</option>
    </select></ConnectionField>
    {address && <p className="full-field field-hint request-address">最终请求地址 <output>{address}</output></p>}
    <details className="full-field" ref={advanced}><summary>高级连接设置</summary>
      <ConnectionField title="本机 HTTP 代理"><input name="proxy_url" value={draft.proxy_url} placeholder="http://127.0.0.1:端口"
        spellCheck={false} autoComplete="off" onChange={e => change({proxy_url: e.target.value})} /></ConnectionField>
      <Toggle label="虚拟地址兼容" hint="允许模型域名解析到 198.18.0.0/15" checked={draft.allow_virtual_ip}
        change={value => change({allow_virtual_ip: value})} />
    </details>
  </>
}

function modelOptions(settings: ModelSettings): ModelOptions {
  const { has_api_key: _hasKey, api_key_mask: _mask, ...options } = settings
  return options
}

function ModelCard({ saved, onSaved, describe, focused }: {
  saved: ModelSettings; onSaved: (value: ModelSettings) => void; describe: DescribeError; focused: boolean
}) {
  const [baseline, setBaseline] = useState(saved)
  const [draft, setDraft] = useState(() => modelOptions(saved))
  const [seconds, setSeconds] = useState(String(saved.timeout_seconds))
  const [key, setKey] = useState('')
  const [clearKey, setClearKey] = useState(false)
  const { expanded, setExpanded, advanced, locate } = useConnectionDisclosure(focused)
  const [action, setAction] = useState<'test' | 'save' | null>(null)
  const [result, setResult] = useState<Feedback>(null)
  const {formProblem,errorId} = useFormProblem(result?.message)
  const form = useRef<HTMLFormElement>(null)
  if (baseline !== saved) {
    setBaseline(saved); setDraft(modelOptions(saved)); setSeconds(String(saved.timeout_seconds))
    setKey(''); setClearKey(false)
  }
  const options = { ...draft, timeout_seconds: Number(seconds) }
  const changes = Object.fromEntries(Object.entries(options).filter(([name, value]) => saved[name as keyof ModelOptions] !== value))
  const payload = { ...changes, ...(key ? { api_key: key } : clearKey ? { api_key: '' } : {}) }
  const dirty = Object.keys(payload).length > 0
  const endpointChanged = saved.base_url !== draft.base_url
  const dropsKey = saved.has_api_key && !key && (endpointChanged || clearKey)

  function update(patch: Partial<ModelOptions>) {
    if ('base_url' in patch) setKey('')
    setDraft(previous => ({ ...previous, ...patch }))
    setResult(null)
  }
  async function submit(mode: 'save' | 'test') {
    if (!form.current) return
    const problem = formProblem(form.current)
    if (problem) {
      setExpanded(true)
      setResult({ ok: false, message: problem })
      return
    }
    if ((mode === 'test' || draft.enabled) && (!draft.base_url.trim() || !draft.model.trim())) {
      setExpanded(true)
      setResult({ ok: false, message: '请填写服务地址和模型名称' })
      return
    }
    setAction(mode); setResult(null)
    try {
      if (mode === 'test') {
        const reply = await (await mutate('/settings/llm/test', 'POST', { ...payload, expected_base_url: saved.base_url })).json()
        setResult({ ok: reply.ok === true, message: reply.ok === true ? '已连接到模型服务' : '模型服务响应异常，请核对配置' })
      } else {
        const reply = await patch({ llm: { ...payload, expected_base_url: saved.base_url } })
        onSaved(reply.llm)
        setResult({ ok: true, message: '识别设置已保存' })
      }
    } catch (e) { setResult({ ok: false, message: describe(e), code: e instanceof ApiError ? e.code : undefined }) }
    finally { setAction(null) }
  }

  return <section className="card setting-card model-card" aria-labelledby="model-title">
    <form ref={form} noValidate onSubmit={e => { e.preventDefault(); void submit('save') }}>
      <fieldset className="settings-fields" disabled={!!action}>
        <div className="model-intro">
          <CardTitle icon="spark" title="视觉多模态识图" id="model-title" />
          <p className="model-description">本地识别失败时，将获准的截图原图发送给视觉模型。XML、OFD 和文字 PDF 仅在本机处理。</p>
          {saved.base_url.startsWith('http://') && <p className="restart-note">旧端点已停止外发，请将服务地址升级为 HTTPS。</p>}
          <Toggle label="启用视觉识图" hint="可分别设置允许发送的图片类型" checked={draft.enabled}
            change={value => { update({enabled: value}); if (value) setExpanded(true) }} />
          <FeedbackLine id={errorId} result={result} model="vision" locate={locate} />
        </div>
        <button className="disclosure" type="button" aria-expanded={expanded} aria-controls="vision-options"
          onClick={() => setExpanded(!expanded)}>{expanded ? '收起连接配置' : '展开连接配置'} <Icon name="chevron" size={16} /></button>
        <div id="vision-options" hidden={!expanded}>
          <div className="model-fields">
            <ConnectionFields draft={draft} savedBase={saved.base_url} change={update} advanced={advanced} />
            <ConnectionField title="模型名称"><input value={draft.model} onChange={e => update({model: e.target.value})}
              placeholder="服务商提供的模型名" maxLength={256} spellCheck={false} autoCapitalize="none" /></ConnectionField>
            <ConnectionField title="超时时间（秒）"><input type="number" min="1" max="120" inputMode="numeric" required value={seconds}
              onChange={e => { setSeconds(e.target.value); setResult(null) }} /></ConnectionField>
            <div className="full-field secret-field"><label htmlFor="vision-key">密钥</label>
              {saved.has_api_key && <span className="masked-key">{clearKey ? '待清除' : '已配置 ' + saved.api_key_mask}</span>}
              <input id="vision-key" type="password" autoComplete="new-password" spellCheck={false} maxLength={4096}
                placeholder={saved.has_api_key ? '输入新密钥以替换' : '输入密钥（如服务商需要）'} value={key}
                onChange={e => { setKey(e.target.value); setClearKey(false); setResult(null) }} />
              {saved.has_api_key && <button type="button" className="text-button" onClick={() => {
                setKey(''); setClearKey(!clearKey); setResult(null)
              }}>{clearKey ? '撤销清除' : '清除密钥'}</button>}
              <small>{dropsKey ? '保存后将清除原密钥。' : '密钥仅保存在本机，备份包自动排除密钥。'}</small>
            </div>
          </div>
          <fieldset className="privacy-list"><legend className="field-title">允许外发的图片</legend>
            {privacyOptions.map(({ key: name, label, hint }) => <Toggle key={name} label={label} hint={hint}
              checked={draft[name]} change={value => update({[name]: value})} />)}
          </fieldset>
        </div>
        <div className="model-actions" data-dirty={dirty} hidden={!expanded && !dirty}>
          {expanded && <button type="button" className="btn secondary" onClick={() => void submit('test')}>
            <Icon name="link" size={15} />{action === 'test' ? '测试中…' : '测试连通性'}</button>}
          <button className="btn primary" disabled={!dirty}>{action === 'save' ? '正在保存…' : '保存识别设置'}</button>
        </div>
      </fieldset>
    </form>
  </section>
}

function TextModelCard({ saved, onSaved, onUsage, describe, focused }: {
  saved: TextModelSettings; onSaved: (value: TextModelSettings) => void
  onUsage: (value: TextModelSettings['usage']) => void; describe: DescribeError; focused: boolean
}) {
  const [enabledDraft, setEnabled] = useState<boolean>()
  const enabled = enabledDraft ?? saved.enabled
  const [assistDraft, setAssist] = useState<boolean>()
  const assist = assistDraft ?? saved.bundle_assist_enabled
  const { expanded, setExpanded, advanced, locate } = useConnectionDisclosure(focused)
  const [busy, setBusy] = useState<'save' | 'test' | null>(null)
  const [feedback, setFeedback] = useState<Feedback>(null)
  const {formProblem,errorId} = useFormProblem(feedback?.message)
  const [dirty, setDirty] = useState(false)
  const [clearKey, setClearKey] = useState(false)
  const form = useRef<HTMLFormElement>(null)
  const secret = useRef<HTMLInputElement>(null)
  const [connection, setConnection] = useState<ModelConnection>(() => connectionOptions(saved))
  const [formEndpoint, setFormEndpoint] = useState(saved.base_url)
  if (formEndpoint !== saved.base_url) {
    setFormEndpoint(saved.base_url); setConnection(connectionOptions(saved)); setEnabled(undefined); setAssist(undefined); setDirty(false); setClearKey(false)
  }

  async function submit(mode: 'save' | 'test') {
    if (!form.current) return
    const problem = formProblem(form.current)
    if (problem) {
      setExpanded(true)
      setFeedback({ ok: false, message: problem })
      return
    }
    const fields = new FormData(form.current)
    const options = { ...connection, enabled, bundle_assist_enabled: assist, model: String(fields.get('model')).trim(),
      timeout_seconds: Number(fields.get('timeout_seconds')), max_input_chars: Number(fields.get('max_input_chars')),
      monthly_max_calls: Number(fields.get('monthly_max_calls')) }
    if (mode === 'test' && (!options.base_url || !options.model)) {
      setExpanded(true); setFeedback({ ok: false, message: '请填写服务地址和模型名称' }); return
    }
    const changes = Object.fromEntries(Object.entries(options).filter(([k, v]) => saved[k as keyof typeof options] !== v))
    const key = secret.current?.value
    const draft = { ...changes, expected_base_url: saved.base_url, ...(key || clearKey ? { api_key: key || '' } : {}) }
    setBusy(mode); setFeedback(null)
    try {
      if (mode === 'test') {
        await mutate('/settings/text-llm/test', 'POST', draft)
        setFeedback({ ok: true, message: '已连接到模型服务' })
      } else {
        const reply = (await patch({ text_llm: draft })).text_llm
        onSaved(reply)
        if (secret.current) secret.current.value = ''
        setEnabled(undefined); setAssist(undefined); setDirty(false); setClearKey(false)
        setFeedback({ ok: true, message: '字段整理设置已保存' })
      }
    } catch (e) { setFeedback({ ok: false, message: describe(e), code: e instanceof ApiError ? e.code : undefined }) }
    finally {
      if (mode === 'test') {
        try { onUsage((await get<Settings>('/settings')).text_llm.usage) } catch { /* Keep last known usage. */ }
      }
      setBusy(null)
    }
  }

  return <section className="card setting-card model-card" aria-labelledby="text-model-title">
    <form ref={form} key={saved.base_url} noValidate onChange={() => { setDirty(true); setFeedback(null) }}
      onSubmit={event => { event.preventDefault(); void submit('save') }}>
      <fieldset className="settings-fields" disabled={!!busy}>
        <div className="model-intro">
          <CardTitle icon="book" title="纯文本字段整理" id="text-model-title" />
          <p className="model-description">仅发送脱敏后的识别文本，用于整理字段或辅助归集。</p>
          <Toggle label="启用字段整理" hint="默认关闭 · 仅缺关键字段时按需触发" checked={enabled}
            change={value => { setEnabled(value); if (value) setExpanded(true) }} />
          <Toggle label="大模型辅助归集" hint="仅在点击分析时发送脱敏摘要，归集建议需手动确认。" checked={assist}
            disabled={!enabled} change={setAssist} />
          <p className="field-hint">模型 {saved.model || '未配置'} · 本月 {saved.usage.calls} / {saved.monthly_max_calls} 次</p>
          <FeedbackLine id={errorId} result={feedback} model="text" locate={locate} />
        </div>
        <button type="button" className="disclosure" aria-expanded={expanded} aria-controls="text-model-options"
          onClick={() => setExpanded(!expanded)}>{expanded ? '收起连接配置' : '展开连接配置'} <Icon name="chevron" size={16} /></button>
        <div id="text-model-options" hidden={!expanded}><div className="model-fields">
          <ConnectionFields draft={connection} savedBase={saved.base_url} advanced={advanced} required={enabled} change={patch => {
            if ('base_url' in patch && secret.current) secret.current.value = ''
            setConnection(previous => ({...previous, ...patch}))
          }} />
          <ConnectionField title="模型名称"><input name="model" required={enabled} placeholder="服务商提供的模型名" maxLength={256} defaultValue={saved.model} spellCheck={false} /></ConnectionField>
          <ConnectionField title="月度调用上限"><input name="monthly_max_calls" type="number" min="0" max="100000" required defaultValue={saved.monthly_max_calls} /></ConnectionField>
          <ConnectionField title="最长输入（字符）"><input name="max_input_chars" type="number" min="1" max="32000" required defaultValue={saved.max_input_chars} /></ConnectionField>
          <ConnectionField title="超时时间（秒）"><input name="timeout_seconds" type="number" min="1" max="120" required defaultValue={saved.timeout_seconds} /></ConnectionField>
          <div className="full-field secret-field"><label htmlFor="text-key">密钥</label>
            {saved.has_api_key && <span className="masked-key">{clearKey ? '待清除' : '已配置'}</span>}
            <input ref={secret} id="text-key" type="password" autoComplete="new-password" maxLength={4096}
              placeholder={saved.has_api_key ? '输入新密钥以替换' : '输入纯文本服务密钥'} onChange={() => setClearKey(false)} />
            {saved.has_api_key && <button type="button" className="text-button" onClick={() => {
              if (secret.current) secret.current.value = ''
              setClearKey(!clearKey); setDirty(true); setFeedback(null)
            }}>{clearKey ? '撤销清除' : '清除密钥'}</button>}
            <small>变更端点后需重新输入密钥。测试连接计入月度上限。</small>
          </div></div></div>
        <div className="model-actions" data-dirty={dirty} hidden={!expanded && !dirty}>
          {expanded && <button type="button" className="btn secondary" onClick={() => void submit('test')}>
            <Icon name="link" size={15} />{busy === 'test' ? '测试中…' : '测试连接'}</button>}
          <button className="btn primary" disabled={!dirty}>保存纯文本设置</button></div>
      </fieldset>
    </form>
  </section>
}

function storageSize(bytes: number) {
  const units = ['B', 'KiB', 'MiB', 'GiB', 'TiB']
  let value = bytes, unit = 0
  while (value >= 1024 && unit < units.length - 1) { value /= 1024; unit++ }
  return [value.toLocaleString('zh-CN', { maximumFractionDigits: 1 }), units[unit]]
}

const restoreCommand = 'python -m backend.infra.backup restore "备份.zip" "目标数据目录"'

function ExportDirectory({notify}: {notify: Notify}) {
  const [directory,setDirectory] = useState<string | null>()
  const [busy,setBusy] = useState(true)
  const [error,setError] = useState('')
  useEffect(() => {
    let active = true
    getExportDir().then(path => { if (active) setDirectory(path) })
      .catch(e => { if (active) setError(errorText(e)) })
      .finally(() => { if (active) setBusy(false) })
    return () => { active = false }
  }, [])
  async function change(clear: boolean) {
    setBusy(true)
    try {
      if (clear) { await clearExportDir(); setDirectory(null) }
      else {
        const path = await pickExportDir()
        if (!path) return
        setDirectory(path)
      }
      setError('')
      notify(clear ? '已恢复每次询问导出位置' : '已更新默认导出目录')
    } catch (e) { setError(errorText(e)) }
    finally { setBusy(false) }
  }
  return <div className="setting-row"><div><strong>默认导出目录</strong>
    <p className="data-path">{directory === undefined ? error || '正在读取…' : directory ?? '每次导出询问位置'}</p></div>
    <div className="actions"><button className="btn secondary" disabled={busy} onClick={()=>void change(false)}>选择目录</button>
      {directory && <button className="text-button" disabled={busy} onClick={()=>void change(true)}>恢复每次询问</button>}</div>
    {error && directory !== undefined && <span role="alert">{error}</span>}</div>
}

function BackupCard({ storage, describe, notify }: { storage: StorageStats; describe: DescribeError; notify: Notify }) {
  const [exporting, setExporting] = useState(false)
  const [exportResult, setExportResult] = useState<Feedback>(null)
  const [verifying, setVerifying] = useState(false)
  const [filename, setFilename] = useState('')
  const [report, setReport] = useState<Verification | null>(null)
  const [dragging, setDragging] = useState(false)
  const verifyArea = useRef<HTMLDivElement>(null)
  const fileInput = useRef<HTMLInputElement>(null)
  const inFlight = useRef(false)
  const [size, unit] = storageSize(storage.total_bytes)
  async function download() {
    const current = currentSessionGuard()
    setExporting(true); setExportResult(null)
    try {
      const response = await mutate('/backup/export', 'POST')
      if (!current()) return
      const name = /backup-\d{8}-\d{6}\.zip/i.exec(response.headers.get('Content-Disposition') ?? '')
      if (await downloadZip(response, name?.[0] ?? 'backup.zip', current) && current()) {
        setExportResult({ ok: true, message: '备份已导出' })
      }
    } catch (e) {
      if (current() && !(e instanceof DOMException && e.name === 'AbortError')) {
        setExportResult({ ok: false, message: describe(e) })
      }
    } finally {
      if (current()) setExporting(false)
    }
  }
  async function verify(source: File | string | null) {
    if (inFlight.current) return
    const current = currentSessionGuard()
    const name = typeof source === 'string' ? source.split(/[\\/]/).pop() || '' : source?.name || ''
    setFilename(name)
    if (!source || !/\.zip$/i.test(name)) {
      setReport({ ok: false, errors: ['请一次选择或拖入一个 .zip 备份包。'] })
      return
    }
    inFlight.current = true; setVerifying(true); setReport(null)
    try {
      const file = typeof source === 'string' ? await readSelectedFile(source, true) : source
      if (!current()) return
      if (!file) throw new Error('无法读取备份包，请重新拖入文件')
      const body = new FormData()
      body.append('file', file)
      const response = await request('/backup/verify', { method: 'POST', body })
      const data = await response.json()
      if (current()) setReport(data)
    } catch (e) {
      if (current() && !(e instanceof DOMException && e.name === 'AbortError')) {
        setReport({ ok: false, errors: [describe(e)] })
      }
    } finally {
      inFlight.current = false
      if (current()) setVerifying(false)
    }
  }
  const verifyNativeDrop = useEffectEvent((backup: string | null) => { void verify(backup) })
  useEffect(() => {
    if (!isDesktop()) return
    let active = true
    const sub = onFileDrop(({ backup, x, y }) => {
      const { page, settingsTab } = readRoute()
      if (!active || page !== 'settings' || settingsTab !== 'backup' || document.querySelector('dialog[open]')) return
      const target = document.elementFromPoint(x / window.devicePixelRatio, y / window.devicePixelRatio)
      if (target && verifyArea.current?.contains(target)) verifyNativeDrop(backup)
    })
    void sub.catch(() => { if (active) setReport({ ok: false, errors: ['桌面拖放暂不可用，请点击选择备份包。'] }) })
    return () => { active = false; void sub.then(stop => stop(), () => {}) }
  }, [])
  return <section className="card setting-card backup-card" aria-labelledby="backup-title">
    <CardTitle icon="storage" title="数据安全与备份" id="backup-title" />
    {isDesktop() && <ExportDirectory notify={notify}/>}
    <dl className="storage-metrics">
      <div><dt>原件数</dt><dd>{storage.original_count.toLocaleString('zh-CN')}<small>份</small></dd></div>
      <div><dt>报销事项</dt><dd>{storage.expense_count.toLocaleString('zh-CN')}<small>笔</small></dd></div>
      <div><dt>总占用</dt><dd>{size}<small>{unit}</small></dd></div>
    </dl>
    <button className="btn primary export-backup" disabled={exporting} onClick={() => void download()}>
      <Icon name="download" size={16} />{exporting ? '正在生成备份…' : '导出备份'}</button>
    <p className="field-hint backup-hint"><Icon name="lock" size={13} />备份包含数据库与材料，自动排除明文密钥。</p>
    <FeedbackLine result={exportResult} />
    <div className="verify-area" ref={verifyArea}
      onDragOver={e => { e.preventDefault(); setDragging(true) }}
      onDragLeave={() => setDragging(false)} onDrop={e => {
        e.preventDefault(); e.stopPropagation(); setDragging(false)
        if (!isDesktop()) void verify(e.dataTransfer.files.length === 1 ? e.dataTransfer.files[0] : null)
      }}><h3>校验备份包完整性</h3>
      <input type="file" accept=".zip,application/zip" ref={fileInput} hidden onChange={e => {
        if (e.target.files?.length) void verify(e.target.files[0])
        e.target.value = ''
      }} />
      <button type="button" className={'verify-drop' + (dragging ? ' dragging' : '')} disabled={verifying}
        onClick={() => fileInput.current?.click()}><Icon name="upload" size={23} /><span><strong>{verifying ? '正在校验…' : '选择或拖入备份 ZIP'}</strong>
          <small>检查数据库和备份文件是否完整</small></span></button>
      <div aria-live="polite">{report && <div className={'verify-report ' + (report.ok ? 'success' : 'failure')}>
        <strong><Icon name={report.ok ? 'circleCheck' : 'info'} size={15} />{report.ok ? '校验通过' : '校验失败'}</strong>
        <small>{filename}</small>
        {report.ok ? <p>数据库完整、文件校验通过。原件 {report.counts.originals} 份、事由文件 {report.counts.derived} 份、识别副本 {report.counts.ocr_staging} 份。</p>
          : report.errors.map((error, i) => <p key={i}>{friendlyMessage(error, '备份文件无法通过校验，请重新选择备份包')}</p>)}</div>}</div>
    </div>
    <details className="restore-guide"><summary>从备份恢复工作区</summary><p>先校验备份并退出托盘中的报销台，再使用项目的离线恢复命令。恢复工具会保留原工作区目录。</p>
      <div className="restore-command"><code>{restoreCommand}</code><button className="btn secondary" onClick={async () => {
        const copied = await copyText(restoreCommand)
        notify(copied ? '已复制恢复命令' : '复制失败，请选中命令后复制',copied ? 'success' : 'error')
      }}>复制命令</button></div></details>
  </section>
}

function AboutCard({autostart, onSaved}: {autostart:boolean; onSaved:(value:boolean)=>void}) {
  const [dir,setDir] = useState('')
  const [busy,setBusy] = useState(false)
  const [feedback,setFeedback] = useState<Feedback>(null)
  const edited = useRef(false)
  const acceptNativeAutostart = useEffectEvent(onSaved)
  useEffect(()=>{
    let active = true
    const info = isDesktop() ? getDesktopRuntimeInfo() : get<{data_dir:string}>('/settings/runtime')
    void info.then(v=>setDir(v.data_dir || '')).catch(e=>setFeedback({ok:false,message:errorText(e)}))
    if (isDesktop()) void getAutostart().then(value => {
      if (active && !edited.current) acceptNativeAutostart(value)
    }).catch(e=>{if (active && !edited.current) setFeedback({ok:false,message:errorText(e)})})
    return () => { active = false }
  },[])
  async function change(enabled:boolean) {
    edited.current = true
    setBusy(true)
    try {
      if (isDesktop()) {await setAutostart(enabled); onSaved(await getAutostart())}
      else onSaved((await patch({autostart:enabled})).autostart)
      setFeedback({ok:true,message:'已更新自启动设置'})
    } catch(e){setFeedback({ok:false,message:errorText(e)})} finally {setBusy(false)}
  }
  return <section className="card setting-card about-card"><CardTitle icon="receipt" title="关于报销台"/>
    <dl className="about-info">
      <div><dt>版本</dt><dd>1.0.0</dd></div>
      <div><dt>数据目录</dt><dd><span className="data-path">{dir || (feedback?.ok === false ? '无法读取' : '正在读取…')}</span>
        {isDesktop() && <button className="btn secondary" onClick={()=>void openDataDir().catch(e=>setFeedback({ok:false,message:errorText(e)}))}><Icon name="folder" size={15}/>打开目录</button>}</dd></div>
    </dl>
    <Toggle label="开机自启动" hint="登录 Windows 时启动报销台" checked={autostart} disabled={busy} change={value=>void change(value)}/>
    <div className="about-tray"><h3>托盘常驻</h3><p>关闭窗口后仍可接收材料，双击托盘图标可重新打开</p></div>
    <details className="technical-info"><summary>技术信息</summary><p>Windows 11 · Tauri 2 / WebView2 · React 19 · Python / FastAPI · SQLite</p></details>
    <a className="license-link" href="/third-party-licenses.txt" target="_blank" rel="noreferrer">查看第三方许可 <Icon name="external" size={13}/></a>
    <FeedbackLine result={feedback}/></section>
}
const tabs = {appearance:'外观与主题',network:'手机与网络',models:'识别与模型',backup:'数据与备份',about:'关于'} as const
export function SettingsView({section, modelFocus, notify}: {section:string|null; modelFocus?:string|null; notify:Notify}) {
  const tab = section && Object.hasOwn(tabs,section) ? section : 'appearance'
  const [data, setData] = useState<Settings | null>(null)
  const [restricted, setRestricted] = useState(false)
  const [error, setError] = useState('')
  const [revision, setRevision] = useState(0)
  function updatePreferences(changes: Partial<Preferences>) {
    setData(current => current && { ...current, ...changes })
  }
  function updateTextUsage(usage: TextModelSettings['usage']) {
    setData(current => current && { ...current, text_llm: { ...current.text_llm, usage } })
  }
  function describe(e: unknown) {
    if (e instanceof ApiError && e.status === 403) { setRestricted(true); return '' }
    return errorText(e)
  }
  useEffect(() => {
    const abort = new AbortController()
    get<Settings>('/settings', abort.signal).then(value => {
      if (!abort.signal.aborted) setData(value)
    }).catch(e => { if (!abort.signal.aborted) setError(describe(e)) })
    return () => abort.abort()
  }, [revision])
  const modelGrid = useRef<HTMLDivElement>(null)
  useLayoutEffect(()=>{
    const grid=modelGrid.current
    if (!grid) return
    const intros=Array.from(grid.querySelectorAll<HTMLElement>('.model-intro'))
    // The intro keeps its intrinsic height at every width, including while the form is open.
    const measure=()=>{
      const heights=intros.map(intro=>intro.getBoundingClientRect().height)
      const tallest=Math.max(...heights)
      intros.forEach((intro,i)=>intro.style.setProperty('--model-intro-gap',tallest-heights[i]+'px'))
    }
    measure()
    const observer=new ResizeObserver(measure)
    for (const intro of intros) observer.observe(intro)
    return ()=>observer.disconnect()
  },[tab,!!data,data?.text_llm?.base_url,restricted])
  let content: ReactNode
  if (restricted) {
    content = <section className="card local-only"><span className="local-seal"><Icon name="lock" size={27} /></span>
      <h2>请在本机管理</h2><p>系统设置与数据备份仅限在 Windows 本机桌面端操作</p>
      <a className="btn secondary" href="#capture"><Icon name="phone" size={16} />前往手机快传</a></section>
  } else if (!data) {
    content = <div className="card local-only" role="status">{error || '正在读取本机设置…'}
      {error && <button className="btn secondary" onClick={() => { setError(''); setRevision(n => n + 1) }}>重新加载</button>}</div>
  } else {
    content = <><nav className="setting-tabs" aria-label="设置分类">{Object.entries(tabs).map(([key,label])=><button key={key} aria-pressed={tab===key} onClick={()=>{location.hash='settings?tab='+key}}>{label}</button>)}</nav>
      {tab==='appearance' && <ThemeSettings/>}
      {tab==='network' && <><DesktopCard saved={data.desktop} storage={data.storage} describe={describe}
        onSaved={desktop => updatePreferences({ desktop })}/><DeviceManager notify={notify}/></>}
      {tab==='models' && <div ref={modelGrid} className="settings-grid"><ModelCard saved={data.llm} describe={describe} focused={modelFocus==='vision'}
        onSaved={llm => updatePreferences({ llm })}/><TextModelCard saved={data.text_llm} describe={describe} focused={modelFocus==='text'}
        onSaved={text_llm => updatePreferences({ text_llm })} onUsage={updateTextUsage}/></div>}
      {tab==='backup' && <BackupCard storage={data.storage} describe={describe} notify={notify}/>}
      {tab==='about' && <AboutCard autostart={data.autostart} onSaved={autostart => updatePreferences({ autostart })}/>}</>
  }
  return <div className="settings-page"><div className="page-heading"><div><h1>设置与关于</h1></div></div>{content}</div>
}

