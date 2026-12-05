import { invoke, isTauri } from '@tauri-apps/api/core'
import { getCurrentWindow } from '@tauri-apps/api/window'
import { listen, type UnlistenFn } from '@tauri-apps/api/event'

export interface DesktopRuntimeInfo {
  backend_url: string
  app_version: string
  data_dir: string | null
  is_portable: boolean
  is_tauri: boolean
  workspace_id: string | null
  instance_token: string | null
}

export const isDesktop = () => typeof window !== 'undefined' && isTauri()

export const localWorkspace = () => isDesktop() || ['127.0.0.1', 'localhost', '[::1]'].includes(location.hostname)

export function onDropHover(handler: (active: boolean) => void) {
  return isDesktop() ? listen<boolean>('desktop-drop-hover', e => handler(e.payload), { target: 'main' })
    : Promise.resolve(() => {})
}

// Subscribe before reading the initial state so a tray transition cannot be lost.
export async function onWindowVisible(handler: (visible: boolean) => void): Promise<UnlistenFn> {
  if (!isDesktop()) { handler(true); return () => {} }
  let changed = false
  const stop = await listen<boolean>('desktop-window-visible', event => {
    changed = true
    handler(event.payload)
  }, { target: 'main' })
  try {
    const visible = await getCurrentWindow().isVisible()
    if (!changed) handler(visible)
    return stop
  } catch (error) { stop(); throw error }
}

let runtime: Promise<DesktopRuntimeInfo> | undefined
export function getDesktopRuntimeInfo(): Promise<DesktopRuntimeInfo> {
  if (!isDesktop()) return Promise.resolve({
    backend_url: location.origin, app_version: '1.0.0', data_dir: null,
    is_portable: false, is_tauri: false, workspace_id: null, instance_token: null,
  })
  return runtime ??= invoke<DesktopRuntimeInfo>('get_desktop_runtime_info').catch(error => {
    runtime = undefined
    throw error
  })
}

function command<T>(name: string, fallback: T, args?: Record<string, unknown>): Promise<T> {
  return isDesktop() ? invoke<T>(name, args) : Promise.resolve(fallback)
}

export const minimizeWindow = () => command('minimize_window', undefined)
export const toggleMaximize = () => command('toggle_maximize', undefined)
export const isMaximized = () => command('is_maximized', false)
export const hideToTray = () => command('hide_to_tray', undefined)
export const quitApp = () => command('quit_app', undefined)
export const startWindowDrag = () => command('start_window_drag', undefined)
export const openDataDir = () => command('open_data_dir', undefined)
export const revealPathInExplorer = (path: string) => command('reveal_path_in_explorer', undefined, { path })
export const getAutostart = () => command('get_autostart', false)
export const setAutostart = (enabled: boolean) => command('set_autostart', undefined, { enabled })
export const openUprightFile = (digest: string, copyHash: string, rotationVersion: number) =>
  command<void>('open_upright_file', undefined, {digest, copyHash, rotationVersion})
export const openOriginalFile = (digest: string) => command<void>('open_original_file', undefined, { digest })
export const openDerivedCopy = (expenseId: string, digest: string, copyHash: string) =>
  command<void>('open_derived_copy', undefined, { expenseId, digest, copyHash })
export const getExportDir = () => command<string | null>('get_export_dir', null)
export const pickExportDir = () => command<string | null>('pick_export_dir', null)
export const clearExportDir = () => command<void>('clear_export_dir', undefined)

interface ImportSelection { materials: string[]; limited: boolean }
export const pickImportFiles = (folder = false) => command<ImportSelection>('pick_import_files', {materials: [], limited: false}, {folder})
export const pickThemeImage = () => command<string | null>('pick_theme_image', null)

export const setAppIcon = (assetId: string) => command<void>('set_app_icon', undefined, { assetId })
export const resetAppIcon = () => command<void>('reset_app_icon', undefined)

export async function readSelectedFile(path: string, backup = false): Promise<File | null> {
  if (!isDesktop()) return null
  const name = path.split(/[\\/]/).pop() || path
  const bytes = await invoke<ArrayBuffer>('read_selected_file', { path, backup })
  return new File([bytes], name)
}

interface DroppedFiles extends ImportSelection { backup: string | null; x: number; y: number }
export function onFileDrop(handler: (drop: DroppedFiles) => void): Promise<UnlistenFn> {
  return isDesktop()
    ? listen<DroppedFiles>('desktop-file-drop', e => handler(e.payload), { target: 'main' })
    : Promise.resolve(() => {})
}

const EXPORT_TICKET_PREFIX = '__reimburse_export_ticket__:'
const EXPORT_REPICK_SENTINEL = '__reimburse_export_repick__'

export async function saveExportFile(response: Response, filename = '报销材料.zip', current = () => true): Promise<{path:string|null} | null> {
  if (!current()) return null
  if (isDesktop()) {
    const bytes = await response.arrayBuffer()
    if (!current()) return null
    const encodedName = encodeURIComponent(filename)
    const runAttempt = async (forceDialog: boolean): Promise<{ path: string | null } | 'repick' | null> => {
      const picked = await invoke<string | null>('save_export_file', new Uint8Array(0), {
        headers: {
          'X-Export-Filename': encodedName,
          'X-Export-Phase': 'pick',
          ...(forceDialog ? { 'X-Export-Force-Dialog': '1' } : {}),
        },
      })
      if (!picked) return null
      if (!picked.startsWith(EXPORT_TICKET_PREFIX)) {
        return current() ? { path: picked } : null
      }
      const ticket = picked.slice(EXPORT_TICKET_PREFIX.length)
      if (!current()) {
        void invoke<string | null>('save_export_file', new Uint8Array(0), {
          headers: { 'X-Export-Phase': 'discard', 'X-Export-Ticket': ticket },
        }).catch(() => {})
        return null
      }
      const saved = await invoke<string | null>('save_export_file', bytes, {
        headers: {
          'X-Export-Filename': encodedName,
          'X-Export-Phase': 'commit',
          'X-Export-Ticket': ticket,
        },
      })
      if (saved === EXPORT_REPICK_SENTINEL) return current() ? 'repick' : null
      if (!current()) return null
      return saved ? { path: saved } : null
    }
    const first = await runAttempt(false)
    if (first === 'repick') {
      if (!current()) return null
      const retry = await runAttempt(true)
      return retry === 'repick' ? null : retry
    }
    return first
  }
  const blob = await response.blob()
  if (!current()) return null
  const url = URL.createObjectURL(blob)
  const link = Object.assign(document.createElement('a'), { href: url, download: filename })
  document.body.append(link)
  link.click()
  link.remove()
  window.setTimeout(() => URL.revokeObjectURL(url), 60000)
  return {path:null}
}
