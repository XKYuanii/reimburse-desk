import assert from 'node:assert/strict'
import test from 'node:test'
import { renderToStaticMarkup } from 'react-dom/server'
import { ImportPanel, InvoiceReview, Library, needsProductName, ProductNameAction, uploadClipboardFiles, type useImport } from '../src/materials'
import { Board, byProgress, readyForSubmission, Summary } from '../src/Board'
import { MaterialPicker, pickerRows } from '../src/components/MaterialPicker'
import { AmountReview } from '../src/ExpenseForm'
import { dismissReceipts, groupReceipts, partitionSuggestions } from '../src/materials'
import { mergeSuggestions } from '../src/components/BundleSuggestions'
import type { BundleSuggestion, Transaction } from '../src/api'
import { progressOptions } from '../src/components/ExpenseMenu'
import { ReviewPane } from '../src/components/ReviewPane'
import { friendlyMessage, localDateTime, readRoute, type Expense, type JobStatus, type SourceFile } from '../src/api'
import { CaptureView } from '../src/CaptureView'
import { expensePatch } from '../src/ExpenseForm'
import { ExpenseDetail } from '../src/ExpenseDetail'
import { commonReasons, ItineraryEditor, saveItineraryReason } from '../src/ItineraryEditor'

const idleTitles = { active: new Set<string>(), submit: () => {} }

test('receipt and device timestamps cross midnight in the local time zone', () => {
  const previous = process.env.TZ
  try {
    process.env.TZ = 'Asia/Shanghai'
    const expected = new Date(2026,11,4,0,30).toLocaleString('zh-CN')
    assert.equal(localDateTime('2026-12-03T16:30:00Z'), expected)
    assert.equal(localDateTime('2026-12-03T17:30:00+01:00'), expected)
  } finally {
    if (previous === undefined) delete process.env.TZ
    else process.env.TZ = previous
  }
})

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
    return {message:'ok',kind:'success' as const}
  }
  const files = (sizes: number[]) => sizes.map(size => ({size} as File))
  assert.deepEqual(await uploadClipboardFiles(files(Array(21).fill(1)), upload), {kind:'error',message:'一次最多粘贴 20 份材料，请分批粘贴'})
  const overflow = await uploadClipboardFiles(files([limit / 2, limit / 2 + 1]), upload)
  assert.equal(overflow.kind, 'error')
  assert.match(overflow.message, /64 MiB/)
  assert.equal(uploads.length, 0)
  const boundary = files([limit - 19, ...Array(19).fill(1)])
  assert.deepEqual(await uploadClipboardFiles(boundary, upload), {message:'ok',kind:'success'})
  assert.deepEqual(uploads, [boundary])
})

function materialReceipt(jobStatus: JobStatus, status: SourceFile['status']) {
  const file = {sha256: 'test-digest', original_name: 'receipt.png', format: 'png', role: 'other',
    status, amount_cents: null} as SourceFile
  const batch: ReturnType<typeof useImport> = {batchId: 1, progress: '', receipts: [{rowId: 1, id: 'paste', digest: file.sha256, jobStatus, name: file.original_name}],
    retry: async () => {}, dismiss: () => {}, collapsed: false, setCollapsed: () => {}, suggestionId: null,
    setSuggestionId: () => {}, forget: () => {}, nativePaste: async () => ({message:'',kind:'info'}), upload: async () => ({message:'',kind:'info'})}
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
  const batch = {progress:'',receipts:[{rowId: 1, id:'capture',digest:f.sha256,name:f.original_name,jobStatus:'done'}]} as ReturnType<typeof useImport>
  const {batchCards,otherCards}=partitionSuggestions(batch.receipts,[card])
  const duplicate: BundleSuggestion = {...card, id:'ai', kind:'multi_invoice', source:'llm', members:[...parts].reverse()}
  const distinct: BundleSuggestion = {...duplicate, members:parts.slice(1)}
  assert.deepEqual(mergeSuggestions([card], [duplicate, distinct, distinct]), [distinct, card])
  assert.deepEqual(batchCards,[card]); assert.deepEqual(otherCards,[])
  const html=renderToStaticMarkup(<ImportPanel files={[f]} batch={batch} cards={batchCards} refresh={async()=>{}}/>)
  assert.ok(html.indexOf('一票多单合报') < html.indexOf('synthetic.png'))
  assert.match(html,/待确认归集建议 1 条/); assert.match(html,/实付合计 ¥69.90/); assert.match(html,/差额 ¥0.10/)
  assert.equal(html.match(/确认归集<\/button>/g)?.length,1)
  const onlyLibrary={...batch,receipts:[{rowId: 2, record:f,name:f.original_name}]}
  assert.match(renderToStaticMarkup(<ImportPanel files={[f]} batch={onlyLibrary} refresh={async()=>{}}/>),/仅入材料库/)
})

