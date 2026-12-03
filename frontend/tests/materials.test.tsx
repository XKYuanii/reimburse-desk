import assert from 'node:assert/strict'
import test from 'node:test'
import { renderToStaticMarkup } from 'react-dom/server'
import { ImportPanel, InvoiceReview, Library, ProductNameAction, uploadClipboardFiles, type useImport } from '../src/materials'
import { Board, byProgress, readyForSubmission, Summary } from '../src/Board'
import { partitionSuggestions } from '../src/materials'
import { mergeSuggestions } from '../src/components/BundleSuggestions'
import type { BundleSuggestion, Transaction } from '../src/api'
import { progressOptions } from '../src/components/ExpenseMenu'
import { ReviewPane } from '../src/components/ReviewPane'
import { friendlyMessage, readRoute, type Expense, type JobStatus, type SourceFile } from '../src/api'
import { CaptureView } from '../src/CaptureView'
import { expensePatch } from '../src/ExpenseForm'

const idleTitles = { active: new Set<string>(), submit: () => {} }

test('invoice review and pending title jobs follow the material role and digest', () => {
  for (const role of ['invoice','other','payment','detail','itinerary'] as const) {
    const file = {sha256:'sample',role,format:'png'} as SourceFile
    const review = renderToStaticMarkup(<InvoiceReview file={file} refresh={async()=>{}}/>)
    assert.equal(review.includes('核定发票'), role === 'invoice' || role === 'other')
    for (const digest of ['sample','another']) {
      const html = renderToStaticMarkup(<ProductNameAction file={file} jobs={{...idleTitles,active:new Set([digest])}}/>)
      assert.equal(html.includes('disabled'),digest === file.sha256)
      assert.ok(html.includes(digest === file.sha256 ? '识别中…' : '补识别商品名'))
    }
  }
})

test('editing one field from an old window only patches that field and its lock', () => {
  const fields = {title: '旧标题', category: 'general' as const, reason: '', expense_date: null, claim_amount_cents: 7000}
  const locks = {title_locked: false, category_locked: false, reason_locked: false}
  const item = {...fields, ...locks, amount_locked: false} as Expense
  assert.deepEqual(expensePatch(item, {...fields, reason: '新事由'}, {...locks, reason_locked: true}, false),
    {reason: '新事由', reason_locked: true, expected_reason: ''})
  assert.deepEqual(expensePatch(item, fields, {...locks, title_locked: true}, false), {title_locked: true})
  assert.deepEqual(expensePatch(item, fields, locks, false), {})
})

test('clipboard rejects the whole batch before calling upload', async () => {
  const limit = 64 * 1024 * 1024
  const uploads: File[][] = []
  const upload = async (files: File[], auto: boolean) => {
    assert.equal(auto, true)
    uploads.push(files)
    return 'ok'
  }
  const files = (sizes: number[]) => sizes.map(size => ({size} as File))
  assert.match(await uploadClipboardFiles(files(Array(21).fill(1)), upload), /20 份/)
  assert.match(await uploadClipboardFiles(files([limit / 2, limit / 2 + 1]), upload), /64 MiB/)
  assert.equal(uploads.length, 0)
  const boundary = files([limit - 19, ...Array(19).fill(1)])
  assert.equal(await uploadClipboardFiles(boundary, upload), 'ok')
  assert.deepEqual(uploads, [boundary])
})

function materialReceipt(jobStatus: JobStatus, status: SourceFile['status']) {
  const file = {sha256: 'test-digest', original_name: 'receipt.png', format: 'png', role: 'other',
    status, amount_cents: null} as SourceFile
  const batch: ReturnType<typeof useImport> = {progress: '', receipts: [{id: 'paste', digest: file.sha256, jobStatus, name: file.original_name}],
    retry: async () => {}, clear: () => {}, forget: () => {}, nativePaste: async () => '', upload: async () => ''}
  return renderToStaticMarkup(<ImportPanel batch={batch} files={[file]} refresh={async () => {}} />)
}

