import assert from 'node:assert/strict'
import test from 'node:test'
import { renderToStaticMarkup } from 'react-dom/server'
import { ImportPanel, InvoiceReview, Library, ProductNameAction, uploadClipboardFiles, type useImport } from '../src/materials'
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
  const options = ['detail','detail','other','detail'].map((role,i) => ({
    file:{role, original_name:'样本' + i, role_review_required:i === 3} as SourceFile,
    draft_title:i === 1 ? '合成草稿' : null,
  }))
  assert.deepEqual(pickerRows(options, 'detail', false, ''), options.slice(0,2))
  assert.deepEqual(pickerRows(options, 'detail', false, '草稿'), [options[1]])
  assert.deepEqual(pickerRows(options, 'detail', true, ''), options.slice(2))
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
