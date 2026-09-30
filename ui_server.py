# ui_server.py — web UI quản lý account Kaggle (localhost only).
# Cách dùng: python ui_server.py [port]   (mặc định 8765)
# Trang: http://127.0.0.1:8765/
#
# Chỉ bind 127.0.0.1. KHÔNG bao giờ trả token / cookie value trong response.
# Mọi logic nghiệp vụ qua kaggle_pool (dùng chung với MCP server).
import json
import os
import sys
import time
import urllib.parse
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import kaggle_pool as pool

BASE = os.path.dirname(os.path.abspath(__file__))
PORT = int(sys.argv[1]) if len(sys.argv) > 1 else int(os.environ.get('KAGGLE_UI_PORT', '8765'))
QUOTA_TTL = 60  # giây

_quota_cache = {'at': 0.0, 'data': None}
_quota_lock = threading.Lock()
_sessions_cache = {}  # account -> (at, data)
_sessions_lock = threading.Lock()
SESSIONS_TTL = 30


def _proxy_status():
    """Health proxy: ping tới proxy local (port 80). Proxy PHẢN HỒI (dù HTTP lỗi 4xx/5xx,
    vd 400 cho body {} của introspect) vẫn là đang chạy — chỉ lỗi kết nối mới là DOWN."""
    try:
        req = urllib.request.Request('http://127.0.0.1:80/api/v1/oauth2/introspect',
                                     data=b'{}', method='POST')
        try:
            urllib.request.urlopen(req, timeout=3)
        except urllib.error.HTTPError:
            pass  # proxy có phản hồi HTTP => đang chạy
        return True
    except Exception:
        return False


def _quota(refresh=False):
    now = time.time()
    with _quota_lock:
        if refresh or not _quota_cache['data'] or (now - _quota_cache['at']) > QUOTA_TTL:
            data = pool.quota_all()
            _quota_cache['at'] = now
            _quota_cache['data'] = data
        else:
            data = _quota_cache['data']
        return {'cached_at': _quota_cache['at'], 'ttl_seconds': QUOTA_TTL, 'accounts': data}


def _shutdown_server():
    """Dừng chính process UI server (sau khi đã gửi response)."""
    time.sleep(0.5)
    os._exit(0)


