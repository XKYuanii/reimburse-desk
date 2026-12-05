import {
  captureSessionIdentity,
  isSessionIdentityCurrent,
  onSessionInvalidated,
  readResponseBlob,
  request,
  requestConditional,
  type SessionIdentity,
} from './api'

export interface CachedBlobEntry {
  readonly key: string
  readonly sid: SessionIdentity
  readonly blob: Blob
  readonly etag: string | null
  readonly pdf: boolean
  readonly size?: { width: number; height: number }
  readonly hash: string | null
  readonly version: number
  readonly bytes: number
}

export interface VerifiedBlobResult {
  blob: Blob
  etag: string | null
  pdf: boolean
  size?: { width: number; height: number }
  hash: string | null
  version: number
  sid: SessionIdentity
}

interface InFlightRevalidation {
  controller: AbortController
  subscribers: number
  promise: Promise<VerifiedBlobResult>
}

const MAX_ENTRIES = 64
const MAX_BYTES = 64 * 1024 * 1024
const cache = new Map<string, CachedBlobEntry>()
const pdfInfoCache = new Map<string, { sid: SessionIdentity; value: unknown }>()
const inFlight = new Map<string, InFlightRevalidation>()
let totalBytes = 0
let nextCredSlot = 1
const credSlots = new Map<string, number>([['', 0]])

function credSlot(cred: string): number {
  let slot = credSlots.get(cred)
  if (slot === undefined) {
    if (credSlots.size > 64) {
      credSlots.clear()
      credSlots.set('', 0)
    }
    slot = nextCredSlot++
    credSlots.set(cred, slot)
  }
  return slot
}

export function releaseObjectUrl(url: string) {
  if (url) window.setTimeout(() => URL.revokeObjectURL(url), 1500)
}

export function previewCacheKey(resource: string, versionOrPage: number | string, sid = captureSessionIdentity()) {
  return `${sid.gen}|${sid.scope}|${credSlot(sid.cred)}|${resource}|${versionOrPage}`
}

function trimCache() {
  while (cache.size > MAX_ENTRIES || totalBytes > MAX_BYTES) {
    const oldest = cache.keys().next().value
    if (oldest === undefined) break
    const removed = cache.get(oldest)!
    cache.delete(oldest)
    totalBytes = Math.max(0, totalBytes - removed.bytes)
  }
}

export function peekCachedBlob(key: string, sid = captureSessionIdentity()): CachedBlobEntry | null {
  const entry = cache.get(key)
  if (!entry || !isSessionIdentityCurrent(sid) || entry.sid.gen !== sid.gen || entry.sid.scope !== sid.scope || entry.sid.cred !== sid.cred) {
    return null
  }
  cache.delete(key)
  cache.set(key, entry)
  return entry
}

export function storeCachedBlob(
  sid: SessionIdentity,
  key: string,
  init: {
    blob: Blob
    etag: string | null
    pdf: boolean
    size?: { width: number; height: number }
    hash: string | null
    version: number
  },
): CachedBlobEntry | null {
  if (!isSessionIdentityCurrent(sid)) return null
  const existing = cache.get(key)
  if (existing) {
    cache.delete(key)
    totalBytes = Math.max(0, totalBytes - existing.bytes)
  }
  const entry: CachedBlobEntry = {
    key,
    sid,
    blob: init.blob,
    etag: init.etag,
    pdf: init.pdf,
    size: init.size,
    hash: init.hash,
    version: init.version,
    bytes: init.blob.size,
  }
  cache.set(key, entry)
  totalBytes += entry.bytes
  trimCache()
  return entry
}

export function recordCachedBlobSize(
  key: string,
  sid: SessionIdentity,
  size: { width: number; height: number },
) {
  const entry = cache.get(key)
  if (!entry || !isSessionIdentityCurrent(sid) || entry.sid.gen !== sid.gen || entry.sid.scope !== sid.scope || entry.sid.cred !== sid.cred) {
    return
  }
  if (!entry.size) {
    cache.set(key, { ...entry, size })
  }
}

export function evictCachedBlob(key: string, expected?: CachedBlobEntry | null) {
  const entry = cache.get(key)
  if (!entry) return
  if (expected && entry !== expected) return
  cache.delete(key)
  totalBytes = Math.max(0, totalBytes - entry.bytes)
}

async function decodeImageDimensions(blob: Blob, signal: AbortSignal): Promise<{ width: number; height: number }> {
  const tempUrl = URL.createObjectURL(blob)
  try {
    const img = new Image()
    img.src = tempUrl
    await img.decode()
    if (signal.aborted) throw new DOMException('Aborted', 'AbortError')
    return { width: img.naturalWidth, height: img.naturalHeight }
  } finally {
    URL.revokeObjectURL(tempUrl)
  }
}

function isAbortLike(err: unknown, signal?: AbortSignal): boolean {
  return Boolean(signal?.aborted) || (err instanceof DOMException && err.name === 'AbortError')
}

