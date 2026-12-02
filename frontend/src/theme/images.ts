import { request } from '../api'

export interface ThemeAsset { asset_id: string; media_type: string; size: number }

export async function uploadThemeAsset(file: Blob): Promise<ThemeAsset> {
  if (file.size > 10 * 1024 * 1024) throw new Error('单张图片上限为 10 MiB')
  const url = URL.createObjectURL(file)
  const image = new Image()
  const body = new FormData()
  body.append('file', file)
  try {
    image.src = url
    try { await image.decode() }
    catch { throw new Error('无法读取图片，请选择有效的 PNG、JPEG 或 WebP 文件') }
    const header = await file.slice(0, 12).text()
    if (header.startsWith('RIFF') && header.endsWith('WEBP')) {
      // WebView2 can decode WebP even on Windows installations without the
      // optional WIC codec. Keep the original asset and its content digest.
      const canvas = document.createElement('canvas')
      canvas.width = canvas.height = 512
      const g = canvas.getContext('2d')!
      const ratio = 512 / Math.max(image.naturalWidth, image.naturalHeight)
      const w = image.naturalWidth * ratio, h = image.naturalHeight * ratio
      g.imageSmoothingQuality = 'high'
      g.drawImage(image, (512 - w) / 2, (512 - h) / 2, w, h)
      const png = await new Promise<Blob>((resolve, reject) => canvas.toBlob(blob =>
        blob ? resolve(blob) : reject(new Error('生成图标预览失败')), 'image/png'))
      body.append('icon_png', png, 'icon.png')
    }
  } finally { URL.revokeObjectURL(url) }
  return (await request('/theme/assets', { method: 'POST', body })).json()
}
