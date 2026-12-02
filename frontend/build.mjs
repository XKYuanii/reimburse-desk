import { cp, mkdir, mkdtemp, readFile, realpath, rename, rm, writeFile } from 'node:fs/promises'
import { createServer, request } from 'node:http'
import { basename, dirname, join, relative, resolve } from 'node:path'
import { fileURLToPath } from 'node:url'
import { build, context } from 'esbuild'
import viteConfig from './vite.config.ts'

const development = process.argv.includes('--dev')
const outdir = development ? '.dev' : viteConfig.build.outDir
const options = {
  entryPoints: ['src/main.tsx'],
  bundle: true,
  minify: !development,
  format: 'esm',
  target: 'es2022',
  // The desktop distribution ships the entry CSS and JS from index.html.
  loader: { '.svg': 'dataurl' },
  outdir,
  entryNames: development ? 'assets/[name]' : 'assets/[name]-[hash]',
  metafile: true,
  logLevel: development ? 'warning' : 'info',
}
const template = await readFile('index.html', 'utf8')
async function index(js, css, directory = outdir) {
  const html = template.replace('/src/main.tsx', js)
    .replace('</head>', `  <link rel="stylesheet" href="${css}" />\n  </head>`)
  await mkdir(directory, { recursive: true })
  await cp('public', directory, { recursive: true })
  await writeFile(directory + '/index.html', html)
}

if (development) {
  await index('/assets/main.js', '/assets/main.css')
  const bundler = await context(options)
  const assets = await bundler.serve({ host: '127.0.0.1', port: 0, servedir: outdir })
  const api = new URL(viteConfig.server.proxy['/api'])
  // Keep development requests same-origin, including multipart uploads and PDF responses.
  const server = createServer((incoming, outgoing) => {
    const isApi = /^\/api(?:\/|\?|$)/.test(incoming.url)
    const target = isApi ? api : new URL('http://127.0.0.1:' + assets.port)
    const proxy = request({
      hostname: target.hostname, port: target.port, path: incoming.url, method: incoming.method,
      headers: { ...incoming.headers, host: isApi ? incoming.headers.host : target.host },
    }, response => {
      outgoing.writeHead(response.statusCode, response.headers)
      response.pipe(outgoing)
    })
    proxy.on('error', () => {
      if (!outgoing.headersSent) outgoing.writeHead(502, { 'Content-Type': 'application/json; charset=utf-8' })
      outgoing.end(JSON.stringify({ detail: '无法连接本地服务' }))
    })
    outgoing.on('close', () => proxy.destroy())
    incoming.pipe(proxy)
  })
  server.listen(5173, '127.0.0.1', () => console.log('开发页面 http://127.0.0.1:5173'))
} else {
  const root = await realpath(dirname(fileURLToPath(import.meta.url)))
  const dest = resolve(outdir)
  if (relative(root, dest) !== 'dist') throw new Error('Unexpected frontend output directory')
  const work = await mkdtemp(join(root, '.publish-'))
  const stage = join(work, 'next'), previous = join(work, 'previous')
  let moved = false
  try {
    const { metafile } = await build({ ...options, outdir: stage })
    const [entry, output] = Object.entries(metafile.outputs).find(([, file]) => file.entryPoint)
    await index('/assets/' + basename(entry), '/assets/' + basename(output.cssBundle), stage)
    try {
      if (relative(dest, await realpath(dest)) !== '') throw new Error('Refusing redirected dist directory')
      await rename(dest, previous)
      moved = true
    } catch (error) { if (error.code !== 'ENOENT') throw error }
    await rename(stage, dest)
    moved = false
  } finally {
    if (moved) await rename(previous, dest)
    await rm(work, { recursive: true, force: true })
  }
}