test('product-name eligibility follows title, status and verification', () => {
  const base = {sha256: 'old', original_name: 'scan.pdf', format: 'pdf', role: 'detail', status: 'parsed'} as SourceFile
  for (const title of [null, '  ', '资料夹（加厚', '投影幕…', '办公用品...']) {
    assert.equal(needsProductName({...base, item_title: title}), true)
  }
  for (const title of ['资料夹（加厚）', '六角扳手']) {
    assert.equal(needsProductName({...base, item_title: title}), false)
  }
  assert.equal(needsProductName({...base, item_title: null, status: 'unrecognized'}), false)
  assert.equal(needsProductName({...base, item_title: null, manually_verified: true}), false)
})

function renderLibraryRow(overrides: Partial<SourceFile>, sealed = false) {
  const file = {sha256: 'scan', original_name: 'scan.pdf', format: 'pdf', role: 'detail', status: 'parsed', ...overrides} as SourceFile
  const items = sealed ? [{id: 's1', sealed: true, progress: 'submitted', title: '封板事项', attachments: [{sha256: file.sha256}]} as Expense] : []
  return renderToStaticMarkup(<Library titleJobs={idleTitles} files={[file]} items={items} refresh={async () => {}} onDeleted={() => {}} />)
}

test('library rows expose one collapsed recognition menu and protect sealed and verified files', () => {
  for (const [sealed, verified] of [[false, false], [true, false], [false, true]]) {
    const html = renderLibraryRow({manually_verified: verified}, sealed)
    const button = html.match(/<button[^>]*class="recognition-menu-btn"[^>]*>识别<span[^>]*>▾<\/span><\/button>/g)
    assert.equal(button?.length, 1)
    assert.match(button![0], /aria-haspopup="menu" aria-expanded="false"/)
    assert.equal(button![0].includes('disabled=""'), sealed || verified)
    assert.doesNotMatch(html, /role="menuitem"|补识别商品名/)
  }
})

test('the row-wide strip presents proposals, neutral feedback and legacy candidates once', () => {
  const common = {channel: 'local', updated_at: '2026-12-06T00:00:00Z'} as const
  const diagnostic = {ocr_error: '未能读取文字'}
  assert.match(renderLibraryRow(diagnostic), /recognition-notes/)
  const proposal = {id:'p1', source_sha:'source', channel:'local', role:'detail', amount_cents:1600,
    paid_amount_cents:null, invalidate_paid:false, event_date:null, invoice:null, item_title:null,
    merchant:null, order_no:null, payment_no:null,
    diffs:[{field:'amount_cents', label:'金额', before:'¥12.35', after:'¥16.00'}]} as const
  const pending = {...common, outcome:'pending' as const, summary:'检出 1 项字段变更，请确认是否采用',
    proposal:{...proposal, diffs:[...proposal.diffs]}}
  const historical = {role:'detail' as const, amount_cents:1640, event_date:'2026-11-25', invoice:null, conflicts:['role']}
  for (const [file, heading, before, after] of [
    [{...diagnostic, vision_candidate:historical, last_recognition:pending}, '本地识别 · 待确认变更', '¥12.35', '¥16.00'],
    [{...diagnostic, role:'payment', vision_candidate:historical}, '大模型识图 · 待确认建议', '支付记录', '订单详情'],
  ] as const) {
    for (const sealed of [false, true]) {
      const html = renderLibraryRow(file, sealed)
      assert.equal(html.match(/class="recognition-strip candidate"/g)?.length, 1)
      assert.ok(html.includes(heading) && html.includes('class="diff-chip"'))
      assert.ok(html.includes('<s>' + before + '</s>') && html.includes('<b>' + after + '</b>'))
      assert.equal(html.includes('>采用结果</button>'), !sealed)
      assert.equal(html.includes('>保留原值</button>'), !sealed)
      assert.doesNotMatch(html, /recognition-notes/)
    }
  }

  for (const [outcome, summary] of [['empty', '未检出金额、日期或单号字段'], ['unchanged', '识别结果与当前记录一致']] as const) {
    const html = renderLibraryRow({...diagnostic, vision_candidate:historical, last_recognition:{...common, outcome, summary}})
    assert.equal(html.match(/class="recognition-strip neutral"/g)?.length, 1)
    assert.ok(html.includes(summary) && html.includes('aria-label="关闭识别结果"'))
    assert.doesNotMatch(html, /diff-chip|保留原值|采用结果|recognition-notes/)
  }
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
    const link = library.match(/href="([^"]+)">去手机快传补传识别 PNG<\/a>/)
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
    assert.match(html, /<details[^>]*><summary>已入库，(?:未识别出有效信息|识别失败)[\s\S]*?重新识别<\/button><\/details>/)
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
  assert.deepEqual(byProgress(rows,'unsubmitted'),[base, rows[4]])
  assert.deepEqual(readyForSubmission(rows),[base])
  const html=renderToStaticMarkup(<Summary items={rows} onPayout={()=>{}}/>)
  assert.match(html,/5\.50/);assert.match(html,/已知申报额 ¥2\.50/)
})