test('batch cards precede receipts and include historical members only once', () => {
  const parts = ['historical','batch-pay','combined-invoice'].map((h,i)=>({
    id:h,expense_id:h,source_hashes:[h],title:['支付一','支付二','合开发票'][i],date:'2026-01-01',
    merchant:null,roles:[i===2?'invoice':'payment'],paid_cents:i===2?null:3495,
    original_paid_cents:i===2?null:3495,invoice_cents:i===2?7000:null
  } as Transaction))
  const card:BundleSuggestion = {id:'group',kind:'multi_order',left:parts[0],right:parts[1],members:parts,
    left_transactions:[],right_transactions:[],evidence:['同一商户'],missing:[],paid_cents:6990,invoice_cents:7000,delta_cents:10}
  const f = {sha256:'batch-pay', original_name:'synthetic.png', role:'payment', format:'png',status:'parsed'} as SourceFile
  const batch = {progress:'',receipts:[{id:'capture',digest:f.sha256,name:f.original_name,jobStatus:'done'}]} as ReturnType<typeof useImport>
  const {batchCards,otherCards}=partitionSuggestions(batch.receipts,[card])
  const duplicate: BundleSuggestion = {...card, id:'ai', kind:'multi_invoice', source:'llm', members:[...parts].reverse()}
  const distinct: BundleSuggestion = {...duplicate, members:parts.slice(1)}
  assert.deepEqual(mergeSuggestions([card], [duplicate, distinct, distinct]), [distinct, card])
  assert.deepEqual(batchCards,[card]); assert.deepEqual(otherCards,[])
  const html=renderToStaticMarkup(<ImportPanel files={[f]} batch={batch} cards={batchCards} refresh={async()=>{}}/>)
  assert.ok(html.indexOf('一票多单合报') < html.indexOf('synthetic.png'))
  assert.match(html,/待确认归集建议 1 条/); assert.match(html,/实付合计 ¥69.90/); assert.match(html,/差额 ¥0.10/)
  assert.equal(html.match(/确认归集<\/button>/g)?.length,1)
  const onlyLibrary={...batch,receipts:[{record:f,name:f.original_name}]}
  assert.match(renderToStaticMarkup(<ImportPanel files={[f]} batch={onlyLibrary} refresh={async()=>{}}/>),/仅入材料库/)
})

test('only eligible legacy materials offer title-only recognition', () => {
  const material = {sha256: 'old', original_name: 'scan.pdf', format: 'pdf', role: 'detail', status: 'parsed'} as SourceFile
  const showsAction = (title: string | null, overrides: Partial<SourceFile> = {}, sealed = false) => {
    const items = sealed ? [{sealed: true, attachments: [{sha256: material.sha256}]} as Expense] : []
    const html = renderToStaticMarkup(<Library titleJobs={idleTitles} files={[{...material, item_title: title, ...overrides}]}
      items={items} refresh={async () => {}} onDeleted={() => {}} />)
    return html.includes('补识别商品名')
  }
  for (const title of [null, '  ', '资料夹（加厚', '投影幕…', '办公用品...']) assert.equal(showsAction(title), true)
  for (const title of ['资料夹（加厚）', '六角扳手']) assert.equal(showsAction(title), false)
  assert.equal(showsAction(null, {status: 'unrecognized'}), false)
  assert.equal(showsAction(null, {manually_verified: true}), false)
  assert.equal(showsAction(null, {}, true), true)
})

test('legacy HEIC and HEIF links open the PNG upload for the matching original', t => {
  const url = new URL('http://localhost/')
  Object.defineProperty(globalThis, 'location', {configurable: true, value: url})
  t.after(() => { Reflect.deleteProperty(globalThis, 'location') })
  const files = ['heic', 'heif'].map(format => ({
    sha256: format === 'heic' ? '1'.repeat(64) : '2'.repeat(64), format, status: 'parsed',
    role: 'detail', original_name: '旧材料.' + format, item_title: null,
  } as SourceFile))
  for (const file of files) {
    const library = renderToStaticMarkup(<Library titleJobs={idleTitles} files={[file]} items={[]} refresh={async () => {}} onDeleted={() => {}} />)
    assert.doesNotMatch(library, />补识别商品名<\/button>/)
    const link = library.match(/href="([^"]+)">去手机采集页补传识别 PNG<\/a>/)
    assert.ok(link)
    url.hash = link[1]
    const {page, productNameDigest} = readRoute()
    assert.equal(page, 'capture')
    assert.equal(productNameDigest, file.sha256)
    const capture = renderToStaticMarkup(<CaptureView productNameDigest={productNameDigest} files={files} items={[]}
      refresh={async () => {}} notify={() => {}} token="" changeToken={() => {}} />)
    assert.ok(capture.includes(file.original_name))
    assert.ok(!capture.includes(files.find(other => other !== file)!.original_name))
    assert.match(capture, /<input[^>]+type="file"[^>]+accept="image\/png"/)
  }
})

test('diagnostics retain actionable Chinese while suppressing provider and validator details', () => {
  const fallback = '请核对材料'
  for (const raw of ['Failed to fetch', '解析失败：Internal Server Error', {msg: 'Field required'}])
    assert.equal(friendlyMessage(raw, fallback), fallback)
  assert.equal(friendlyMessage('Value error, 金额超过上限', fallback), '金额超过上限')
  assert.equal(friendlyMessage('缺少设备配对凭据（X-Device-Token）', fallback), '缺少设备凭据')
})

test('the materials panel offers retry only after recognition finishes without a result', () => {
  for (const status of ['unrecognized', 'failed', 'limited'] as const) {
    const html = materialReceipt('done', status)
    assert.match(html, /已收件，未识别出有效信息/)
    assert.match(html, /<div class="actions"><button[^>]*class="text-button"[^>]*>重新识别<\/button>/)
    assert.doesNotMatch(materialReceipt('running', status), /重新识别/)
  }
  assert.doesNotMatch(materialReceipt('done', 'parsed'), /未识别出有效信息|重新识别/)
})

