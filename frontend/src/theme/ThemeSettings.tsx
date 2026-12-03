import { useCallback, useEffect, useRef, useState } from 'react'
import { errorText, get, mutate, request } from '../api'
import { isDesktop, pickThemeImage, readSelectedFile } from '../desktop/bridge'
import { Icon, Modal } from '../ui'
import { AppIcon, presets, ThemeImage, useAppearance, type BackgroundConfig, type Preset } from './appearance'
import { uploadThemeAsset, type ThemeAsset } from './images'

const baseThemes: Preset[] = ['warm-craft', 'classic-cobalt', 'slate-mist', 'graphite-gray']
const moreThemes: Preset[] = ['tomori-mist', 'anon-sakura', 'rana-matcha', 'soyo-amber', 'taki-indigo', 'custom']
const modes = [['light', '浅色', 'sun'], ['dark', '黑夜', 'moon'], ['system', '跟随系统', 'monitor'], ['schedule', '定时', 'clock']] as const

function DarkPeriod() {
  const { theme, update } = useAppearance()
  const [start, setStart] = useState(theme.dark_start)
  const [end, setEnd] = useState(theme.dark_end)
  useEffect(() => {
    setStart(theme.dark_start)
    setEnd(theme.dark_end)
  }, [theme.dark_start, theme.dark_end])
  function change(start: string, end: string) {
    setStart(start)
    setEnd(end)
    const time = /^(?:[01][0-9]|2[0-3]):[0-5][0-9]$/
    if (time.test(start) && time.test(end) && start !== end) update({dark_start: start, dark_end: end})
  }
  const equal = !!start && start === end
  return <div className="dark-period" role="group" aria-label="黑夜时段">
    <b>黑夜时段</b><input type="time" aria-label="开始时间" aria-invalid={equal} value={start} onChange={e=>change(e.target.value,end)} />
    <span>至</span><input type="time" aria-label="结束时间" aria-invalid={equal} value={end} onChange={e=>change(start,e.target.value)} />
    {equal && <small role="alert">开始时间和结束时间须不同</small>}
  </div>
}

function PresetCard({ preset, selected, choose }: { preset: Preset; selected: boolean; choose: (p: Preset) => void }) {
  return <button type="button" className="preset" data-choice={preset} aria-pressed={selected} onClick={() => choose(preset)}>
    <span className="mini-window" aria-hidden="true">{preset === 'custom' && <Icon name="palette" size={16} />}
      <i /><span><b /><em /><em /></span><span><b /><em /><em /></span></span>
    <span className="preset-title">{presets[preset]}{selected && <Icon name="circleCheck" size={15} />}</span>
  </button>
}