test('amount cards distinguish unknown frozen snapshots, a real zero and a mixed total', () => {
  const submitted = {progress:'submitted', sealed:true, confirmed_amount_cents:12500,
    submitted_amount_cents:null, status:{light:'green'}} as Expense
  const zero = {...submitted, submitted_amount_cents:0}
  const summary = (items: Expense[]) => renderToStaticMarkup(<Summary items={items} onPayout={()=>{}}/>).replace(/<[^>]+>/g, '')

  const unknown = summary([submitted])
  assert.ok(unknown.includes('已核定金额合计—已核定 0 笔 · 金额待核对 1 笔'))
  assert.ok(unknown.includes('已知申报额 — · 金额待核对 1 笔'))
  const known = summary([zero])
  assert.ok(known.includes('已核定金额合计¥0.00已核定 1 笔'))
  assert.ok(known.includes('已知申报额 ¥0.00'))
  assert.doesNotMatch(known, /金额待核对/)
  const mixed = summary([zero, submitted])
  assert.ok(mixed.includes('已核定金额合计¥0.00已核定 1 笔 · 金额待核对 1 笔'))
  assert.ok(mixed.includes('已知申报额 ¥0.00 · 金额待核对 1 笔'))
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
  const review = <ReviewPane items={[item]} item={item} files={[]} detail={false} titleJobs={idleTitles} editReason={noop}
    onDelete={noop} manage={noop} edit={noop} refresh={refresh}/>
  for (const ids of [[], [item.id]]) {
    const html = renderToStaticMarkup(<Board newExpense={noop} rangeOpen={false} setRangeOpen={noop} items={[item]} files={[]} ids={ids} suggestions={[]} review={review} editReason={noop}
      current={item.id} onCurrent={noop} onDelete={noop} setSelected={noop} onExport={refresh} notify={noop} refresh={refresh}/>)
    assert.equal((html.match(/aria-haspopup="menu"/g) ?? []).length, 2)
    const pane = html.slice(html.indexOf('<aside class="review-pane'))
    assert.doesNotMatch(pane, /<select/)
    assert.match(pane, /<button type="button" class="btn secondary danger"><svg[^]*?<\/svg>删除事项<\/button>/)
    assert.doesNotMatch(pane, /核对金额/)
    const footer = html.slice(html.indexOf('class="table-foot"'), html.indexOf('</section>', html.indexOf('class="table-foot"')))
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
    const html=renderToStaticMarkup(<ReviewPane items={[item]} item={item} files={[]} detail titleJobs={idleTitles} editReason={()=>{}}
      onDelete={()=>{}} manage={()=>{}} edit={()=>{}} refresh={async()=>{}}/>)
    assert.deepEqual([...html.matchAll(/data-role="(\w+)"/g)].map(m=>m[1]),category==='general'?['payment','detail','invoice']:['invoice','itinerary','payment'])
    assert.ok(!html.includes('更改报销进度'))
  }
})

test('trip shortcuts use workspace history and the editor follows the available delivery methods', () => {
  const history = ['常用事由', '', '旧记录', ' 常用事由 ', '现场验收', '业务交流', '   '].map(reason =>
    ({category:'transport', reason} as Expense))
  history.push({category:'general', reason:'一般采购'} as Expense)
  assert.deepEqual(commonReasons(history), ['常用事由', '业务交流', '现场验收'])
  const item = {id:'test', title:'合成交通费', reason:'已有事由', attachments:[]} as Expense
  for (const format of ['pdf', 'png']) {
    const html = renderToStaticMarkup(<ItineraryEditor item={item} trips={[{format} as SourceFile]}
      items={[]} close={()=>{}} saved={async()=>{}} />)
    assert.match(html, /data-initial-focus[^>]*>已有事由<\/textarea>/)
    assert.doesNotMatch(html, /常用事由/)
    assert.match(html, format === 'pdf' ? /<input\b(?=[^>]*checked="")[^>]*\/>写入行程单/ :
      /<input\b(?=[^>]*checked="")[^>]*\/>生成独立说明 PDF/)
  }
})