class UI(BaseHTTPRequestHandler):
    def _send(self, code, body_bytes, ctype='application/json; charset=utf-8'):
        self.send_response(code)
        self.send_header('Content-Type', ctype)
        self.send_header('Content-Length', str(len(body_bytes)))
        self.send_header('Cache-Control', 'no-store')
        self.end_headers()
        self.wfile.write(body_bytes)

    def _json(self, code, obj):
        self._send(code, json.dumps(obj, ensure_ascii=False, indent=1).encode('utf-8'))

    def _err(self, code, msg):
        self._json(code, {'error': str(msg)})

    def _read_body(self):
        ln = int(self.headers.get('Content-Length') or 0)
        return json.loads(self.rfile.read(ln).decode('utf-8')) if ln else {}

    def _serve_static(self):
        path = urllib.parse.urlsplit(self.path).path
        if path == '/':
            path = '/index.html'
        fpath = os.path.realpath(os.path.join(BASE, 'ui', path.lstrip('/')))
        if not fpath.startswith(os.path.realpath(os.path.join(BASE, 'ui'))):
            return self._err(403, 'forbidden')
        if not os.path.isfile(fpath):
            return self._err(404, 'not found')
        ctype = 'text/html; charset=utf-8' if fpath.endswith('.html') else \
                ('text/css; charset=utf-8' if fpath.endswith('.css') else
                 'application/javascript; charset=utf-8')
        with open(fpath, 'rb') as f:
            self._send(200, f.read(), ctype)

    def do_GET(self):
        path = urllib.parse.urlsplit(self.path).path
        qs = urllib.parse.parse_qs(urllib.parse.urlsplit(self.path).query)
        if path in ('/', '/index.html'):
            return self._serve_static()
        if path == '/api/accounts':
            accs = pool.list_accounts_public()
            for a in accs:
                if 'account' in a:
                    h = pool.cookie_health(a['account'])
                    a['cookie_revoked'] = h.get('revoked')
                    a['cookie_health_at'] = h.get('at')
            return self._json(200, {'accounts': accs,
                                    'proxy_up': _proxy_status()})
        if path == '/api/quota':
            refresh = qs.get('refresh', ['0'])[0] in ('1', 'true')
            return self._json(200, _quota(refresh=refresh))
        if path == '/api/sessions':
            acct = qs.get('account', [''])[0]
            if not acct:
                return self._err(400, 'cần ?account=')
            refresh = qs.get('refresh', ['0'])[0] in ('1', 'true')
            now = time.time()
            with _sessions_lock:
                hit = _sessions_cache.get(acct)
                if refresh or not hit or (now - hit[0]) > SESSIONS_TTL:
                    try:
                        data = pool.running_sessions(acct)
                    except Exception as e:
                        return self._err(400, str(e))
                    _sessions_cache[acct] = (now, data)
                else:
                    data = hit[1]
            return self._json(200, {'account': acct,
                                    'sessions': data.get('sessions', []) if isinstance(data, dict) else data,
                                    'quota_limits': data.get('quota_limits', {}) if isinstance(data, dict) else {},
                                    'cached_at': _sessions_cache[acct][0]})
        if path.startswith('/api/accounts/'):
            key = urllib.parse.unquote(path[len('/api/accounts/'):])
            if qs.get('check', ['0'])[0] == '1':
                try:
                    return self._json(200, pool._public(pool._account(key)))
                except Exception as e:
                    return self._err(404, str(e))
        return self._err(404, 'not found')

    def do_POST(self):
        path = urllib.parse.urlsplit(self.path).path
        if path == '/api/accounts':
            b = self._read_body()
            token = (b.get('token') or '').strip()
            alias = (b.get('alias') or '').strip()
            browser = b.get('browser') or 'coccoc'
            open_login = bool(b.get('open_login', True))
            # Credential auto-login (tùy chọn)
            ku = (b.get('kaggle_username') or '').strip() or None
            kp = b.get('kaggle_password') or None
            try:
                res = pool.add_account_core(token, alias, browser,
                                            int(b.get('timeout_minutes', 15)),
                                            open_login=open_login)
                if ku and kp:
                    pool.store_credentials_core(alias + '.txt', ku, kp)
                    res['credentials_stored'] = True
                return self._json(200, res)
            except Exception as e:
                return self._err(400, str(e))
        if path == '/api/sessions/cancel':
            b = self._read_body()
            acct = (b.get('account') or '').strip()
            ref = b.get('kernel_ref')
            sid = b.get('kernel_session_id')
            if not acct:
                return self._err(400, 'cần account')
            try:
                return self._json(200, pool.cancel_core(acct, sid, ref))
            except Exception as e:
                return self._err(400, str(e))
        if path == '/api/shutdown':
            # Trả response rồi tự kill process của chính server (0.5s sau).
            threading.Thread(target=_shutdown_server, daemon=True).start()
            return self._json(200, {'shutting_down': True})
        if path.startswith('/api/accounts/'):
            rest = path[len('/api/accounts/'):]
            action = None
            for suf in ('/login', '/refresh-cookie', '/recover', '/credentials'):
                if rest.endswith(suf):
                    action = suf
                    rest = rest[:-len(suf)]
                    break
            key = urllib.parse.unquote(rest)
            if action == '/login':
                try:
                    return self._json(200, pool.login_account_core(key))
                except Exception as e:
                    return self._err(400, str(e))
            if action == '/refresh-cookie':
                try:
                    return self._json(200, pool.get_web_session_core(key, headless=True))
                except Exception as e:
                    return self._err(400, str(e))
            if action == '/recover':
                # Recovery 1 click: headless refresh -> nếu vẫn chưa được thì mở headed login.
                try:
                    return self._json(200, pool.recover_cookie_core(key))
                except Exception as e:
                    return self._err(400, str(e))
            if action == '/credentials':
                # Lưu/sửa username/password Kaggle dùng cho auto-login.
                b = self._read_body()
                try:
                    res = pool.store_credentials_core(
                        key,
                        kaggle_username=(b.get('kaggle_username') or '').strip() or None,
                        kaggle_password=b.get('kaggle_password') or None)
                    return self._json(200, res)
                except Exception as e:
                    return self._err(400, str(e))
        return self._err(404, 'not found')

    def do_DELETE(self):
        path = urllib.parse.urlsplit(self.path).path
        qs = urllib.parse.parse_qs(urllib.parse.urlsplit(self.path).query)
        if path.startswith('/api/accounts/'):
            key = urllib.parse.unquote(path[len('/api/accounts/'):])
            try:
                return self._json(200, pool.remove_account_core(
                    key,
                    delete_profile=qs.get('delete_profile', ['0'])[0] in ('1', 'true'),
                    delete_token=qs.get('delete_token', ['0'])[0] in ('1', 'true')))
            except Exception as e:
                return self._err(404, str(e))
        return self._err(404, 'not found')

    def log_message(self, *a):
        pass


def main():
    srv = ThreadingHTTPServer(('127.0.0.1', PORT), UI)
    print('kaggle-ui: http://127.0.0.1:%d  (tokens=%d, quota TTL=%ss)' %
          (PORT, len(pool.TOKENS), QUOTA_TTL), flush=True)
    srv.serve_forever()
    return 0


if __name__ == '__main__':
    sys.exit(main())