export function ThemeSettings() {
  const { theme, update, ready, error, retry } = useAppearance()
  const [assets, setAssets] = useState<ThemeAsset[]>([])
  const [message, setMessage] = useState('')
  const [busy, setBusy] = useState(false)
  const [more, setMore] = useState(false)
  const [name, setName] = useState('')
  const [accent, setAccent] = useState(theme.custom_accent)
  const input = useRef<HTMLInputElement>(null)
  const destination = useRef<Preset | 'icon'>(theme.preset)
  const background = theme.preset_backgrounds[theme.preset]
  const backgroundInactive = theme.clean_office_mode || background.source === 'none'
  const load = useCallback(async () => setAssets(await get<ThemeAsset[]>('/theme/assets')), [])
  useEffect(() => { void load().catch(e => setMessage(errorText(e))) }, [load])
  useEffect(() => setAccent(theme.custom_accent), [theme.custom_accent])

  function changeBackground(patch: Partial<BackgroundConfig>, preset = theme.preset) {
    update(previous => ({ preset_backgrounds: {
      ...previous.preset_backgrounds, [preset]: { ...previous.preset_backgrounds[preset], ...patch },
    } }))
  }
  async function upload(file: File, target: Preset | 'icon') {
    setBusy(true); setMessage('')
    try {
      const asset = await uploadThemeAsset(file)
      setAssets(previous => previous.some(a => a.asset_id === asset.asset_id) ? previous : [...previous, asset])
      if (target === 'icon') update({ app_icon_asset_id: asset.asset_id })
      else changeBackground({ source: 'asset', asset_id: asset.asset_id }, target)
    } catch (e) { setMessage(errorText(e)) } finally { setBusy(false) }
  }
  async function selectIcon(asset: ThemeAsset) {
    setBusy(true); setMessage('')
    try {
      if (asset.media_type === 'image/webp') {
        await uploadThemeAsset(await (await request('/theme/assets/' + asset.asset_id)).blob())
      }
      update({ app_icon_asset_id: asset.asset_id })
    } catch (e) { setMessage(errorText(e)) } finally { setBusy(false) }
  }
  async function pick(target: Preset | 'icon') {
    if (!isDesktop()) {
      destination.current = target
      input.current?.click()
      return
    }
    try {
      const path = await pickThemeImage()
      const file = path && await readSelectedFile(path)
      if (file) await upload(file, target)
    } catch (e) { setMessage(errorText(e)) }
  }
  async function remove(id: string) {
    setBusy(true); setMessage('')
    try { await mutate('/theme/assets/' + id, 'DELETE'); await load(); setMessage('图片已删除') }
    catch (e) { setMessage(errorText(e)) } finally { setBusy(false) }
  }
  function saveProfile() {
    const title = name.trim()
    if (!title) return
    if (theme.saved_profiles.some(p => p.name === title)) { setMessage('组合名称已存在'); return }
    const { preset, mode, dark_start, dark_end, custom_accent, clean_office_mode } = theme
    const profile = { name: title, preset, mode, dark_start, dark_end, custom_accent, clean_office_mode, preset_backgrounds: { [preset]: background } }
    update({ saved_profiles: [...theme.saved_profiles, profile] })
    setName(''); setMessage('')
  }
  function card(preset: Preset) {
    return <PresetCard key={preset} preset={preset} selected={theme.preset === preset}
      choose={p => { update({ preset: p }); setMore(false) }} />
  }
  return <section className="card theme-settings">
    <div className="theme-head"><div className="heading-icon"><Icon name="palette" size={21} /><h2>主题</h2></div>
      <button className="btn secondary" disabled={!ready} onClick={() => setMore(true)}>{moreThemes.includes(theme.preset) ? '当前：' + presets[theme.preset] : '更多主题'}</button></div>
    {error && <p className="error" role="alert">{error} <button className="text-button" onClick={retry}>重新读取</button></p>}
    <fieldset disabled={!ready} className="theme-fields">
      <div className="preset-grid recent-presets" aria-label="通用主题">{baseThemes.map(card)}</div>
      {theme.preset === 'custom' && <label className="custom-accent">强调色<input aria-label="选择强调色" type="color"
        value={theme.custom_accent} onChange={e => update({ custom_accent: e.target.value })} />
        <input aria-label="十六进制强调色" value={accent} maxLength={7} onChange={e => {
          setAccent(e.target.value); if (/^#[0-9a-f]{6}$/i.test(e.target.value)) update({ custom_accent: e.target.value })
        }} onBlur={() => setAccent(theme.custom_accent)} /></label>}
      <div className="appearance-toolbar"><b>显示模式</b><div className="segments">{modes.map(([v, label, icon]) =>
        <button key={v} className={theme.mode === v ? 'active' : ''} aria-pressed={theme.mode === v}
          title={v === 'system' ? '跟随 Windows 的浅色或深色外观' : undefined}
          onClick={() => update({ mode: v })}><Icon name={icon} size={14} />{label}</button>)}</div>
        <label className="check-row"><input type="checkbox" checked={theme.clean_office_mode}
          onChange={e => update({ clean_office_mode: e.target.checked })} />纯色模式</label></div>
      {theme.mode === 'schedule' && <DarkPeriod/>}
      <section className="theme-background"><div className="section-head"><h3>{presets[theme.preset]} · 背景</h3>
        <button className="btn secondary" disabled={busy} onClick={() => void pick(theme.preset)}><Icon name="upload" size={15} />上传背景</button></div>
        <div className="background-controls"><label>背景图片<select value={background.source === 'asset' ? background.asset_id! : background.source}
          onChange={e => { const v = e.target.value; changeBackground(v === 'none' || v === 'builtin'
            ? { source: v, asset_id: null } : { source: 'asset', asset_id: v }) }}>
          {(!['classic-cobalt','slate-mist','graphite-gray'].includes(theme.preset) || background.source === 'builtin') && <option value="builtin">内置背景</option>}<option value="none">关闭背景</option>
          {assets.map(a => <option key={a.asset_id} value={a.asset_id}>本地图片 · {a.asset_id.slice(0, 8)}</option>)}</select></label>
          <label>显示位置<select disabled={backgroundInactive} value={background.slot} onChange={e => changeBackground({ slot: e.target.value as BackgroundConfig['slot'] })}>
            <option value="sidebar">侧边栏</option><option value="canvas">主工作区</option></select></label>
          <label>透明度 <output>{Math.round(background.opacity * 100)}%</output><input type="range" disabled={backgroundInactive} min={5} max={45}
            value={Math.round(background.opacity * 100)} onChange={e => changeBackground({ opacity: Number(e.target.value) / 100 })} /></label>
          <label>模糊度 <output>{background.blur} px</output><input type="range" disabled={backgroundInactive} min={0} max={20}
            value={background.blur} onChange={e => changeBackground({ blur: Number(e.target.value) })} /></label></div>
      </section>
      <details className="asset-library"><summary>本地图片（{assets.length}）</summary>
        {assets.length === 0 && <p className="hint">暂无已上传的图片</p>}
        {assets.map(a => <div className="asset-row" key={a.asset_id}><ThemeImage id={a.asset_id} alt="" />
          <span>{a.asset_id.slice(0, 8)}<small>{a.media_type} · {Math.ceil(a.size / 1024)} KiB</small></span>
          <button className="text-button" disabled={busy || theme.app_icon_asset_id === a.asset_id}
            onClick={() => void selectIcon(a)}>设为图标</button>
          <button className="text-button danger" disabled={busy} onClick={() => void remove(a.asset_id)}>删除</button></div>)}</details>
      <details className="profile-list"><summary>个人主题组合</summary><div className="actions"><input aria-label="组合名称"
        placeholder="组合名称" maxLength={80} value={name} onChange={e => setName(e.target.value)} />
        <button className="btn secondary" disabled={!name.trim() || theme.saved_profiles.length >= 100} onClick={saveProfile}>保存当前组合</button></div>
        {theme.saved_profiles.map(({ name: label, preset_backgrounds, ...appearance }) => <div key={label} className="asset-row"><b>{label}</b>
          <button className="text-button" onClick={() => update(previous => ({ ...appearance,
            preset_backgrounds: { ...previous.preset_backgrounds,
              [appearance.preset]: preset_backgrounds[appearance.preset] ?? previous.preset_backgrounds[appearance.preset] },
          }))}>应用组合</button>
          <button className="text-button danger" onClick={() => update({ saved_profiles: theme.saved_profiles.filter(p => p.name !== label) })}>移除</button></div>)}</details>
      <div className="app-icon-row"><AppIcon /><div><h3>应用图标</h3><small>PNG、JPEG、WebP · 最大 10 MiB</small></div>
        <button className="btn secondary" disabled={busy} onClick={() => void pick('icon')}>上传图标</button>
        <button className="text-button" disabled={busy || !theme.app_icon_asset_id} onClick={() => update({ app_icon_asset_id: null })}>恢复默认图标</button></div>
      <input type="file" hidden ref={input} accept="image/jpeg,image/png,image/webp" onChange={e => {
        const file = e.target.files?.[0]; e.target.value = ''
        if (file) void upload(file, destination.current)
      }} />
    </fieldset>
    {message && <p role="status" className="hint inset">{message}</p>}
    {more && <Modal title="更多主题" onClose={() => setMore(false)}><div className="theme-picker">
      <div className="preset-grid">{moreThemes.map(card)}</div>
    </div></Modal>}
  </section>
}
