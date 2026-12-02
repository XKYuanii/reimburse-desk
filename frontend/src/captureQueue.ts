import type { Category, GroupMode } from './api'

export interface PendingCapture {
  captureId: string
  file: File
  queuedAt: number
  position: number
  groupMode: GroupMode
  parentId?: string
  expenseId: string
  title: string
  category: Category
  reason: string
}

// Each selection is one atomic write. Other tabs can independently acknowledge
// individual IDs without replacing a snapshot of the whole queue.
async function pendingStore(mode: IDBTransactionMode, action: (store: IDBObjectStore) => void) {
  const db = await new Promise<IDBDatabase>((resolve, reject) => {
    const open = indexedDB.open('reimburse-captures', 1)
    open.onupgradeneeded = () => open.result.createObjectStore('pending', { keyPath: 'captureId' })
    open.onsuccess = () => resolve(open.result)
    open.onerror = () => reject(open.error)
  })
  try {
    await new Promise<void>((resolve, reject) => {
      const tx = db.transaction('pending', mode)
      tx.oncomplete = () => resolve()
      tx.onabort = () => reject(tx.error ?? new Error('无法保存待传队列'))
      action(tx.objectStore('pending'))
    })
  } finally { db.close() }
}

export async function loadPending() {
  let entries: PendingCapture[] = []
  await pendingStore('readonly', store => {
    const read = store.getAll()
    read.onsuccess = () => { entries = read.result as PendingCapture[] }
  })
  return entries.sort((a, b) => a.queuedAt - b.queuedAt || a.position - b.position)
}

export function addPending(entries: PendingCapture[]) {
  return pendingStore('readwrite', store => { for (const entry of entries) store.add(entry) })
}

export function acknowledge(id: string) {
  return pendingStore('readwrite', store => { store.delete(id) })
}

export function reassignPending(id: string, groupMode: 'new' | 'none') {
  return pendingStore('readwrite', store => {
    const read = store.get(id)
    read.onsuccess = () => {
      if (read.result) store.put({ ...read.result, groupMode, expenseId: '', parentId: undefined })
      else store.transaction.abort()
    }
  })
}