test('trip actions and amount reflect a failed save followed by a successful retry and refresh', async t => {
  const file = {sha256:'trip', role:'itinerary', format:'pdf', original_name:'样本.pdf', status:'parsed'} as SourceFile
  const link = {sha256:file.sha256, expense_id:'owner', transaction_id:null, allocation_cents:null, derived:null}
  let item = {id:'owner', category:'transport', title:'合成交通费', reason:'', progress:'unsubmitted', sealed:false,
    confirmed_amount_cents:100, claim_amount_cents:100, amount_source:'payment', transactions:[], attachments:[link],
    status:{missing:['itinerary_copy','reason'],light:'red',conflicts:[],payment_confirmed:true,materials_complete:false}} as Expense
  const noop = () => {}, empty = async () => {}
  function views() {
    const props = {item, items:[item], files:[file], refresh:empty, notify:noop, edit:noop, editReason:noop, onDelete:noop, onExport:empty}
    return [
      renderToStaticMarkup(<Board {...props} newExpense={noop} rangeOpen={false} setRangeOpen={noop} ids={[]} suggestions={[]} review={null} onCurrent={noop} setSelected={noop} />),
      renderToStaticMarkup(<ReviewPane {...props} detail={false} manage={noop} titleJobs={idleTitles}/>),
      renderToStaticMarkup(<ExpenseDetail {...props} titleJobs={idleTitles} reviewAmount={noop} recognizing={new Set()}/>)
    ]
  }
  const [board, pane, detail] = views()
  assert.match(board, /<button[^>]*>缺出行事由<\/button>/)
  assert.doesNotMatch(board, /事由文件待生成/)
  assert.match(board, /¥1\.00/)
  assert.match(pane, /<button[^>]*>补充出行事由<\/button>/)
  assert.match(detail, /class="reason"[\s\S]*?<button[^>]*>填写<\/button>/)

  Object.defineProperty(globalThis, 'location', {configurable:true, value:new URL('http://localhost/')})
  t.after(() => Reflect.deleteProperty(globalThis, 'location'))
  const requests: object[] = []
  t.mock.method(globalThis, 'fetch', async (url, init) => {
    assert.equal(url, '/api/expenses/owner/itineraries/reason')
    assert.equal(init.method, 'POST')
    requests.push(JSON.parse(init.body))
    return requests.length === 1 ? Response.json({detail:'生成失败，请重试'}, {status:422}) : Response.json({})
  })
  let refreshed = 0
  async function refresh() {
    refreshed++
    item = {...item, reason:'现场复验', attachments:[{...link, derived:{mode:'standalone', sha256:'statement'}}],
      status:{...item.status, materials_complete:true, light:'green', missing:[]}}
  }
  const save = () => saveItineraryReason(item, [file], ' 现场复验 ', 'standalone', refresh)
  await assert.rejects(save, /生成失败/)
  assert.equal(refreshed, 0)
  await save()
  assert.equal(refreshed, 1)
  assert.deepEqual(requests, Array(2).fill({reason:'现场复验', expected_reason:'', mode:'standalone', expected_itineraries:['trip']}))
  const [ready, preview, edited] = views()
  assert.match(ready, /可申报/); assert.doesNotMatch(ready, /缺出行事由|事由文件待生成/)
  assert.match(preview, /现场复验[\s\S]*?查看事由文件/)
  assert.match(edited, /class="reason"[\s\S]*?<button[^>]*>编辑<\/button>/)
  item = {...item, attachments:[link], status:{...item.status, light:'red', missing:['itinerary_copy']}}
  const [pending, regenerate] = views()
  assert.match(pending, />事由文件待生成<\/button>/)
  assert.match(regenerate, />重新生成事由文件<\/button>/)
})

test('closing one skip or a whole reason preserves successful and unrelated receipts', () => {
  const rows = [
    {rowId: 1, name: 'same.txt', error: '格式不支持'},
    {rowId: 2, name: 'same.txt', error: '格式不支持'},
    {rowId: 3, name: 'other.txt', error: '格式不支持'},
    {rowId: 4, name: 'ok.png', digest: 'ok', id: 'captured'},
    {rowId: 5, name: 'missing.png', error: '文件不存在'},
  ]
  const render = (receipts: typeof rows) => renderToStaticMarkup(<ImportPanel files={[]} refresh={async () => {}}
    batch={{receipts, progress: ''} as ReturnType<typeof useImport>} />)
  const html = render(rows)
  assert.match(html, /<details[^>]*><summary>3 份材料导入失败[\s\S]*?same.txt[\s\S]*?other.txt[\s\S]*?<\/details>/)
  assert.equal(html.split('格式不支持').length, 2)
  assert.match(html, /missing.png[\s\S]*关闭此提示/)
  assert.deepEqual(groupReceipts(rows).map(g => g.map(r => r.rowId)), [[1,2,3], [4], [5]])
  const remaining = dismissReceipts(rows, [2])
  assert.deepEqual(remaining.map(r => r.rowId), [1,3,4,5])
  const group = groupReceipts(remaining)[0]
  assert.deepEqual(dismissReceipts(remaining, group.map(r => r.rowId)), rows.slice(3))
})

