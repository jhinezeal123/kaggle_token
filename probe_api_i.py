"""probe_api_i.py — dò bề mặt /api/i/ (web cookie) cho các thao tác cancel/push/quota/list.

AN TOÀN: chỉ gửi body KHÔNG HỢP LỆ ({} hoặc id=0 / slug không tồn tại) để endpoint fail
validation trước khi có side-effect. Không bao giờ gửi body hợp lệ cho SaveKernel/CancelKernelSession.

Output: logs/probe_api_i_report.json + bảng in ra màn hình.
Cách dùng: python probe_api_i.py [account_key]
"""
import sys, json, os, urllib.request, urllib.error, urllib.parse
sys.stdout.reconfigure(encoding='utf-8', errors='replace')
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import web_session

BASE = os.path.dirname(os.path.abspath(__file__))
ACCOUNT = sys.argv[1] if len(sys.argv) > 1 else 'sample-account.txt'
reg = web_session.load_registry().get('accounts', {}).get(ACCOUNT, {})
cookie_file = os.path.join(BASE, reg.get('cookie_file') or 'profiles/sample-account/web-session.json')

jar = web_session.cookie_jar(cookie_file)
opener = urllib.request.build_opener(urllib.request.HTTPCookieProcessor(jar))
xsrf = next((c.value for c in jar if c.name == 'XSRF-TOKEN' and c.value), None)
if not xsrf:
    xsrf = next((c.value for c in jar if c.name == 'CSRF-TOKEN' and c.value), None)
headers = {'User-Agent': 'Mozilla/5.0'}
if xsrf:
    headers['X-XSRF-TOKEN'] = urllib.parse.unquote(xsrf)

# (method, body, ghi chú) — body CHỦ Ý không hợp lệ
PROBES = [
    ('kernels.KernelsService/CancelKernelSession', {'kernelSessionId': 0}, 'cancel interactive/non-interactive'),
    ('kernels.KernelsService/CancelKernelSession', {'kernel_session_id': 0}, 'field-name variant snake'),
    ('kernels.KernelsService/SaveKernel', {'slug': 'nonexistent/xyz'}, 'push+run non-interactive (legacy method)'),
    ('kernels.KernelsService/CommitAndRun', {}, 'web save+run (needs scriptId)'),
    ('kernels.KernelsService/CreateKernelWithSettings', {}, 'tạo kernel mới (web)'),
    ('kernels.KernelsService/UpdateKernelDraft', {}, 'update draft (web)'),
    ('kernels.KernelsService/GetAcceleratorQuotaStatistics', {}, 'quota qua cookie'),
    ('kernels.KernelsService/ListKernels', {}, 'list kernels qua cookie'),
    ('kernels.KernelsService/GetKernelSessionLog', {'kernelId': 0}, 'logs theo kernelId'),
    ('kernels.KernelsService/GetKernelSessionLog', {'kernelSessionId': 0}, 'logs theo sessionId'),
    ('kernels.KernelsService/GetKernel', {'kernelId': 0}, 'kernel info theo id'),
]


def post_i(method, body):
    req = urllib.request.Request('https://www.kaggle.com/api/i/' + method,
        data=json.dumps(body).encode(), method='POST',
        headers=dict(headers, **{'Content-Type': 'application/json'}))
    try:
        with opener.open(req, timeout=30) as r:
            raw = r.read().decode('utf-8', 'ignore')
            try:
                return r.status, json.loads(raw)
            except Exception:
                return r.status, raw[:200]
    except urllib.error.HTTPError as e:
        raw = e.read(300).decode('utf-8', 'ignore')
        try:
            return e.code, json.loads(raw)
        except Exception:
            return e.code, raw[:200]
    except Exception as e:
        return 'ERR', str(e)[:120]


report = {'account': ACCOUNT, 'cookie_file': cookie_file, 'results': []}
print('%-58s %-6s %s' % ('method', 'code', 'kết luận / chi tiết'))
for method, body, note in PROBES:
    s, d = post_i(method, body)
    if isinstance(d, dict):
        err = (d.get('error') or {})
        msg = err.get('message') if isinstance(err, dict) else str(d)[:120]
    else:
        msg = str(d)[:120]
    msg = (msg or '')
    if s == 404:
        verdict = 'KHÔNG CÓ (404)'
    elif s == 400:
        verdict = 'CÓ (400 invalid-arg)'
    elif s == 403:
        verdict = 'CÓ (403 permission)'
    elif s == 200:
        verdict = 'CÓ (200 — coi chừng side-effect!)'
    else:
        verdict = '?'
    print('%-58s %-6s %s | %s | %s' % (method, s, verdict, note, msg[:110]))
    report['results'].append({'method': method, 'status': s, 'verdict': verdict,
                              'note': note, 'detail': msg[:300]})

os.makedirs(os.path.join(BASE, 'logs'), exist_ok=True)
with open(os.path.join(BASE, 'logs', 'probe_api_i_report.json'), 'w', encoding='utf-8') as f:
    json.dump(report, f, indent=1, ensure_ascii=False)
print('\nReport saved: logs/probe_api_i_report.json')
