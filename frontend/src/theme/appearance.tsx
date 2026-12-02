import { createContext, useCallback, useContext, useEffect, useLayoutEffect, useRef, useState, type ReactNode } from 'react'
import { errorText, get, mutate, request } from '../api'
import { isDesktop, localWorkspace, onWindowVisible, resetAppIcon, setAppIcon } from '../desktop/bridge'
import { uploadThemeAsset } from './images'

export const presets = {
  'warm-craft': '暖纸墨绿', custom: '自定义强调色',
  'slate-mist': '雾蓝灰', 'graphite-gray': '石墨灰',
  'tomori-mist': '高松灯', 'anon-sakura': '千早爱音', 'rana-matcha': '要乐奈',
  'soyo-amber': '长崎爽世', 'taki-indigo': '椎名立希',
}
export type Preset = keyof typeof presets
export interface BackgroundConfig {
  source: 'builtin' | 'asset' | 'none'
  slot: 'sidebar' | 'canvas'
  asset_id: string | null
  opacity: number
  blur: number
}
export interface Appearance {
  preset: Preset
  mode: 'light' | 'dark' | 'system' | 'schedule'
  dark_start: string
  dark_end: string
  custom_accent: string
  clean_office_mode: boolean
  preset_backgrounds: Record<Preset, BackgroundConfig>
}
export interface Profile extends Omit<Appearance, 'preset_backgrounds'> {
  name: string
  preset_backgrounds: Partial<Record<Preset, BackgroundConfig>>
}
export interface Theme extends Appearance { saved_profiles: Profile[]; recent_presets: Preset[]; app_icon_asset_id: string | null }
declare global {
  interface Window {
    reimburseDarkMode(settings: Pick<Appearance, 'mode' | 'dark_start' | 'dark_end'>, systemDark: boolean, now?: Date): boolean
  }
}
const defaults: Theme = {
  preset: 'warm-craft', mode: 'system', dark_start: '22:00', dark_end: '07:00', custom_accent: '#175C4A', clean_office_mode: false,
  preset_backgrounds: Object.fromEntries(Object.keys(presets).map(p => [p, {
    source: ['warm-craft','custom','slate-mist','graphite-gray'].includes(p) ? 'none' : 'builtin', slot: 'sidebar', asset_id: null, opacity: .15, blur: 0,
  }])) as Record<Preset, BackgroundConfig>,
  recent_presets: ['warm-craft', 'anon-sakura', 'tomori-mist', 'custom'], app_icon_asset_id: null, saved_profiles: [],
}
const media = matchMedia('(prefers-color-scheme: dark)')
function luminance(rgb: number[]) {
  const [r, g, b] = rgb.map(c => c / 255).map(c => c <= .04045 ? c / 12.92 : ((c + .055) / 1.055) ** 2.4)
  return .2126 * r + .7152 * g + .0722 * b
}
function customPalette(hex: string, dark: boolean) {
  const channel = (i: number) => parseInt(hex.slice(i, i + 2), 16)
  const mix = (a: number[], b: number[], t: number) => a.map((v, i) => Math.round(v * (1 - t) + b[i] * t))
  const format = (rgb: number[]) => '#' + rgb.map(v => v.toString(16).padStart(2, '0')).join('')
  const target = dark ? [238, 238, 230] : [32, 38, 34]
  const ink = dark ? [13, 30, 24] : [255, 255, 255]
  const source = mix([channel(1), channel(3), channel(5)], [124, 128, 122], .14)
  let rgb = source
  // Also leave contrast headroom for accent text on tinted buttons and cards.
  for (let n = 1; n <= 20; n++) {
    const lum = luminance(rgb)
    if (dark ? lum >= .35 : lum <= .15) break
    rgb = mix(source, target, n / 20)
  }
  return { color: format(rgb), hover: format(mix(rgb, target, .18)), fg: format(ink) }
}
function paint(theme: Theme, dark: boolean) {
  const preset = theme.preset
  const light = customPalette(theme.custom_accent, false)
  const night = customPalette(theme.custom_accent, true)
  const root = document.documentElement
  root.dataset.mode = dark ? 'dark' : 'light'
  root.dataset.preset = preset
  for (const [key, value] of Object.entries(dark ? night : light)) root.style.setProperty('--custom-' + key, value)
  const {mode, dark_start, dark_end} = theme
  try { localStorage.setItem('reimburse.appearance', JSON.stringify({ preset, mode, dark_start, dark_end, light, dark: night })) } catch { }
}
function useAppearanceState() {
  const [theme, setTheme] = useState(defaults)
  const [ready, setReady] = useState(false)
  const [error, setError] = useState('')
  const [savedIcon, setSavedIcon] = useState<string | null>()
  const [iconError, setIconError] = useState('')
  const nativeIconJob = useRef(Promise.resolve())
  const [attempt, setAttempt] = useState(0)
  const [systemDark, setSystemDark] = useState(media.matches)
  const [, setMinute] = useState(-1)
  useEffect(() => {
    if (theme.mode !== 'schedule') return
    let mounted = true
    let nativeVisible = false
    let timer: number | undefined
    function sync() {
      clearTimeout(timer)
      if (!mounted || !nativeVisible || document.hidden) return
      const now = new Date()
      setMinute(now.getHours() * 60 + now.getMinutes())
      timer = window.setTimeout(sync, 60000 - now.getSeconds() * 1000 - now.getMilliseconds())
    }
    const subscription = onWindowVisible(visible => { nativeVisible = visible; sync() })
    void subscription.catch(e => { if (mounted) setError(errorText(e)) })
    document.addEventListener('visibilitychange', sync)
    window.addEventListener('focus', sync)
    return () => {
      mounted = false
      clearTimeout(timer)
      document.removeEventListener('visibilitychange', sync)
      window.removeEventListener('focus', sync)
      void subscription.then(stop => stop(), () => {})
    }
  }, [theme.mode])
  const current = useRef(theme)
  const persisted = useRef(theme)
  const saving = useRef(false)
  useEffect(() => {
    const update = () => setSystemDark(media.matches)
    media.addEventListener('change', update)
    return () => media.removeEventListener('change', update)
  }, [])
  useEffect(() => {
    let active = true
    if (!localWorkspace()) { setReady(true); return }
    get<Theme>('/theme').then(value => {
      if (!active) return
      current.current = persisted.current = value
      setTheme(value); setSavedIcon(value.app_icon_asset_id); setReady(true); setError('')
    }).catch(e => { if (active) setError(errorText(e)) })
    return () => { active = false }
  }, [attempt])
  useEffect(() => {
    if (savedIcon === undefined || !isDesktop()) return
    let active = true
    setIconError('')
    nativeIconJob.current = nativeIconJob.current.then(async () => {
      if (!active) return
      if (!savedIcon) { await resetAppIcon(); return }
      try { await setAppIcon(savedIcon) }
      catch (e) {
        // Older workspaces can contain a saved WebP without native frames.
        const original = await (await request('/theme/assets/' + savedIcon)).blob()
        if (original.type !== 'image/webp') throw e
        await uploadThemeAsset(original)
        if (active) await setAppIcon(savedIcon)
      }
    }).catch(e => { if (active) setIconError(errorText(e)) })
    return () => { active = false }
  }, [savedIcon, attempt])
  const dark = ready ? window.reimburseDarkMode(theme, systemDark) : document.documentElement.dataset.mode === 'dark'
  useLayoutEffect(() => { if (ready) paint(theme, dark) }, [theme, dark, ready])
  const update = useCallback((changes: Partial<Theme> | ((previous: Theme) => Partial<Theme>)) => {
    if (!ready) return
    const previous = current.current
    const patch = typeof changes === 'function' ? changes(previous) : changes
    current.current = { ...previous, ...patch }
    if (patch.preset) {
      current.current.recent_presets = [patch.preset, ...previous.recent_presets.filter(p => p !== patch.preset)].slice(0, 4)
    }
    setTheme(current.current); setError('')
    if (!localWorkspace() || saving.current) return
    async function flush() {
      saving.current = true
      while (current.current !== persisted.current) {
        const snapshot = current.current
        try {
          await mutate('/theme', 'PUT', snapshot)
          persisted.current = snapshot
          setSavedIcon(snapshot.app_icon_asset_id)
        } catch (e) {
          if (current.current !== snapshot) continue
          current.current = persisted.current
          setTheme(persisted.current); setError(errorText(e))
        }
      }
      saving.current = false
    }
    void flush()
  }, [ready])
  return {
    theme, ready, dark, error: error || iconError, retry: () => setAttempt(n => n + 1), update,
    toggleDark: () => update(previous => ({ mode: window.reimburseDarkMode(previous, media.matches) ? 'light' : 'dark' })),
    toggleClean: () => update({ clean_office_mode: !current.current.clean_office_mode }),
  }
}
const Context = createContext<ReturnType<typeof useAppearanceState> | null>(null)
export function ThemeProvider({ children }: { children: ReactNode }) {
  const appearance = useAppearanceState()
  return <Context.Provider value={appearance}>{children}</Context.Provider>
}
export function useAppearance() { return useContext(Context)! }

export function AppIcon() {
  const { theme } = useAppearance()
  return theme.app_icon_asset_id ? <ThemeImage id={theme.app_icon_asset_id} alt="" /> : <img src="/icon-192.png" alt="" />
}

export function ThemeImage({ id, alt }: { id: string; alt: string }) {
  const path = /^[a-f0-9]{64}$/.test(id) ? '/theme/assets/' + id : ''
  const [asset, setAsset] = useState<{ path: string; url: string } | null>(null)
  useEffect(() => {
    if (!isDesktop() || !path) return
    const abort = new AbortController()
    let url = ''
    request(path, { signal: abort.signal }).then(response => response.blob()).then(blob => {
      if (abort.signal.aborted) return
      url = URL.createObjectURL(blob)
      setAsset({ path, url })
    }).catch(() => { if (!abort.signal.aborted) setAsset(null) })
    return () => { abort.abort(); if (url) URL.revokeObjectURL(url) }
  }, [path])
  const src = isDesktop() ? (asset?.path === path ? asset.url : undefined) : (path ? '/api' + path : undefined)
  return <img src={src} alt={alt} />
}