test('empty slots open a role-specific picker and pending export has no numeric total', () => {
  const item = {id:'a', title:'合成事项', category:'general', progress:'unsubmitted', attachments:[],
    confirmed_amount_cents:null, status:{light:'red'}} as unknown as Expense
  const refresh = async () => {}
  const html = renderToStaticMarkup(<ReviewPane item={item} items={[item]} detail={false} files={[]} refresh={refresh}
    edit={() => {}} manage={() => {}} onDelete={() => {}} titleJobs={idleTitles} />)
  for (const role of ['订单详情', '发票', '支付记录']) {
    assert.ok(html.includes('>关联' + role + '</button>'))
  }
  assert.match(html, /<tbody><tr><td>合成事项（待核对）<\/td><td class="amount">待核对<\/td><\/tr><\/tbody>/)
  assert.doesNotMatch(html, /申报合计|<tfoot|¥0\.00/)
  assert.match(html, /核对金额<\/button>/)
  assert.match(html, /事项详情<\/button>/)
  const dialog = renderToStaticMarkup(<MaterialPicker initialRole="detail" itemId="a" close={() => {}} refresh={refresh} />)
  assert.match(dialog, /value="detail" selected=""/)
  const options = ['detail','detail','other','invoice'].map((role,i) => ({
    file:{sha256: String(i), role, original_name:'样本' + i, role_review_required:i === 2} as SourceFile,
    draft_title:i === 1 ? '合成草稿' : null,
    owner_ids:i === 1 ? ['draft-1'] : [],
    owner_titles:i === 1 ? ['合成草稿'] : [],
  }))
  assert.deepEqual(pickerRows(options, 'detail', ''), [options[0], options[2], options[3], options[1]])
  assert.deepEqual(pickerRows(options, 'detail', '草稿'), [options[1]])
  assert.deepEqual(pickerRows(options, 'invoice', ''), [options[3], options[2], options[0], options[1]])
  const payments = [3000,3000,990].map((c,i) => ({id:String(i), title:'测试支付', paid_cents:c,
    original_paid_cents:c, invoice_cents:null} as Transaction))
  const review = renderToStaticMarkup(<AmountReview item={{...item, transactions:payments, invoice_total_cents:7000,
    review_amount_cents:6990}} saved={refresh} close={() => {}} />)
  assert.match(review, /第3笔/); assert.match(review, /差额<\/dt><dd>¥0.10/)
  assert.match(review, /按实付合计 ¥69.90 确认/)

  const paySha = '1'.repeat(64), invSha = '2'.repeat(64)
  const payFile = {sha256:paySha, original_name:'支付截图.jpg', role:'payment', format:'jpg', status:'parsed',
    paid_amount_cents:5284, amount_cents:5284, extracted_facts:[]} as unknown as SourceFile
  const invFile = {sha256:invSha, original_name:'电子发票.pdf', role:'invoice', format:'pdf', status:'parsed',
    amount_cents:5254, invoice:{invoice_no:'2'.repeat(20), amount_cents:5254, issue_date:'2026-10-11'}, extracted_facts:[]} as unknown as SourceFile
  const editableReview = renderToStaticMarkup(<AmountReview
    item={{...item, invoice_total_cents:5254, review_amount_cents:null, payment_warning:'实付高于票面，请核对',
      transactions:[{id:'t1', title:'公牛转换器', paid_cents:null, original_paid_cents:5284, invoice_cents:5254} as Transaction],
      attachments:[{sha256:paySha, transaction_id:'t1'}, {sha256:invSha, transaction_id:null}]} as unknown as Expense}
    files={[payFile, invFile]} saved={refresh} close={() => {}} />)
  assert.match(editableReview, /aria-label="第1笔凭证实付（元）"[^>]*value="52\.84"/)
  assert.match(editableReview, /aria-label="发票1票面金额（元）"[^>]*value="52\.54"/)
  assert.match(editableReview, /实付合计高于发票票面合计，请核对实付或票面金额/)
})

test('folder drops drain successive reader batches and respect the depth boundary', async () => {
  const {droppedFiles, folderFiles} = await import('../src/materialFiles')
  const file = (name: string) => ({name, isFile: true, isDirectory: false,
    file: (resolve: (value: File) => void) => resolve(new File(['fixture'], name))})
  function directory(batches: unknown[][]) {
    return {isFile: false, isDirectory: true, createReader: () => {
      let index = 0
      return {readEntries: (resolve: (value: unknown[]) => void) => resolve(batches[index++] ?? [])}
    }}
  }
  let nested = directory([[file('too-deep.xml')]])
  for (let depth = 0; depth < 8; depth++) nested = directory([[nested]])
  const root = directory([[file('a.pdf'), file('notes.txt')], [directory([[file('many.zip'), file('original.ofd')]]), nested]])
  const transfer = {items: [{kind: 'file', webkitGetAsEntry: () => root, getAsFile: () => null}], files: []} as unknown as DataTransfer
  const result = await droppedFiles(transfer)
  assert.deepEqual(result.materials.map(f => f.name), ['a.pdf', 'many.zip', 'original.ofd'])
  assert.equal(result.limited, true)
  const paths = ['root/a/b/document.xml', 'root/' + 'd/'.repeat(9) + 'deep.pdf', 'root/ignored.txt']
  const picked = paths.map(path => Object.defineProperty(new File([], path.split('/').pop()!), 'webkitRelativePath', {value: path}))
  assert.deepEqual(folderFiles(picked), {materials: [picked[0]], limited: true})
})

test('archive uploads preserve member receipts and RAR returns guidance before upload', async () => {
  const {uploadMaterial, archiveSummary} = await import('../src/materialFiles')
  const zip = new File(['synthetic'], 'materials.ZIP')
  const report = {receipts: [{name: 'original.ofd', reused: true, receipt: {sha256: 'digest'}}],
    imported: 0, reused: 1, skipped: 1, failed: 0, reasons: {'已跳过内嵌 ZIP': 1}, stopped: ''}
  for (const auto of [false, true]) {
    const result = await uploadMaterial(zip, auto, async (path, init) => {
      assert.equal(path, '/files/import-archive' + (auto ? '?group_mode=auto' : ''))
      assert.equal((init?.body as FormData).get('file'), zip)
      return Response.json(report)
    })
    assert.deepEqual(result, report)
    assert.match(archiveSummary(result), /复用 1 份，跳过 1 份，失败 0 份.*内嵌 ZIP/)
  }
  await assert.rejects(uploadMaterial(new File([], 'sample.RAR'), false, () => assert.fail('unexpected upload')), /先解压 RAR/)
})

