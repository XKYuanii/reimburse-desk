import { request, type CaptureReceipt, type SourceFile } from './api'

const supported = /\.(pdf|ofd|xml|png|jpe?g|webp|bmp|tiff?|gif|heic|heif|avif|zip)$/i
export const materialAccept = '.pdf,.ofd,.xml,image/*,.heic,.heif,.tif,.tiff,.zip,.rar'
export const rarHint = '请先解压 RAR 后拖入文件夹，或改用 ZIP'
export const folderLimit = '已达到目录导入范围上限'

export function folderFiles(files: File[]) {
  const withinDepth = (file: File) => file.webkitRelativePath.split('/').length - 2 <= 8
  return {materials: files.filter(f => supported.test(f.name) && withinDepth(f)), limited: files.some(f => !withinDepth(f))}
}

export async function droppedFiles(transfer: DataTransfer) {
  // The browser revokes access to DataTransferItem after the drop callback returns.
  const entries = Array.from(transfer.items ?? []).filter(item => item.kind === 'file')
    .map(item => ({entry: item.webkitGetAsEntry?.(), file: item.getAsFile()}))
  const materials: File[] = []
  let limited = false
  async function visit(entry: FileSystemEntry, depth: number) {
    if (entry.isFile) {
      if (depth === 0 || supported.test(entry.name)) {
        const file = await new Promise<File>((resolve, reject) => (entry as FileSystemFileEntry).file(resolve, reject))
        materials.push(file)
      }
    } else if (entry.isDirectory) {
      if (depth > 8) { limited = true; return }
      const reader = (entry as FileSystemDirectoryEntry).createReader()
      while (true) {
        const batch = await new Promise<FileSystemEntry[]>((resolve, reject) => reader.readEntries(resolve, reject))
        if (!batch.length) break
        for (const child of batch) await visit(child, depth + 1)
      }
    }
  }
  if (!entries.length) return {materials: Array.from(transfer.files), limited}
  for (const {entry, file} of entries) {
    if (entry) await visit(entry, 0)
    else if (file) materials.push(file)
  }
  return {materials, limited}
}

export interface MaterialReport {
  receipts: {name: string; reused: boolean; receipt: CaptureReceipt | SourceFile}[]
  imported: number; reused: number; skipped: number; failed: number
  reasons: Record<string, number>; stopped: string
}

export function archiveSummary(report: MaterialReport) {
  return [`已导入 ${report.imported} 份，复用 ${report.reused} 份，跳过 ${report.skipped} 份，失败 ${report.failed} 份`,
    ...Object.entries(report.reasons).map(([reason, count]) => reason + ' ' + count + ' 项'), report.stopped].filter(Boolean).join('；')
}

export async function uploadMaterial(file: File, auto: boolean, send = request): Promise<MaterialReport> {
  if (/\.rar$/i.test(file.name)) throw new Error(rarHint)
  if (!supported.test(file.name) && !file.type.startsWith('image/')) throw new Error('请选择 PDF、OFD、XML、图片或 ZIP')
  const archive = /\.zip$/i.test(file.name)
  const form = new FormData()
  form.append('file', file)
  const path = archive ? '/files/import-archive' : '/files'
  const response = await send(path + (auto ? '?group_mode=auto' : ''), {method: 'POST', body: form})
  if (archive) return response.json()
  const receipt = await response.json()
  const reused = auto ? receipt.file_reused : response.status === 200
  return {receipts: [{name: file.name, reused, receipt}], imported: reused ? 0 : 1, reused: reused ? 1 : 0,
    failed: 0, skipped: 0, reasons: {}, stopped: ''}
}
