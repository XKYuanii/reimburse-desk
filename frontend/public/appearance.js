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
  function rgb(hex) {
    return hex.slice(1).match(/../g).map(v => parseInt(v, 16))
  }
  function mix(from, to, amount) {
    const end = rgb(to)
    return '#' + rgb(from).map((v, i) => Math.round(v + (end[i] - v) * amount).toString(16).padStart(2, '0')).join('')
  }
  function luminance(hex) {
    const [r,g,b] = rgb(hex).map(v => v / 255).map(v => v <= .04045 ? v / 12.92 : ((v + .055) / 1.055) ** 2.4)
    return .2126*r + .7152*g + .0722*b
  }
  function contrast(a, b) {
    return (Math.max(a,b) + .05) / (Math.min(a,b) + .05)
  }
  function customPalette(color, dark, clean) {
    const black = '#000000', white = '#FFFFFF'
    const lightness = luminance(color)
    const fg = contrast(lightness, 0) >= contrast(lightness, 1) ? black : white
    const opposite = fg === black ? white : black
    let hover = mix(color, fg, .10)
    if (contrast(luminance(hover), luminance(fg)) < 4.5) hover = mix(color, opposite, .12)
    const tint = (light, night, amount) => mix(dark ? night : light, color, clean ? 0 : amount)
    const card = dark ? '#25272A' : white
    const canvas = tint('#FAFAFA', '#202124', .02)
    const sidebar = tint('#F2F2F2', '#191A1C', .06)
    const titlebar = tint('#EEEEEE', '#161719', .04)
    const subtle = tint('#F6F6F6', '#222326', .06)
    const border = tint('#DCDCDC', '#414346', .12)
    const soft = mix(card, color, dark ? .16 : .13)
    const surfaces = [card, canvas, sidebar, titlebar, subtle, soft].map(luminance)
    let ink = color
    for (let step = 1; step <= 100 && surfaces.some(s => contrast(s, luminance(ink)) < 4.5); step++) {
      ink = mix(color, dark ? white : black, step / 100)
    }
    return {color, fg, hover, ink, soft, card, canvas, sidebar, titlebar, subtle, border,
      'decoration-blend':fg === black ? 'lighten' : 'darken'}
  }
  window.reimbursePaint = (settings, dark, cache = false) => {
    root.dataset.mode = dark ? 'dark' : 'light'
    root.dataset.preset = settings.preset || 'warm-craft'
    const color = /^#[\da-f]{6}$/i.test(settings.custom_accent) ? settings.custom_accent : '#7AB3A6'
    for (const [key, value] of Object.entries(customPalette(color, dark, settings.clean_office_mode))) {
      root.style.setProperty('--custom-' + key, value)
    }
    delete root.dataset.awaitTheme
    if (cache) {
      const {preset, mode, dark_start, dark_end, custom_accent, clean_office_mode} = settings
      try {
        localStorage.setItem('reimburse.appearance', JSON.stringify({
          version:2, preset, mode, dark_start, dark_end, custom_accent, clean_office_mode,
        }))
      } catch { }
    }
  }
  let cached = {}
  try { cached = JSON.parse(localStorage.getItem('reimburse.appearance') || '{}') || {} } catch {}
  const dark = window.reimburseDarkMode(cached, matchMedia('(prefers-color-scheme: dark)').matches)
  if (cached.preset === 'custom' && (cached.version !== 2 || !/^#[\da-f]{6}$/i.test(cached.custom_accent))) {
    root.dataset.mode = dark ? 'dark' : 'light'
    root.dataset.awaitTheme = 'true'
  } else window.reimbursePaint(cached, dark)
})()