test('identical model diagnostics appear once in the import receipt and library', () => {
  const reason = '大模型端点解析到非公网地址'
  const file = {sha256: 'demo', original_name: 'original.png', role: 'detail', format: 'png', status: 'parsed',
    llm_error: reason, text_llm_notice: reason} as SourceFile
  const batch = {batchId: 1, progress: '', receipts: [{rowId: 1, name: file.original_name, record: file}]} as ReturnType<typeof useImport>
  for (const component of [
    <Library titleJobs={idleTitles} files={[file]} items={[]} refresh={async () => {}} onDeleted={() => {}}/>,
    <ImportPanel batch={batch} files={[file]} refresh={async () => {}}/>,
  ]) {
    const html = renderToStaticMarkup(component)
    assert.equal(html.split(reason).length, 2)
    assert.match(html, /已保留本地结果/)
  }
})

test('preview revalidation detaches aborted in-flight entry synchronously and getWithRevision verifies session after json body', async () => {
  const prevFetch = globalThis.fetch
  const prevWindow = (globalThis as Record<string, unknown>).window
  const prevLocation = (globalThis as Record<string, unknown>).location
  const prevStorage = (globalThis as Record<string, unknown>).localStorage
  const store = new Map<string, string>()
  ;(globalThis as Record<string, unknown>).localStorage = {
    getItem: (k: string) => store.get(k) ?? null,
    setItem: (k: string, v: string) => { store.set(k, v) },
    removeItem: (k: string) => { store.delete(k) },
  }
  ;(globalThis as Record<string, unknown>).location = {
    hash: '#capture', search: '', pathname: '/capture', hostname: 'paired.test', href: 'http://paired.test/capture#capture',
  }
  ;(globalThis as Record<string, unknown>).window = {
    isTauri: false,
    setTimeout,
    clearTimeout,
    dispatchEvent: () => true,
  }
  try {
    const { getWithRevision, storeToken } = await import('../src/api')
    const { revalidateOrFetchBlob, clearPreviewCache } = await import('../src/previewCache')
    clearPreviewCache()
    storeToken('token-A')

    // 1. Cancel last subscriber of in-flight preview, then immediately remount in the same tick: must issue 2 fetches!
    let previewFetches = 0
    globalThis.fetch = (async (_url, init) => {
      previewFetches++
      const callNum = previewFetches
      return await new Promise<Response>((resolve, reject) => {
        if (init?.signal?.aborted) {
          reject(new DOMException('Aborted', 'AbortError'))
          return
        }
        init?.signal?.addEventListener('abort', () => reject(new DOMException('Aborted', 'AbortError')), { once: true })
        setTimeout(() => {
          resolve(new Response('png-' + callNum, { status: 200, headers: { 'Content-Type': 'application/pdf', ETag: '"v1"' } }))
        }, 15)
      })
    }) as typeof fetch

    const c1 = new AbortController()
    const p1 = revalidateOrFetchBlob({ cacheKey: 'k1', urlPath: '/files/a/preview', version: 0, decodeSize: false, signal: c1.signal })
    c1.abort()
    const c2 = new AbortController()
    const p2 = revalidateOrFetchBlob({ cacheKey: 'k1', urlPath: '/files/a/preview', version: 0, decodeSize: false, signal: c2.signal })
    await assert.rejects(p1, (e: unknown) => e instanceof DOMException && e.name === 'AbortError')
    const res2 = await p2
    assert.equal(previewFetches, 2)
    assert.equal(await res2.blob.text(), 'png-2')

    // 2. Credential switch AFTER response headers arrive but BEFORE json() resolves must reject stale response!
    let releaseJson!: () => void
    const jsonGate = new Promise<void>(r => { releaseJson = r })
    globalThis.fetch = (async () => ({
      ok: true,
      status: 200,
      headers: new Headers({ 'X-Workspace-Revision': '7' }),
      json: async () => {
        await jsonGate
        return [{ id: 'stale-row' }]
      },
    } as unknown as Response)) as typeof fetch

    const readPromise = getWithRevision('/expenses')
    await new Promise(r => setTimeout(r, 5))
    storeToken('token-B')
    releaseJson()
    await assert.rejects(readPromise, (e: unknown) => e instanceof DOMException && e.name === 'AbortError')

    // 3. Direct (await mutate(...)).json() and (await request(...)).blob() also enforce post-body session verification!
    const { mutate, request } = await import('../src/api')
    let releaseMutateJson!: () => void
    const mutateGate = new Promise<void>(r => { releaseMutateJson = r })
    globalThis.fetch = (async () => ({
      ok: true,
      status: 200,
      headers: new Headers(),
      json: async () => { await mutateGate; return { saved: true } },
      blob: async () => { await mutateGate; return new Blob(['secret']) },
      text: async () => '',
    } as unknown as Response)) as typeof fetch
    const directMutate = (async () => (await mutate('/settings', 'PATCH', { a: 1 })).json())()
    await new Promise(r => setTimeout(r, 5))
    storeToken('token-C')
    releaseMutateJson()
    await assert.rejects(directMutate, (e: unknown) => e instanceof DOMException && e.name === 'AbortError')

    // 4. Device management pairing-code endpoint AND desktop backup arrayBuffer()/downloadZip() reject on session invalidation!
    const { invalidateWorkspaceSession, downloadZip, currentSessionGuard } = await import('../src/api')
    let releasePairJson!: () => void
    const pairGate = new Promise<void>(r => { releasePairJson = r })
    globalThis.fetch = (async () => ({
      ok: true,
      status: 200,
      headers: new Headers(),
      json: async () => { await pairGate; return { code: '123456', expires_at: 9999999999 } },
      arrayBuffer: async () => { await pairGate; return new TextEncoder().encode('zip-bytes').buffer },
    } as unknown as Response)) as typeof fetch
    const pairCall = (async () => (await mutate('/devices/dev-1/pairing-code', 'POST')).json())()
    await new Promise(r => setTimeout(r, 5))
    invalidateWorkspaceSession()
    releasePairJson()
    await assert.rejects(pairCall, (e: unknown) => e instanceof DOMException && e.name === 'AbortError')

    let nativeSaves = 0
    let discardedTickets: string[] = []
    let releasePickDialog!: () => void
    const pickDialogGate = new Promise<void>(r => { releasePickDialog = r })
    let mode: 'buf' | 'dialog' = 'buf'
    const mockTauri = {
      invoke: async (cmd: string, _args?: unknown, options?: { headers?: Record<string, string> }) => {
        if (cmd === 'get_desktop_runtime_info') {
          return { backend_url: 'http://127.0.0.1:8000', app_version: '1.0.0', data_dir: null, is_portable: true, is_tauri: true, workspace_id: 'ws-1', instance_token: 'inst-1' }
        }
        const phase = options?.headers?.['X-Export-Phase']
        if (phase === 'pick') {
          if (mode === 'dialog') await pickDialogGate
          return '__reimburse_export_ticket__:tok-mid-dialog'
        }
        if (phase === 'discard') {
          discardedTickets.push(String(options?.headers?.['X-Export-Ticket'] ?? ''))
          return null
        }
        nativeSaves++
        return 'D:/backup.zip'
      },
    }
    const winObj = (globalThis as unknown as { window: Record<string, unknown> }).window
    ;(globalThis as Record<string, unknown>).isTauri = true
    ;(globalThis as Record<string, unknown>).__TAURI_INTERNALS__ = mockTauri
    winObj.isTauri = true
    winObj.__TAURI_INTERNALS__ = mockTauri
    let releaseBuf!: () => void
    const bufGate = new Promise<void>(r => { releaseBuf = r })
    globalThis.fetch = (async () => ({
      ok: true,
      status: 200,
      headers: new Headers({ 'Content-Disposition': 'attachment; filename="backup-20261205-210000.zip"' }),
      arrayBuffer: async () => {
        if (mode === 'buf') await bufGate
        return new TextEncoder().encode('zip-bytes').buffer
      },
    } as unknown as Response)) as typeof fetch
    const guard = currentSessionGuard()
    const backupRes = await mutate('/backup/export', 'POST')
    const zipPromise = downloadZip(backupRes, 'backup-20261205-210000.zip', guard)
    await new Promise(r => setTimeout(r, 5))
    invalidateWorkspaceSession()
    releaseBuf()
    await assert.rejects(zipPromise, (e: unknown) => e instanceof DOMException && e.name === 'AbortError')
    assert.equal(nativeSaves, 0)

    // 5. Session invalidation WHILE native Win32 Save As dialog is open discards ticket and writes 0 bytes!
    mode = 'dialog'
    const guard2 = currentSessionGuard()
    const backupRes2 = await mutate('/backup/export', 'POST')
    const zipPromise2 = downloadZip(backupRes2, 'backup-20261205-210000.zip', guard2)
    await new Promise(r => setTimeout(r, 5))
    invalidateWorkspaceSession()
    releasePickDialog()
    assert.equal(await zipPromise2, false)
    await new Promise(r => setTimeout(r, 5))
    assert.equal(nativeSaves, 0)
    assert.deepEqual(discardedTickets, ['tok-mid-dialog'])
    delete (globalThis as Record<string, unknown>).isTauri
    delete (globalThis as Record<string, unknown>).__TAURI_INTERNALS__
    winObj.isTauri = false

    // 6. Batch delete stops immediately on mid-batch credential change without sending 2nd DELETE under new token!
    const { executeBatchDelete } = await import('../src/materials')
    const { deleteFile } = await import('../src/api')
    storeToken('batch-tok-1')
    const deleteCalls: Array<{ url: string; token: string | null }> = []
    let releaseFirstDel!: () => void
    const firstDelGate = new Promise<void>(r => { releaseFirstDel = r })
    globalThis.fetch = (async (input: RequestInfo | URL, init?: RequestInit) => {
      deleteCalls.push({ url: String(input), token: new Headers(init?.headers).get('X-Device-Token') })
      await firstDelGate
      return new Response(null, { status: 204 })
    }) as typeof fetch
    const batchGuard = currentSessionGuard()
    const batchPromise = executeBatchDelete({
      pending: [
        { sha256: 'a'.repeat(64), original_name: '1.png', import_epoch: 1 } as SourceFile,
        { sha256: 'b'.repeat(64), original_name: '2.png', import_epoch: 2 } as SourceFile,
      ],
      alive: batchGuard,
      deleteOps: new Map(),
      runDelete: deleteFile,
    })
    await new Promise(r => setTimeout(r, 5))
    storeToken('batch-tok-2')
    releaseFirstDel()
    assert.equal(await batchPromise, null)
    assert.equal(deleteCalls.length, 1)
    assert.equal(deleteCalls[0].token, 'batch-tok-1')

    // 7. Desktop Tauri batch delete unmounting during getDesktopRuntimeInfo() microtask sends 0 DELETE fetches!
    const { saveExportFile } = await import('../src/desktop/bridge')
    const repickCalls: Array<{ phase?: string; forceDialog?: string; ticket?: string }> = []
    const tauriDesktop = {
      invoke: async (cmd: string, _args?: unknown, options?: { headers?: Record<string, string> }) => {
        if (cmd === 'get_desktop_runtime_info') {
          return { backend_url: 'http://127.0.0.1:8000', app_version: '1.0.0', data_dir: null, is_portable: true, is_tauri: true, workspace_id: 'ws-1', instance_token: 'inst-1' }
        }
        const h = options?.headers ?? {}
        repickCalls.push({ phase: h['X-Export-Phase'], forceDialog: h['X-Export-Force-Dialog'], ticket: h['X-Export-Ticket'] })
        if (h['X-Export-Phase'] === 'pick' && h['X-Export-Force-Dialog'] !== '1') {
          return '__reimburse_export_ticket__:tok-autodir'
        }
        if (h['X-Export-Phase'] === 'commit' && h['X-Export-Ticket'] === 'tok-autodir') {
          return '__reimburse_export_repick__'
        }
        if (h['X-Export-Phase'] === 'pick' && h['X-Export-Force-Dialog'] === '1') {
          return '__reimburse_export_ticket__:tok-dialog-fallback'
        }
        if (h['X-Export-Phase'] === 'commit' && h['X-Export-Ticket'] === 'tok-dialog-fallback') {
          return 'D:/fallback-chosen.zip'
        }
        return null
      },
    }
    ;(globalThis as Record<string, unknown>).isTauri = true
    ;(globalThis as Record<string, unknown>).__TAURI_INTERNALS__ = tauriDesktop
    winObj.isTauri = true
    winObj.__TAURI_INTERNALS__ = tauriDesktop
    // Pre-warm desktopRuntimePromise, then verify synchronous unmount + AbortController stops fetch!
    globalThis.fetch = (async () => new Response(JSON.stringify({ ok: true }), { status: 200 })) as typeof fetch
    await mutate('/health-warmup', 'POST').catch(() => {})
    let mountedFlag = true
    const unmountCtrl = new AbortController()
    const desktopDeleteFetches: Array<{ method?: string; mounted: boolean }> = []
    globalThis.fetch = (async (_input: RequestInfo | URL, init?: RequestInit) => {
      desktopDeleteFetches.push({ method: init?.method, mounted: mountedFlag })
      return new Response(null, { status: 204 })
    }) as typeof fetch
    const dGuard = currentSessionGuard()
    const dPromise = executeBatchDelete({
      pending: [{ sha256: 'c'.repeat(64), original_name: '3.png', import_epoch: 1 } as SourceFile],
      alive: () => mountedFlag && !unmountCtrl.signal.aborted && dGuard(),
      signal: unmountCtrl.signal,
      deleteOps: new Map(),
      runDelete: deleteFile,
    })
    mountedFlag = false
    unmountCtrl.abort()
    assert.equal(await dPromise, null)
    assert.deepEqual(desktopDeleteFetches, [])

    // 8. AutoDir commit failure falls back to Save As dialog (X-Export-Force-Dialog: 1) under session guard!
    const fakeZipResp = {
      arrayBuffer: async () => new TextEncoder().encode('zip-payload').buffer,
    } as unknown as Response
    const savedFallback = await saveExportFile(fakeZipResp, '报销材料.zip', currentSessionGuard())
    assert.deepEqual(savedFallback, { path: 'D:/fallback-chosen.zip' })
    assert.deepEqual(repickCalls, [
      { phase: 'pick', forceDialog: undefined, ticket: undefined },
      { phase: 'commit', forceDialog: undefined, ticket: 'tok-autodir' },
      { phase: 'pick', forceDialog: '1', ticket: undefined },
      { phase: 'commit', forceDialog: undefined, ticket: 'tok-dialog-fallback' },
    ])
    delete (globalThis as Record<string, unknown>).isTauri
    delete (globalThis as Record<string, unknown>).__TAURI_INTERNALS__
    winObj.isTauri = false
  } finally {
    globalThis.fetch = prevFetch
    if (prevWindow === undefined) delete (globalThis as Record<string, unknown>).window
    else (globalThis as Record<string, unknown>).window = prevWindow
    if (prevLocation === undefined) delete (globalThis as Record<string, unknown>).location
    else (globalThis as Record<string, unknown>).location = prevLocation
    if (prevStorage === undefined) delete (globalThis as Record<string, unknown>).localStorage
    else (globalThis as Record<string, unknown>).localStorage = prevStorage
  }
})