test('progress, readiness and frozen amounts are independent', () => {
  const base={attachments:[],progress:'unsubmitted',status:{light:'green'},confirmed_amount_cents:100} as unknown as Expense
  const rows=[base,{...base,legacy_sealed:true,sealed:true},{...base,progress:'submitted',sealed:true,submitted_amount_cents:250},
    {...base,progress:'reimbursed',sealed:true,submitted_amount_cents:null},{...base,status:{light:'red'}}] as Expense[]
  assert.deepEqual(byProgress(rows,'submitted'),[rows[2]])
  assert.deepEqual(byProgress(rows,'legacy'),[rows[1]])
  assert.deepEqual(readyForSubmission(rows),[base])
  const html=renderToStaticMarkup(<Summary items={rows}/>)
  assert.match(html,/5\.50/);assert.match(html,/已知申报额 ¥2\.50/)
})
test('badge menu permits only direct transitions and requires a choice for legacy sealed items', () => {
  const transitions = [
    ['unsubmitted', false, ['submitted', 'reimbursed']],
    ['submitted', false, ['unsubmitted', 'reimbursed']],
    ['reimbursed', false, ['submitted']],
    ['unsubmitted', true, ['unsubmitted', 'submitted', 'reimbursed']],
  ] as const
  for (const [progress, legacy_sealed, allowed] of transitions) {
    const options = progressOptions({progress, legacy_sealed} as Expense)
    assert.deepEqual(options.filter(o => !o.disabled).map(o => o.target), allowed)
    assert.deepEqual(options.filter(o => o.checked).map(o => o.target), legacy_sealed ? [] : [progress])
    if (progress === 'reimbursed') assert.match(options.find(o => o.target === 'unsubmitted')!.hint!, /先撤销到账/)
  }
})

test('board and review expose the badge while selection controls batch deletion', () => {
  const item = {id:'paid', title:'已到账样本', category:'general', progress:'reimbursed', sealed:true,
    attachments:[], submitted_amount_cents:100, status:{light:'red', missing:[], conflicts:[]}} as unknown as Expense
  const noop = () => {}, refresh = async () => {}
  const review = <ReviewPane items={[item]} item={item} files={[]} detail={false} titleJobs={idleTitles}
    onDelete={noop} manage={noop} edit={noop} refresh={refresh}/>
  for (const ids of [[], [item.id]]) {
    const html = renderToStaticMarkup(<Board items={[item]} files={[]} ids={ids} suggestions={[]} review={review}
      current={item.id} onCurrent={noop} onDelete={noop} setSelected={noop} onExport={refresh} notify={noop} refresh={refresh}/>)
    assert.equal((html.match(/aria-haspopup="menu"/g) ?? []).length, 2)
    const pane = html.slice(html.indexOf('<aside class="review-pane'))
    assert.doesNotMatch(pane, /<select/)
    assert.match(pane, /<button class="btn secondary danger">删除<\/button>/)
    const footer = html.slice(html.indexOf('class="table-foot"'), html.indexOf('</section>'))
    assert.equal(footer.includes('删除所选'), ids.length > 0)
    assert.equal(footer.includes('progress-control'), ids.length > 0)
  }
})

test('shared protected materials keep preview and disable editing', () => {
  const f={sha256:'x',original_name:'scan.png',role:'invoice',format:'png',status:'parsed'} as SourceFile
  const owners=['unsubmitted','submitted'].map((progress,i)=>({id:String(i),title:'事项'+i,progress,sealed:!!i,attachments:[{sha256:'x'}]})) as Expense[]
  const html=renderToStaticMarkup(<Library items={owners} files={[f]} titleJobs={idleTitles} refresh={async()=>{}} onDeleted={()=>{}}/>)
  assert.match(html,/关联 2 项/);assert.match(html,/事项1 · 已提交/)
  assert.match(html,/查看原件[\s\S]+<fieldset[^>]+disabled=""[\s\S]+核定发票[\s\S]+删除<\/button><\/fieldset>/)
})
test('review slots use semantic role and category order', () => {
  for(const category of ['general','transport'] as const) {
    const item={category,progress:'unsubmitted',attachments:[],status:{light:'red'}} as unknown as Expense
    const html=renderToStaticMarkup(<ReviewPane items={[item]} item={item} files={[]} detail titleJobs={idleTitles}
      onDelete={()=>{}} manage={()=>{}} edit={()=>{}} refresh={async()=>{}}/>)
    assert.deepEqual([...html.matchAll(/data-role="(\w+)"/g)].map(m=>m[1]),category==='general'?['payment','detail','invoice']:['invoice','itinerary','payment'])
    assert.ok(!html.includes('更改报销进度'))
  }
})
