import type { Attachment, Expense, Role, SourceFile } from './api'

export interface LinkedOriginal { link: Attachment; file?: SourceFile }

export function expenseOriginals(item: Expense, files: SourceFile[]): LinkedOriginal[] {
  const byHash = new Map(files.map(file => [file.sha256, file]))
  return item.attachments.map(link => ({link, file: byHash.get(link.sha256)}))
}

export function firstOriginals(originals: LinkedOriginal[]) {
  const visible = new Set<string>()
  const roles = new Set<Role | undefined>()
  for (const {link, file} of originals) {
    if (!roles.has(file?.role)) {
      roles.add(file?.role)
      visible.add(link.sha256)
    }
  }
  for (const {link} of originals) {
    if (visible.size >= 6) break
    visible.add(link.sha256)
  }
  return visible
}

export function comparisonPartner(primary: SourceFile, choices: SourceFile[]) {
  const preferred: Partial<Record<Role, Role[]>> = {
    payment: ['invoice', 'detail'], invoice: ['payment'], itinerary: ['invoice'],
  }
  for (const role of preferred[primary.role] ?? []) {
    const match = choices.find(file => file.role === role)
    if (match) return match
  }
  return choices[0]
}
