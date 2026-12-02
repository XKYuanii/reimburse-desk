// Runs before the stylesheet and React, including under the desktop script CSP.
(() => {
  const root = document.documentElement
  // The provider uses this same resolver after the first paint.
  window.reimburseDarkMode = (settings, systemDark, now = new Date()) => {
    if (settings.mode === 'dark') return true
    if (settings.mode === 'light') return false
    if (settings.mode !== 'schedule') return systemDark
    const time = /^(?:[01][0-9]|2[0-3]):[0-5][0-9]$/
    let {dark_start: start, dark_end: end} = settings
    if (!time.test(start) || !time.test(end) || start === end) {
      start = '22:00'
      end = '07:00'
    }
    const local = [now.getHours(), now.getMinutes()].map(n => String(n).padStart(2, '0')).join(':')
    return start < end ? local >= start && local < end : local >= start || local < end
  }
  let cached = {}
  try { cached = JSON.parse(localStorage.getItem('reimburse.appearance') || '{}') || {} } catch {}
  const dark = window.reimburseDarkMode(cached, matchMedia('(prefers-color-scheme: dark)').matches)
  root.dataset.mode = dark ? 'dark' : 'light'
  root.dataset.preset = cached.preset || 'warm-craft'
  if (cached.preset === 'custom') {
    const palette = cached[dark ? 'dark' : 'light'] || {}
    for (const key of ['color', 'hover', 'fg']) {
      if (/^#[0-9a-f]{6}$/i.test(palette[key])) root.style.setProperty('--custom-' + key, palette[key])
    }
  }
})()
