"""Serve synthetic UI audit records and the production build on an ephemeral loopback port."""
import io
import json
import time
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import urlsplit

from pypdf import PdfWriter
from pypdf.generic import DecodedStreamObject, DictionaryObject, NameObject

root = Path(__file__).resolve().parents[3]
dist = root / 'frontend' / 'dist'
date = '2026-12-02'
long_name = '差旅费用核对归档用原件_' + '20261202-' * 4 + '电子行程明细.pdf'
long_title = '客户现场技术交流往返交通费（含研发中心至会议场地两段行程）'

def file(i, title, role, name, **extra):
    return dict(dict(sha256=f'{i:064x}', original_name=name, format='pdf', role=role,
                     merchant='示例出行服务', item_title=title, order_no=None, paid_amount_cents=6800,
                     amount_cents=6800, list_amount_cents=None, discount_amount_cents=None,
                     manually_verified=False, role_review_required=False, role_source=None, ocr_error=None,
                     status='parsed', event_date=date, invoice=None), **extra)

files = [
    file(1, '市内网约车支付记录', 'payment', '合成支付回单.pdf'),
    file(2, '商务快车行程（研发中心至会议场地）', 'itinerary', long_name),
    file(3, '项目资料装订（深绿色封面…', 'detail', '合成采购订单.pdf', role_review_required=True, role_source='filename'),
    file(4, '会议场地往返交通电子发票', 'invoice', '合成电子发票.pdf', invoice=dict(invoice_no='0'*20, amount_cents=6800, issue_date=date)),
]
def tx(i, role, sources):
    return dict(id=f'tx-{i}', expense_id='trip', source_hashes=[files[n]['sha256'] for n in sources],
                title=files[sources[0]]['item_title'], merchant='示例出行服务', date=date, roles=[role],
                paid_cents=6800 if role=='payment' else None, original_paid_cents=6800 if role=='payment' else None,
                invoice_cents=6800 if role=='invoice' else None)

transactions = [tx(1, 'itinerary', [1]), tx(2, 'payment', [0])]
def expense(i, title, ready):
    return dict(id=i, title=title, reason='拜访客户', category='transport', claim_amount_cents=6800, expense_date=date,
                sealed=False, title_locked=True, category_locked=False, reason_locked=True, amount_locked=True,
                amount_source='payment', confirmed_amount_cents=6800, manual_amount_cents=None, auto_created=False,
                payment_state='confirmed', payment_warning='', transactions=transactions if i=='trip' else [],
                status=dict(materials_complete=ready, payment_confirmed=True, light='green' if ready else 'red',
                            missing=[] if ready else ['invoice'], conflicts=[]),
                attachments=[dict(expense_id=i, sha256=f['sha256'], allocation_cents=None, derived=None) for f in files[:2]] if i=='trip' else [])
items = [expense('supplies', '项目会议资料装订', True), expense('trip', long_title, False)]
invoice_tx = tx(3,'invoice',[3])
suggestions = [dict(id=str(i), kind='bind', left=invoice_tx, right=transactions[i],
                    left_transactions=[invoice_tx], right_transactions=[transactions[i]]) for i in range(2)]
vision = dict(enabled=True, base_url='https://example.invalid/v1', model='示例识别模型', timeout_seconds=30,
              has_api_key=True, api_key_mask='••••', send_payment_images=False, send_detail_images=False, send_invoice_images=False)
settings = dict(desktop=dict(listen_lan=True, port=8000), autostart=False, llm=vision,
                text_llm=dict(enabled=True, base_url='https://example.invalid/v1', model='示例文本模型',
                              timeout_seconds=20, max_input_chars=4000, monthly_max_calls=100, has_api_key=True,
                              usage=dict(month='2026-12', calls=3, cache_hits=1, successes=3, failures=0, estimated_tokens=100)),
                storage=dict(original_count=len(files), expense_count=len(items), total_bytes=2930000,
                             font=dict(compliant=True, detail='示例字体已就绪')))
captures = [dict(capture_id='audit-sample', sha256=files[1]['sha256'], size_bytes=1000, original_name=long_name, format='pdf',
                 received_at=date+'T09:30:00Z', group_mode='expense', expense_id='trip', job_status='failed',
                 job_error='Failed to parse stream', deduplicated=False, file_reused=False)]
