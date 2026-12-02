// Runs before the stylesheet and React, including under the desktop script CSP.
(() => {
  const root = document.documentElement
  let cached = {}
  try { cached = JSON.parse(localStorage.getItem('reimburse.appearance') || '{}') || {} } catch {}
  const dark = cached.mode === 'dark' || (cached.mode !== 'light' && matchMedia('(prefers-color-scheme: dark)').matches)
  root.dataset.mode = dark ? 'dark' : 'light'
  root.dataset.preset = cached.preset || 'warm-craft'
  if (cached.preset === 'custom') {
    const palette = cached[dark ? 'dark' : 'light'] || {}
    for (const key of ['color', 'hover', 'fg']) {
      if (/^#[0-9a-f]{6}$/i.test(palette[key])) root.style.setProperty('--custom-' + key, palette[key])
    }
  }
})()