export function revalidateOrFetchBlob(opts: {
  cacheKey: string
  urlPath: string
  version: number
  decodeSize: boolean
  fixedSize?: { width: number; height: number }
  bypassCache?: boolean
  signal: AbortSignal
}): Promise<VerifiedBlobResult> {
  const { cacheKey, urlPath, version, decodeSize, fixedSize, bypassCache = false, signal } = opts
  if (signal.aborted) return Promise.reject(new DOMException('Aborted', 'AbortError'))
  const sid = captureSessionIdentity()
  const flightKey = bypassCache ? '' : `${cacheKey}|${urlPath}`

  let shared = flightKey ? inFlight.get(flightKey) : undefined
  if (shared && shared.controller.signal.aborted) {
    if (flightKey) inFlight.delete(flightKey)
    shared = undefined
  }
  if (!shared) {
    const controller = new AbortController()
    let currentRef: InFlightRevalidation | null = null
    const run = (async (): Promise<VerifiedBlobResult> => {
      const cached = bypassCache ? null : peekCachedBlob(cacheKey, sid)
      try {
        if (cached?.etag) {
          const check = await requestConditional(urlPath, cached.etag, controller.signal)
          if (!isSessionIdentityCurrent(sid)) throw new DOMException('Session changed', 'AbortError')
          if (check.status === 304) {
            return {
              blob: cached.blob,
              etag: cached.etag,
              pdf: cached.pdf,
              size: cached.size ?? fixedSize,
              hash: cached.hash,
              version,
              sid,
            }
          }
          const blob = await readResponseBlob(check)
          if (controller.signal.aborted || !isSessionIdentityCurrent(sid)) {
            throw new DOMException('Aborted', 'AbortError')
          }
          const pdf = blob.type === 'application/pdf'
          const size = !pdf && decodeSize ? await decodeImageDimensions(blob, controller.signal) : fixedSize
          if (controller.signal.aborted || !isSessionIdentityCurrent(sid)) {
            throw new DOMException('Aborted', 'AbortError')
          }
          const etag = check.headers.get('ETag')
          const hash = check.headers.get('X-Upright-SHA256')
          if (etag) storeCachedBlob(sid, cacheKey, { blob, etag, pdf, size, hash, version })
          else evictCachedBlob(cacheKey, cached)
          return { blob, etag, pdf, size, hash, version, sid }
        }

        const response = await request(urlPath, { signal: controller.signal })
        const blob = await readResponseBlob(response)
        if (controller.signal.aborted || !isSessionIdentityCurrent(sid)) {
          throw new DOMException('Aborted', 'AbortError')
        }
        const pdf = blob.type === 'application/pdf'
        const size = !pdf && decodeSize ? await decodeImageDimensions(blob, controller.signal) : fixedSize
        if (controller.signal.aborted || !isSessionIdentityCurrent(sid)) {
          throw new DOMException('Aborted', 'AbortError')
        }
        const etag = response.headers.get('ETag')
        const hash = response.headers.get('X-Upright-SHA256')
        if (etag) storeCachedBlob(sid, cacheKey, { blob, etag, pdf, size, hash, version })
        return { blob, etag, pdf, size, hash, version, sid }
      } catch (err) {
        if (!isAbortLike(err, controller.signal)) {
          evictCachedBlob(cacheKey, cached)
        }
        throw err
      } finally {
        if (flightKey && currentRef && inFlight.get(flightKey) === currentRef) {
          inFlight.delete(flightKey)
        }
      }
    })()
    shared = { controller, subscribers: 0, promise: run }
    currentRef = shared
    if (flightKey) inFlight.set(flightKey, shared)
  }

  const target = shared
  target.subscribers += 1
  return new Promise<VerifiedBlobResult>((resolve, reject) => {
    let settled = false
    const onAbort = () => {
      if (settled) return
      settled = true
      target.subscribers = Math.max(0, target.subscribers - 1)
      if (target.subscribers === 0) {
        if (flightKey && inFlight.get(flightKey) === target) {
          inFlight.delete(flightKey)
        }
        target.controller.abort()
      }
      reject(new DOMException('Aborted', 'AbortError'))
    }
    signal.addEventListener('abort', onAbort, { once: true })
    target.promise.then(
      val => {
        signal.removeEventListener('abort', onAbort)
        if (settled) return
        settled = true
        target.subscribers = Math.max(0, target.subscribers - 1)
        if (!isSessionIdentityCurrent(sid) || val.sid.gen !== sid.gen || val.sid.scope !== sid.scope || val.sid.cred !== sid.cred) {
          reject(new DOMException('Session changed', 'AbortError'))
          return
        }
        resolve(val)
      },
      err => {
        signal.removeEventListener('abort', onAbort)
        if (settled) return
        settled = true
        target.subscribers = Math.max(0, target.subscribers - 1)
        reject(err)
      },
    )
  })
}

export function getCachedPdfInfo<T>(path: string, sid = captureSessionIdentity()): T | undefined {
  const key = previewCacheKey(path, 'meta', sid)
  const entry = pdfInfoCache.get(key)
  if (!entry || !isSessionIdentityCurrent(sid) || entry.sid.cred !== sid.cred) return undefined
  return entry.value as T
}

export function setCachedPdfInfo<T>(sid: SessionIdentity, path: string, value: T) {
  if (!isSessionIdentityCurrent(sid)) return
  const key = previewCacheKey(path, 'meta', sid)
  if (pdfInfoCache.size >= 128 && !pdfInfoCache.has(key)) {
    const oldest = pdfInfoCache.keys().next().value
    if (oldest !== undefined) pdfInfoCache.delete(oldest)
  }
  pdfInfoCache.set(key, { sid, value })
}

export function evictCachedPdfInfo(path: string, sid = captureSessionIdentity()) {
  pdfInfoCache.delete(previewCacheKey(path, 'meta', sid))
}

export function clearPreviewCache() {
  for (const [, flight] of inFlight) {
    flight.controller.abort()
  }
  inFlight.clear()
  cache.clear()
  pdfInfoCache.clear()
  totalBytes = 0
}

onSessionInvalidated(clearPreviewCache)