devices = dict(devices=[dict(device_id='demo', name='差旅采集手机', created_at=date+'T09:00:00Z', last_seen_at=None,
                             revoked_at=None)], lan_ips=['192.0.2.10'])

pdf = PdfWriter()
page = pdf.add_blank_page(width=340, height=410)
font = DictionaryObject({NameObject('/Type'):NameObject('/Font'), NameObject('/Subtype'):NameObject('/Type1'), NameObject('/BaseFont'):NameObject('/Helvetica')})
page[NameObject('/Resources')] = DictionaryObject({NameObject('/Font'):DictionaryObject({NameObject('/F1'):font})})
stream = DecodedStreamObject()
stream.set_data(b'0.09 0.36 0.29 rg 22 351 296 35 re f BT /F1 14 Tf 1 1 1 rg 36 364 Td (Sample itinerary) Tj ET BT 0.14 0.22 0.19 rg /F1 12 Tf 36 319 Td (2026-12-02    |    CNY 68.00) Tj 0 -35 Td (R&D Centre  -  Meeting Hall) Tj ET')
page[NameObject('/Contents')] = pdf._add_object(stream)
buffer = io.BytesIO()
pdf.write(buffer)

class Handler(SimpleHTTPRequestHandler):
    def __init__(self,*args,**kwargs):
        super().__init__(*args,directory=str(dist),**kwargs)
    def log_message(self,*args):
        pass
    def reply(self, value, status=200, mime='application/json'):
        body = value if isinstance(value, bytes) else json.dumps(value,ensure_ascii=False).encode()
        self.send_response(status)
        self.send_header('Content-Type',mime)
        self.send_header('Content-Length',str(len(body)))
        self.send_header('Cache-Control','no-store')
        self.end_headers()
        self.wfile.write(body)
    def do_GET(self):
        path=urlsplit(self.path).path
        values={'/api/expenses':items, '/api/files':files, '/api/bundle/suggestions':suggestions,
                '/api/expenses/trip/candidates':[files[3]], '/api/settings':settings,
                '/api/devices':devices, '/api/captures':captures}
        if path == '/api/expenses' and 'audit_wait=1' in self.headers.get('Cookie',''):
            time.sleep(0.6)
        if 'audit_unpaired=1' in self.headers.get('Cookie','') and path.startswith('/api/'):
            self.reply({'detail':'设备需要配对'},401)
        elif path in values:
            self.reply(values[path])
        elif path.endswith('/preview'):
            self.reply(buffer.getvalue(), mime='application/pdf')
        elif path.startswith('/api/'):
            self.reply({'detail':'未找到示例记录'},404)
        else:
            super().do_GET()
    def do_DELETE(self):
        # Busy-state check: keep the dialog open, then report a recoverable conflict.
        time.sleep(0.8)
        self.reply({'detail':'记录已变更，请刷新后重新核对'},409)
    def do_POST(self):
        path=urlsplit(self.path).path
        self.rfile.read(int(self.headers.get('Content-Length','0')))
        if path=='/end-audit':
            self.reply({})
            self.server.shutdown()
        elif path=='/api/capture':
            self.reply({'detail':'示例事项已不存在，请核对材料归属'},404)
        elif path=='/api/backup/verify':
            self.reply(dict(ok=True,counts=dict(originals=4,derived=1,ocr_staging=0)))
        elif path.endswith('/pairing-code'):
            self.reply(dict(code='268419', expires_at=int(time.time())+600))
        elif path.endswith('/reprocess'):
            if 'title_only=true' in self.path:
                files[2]['item_title']='项目资料装订（深绿色封面）'
            self.reply(dict(job_id=1,job_status='queued'),202)
        elif path.endswith('/itineraries/reason'):
            self.reply({files[1]['sha256']:dict(sha256='1'*64,mode='overlay')})
        elif path.endswith('/reason'):
            self.reply(dict(sha256='1'*64,mode='overlay'))
        else:
            self.reply({},404)

server=ThreadingHTTPServer(('127.0.0.1',0),Handler)
print(f'http://127.0.0.1:{server.server_port}',flush=True)
server.serve_forever()
