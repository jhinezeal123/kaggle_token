"""kaggle_pool.py — core dùng chung cho MCP server và UI server.

Chứa toàn bộ logic "pool account Kaggle" (token scan, registry, username cache,
build/cache KaggleApi, quota, sessions, add/remove account, login/cookie wrapper).
mcp_server.py và ui_server.py đều import từ đây — không duplicate logic.

HIỆU NĂNG:
  - KaggleApi được cache theo account (không đụng os.environ, thread-safe).
  - username được persist vào accounts.json (tránh storm introspect sau restart).
  - quota chạy song song.
"""
import os, json, sys, subprocess, urllib.request, urllib.error, urllib.parse, datetime, re, threading, http.client, time
import web_session

BASE = os.path.dirname(os.path.abspath(__file__))
TOKENS = {}
_TOKEN_ERRORS = {}


def _sync_tokens():
    """Re-read every *.txt token file so tokens rotated on disk (Kaggle
    invalidates old KGAT on "Create New Token") are picked up without a
    process restart. Cheap: a handful of small reads per call."""
    try:
        names = sorted(f for f in os.listdir(BASE) if f.endswith('.txt'))
    except Exception:
        return
    seen = set()
    for f in names:
        if not f.endswith('.txt'):
            continue
        seen.add(f)
        try:
            t = open(os.path.join(BASE, f), encoding='utf-8').read().strip()
        except PermissionError as exc:
            # Do not turn an ACL problem into "account not found".  This is
            # especially important after the workspace is moved between
            # Windows identities (e.g. CodexSandboxUsers -> Offline).
            TOKENS.pop(f, None)
            _TOKEN_ERRORS[f] = 'Permission denied khi đọc token: %s' % f
            continue
        except OSError as exc:
            TOKENS.pop(f, None)
            _TOKEN_ERRORS[f] = 'Không đọc được token %s: %s' % (f, exc)
            continue
        if t.startswith('KGAT_'):
            TOKENS[f] = t
            _TOKEN_ERRORS.pop(f, None)
        else:
            TOKENS.pop(f, None)
            _TOKEN_ERRORS.pop(f, None)

    for f in list(_TOKEN_ERRORS):
        if f not in seen:
            _TOKEN_ERRORS.pop(f, None)


# Load once for backwards-compatible account discovery, but never let one
# unreadable credential file prevent the MCP server from starting.
_sync_tokens()

_username_cache = {}
_api_lock = threading.Lock()
_api_cache = {}


# ---------------------------------------------------------------- identity / api

def _username(key, token=None):
    """username của account (key = tên token file). Đọc registry trước (cache bền vững
    trong accounts.json — tránh storm introspect sau mỗi lần process restart); nếu chưa
    có thì introspect qua proxy 1 lần rồi ghi ngược vào registry."""
    if key in _username_cache:
        return _username_cache[key]
    u = web_session.load_registry().get('accounts', {}).get(key, {}).get('username')
    if u:
        _username_cache[key] = u
        return u
    if token is None:
        _sync_tokens()
        token = TOKENS[key]
    req = urllib.request.Request('http://127.0.0.1:80/api/v1/oauth2/introspect',
        data=json.dumps({'token': token}).encode(), method='POST',
        headers={'Content-Type': 'application/json'})
    try:
        u = json.loads(urllib.request.urlopen(req, timeout=30).read()).get('username')
    except Exception:
        u = None
    _username_cache[key] = u
    if u:
        _set_registry(key, username=u)
    return u


def _api(account):
    """KaggleApi cache theo account. KaggleApi() tự nó KHÔNG authenticate; token được
    set thẳng vào config_values (instance attr) + api.args=['--local'] để route qua proxy
    local (port 80). Cache object VĨNH VIỄN (token tĩnh) — không đụng os.environ, không
    race giữa các thread khi gọi song song."""
    a = _account(account)
    with _api_lock:
        api = _api_cache.get(a['account'])
        if api is not None and api.config_values.get('token') != a['token']:
            # Token rotated on disk -> rebuild the cached client so the new
            # KGAT is used (old token is invalidated by Kaggle at rotation).
            _api_cache.pop(a['account'], None)
            api = _api_cache.get(a['account'])
        if api is None:
            from kaggle.api.kaggle_api_extended import KaggleApi
            api = KaggleApi()
            api.args = ['--local']  # env LOCAL -> http://localhost (proxy port 80)
            api.config_values = {'token': a['token'], 'username': a['username'] or ''}
            _api_cache[a['account']] = api
        return api


def _shape(acc):
    if acc is None:
        return None
    return {'gpu': 'NvidiaTeslaT4', 'tpu': 'TPU_V6E_8', 'cpu': None}.get(acc.lower(), acc)


# ---------------------------------------------------------------- registry / account

def _account(account_or_alias):
    """Resolve account theo key token file -> alias -> stem. Trả dict chi tiết
    (không bao giờ gồm token trong output — token chỉ dùng nội bộ)."""
    _sync_tokens()
    key = None
    if account_or_alias in TOKENS:
        key = account_or_alias
    else:
        entry = web_session.resolve_account(account_or_alias)
        if entry and entry.get('_key') in TOKENS:
            key = entry['_key']
        else:
            stem = os.path.splitext(os.path.basename(str(account_or_alias)))[0]
            for k in TOKENS:
                if os.path.splitext(os.path.basename(k))[0] == stem:
                    key = k
                    break
    if not key:
        requested = str(account_or_alias)
        blocked = next((f for f in _TOKEN_ERRORS
                        if f == requested
                        or os.path.splitext(os.path.basename(f))[0] ==
                           os.path.splitext(os.path.basename(requested))[0]), None)
        if blocked:
            raise RuntimeError('%s. Hãy cấp lại quyền đọc file token cho user chạy MCP.'
                               % _TOKEN_ERRORS[blocked])
        if _TOKEN_ERRORS and not TOKENS:
            details = '; '.join(_TOKEN_ERRORS.values())
            raise RuntimeError('Không đọc được token Kaggle nên MCP chưa thể dùng account: %s. '
                               'Hãy cấp lại quyền đọc file token cho user chạy MCP.' % details)
        raise ValueError('Không tìm thấy account: %s' % account_or_alias)
    token = TOKENS[key]
    reg = web_session.load_registry().get('accounts', {}).get(key, {})
    alias = reg.get('alias') or os.path.splitext(os.path.basename(key))[0]

    def _join(p):
        return os.path.join(web_session.BASE, p) if p else None

    profile_dir = _join(reg.get('profile_dir')) or os.path.join(web_session.PROFILES_DIR, alias)
    cookie_file = _join(reg.get('cookie_file')) or os.path.join(profile_dir, 'web-session.json')
    return {
        'account': key,
        'token': token,
        'username': _username(key),
        'alias': alias,
        'browser': reg.get('browser', 'coccoc'),
        'profile_dir': profile_dir,
        'cookie_file': cookie_file,
        'cookie_expires': reg.get('cookie_expires'),
        'has_profile': os.path.isdir(profile_dir),
    }


def _public(a):
    d = {k: a[k] for k in ('account', 'username', 'alias', 'browser',
                           'profile_dir', 'cookie_file', 'cookie_expires', 'has_profile')}
    st = web_session.cookie_status(a['cookie_file'])
    d['cookie_expired'] = st['expired']
    d['cookie_valid_for_hours'] = st['valid_for_hours']
    reg = _get_registry_entry(a['account'])
    d['has_auto_login'] = bool(reg.get('kaggle_username') and reg.get('kaggle_password'))
    if st.get('server_invalid'):
        d['cookie_status_detail'] = 'REVOKED_BY_SERVER'
        d['invalidation_reason'] = st.get('reason')
    elif st['expired']:
        d['cookie_status_detail'] = 'EXPIRED_LOCAL'
    else:
        d['cookie_status_detail'] = 'VALID'
    return d


def _set_registry(account_key, **fields):
    return web_session.update_registry(account_key, **fields)


# ---------------------------------------------------------------- browser / cookie subprocess

def _web_cli(args, timeout=120, env=None):
    """playwright/headless work chạy trong subprocess riêng (web_session.py standalone):
    Playwright Sync API không chạy được bên trong asyncio loop của MCP server.
    env: dict biến môi trường bổ sung (vd credential auto-login — KHÔNG đưa vào argv)."""
    cmd = [sys.executable, os.path.join(web_session.BASE, 'web_session.py')] + args
    # env=... replaces the whole environment on Windows.  Auto-login used to
    # pass only KG_AUTO_* here, which could leave Playwright/Chromium without
    # PATH/SystemRoot/TEMP and make the browser subprocess fail mysteriously.
    child_env = None
    if env is not None:
        child_env = os.environ.copy()
        child_env.update({str(k): str(v) for k, v in env.items()})
    try:
        res = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout, env=child_env)
    except subprocess.TimeoutExpired as exc:
        raise RuntimeError('web_session.py bị timeout sau %ss (%s). '
                           'Kiểm tra browser/profile lock và kết nối Kaggle.'
                           % (timeout, ' '.join(args))) from exc
    if res.returncode != 0:
        err = (res.stderr or res.stdout or '').strip()
        raise RuntimeError('web_session.py %s thất bại (rc=%s): %s'
                           % (' '.join(args), res.returncode, err[-400:]))
    stdout = res.stdout.strip()
    try:
        return json.loads(stdout)
    except Exception:
        return stdout


def _launch_login_detached(account, timeout_minutes, label=None):
    """Mở cửa sổ headed đăng nhập (subprocess tách rời — không chặn caller).
    label = username thật của account (hiện banner đỏ trên cửa sổ để khỏi nhầm)."""
    if label is None:
        try:
            label = _account(account).get('username')
        except Exception:
            label = os.path.splitext(os.path.basename(account))[0]
    cmd = [sys.executable, os.path.join(web_session.BASE, 'web_session.py'),
           '--login', '--account', account, '--timeout-minutes', str(timeout_minutes)]
    if label:
        cmd += ['--label', str(label)]
    creationflags = getattr(subprocess, 'DETACHED_PROCESS', 0) | getattr(subprocess, 'CREATE_NEW_PROCESS_GROUP', 0)
    subprocess.Popen(cmd, creationflags=creationflags, close_fds=True,
                     stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    return cmd


_COOKIE_LOGIN_MSG = (
    'Cookie của %s đã hết hạn hoặc bị hủy trên server và KHÔNG tự làm mới được. '
    'ĐÃ TỰ ĐỘNG MỞ CỬA SỔ ĐĂNG NHẬP (%s). Vui lòng đăng nhập trong trình duyệt vừa mở rồi chạy lại.\n  %s')


def _ensure_cookie(a, headless=True):
    """Đảm bảo web-session cookie sẵn sàng cho /api/i/ trước khi resolve/cancel.
    Deterministic if-else & Self-Healing:
      (1) cookie còn hạn và hợp lệ server -> dùng ngay;
      (2) hết hạn / server_invalid -> refresh headless (hồi phục im lặng nếu browser còn login);
      (3) vẫn hết hạn & có credential -> thử auto_login bằng username/password;
      (4) không có credential hoặc auto-login thất bại -> tự động MỞ CỬA SỔ HEADED LOGIN cho user."""
    st = web_session.cookie_status(a['cookie_file'])
    if not st['expired']:
        return a
    # (2) Refresh headless (profile còn login)
    try:
        result = _web_cli(['--account', a['account'], '--headless' if headless else '--headed'])
        if isinstance(result, dict) and result.get('expires_iso'):
            _set_registry(a['account'], cookie_expires=result['expires_iso'])
    except Exception:
        pass
    a2 = _account(a['account'])
    if not web_session.cookie_status(a2['cookie_file'])['expired']:
        return a2
    # (3) Vẫn hết hạn -> auto_login bằng credential (nếu account có lưu password)
    reg = _get_registry_entry(a['account'])
    if reg.get('kaggle_username') and reg.get('kaggle_password'):
        try:
            auto = auto_login_core(a['account'])
            if auto.get('status') == 'ok':
                a3 = _account(a['account'])
                if not web_session.cookie_status(a3['cookie_file'])['expired']:
                    return a3
        except Exception:
            pass
    # (4) Vẫn không được (hoặc account không có password) -> mở cửa sổ headed login
    login_account_core(a['account'])
    raise RuntimeError(_COOKIE_LOGIN_MSG % (a['account'], a['account'],
                                            'cookie hết hạn và auto-login không thành công'))


# ---------------------------------------------------------------- account ops

def list_accounts_public():
    out = []
    for name in sorted(TOKENS):
        try:
            out.append(_public(_account(name)))
        except Exception as e:
            out.append({'account': name, 'error': str(e)})
    return out


def add_account_core(token, alias, browser='coccoc', timeout_minutes=15, open_login=True):
    """Thêm account mới: ghi token file, tạo browser profile riêng, (tùy chọn) mở cửa sổ
    headed đăng nhập. Trả dict kết quả, GIỐNG MCP add_account."""
    if not re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9_-]{0,63}', alias):
        raise ValueError('alias chỉ gồm A-Za-z0-9_- và bắt đầu bằng chữ/số')
    if not isinstance(token, str) or not token.startswith('KGAT_'):
        raise ValueError('token phải là KGAT_...')
    if (alias + '.txt') in TOKENS:
        raise ValueError('Đã tồn tại account/alias: %s' % alias)
    existing_aliases = set()
    for k, e in web_session.load_registry().get('accounts', {}).items():
        existing_aliases.add(e.get('alias') or os.path.splitext(os.path.basename(k))[0])
    for k in TOKENS:
        existing_aliases.add(os.path.splitext(os.path.basename(k))[0])
    if alias in existing_aliases:
        raise ValueError('Alias "%s" đã tồn tại (trùng account/tên token có sẵn).' % alias)
    token = token.strip()
    token_file = os.path.join(BASE, alias + '.txt')
    _write_token_file(alias, token)
    TOKENS[alias + '.txt'] = token

    profile_dir = os.path.join(web_session.PROFILES_DIR, alias)
    os.makedirs(profile_dir, exist_ok=True)
    _set_registry(alias + '.txt',
                  alias=alias, browser=browser,
                  profile_dir=os.path.relpath(profile_dir, web_session.BASE).replace('\\', '/'),
                  cookie_file=('profiles/%s/web-session.json' % alias),
                  created_at=datetime.datetime.now().isoformat(timespec='seconds'))
    if open_login:
        _launch_login_detached(alias + '.txt', timeout_minutes)
    return {'account': alias + '.txt', 'status': 'created', 'login_window_opened': bool(open_login),
            'note': 'Đăng nhập Kaggle trong cửa sổ vừa mở, rồi chạy get_web_session để lưu cookie.'}


def _write_token_file(alias, token):
    token_file = os.path.join(BASE, alias + '.txt')
    with open(token_file, 'w', encoding='utf-8') as f:
        f.write(token + '\n')
    web_session.protect_acl(token_file)


def login_account_core(account, timeout_minutes=15):
    a = _account(account)
    os.makedirs(a['profile_dir'], exist_ok=True)
    _launch_login_detached(a['account'], timeout_minutes)
    return {'account': a['account'], 'login_window_opened': True,
            'note': 'Đăng nhập trong cửa sổ vừa mở; sau đó chạy get_web_session để lưu cookie.'}


def get_web_session_core(account, headless=True, timeout=120):
    a = _account(account)
    result = _web_cli(['--account', a['account'], ('--headless' if headless else '--headed')], timeout=timeout)
    if isinstance(result, dict) and result.get('expires_iso'):
        _set_registry(a['account'], cookie_expires=result['expires_iso'])
    out = dict(result) if isinstance(result, dict) else {'raw': str(result)}
    out['account'] = a['account']
    out['saved_to'] = a['cookie_file']
    return out


def store_credentials_core(account, kaggle_username=None, kaggle_password=None):
    """Lưu username/password Kaggle cho auto-login vào registry."""
    a = _account(account)
    fields = {}
    if kaggle_username is not None:
        fields['kaggle_username'] = kaggle_username
    if kaggle_password is not None:
        fields['kaggle_password'] = kaggle_password
    if not fields:
        raise ValueError('Không có credential nào để lưu')
    _set_registry(a['account'], **fields)
    reg = web_session.load_registry().get('accounts', {}).get(a['account'], {})
    return {'account': a['account'], 'stored': sorted(fields.keys()),
            'has_kaggle_login': bool(reg.get('kaggle_username') and reg.get('kaggle_password'))}


def _get_registry_entry(account):
    a = _account(account)
    return web_session.load_registry().get('accounts', {}).get(a['account'], {})


def auto_login_core(account, timeout_minutes=3):
    """Tự đăng nhập lại Kaggle bằng credential đã lưu (headless, stealth).
    - ok: đã login + lưu cookie.
    - needs_manual_verification: Kaggle cần xác minh thêm -> hoàn tất trong cửa sổ login.
    - no_credentials / error: tương ứng."""
    a = _account(account)
    reg = _get_registry_entry(account)
    user = reg.get('kaggle_username')
    pwd = reg.get('kaggle_password')
    if not user or not pwd:
        return {'account': a['account'], 'status': 'no_credentials',
                'note': 'Chưa lưu credential. Chạy store_credentials trước.'}
    env = {'KG_AUTO_USER': user, 'KG_AUTO_PASS': pwd}
    cli_args = ['--auto-login', '--account', a['account'], '--timeout-minutes', str(timeout_minutes)]
    try:
        result = _web_cli(cli_args, timeout=timeout_minutes * 60 + 60, env=env)
    except Exception as exc:
        return {'account': a['account'], 'status': 'error', 'error': str(exc)[:300]}
    if not isinstance(result, dict):
        return {'account': a['account'], 'status': 'error',
                'error': 'auto-login trả về kết quả không hợp lệ: %s' % str(result)[:300]}
    status = result.get('status')
    if status == 'ok':
        if result.get('expires_iso'):
            _set_registry(a['account'], cookie_expires=result['expires_iso'])
        return {'account': a['account'], 'status': 'ok',
                'expires_iso': result.get('expires_iso'), 'username': result.get('username'),
                'note': 'Đã tự đăng nhập lại và lưu cookie.'}
    if status == 'needs_manual_verification':
        return {'account': a['account'], 'status': 'needs_manual_verification',
                'note': 'Đã tự điền username/mật khẩu nhưng Kaggle yêu cầu xác minh thêm. '
                        'Hãy dùng Login để hoàn tất trong trình duyệt.'}
    return {'account': a['account'], 'status': status or 'error', 'raw': str(result)[:300]}


def recover_cookie_core(account, headless_timeout=120):
    """Recovery cookie 1 click.

    Có credential thì ưu tiên auto-login (tự điền username + password) trong
    browser context riêng, để không bị khóa bởi cửa sổ CocCoc đang mở. Chỉ khi
    auto-login không dùng được mới thử lấy lại session từ profile hiện tại rồi
    mới mở cửa sổ login tay.
    """
    a = _account(account)
    errors = []
    auto = None

    # (1) Click Recovery phải thực sự chạy auto-login trước nếu đã lưu credential.
    reg = _get_registry_entry(account)
    if reg.get('kaggle_username') and reg.get('kaggle_password'):
        auto = auto_login_core(account)
        if auto.get('status') == 'ok':
            try:
                if _probe_cookie_liveness(account):
                    st = web_session.cookie_status(a['cookie_file'])
                    return {'account': a['account'], 'stage': 'auto_login',
                            'expires_iso': st['expires_iso'], 'via': 'password',
                            'note': 'Đã tự điền username/mật khẩu, đăng nhập lại và kiểm tra cookie thành công.'}
                errors.append('auto-login tạo cookie nhưng probe liveness không thành công')
            except Exception as exc:
                errors.append('probe sau auto-login: %s' % str(exc)[:200])
        else:
            errors.append('auto-login: %s' % (auto.get('error') or auto.get('note')
                                               or auto.get('raw') or auto.get('status')))

    # (2) Fallback: profile hiện tại có thể vẫn còn session Kaggle hợp lệ.
    try:
        get_web_session_core(account, headless=True, timeout=headless_timeout)
    except Exception as exc:
        errors.append('headless refresh: %s' % str(exc)[:200])
    try:
        if _probe_cookie_liveness(account):
            st = web_session.cookie_status(a['cookie_file'])
            return {'account': a['account'], 'stage': 'refreshed',
                    'expires_iso': st['expires_iso'],
                    'note': 'Cookie đã làm mới từ profile và hoạt động trở lại.'}
    except Exception as exc:
        errors.append('probe cookie: %s' % str(exc)[:200])

    # (3) Vẫn chưa được -> mở headed login, nhưng trả luôn kết quả auto-login để UI
    # không biến lỗi thật thành thông báo mơ hồ.
    login = login_account_core(account)
    login['stage'] = 'login_window_opened'
    if auto:
        login['auto_login'] = auto
    if errors:
        login['note'] = (login.get('note') or '') + ' | ' + ' | '.join(errors)
    return login


def remove_account_core(account, delete_profile=False, delete_token=False):
    """Gỡ account khỏi registry. delete_profile=True cũng xóa profile dir.
    delete_token=True cũng xóa token file (mặc định MCP KHÔNG xóa token file)."""
    a = _account(account)
    web_session.remove_registry_entry(a['account'])  # atomic load+pop+save
    if delete_profile:
        import shutil
        shutil.rmtree(a['profile_dir'], ignore_errors=True)
    removed_token = False
    if delete_token:
        tf = os.path.join(BASE, a['account'])
        try:
            os.remove(tf)
            removed_token = True
        except Exception:
            pass
        TOKENS.pop(a['account'], None)
    return {'account': a['account'], 'removed': True,
            'profile_deleted': bool(delete_profile), 'token_deleted': removed_token}


# ---------------------------------------------------------------- quota / sessions

def _quota_from_cookie(name, d):
    """Parse response GetAcceleratorQuotaStatistics (cookie) thành shape giống get_quota."""
    def secs(v):
        if not v:
            return 0.0
        try:
            return float(str(v).rstrip('s'))
        except ValueError:
            return 0.0
    item = {'account': name, 'username': _username(name),
            'refresh_at': d.get('quotaRefreshTime')}
    for rn, q in (('gpu', d.get('gpuQuota')), ('tpu', d.get('tpuQuota'))):
        if not isinstance(q, dict):
            continue
        used = secs(q.get('timeUsed')) / 3600
        total = secs(q.get('totalTimeAllowed')) / 3600
        if total <= 0:
            continue
        item[rn] = {'used_h': round(used, 2), 'remaining_h': round(max(0, total - used), 2), 'total_h': round(total, 2)}
    return item


# ---------------------------------------------------------------- cookie liveness (revoked detection)

COOKIE_HEALTH = {}  # account key -> {'revoked': bool, 'http': int|None, 'at': ts}
_health_lock = threading.Lock()


def _record_cookie_health(name, status):
    """Ghi kết quả auth của 1 request cookie. CHỈ 401/403 = revoked (server-side session
    bị thu hồi dù file cookie còn hạn); 200 = khỏe; network error / khác = giữ nguyên
    (không false-alarm)."""
    with _health_lock:
        if status in (401, 403):
            COOKIE_HEALTH[name] = {'revoked': True, 'http': status, 'at': time.time()}
        elif status == 200:
            COOKIE_HEALTH[name] = {'revoked': False, 'http': status, 'at': time.time()}


def _probe_cookie_liveness(name):
    """1 request quota qua cookie — cập nhật COOKIE_HEALTH. Trả True nếu cookie còn dùng được."""
    client = _client_for(name)
    status, _d = client.call('kernels.KernelsService/GetAcceleratorQuotaStatistics', {})
    _record_cookie_health(name, status)
    return status == 200


def cookie_health(name):
    """Trạng thái cookie account: {'revoked': bool|None, 'http': int|None, 'at': ts|None,
    'expired': bool (file), 'valid_for_hours': float|None}. revoked=None = chưa kiểm tra."""
    a = _account(name)
    st = web_session.cookie_status(a['cookie_file'])
    with _health_lock:
        h = dict(COOKIE_HEALTH.get(name, {}))
    h['expired'] = st['expired']
    h['valid_for_hours'] = st['valid_for_hours']
    h.setdefault('revoked', None)
    h.setdefault('http', None)
    h.setdefault('at', None)
    return h


def _quota_for(name):
    """Quota 1 account: cookie trước (GetAcceleratorQuotaStatistics /api/i/), fallback token (quota_view).
    Ghi COOKIE_HEALTH để phát hiện cookie bị thu hồi (401/403)."""
    try:
        client = _client_for(name)
        status, d = client.call('kernels.KernelsService/GetAcceleratorQuotaStatistics', {})
        _record_cookie_health(name, status)
        if status == 200 and isinstance(d, dict) and d.get('gpuQuota'):
            return _quota_from_cookie(name, d)
    except Exception:
        pass
    api = _api(name)
    r = api.quota_view()
    item = {'account': name, 'username': _username(name),
            'refresh_at': r.quota_refresh_time.isoformat() if r.quota_refresh_time else None}
    for rn, q in (('gpu', r.gpu_quota), ('tpu', r.tpu_quota)):
        if q is None:
            continue
        used = q.time_used.total_seconds() / 3600
        total = q.total_time_allowed.total_seconds() / 3600
        item[rn] = {'used_h': round(used, 2), 'remaining_h': round(max(0, total - used), 2), 'total_h': round(total, 2)}
    return item


def quota_all():
    """Quota GPU/TPU của TẤT CẢ account, chạy song song. Output GIỐNG get_quota.
    Cookie-first (GetAcceleratorQuotaStatistics), fallback token khi cookie lỗi."""
    from concurrent.futures import ThreadPoolExecutor

    def work(name):
        try:
            return _quota_for(name)
        except Exception as e:
            return {'account': name, 'error': str(e)}

    with ThreadPoolExecutor(max_workers=max(4, len(TOKENS))) as ex:
        return list(ex.map(work, list(TOKENS)))


# ---------------------------------------------------------------- interactive session status (web cookie)

def _web_opener(cookie_file):
    """Build urllib opener + XSRF header từ web-session cookie file."""
    jar = web_session.cookie_jar(cookie_file)
    opener = urllib.request.build_opener(urllib.request.HTTPCookieProcessor(jar))
    xsrf = next((c.value for c in jar if c.name == 'XSRF-TOKEN' and c.value), None)
    if not xsrf:
        xsrf = next((c.value for c in jar if c.name == 'CSRF-TOKEN' and c.value), None)
    headers = {'User-Agent': 'Mozilla/5.0'}
    if xsrf:
        headers['X-XSRF-TOKEN'] = urllib.parse.unquote(xsrf)
    return opener, headers


class _IClient:
    """Client /api/i/ PERSISTENT cho 1 account (cookie auth) — tái dùng 1 kết nối HTTPS
    thay vì mở mới mỗi request (tiết kiệm TCP+TLS handshake). Cookie header được build
    từ cookie jar của account; X-XSRF-TOKEN lấy từ cookie XSRF-TOKEN/CSRF-TOKEN."""

    def __init__(self, cookie_file):
        self._cookie_file = cookie_file  # để invalidate_cookie() khi server từ chối cookie
        jar = web_session.cookie_jar(cookie_file)
        self._cookie_header = '; '.join('%s=%s' % (c.name, c.value) for c in jar if c.value)
        # QUAN TRỌNG: phải ưu tiên cookie XSRF-TOKEN (CSRF-TOKEN là giá trị KHÁC —
        # dùng nhầm sẽ bị server trả 400).
        xsrf = next((c.value for c in jar if c.name == 'XSRF-TOKEN' and c.value), None)
        if not xsrf:
            xsrf = next((c.value for c in jar if c.name == 'CSRF-TOKEN' and c.value), None)
        self._xsrf = urllib.parse.unquote(xsrf) if xsrf else None
        self._conn = None
        self._lock = threading.Lock()

    def _drop(self):
        try:
            if self._conn:
                self._conn.close()
        except Exception:
            pass
        self._conn = None

    def call(self, method, body, timeout=60):
        """POST /api/i/<method>. Trả (status, parsed_json_or_str). Reconnect 1 lần khi stale."""
        data = json.dumps(body).encode()
        headers = {'Content-Type': 'application/json', 'User-Agent': 'Mozilla/5.0'}
        if self._cookie_header:
            headers['Cookie'] = self._cookie_header
        if self._xsrf:
            headers['X-XSRF-TOKEN'] = self._xsrf
        for attempt in range(2):
            with self._lock:
                if self._conn is None:
                    self._conn = http.client.HTTPSConnection('www.kaggle.com', 443, timeout=timeout)
                conn = self._conn
                try:
                    conn.request('POST', '/api/i/' + method, body=data, headers=headers)
                    resp = conn.getresponse()
                    raw = resp.read()
                    status = resp.status
                    if getattr(resp, 'will_close', False):
                        self._drop()
                    text = raw.decode('utf-8', 'ignore')
                    try:
                        parsed = json.loads(text)
                    except Exception:
                        parsed = text
                    if web_session.cookie_rejected(status, text):
                        web_session.invalidate_cookie(self._cookie_file, 'HTTP %s in _IClient (%s)' % (status, method))
                    return status, parsed
                except (http.client.HTTPException, OSError) as exc:
                    self._drop()
                    if attempt == 1:
                        raise RuntimeError('_IClient %s thất bại: %s' % (method, exc)) from exc
        raise RuntimeError('_IClient unreachable')


_iclient_cache = {}  # account key -> (cookie_file_mtime, _IClient)
_iclient_lock = threading.Lock()


def _client_for(account):
    """Lấy (và cache) _IClient theo account. QUAN TRỌNG: cookie file có thể bị thay bằng
    cookie MỚI (recovery/login viết đè) — cache phải rebuild khi mtime file thay đổi,
    nếu không sẽ mãi dùng cookie cũ bị thu hồi (401) dù đã đăng nhập lại."""
    a = _account(account)
    try:
        mtime = os.path.getmtime(a['cookie_file'])
    except OSError:
        mtime = 0
    with _iclient_lock:
        entry = _iclient_cache.get(a['account'])
        if entry is None or entry[0] != mtime:
            entry = (mtime, _IClient(a['cookie_file']))
            _iclient_cache[a['account']] = entry
        return entry[1]


def resolve_run_by_ref(account, kernel_ref):
    """Cookie: kernel_ref -> {kernel_id, kernel_session_id, status} (~1s).
    Hoạt động cho cả interactive/draft. Tự động phục hồi nếu cookie hết hạn."""
    a = _account(account)
    if web_session.cookie_status(a['cookie_file'])['expired']:
        try:
            a = _ensure_cookie(a)
        except Exception:
            return None

    def attempt_resolve():
        client = _client_for(account)
        status, d = client.call('kernels.KernelsService/GetKernelIdByUrl',
                                {'url': 'https://www.kaggle.com/code/%s/edit' % kernel_ref})
        if status in (400, 401, 403):
            raise RuntimeError('cookie_invalid')
        kid = (d or {}).get('kernelId') if isinstance(d, dict) else None
        if not kid:
            return None
        status, k = client.call('kernels.KernelsService/GetKernel', {'kernelId': kid})
        if status in (400, 401, 403):
            raise RuntimeError('cookie_invalid')
        sid = (k or {}).get('mostRecentRunId') if isinstance(k, dict) else None
        status = None
        if sid:
            _, st = client.call('kernels.KernelsService/GetKernelStatus',
                                {'kernelSessionId': sid, 'existingStatus': 0})
            if isinstance(st, dict):
                s = st.get('status')
                status = s.get('name') if isinstance(s, dict) else s
        return {'kernel_id': kid, 'kernel_session_id': sid, 'status': status}

    try:
        return attempt_resolve()
    except RuntimeError as exc:
        if 'cookie_invalid' in str(exc):
            try:
                _ensure_cookie(a)
                return attempt_resolve()
            except Exception:
                return None
        return None
    except Exception:
        return None


def interactive_session_status(account, kernel_ref):
    """Trạng thái interactive/draft session qua web cookie (v1 API không thấy draft).
    Trả dict {kernel_id, kernel_session_id, status} hoặc None."""
    r = resolve_run_by_ref(account, kernel_ref)
    if not r:
        return None
    return {'kernel_id': r['kernel_id'], 'kernel_session_id': r['kernel_session_id'],
            'status': r['status']}


# ---------------------------------------------------------------- session enumeration (mọi version, mọi kernel)

LIVE_STATUSES = ('QUEUED', 'RUNNING')  # KernelWorkerStatus: chỉ 2 trạng thái này chiếm slot


def is_live(status):
    """Session còn chiếm slot? RUNNING/QUEUED = có; mọi trạng thái khác (kể cả None) = không."""
    return str(status or '').upper() in LIVE_STATUSES


def all_kernels(account):
    """MỌI kernel của account. kernels_list mặc định page_size=20 + sort HOTNESS -> phải lặp
    trang, nếu không sẽ bỏ sót kernel và session đang chạy của nó (bug 'chỉ thấy 1 session')."""
    api = _api(account)
    out, seen = [], set()
    for page in range(1, 21):
        ks = api.kernels_list(mine=True, page=page, page_size=100) or []
        for k in ks:
            ref = (k.ref or '').strip()
            if not ref or '/' not in ref or ref in seen:
                continue  # bỏ entry rỗng ('[Private Notebook]')
            seen.add(ref)
            out.append(k)
        if len(ks) < 100:
            break
    return out


def parse_runs(ref, title, items):
    """Parse items của ListKernelVersions -> 1 row / run (thuần, test offline được).
    Run chưa có id (NEW_SCRIPT) bị bỏ; 'live' quyết định bởi run.status."""
    rows = []
    for it in items or []:
        run = it.get('run') or {}
        sid = int(run.get('id') or 0)
        if sid <= 0:
            continue
        rows.append({
            'ref': ref,
            'title': title or run.get('title') or '',
            'kernel_version_number': int((it.get('version') or {}).get('versionNumber') or 0),
            'kernel_session_id': sid,
            'status': run.get('status'),
            'version_type': run.get('kernelVersionType'),
            'last_run_time': run.get('dateEvaluated') or run.get('dateCreated'),
            'live': is_live(run.get('status')),
        })
    return rows


def kernel_runs(account, kernel_ref=None, page_size=500):
    """MỌI run (= session) của MỌI version, qua web cookie ListKernelVersions — mỗi run có
    id + status + versionNumber. Lỗi 1 kernel không làm hỏng cả danh sách: ghi {'ref','error'}."""
    client = _client_for(account)
    refs = ([(kernel_ref, '')] if kernel_ref
            else [(k.ref, k.title or '') for k in all_kernels(account)])
    rows = []
    for ref, title in refs:
        try:
            status, d = client.call('kernels.KernelsService/GetKernelIdByUrl',
                                    {'url': 'https://www.kaggle.com/code/%s/edit' % ref})
            kid = (d or {}).get('kernelId') if isinstance(d, dict) else None
            if not kid:
                rows.append({'ref': ref, 'error': 'không resolve được kernel_id (HTTP %s)' % status})
                continue
            status, v = client.call('kernels.KernelsService/ListKernelVersions',
                                    {'kernelId': kid, 'sortOption': 'VERSION_ID', 'pageSize': page_size})
            items = (v or {}).get('items') if isinstance(v, dict) else None
            if items is None:
                rows.append({'ref': ref, 'error': 'ListKernelVersions thất bại (HTTP %s)' % status})
                continue
            rows += parse_runs(ref, title, items)
        except Exception as exc:
            rows.append({'ref': ref, 'error': str(exc)[:200]})
    return rows


def parse_active_sessions(d, refs=None):
    """Thuần (test offline được): response ListKernelSessions -> dict session đang hoạt động.
    ListKernelSessions là nguồn CHUẨN — đúng cái Kaggle dùng để áp trần session, và trả luôn
    quotaLimits (gpuBatch=2 chính là 'Maximum batch GPU session count of 2 reached')."""
    refs = refs or {}
    sessions = []
    for s in ((d or {}).get('sessions') or []):
        kid = int(s.get('kernelId') or 0)
        sessions.append({
            'ref': refs.get(kid, ''),
            'title': s.get('title') or '',
            'kernel_id': kid,
            'kernel_session_id': int(s.get('kernelRunId') or 0),
            'kernel_version_number': int(s.get('versionNumber') or 0),
            'status': 'RUNNING',                  # danh sách này chỉ chứa session đang hoạt động
            'version_type': s.get('type'),         # BATCH | INTERACTIVE
            'source_type': s.get('sourceType'),
            'accelerator': s.get('accelerator'),
            'last_run_time': s.get('dateCreated'),
            'live': True,
        })
    tc = (d or {}).get('totalCount')
    return {'total_count': int(tc) if tc is not None else len(sessions),
            'quota_limits': (d or {}).get('quotaLimits') or {},
            'sessions': sessions}


def _kernel_ref(account, kernel_id, cache):
    """kernelId -> 'owner/slug' (1 request, cache trong lần gọi). Rỗng nếu không đọc được —
    kernel_session_id vẫn dùng được để hủy."""
    if kernel_id in cache:
        return cache[kernel_id]
    ref = ''
    try:
        status, k = _client_for(account).call('kernels.KernelsService/GetKernel',
                                              {'kernelId': int(kernel_id)})
        if isinstance(k, dict):
            ref = '%s/%s' % ((k.get('author') or {}).get('userName') or '', k.get('slug') or '')
            ref = ref.strip('/')
    except Exception:
        pass
    cache[kernel_id] = ref
    return ref


def active_sessions(account):
    """Session ĐANG hoạt động của account (mọi kernel, mọi version) + quota trần session.
    1 request ListKernelSessions + 1 GetKernel cho mỗi session (~0.4s) — nhanh và đúng."""
    d = active_sessions_core(account)
    cache, refs = {}, {}
    for s in (d.get('sessions') or []):
        kid = int(s.get('kernelId') or 0)
        if kid and kid not in refs:
            refs[kid] = _kernel_ref(account, kid, cache)
    return parse_active_sessions(d, refs)


def active_sessions_core(account):
    """Gọi thẳng kernels.KernelsService/ListKernelSessions (cookie)."""
    status, d = _client_for(account).call('kernels.KernelsService/ListKernelSessions', {})
    if status != 200 or not isinstance(d, dict):
        raise RuntimeError('ListKernelSessions thất bại (HTTP %s): %s' % (status, str(d)[:200]))
    return d


def running_sessions(account, include_finished=False):
    """Session của account — nguồn CHUẨN là ListKernelSessions (mọi kernel/mọi version, không
    gom nhóm theo kernel, không chỉ version mới nhất), kèm quota_limits để đối chiếu trần
    session. include_finished=True: quét thêm lịch sử mọi run của mọi kernel
    (ListKernelVersions từng kernel — chậm hơn nhiều) để chẩn đoán session 'mồ côi'."""
    res = active_sessions(account)
    if include_finished:
        try:
            hist = kernel_runs(account)
        except Exception as exc:
            hist = [{'ref': '', 'error': str(exc)[:200]}]
        seen = {r['kernel_session_id'] for r in res['sessions']}
        res['finished'] = [r for r in hist
                           if r.get('error') or (not r['live'] and r['kernel_session_id'] not in seen)]
        res['note'] = ('finished = lịch sử mọi run của mọi kernel (run đã kết thúc KHÔNG chiếm slot)')
    return res


# ---------------------------------------------------------------- cancel (kết quả THẬT + xác minh)

def cancel_session_cookie(account, kernel_session_id):
    """Hủy session qua /api/i/ bằng web cookie. Đọc KẾT QUẢ THẬT từ server:
    ApiCancelKernelSessionResponse có field errorMessage -> HTTP 200 vẫn có thể là THẤT BẠI,
    nên TUYỆT ĐỐI không hardcode cancelled=true (bug cũ: báo thành công nhưng không hủy gì)."""
    client = _client_for(account)
    status, body = client.call('kernels.KernelsService/CancelKernelSession',
                               {'kernelSessionId': int(kernel_session_id)})
    if status != 200:
        raise RuntimeError('cookie cancel thất bại (HTTP %s): %s' % (status, str(body)[:200]))
    err = (body or {}).get('errorMessage') if isinstance(body, dict) else None
    out = {'via': 'cookie', 'cancelled': not err, 'kernel_session_id': int(kernel_session_id)}
    if err:
        out['error'] = str(err)
    return out


def cancel_via_token(account, kernel_session_id):
    """Đường token: REST /api/v1/kernels/cancel-session/<id> — fallback khi cookie lỗi."""
    api = _api(account)
    from kagglesdk.kernels.types.kernels_api_service import ApiCancelKernelSessionRequest
    with api.build_kaggle_client() as k:
        req = ApiCancelKernelSessionRequest()
        req.kernel_session_id = int(kernel_session_id)
        result = k.kernels.kernels_api_client.cancel_kernel_session(req).to_dict()
    out = dict(result) if isinstance(result, dict) else {'raw': str(result)[:200]}
    err = out.get('errorMessage') or out.get('error')
    out.update(via='token', cancelled=not err, kernel_session_id=int(kernel_session_id))
    if err:
        out['error'] = str(err)
    return out


def _session_gone(account, kernel_session_id):
    """Session có BIẾN MẤT khỏi danh sách session đang hoạt động (nguồn chuẩn) không?
    True = chắc chắn không còn chiếm slot; None = không đọc được danh sách."""
    try:
        ids = {s['kernel_session_id'] for s in active_sessions(account)['sessions']}
    except Exception:
        return None
    return int(kernel_session_id) not in ids


def _session_state(account, kernel_session_id):
    """Trạng thái 1 session: status enum nếu đọc được; 'NOT_ACTIVE' nếu không đọc được status
    nhưng session không còn trong danh sách đang hoạt động (run cũ/đã xong); None nếu mù."""
    st = _session_status_single(account, kernel_session_id)
    if st:
        return st
    return 'NOT_ACTIVE' if _session_gone(account, kernel_session_id) else None


def _wait_session_end(account, kernel_session_id, attempts=3, delay=2.0):
    """Đọc lại trạng thái tới khi session rời RUNNING/QUEUED. None = không đọc được."""
    st = None
    for i in range(max(1, attempts)):
        if i:
            time.sleep(delay)
        st = _session_state(account, kernel_session_id)
        if st is not None and not is_live(st):
            break
    return st


def cancel_verdict(before, after, resp_ok, resp_error=None):
    """Kết luận TRUNG THỰC cho 1 lần hủy (thuần, không I/O).
    before/after = status đọc được (None = không đọc được; 'NOT_ACTIVE' = không còn trong danh
    sách session đang hoạt động).
    verified_gone: True (chắc chắn không còn sống) / False (vẫn sống) / 'unverified'."""
    was_live = is_live(before)
    v = {'was_live': was_live, 'status': after or before}
    if before is not None and not was_live:
        why = ('không có session nào đang hoạt động với id này (đã kết thúc hoặc không tồn tại)'
               if before == 'NOT_ACTIVE' else 'trạng thái %s' % before)
        v.update(cancelled=False, noop=True, verified_gone=True,
                 note='%s — không chiếm slot, không cần hủy' % why)
        return v
    if not resp_ok:
        v.update(cancelled=False, verified_gone=False,
                 note='server TỪ CHỐI hủy — session vẫn còn')
        if resp_error:
            v['error'] = resp_error
        return v
    v['cancelled'] = True
    if after is None:
        v.update(verified_gone='unverified',
                 note='đã gửi lệnh hủy nhưng KHÔNG đọc lại được trạng thái — xác nhận bằng '
                      'list_sessions(include_finished=True)')
    elif is_live(after):
        v.update(verified_gone=False,
                 note='session VẪN sống (%s) sau khi hủy — hủy lại bằng kernel_session_id' % after)
    else:
        v.update(verified_gone=True, note='đã hủy, trạng thái hiện tại: %s' % after)
    return v


def cancel_one(account, kernel_session_id, version_number=None):
    """Hủy 1 session rồi XÁC MINH bằng cách đọc lại trạng thái. Trả dict trung thực
    (cancelled / verified_gone / noop / was_live / note)."""
    sid = int(kernel_session_id)
    before = _session_state(account, sid)
    if before is not None and not is_live(before):
        v = cancel_verdict(before, before, True)   # đã kết thúc -> khỏi gọi API hủy vô ích
    else:
        ok, err = False, None
        try:
            out = cancel_session_cookie(account, sid)
            ok, err = bool(out.get('cancelled')), out.get('error')
        except Exception as cookie_err:
            err = str(cookie_err)[:200]
        if not ok:
            try:
                out = cancel_via_token(account, sid)
                ok = bool(out.get('cancelled'))
                err = out.get('error') or err
            except Exception as token_err:
                err = 'cookie: %s; token: %s' % (err, str(token_err)[:150])
        after = _wait_session_end(account, sid) if ok else _session_state(account, sid)
        v = cancel_verdict(before, after, ok, err)
    v['account'] = account
    v['kernel_session_id'] = sid
    if version_number:
        v['kernel_version_number'] = version_number
    return v



def resolve_session_core(account, kernel_ref, version_number=0, wait_seconds=120):
    a = _ensure_cookie(_account(account))
    try:
        result = web_session.resolve_session_id(a['cookie_file'], kernel_ref, version_number, wait_seconds)
    except Exception as exc:
        if 'Web-session cookie hết hạn' in str(exc) or 'server_invalid' in str(exc):
            a = _ensure_cookie(_account(account))
            result = web_session.resolve_session_id(a['cookie_file'], kernel_ref, version_number, wait_seconds)
        else:
            raise
    st = web_session.cookie_status(a['cookie_file'])
    result['cookie_expires'] = st['expires_iso']
    if st['valid_for_hours'] is not None and st['valid_for_hours'] <= 24:
        result['cookie_refresh_needed'] = True
        result['note'] = ('Cookie còn %s giờ. Kaggle KHÔNG tự gia hạn web-session (hạn cố '
                          'định ~2 tuần) — chạy login_account("%s") để đăng nhập lại trước '
                          'khi hết hạn.' % (st['valid_for_hours'], a['account']))
    return result


def cancel_core(account, kernel_session_id=None, kernel_ref=None, version_number=0):
    """Hủy session — LUÔN xác minh và trả kết quả THẬT (không hardcode 'cancelled'):
      - kernel_session_id: hủy đúng session đó rồi đọc lại trạng thái;
      - kernel_ref + version_number: resolve ĐÚNG run của version đó rồi hủy + xác minh;
      - kernel_ref (không version): hủy MỌI session đang sống của kernel (mọi version) —
        đúng thao tác 'dọn session cũ trước khi push'. Không có session sống thì trả
        noop=true kèm danh sách run đã kết thúc, KHÔNG báo cancelled giả."""
    if kernel_session_id:
        return cancel_one(account, kernel_session_id)
    if not kernel_ref:
        return {'error': 'cần kernel_session_id hoặc kernel_ref(+version_number)'}

    if version_number:
        try:
            a = _ensure_cookie(_account(account))
            resolved = web_session.resolve_session_id(a['cookie_file'], kernel_ref, version_number,
                                                      wait_seconds=180)
        except Exception as exc:
            return {'error': 'không resolve được session của %s v%s: %s'
                             % (kernel_ref, version_number, str(exc)[:200])}
        sid = resolved.get('kernel_session_id')
        if not sid:
            return {'error': 'không resolve được kernel_session_id cho %s v%s' % (kernel_ref, version_number)}
        out = cancel_one(account, sid, version_number)
        out['resolved_from'] = kernel_ref
        return out

    # kernel_ref không version: quét MỌI version, chỉ hủy cái đang sống.
    try:
        rows = kernel_runs(account, kernel_ref)
    except Exception as exc:
        return {'error': 'không đọc được session của %s: %s' % (kernel_ref, str(exc)[:200])}
    live = [r for r in rows if r.get('live')]
    finished = [{k: r[k] for k in ('kernel_version_number', 'kernel_session_id', 'status')}
                for r in rows if not r.get('error') and not r.get('live')]
    out = {'account': account, 'kernel_ref': kernel_ref, 'via': 'cookie',
           'cancelled': False, 'cancelled_count': 0, 'sessions': []}
    if not live:
        # Có thể là session interactive (không thuộc version nào) -> kiểm tra mostRecentRunId.
        info = resolve_run_by_ref(account, kernel_ref) or {}
        if is_live(info.get('status')):
            res = cancel_one(account, info['kernel_session_id'])
            res['note'] = 'session interactive/draft (không thuộc version nào)'
            out['sessions'] = [res]
        else:
            out.update(noop=True,
                       note='không có session nào đang chạy cho %s — run đã kết thúc KHÔNG chiếm slot'
                            % kernel_ref,
                       finished=finished)
    else:
        out['sessions'] = [cancel_one(account, r['kernel_session_id'], r.get('kernel_version_number'))
                           for r in live]
        out['finished'] = finished
    out['cancelled_count'] = sum(1 for r in out['sessions'] if r.get('cancelled'))
    out['cancelled'] = bool(out['sessions']) and out['cancelled_count'] == len(out['sessions'])
    if out.get('noop'):
        out['cancelled'] = False
    return out


def _attach_blocking_sessions(account, result):
    """Lỗi trần session của SaveKernel -> kèm DANH SÁCH session đang chiếm slot, để người gọi
    khỏi đi tìm session thứ hai trong một danh sách thiếu (bug: 'count of 2' mà list báo 1)."""
    if not isinstance(result, dict):
        return result
    msg = str(result.get('error') or result.get('error_message') or '')
    if 'session count' not in msg.lower():
        return result
    try:
        info = running_sessions(account)
        sessions = info.get('sessions') or []
        batch = [r for r in sessions if str(r.get('version_type') or 'BATCH').upper() == 'BATCH']
        blocking = batch or sessions
        cap = (info.get('quota_limits') or {}).get('gpuBatch')
        result['blocking_sessions'] = blocking
        result['quota_limits'] = info.get('quota_limits') or {}
        result['note'] = ('%d/%s session batch đang chiếm slot: %s. Hủy bớt bằng cancel_session '
                          '(kernel_session_id=...) rồi push lại.'
                          % (len(blocking), cap if cap is not None else '?',
                             ', '.join('%s v%s=%s' % (r.get('ref') or ('kernelId %s' % r.get('kernel_id')),
                                                      r['kernel_version_number'], r['kernel_session_id'])
                                       for r in blocking) or '(không đọc được session nào)'))
    except Exception as exc:
        result['blocking_sessions_error'] = str(exc)[:200]
    return result


def push_notebook_core(account, folder, accelerator=None, timeout=None):
    from kagglesdk.kernels.types.kernels_api_service import ApiSaveKernelRequest
    from kagglesdk.kernels.types.kernels_enums import KernelExecutionType

    meta_path = os.path.join(folder, 'kernel-metadata.json')
    if not os.path.isfile(meta_path):
        raise ValueError('Metadata file not found: ' + meta_path)
    with open(meta_path, encoding='utf-8') as f:
        meta = json.load(f)

    code_file = os.path.join(folder, meta.get('code_file') or '')
    if not os.path.isfile(code_file):
        raise ValueError('Source file not found: ' + str(code_file))
    with open(code_file, encoding='utf-8') as f:
        script_body = f.read()

    req = ApiSaveKernelRequest()
    req.slug = meta.get('id')
    req.id = meta.get('id_no')
    req.new_title = meta.get('title')
    req.text = script_body
    req.language = meta.get('language')
    req.kernel_type = meta.get('kernel_type')
    req.is_private = meta.get('is_private', True)
    req.enable_gpu = meta.get('enable_gpu', False)
    req.enable_tpu = meta.get('enable_tpu', False)
    req.enable_internet = meta.get('enable_internet', True)
    req.dataset_data_sources = meta.get('dataset_sources', [])
    req.competition_data_sources = meta.get('competition_sources', [])
    req.kernel_data_sources = meta.get('kernel_sources', [])
    req.model_data_sources = meta.get('model_sources', [])
    req.category_ids = meta.get('keywords', [])
    req.docker_image_pinning_type = meta.get('docker_image_pinning_type')
    req.docker_image = meta.get('docker_image')
    if timeout:
        req.session_timeout_seconds = int(timeout)
    acc = _shape(accelerator)
    req.machine_shape = acc if acc else meta.get('machine_shape')
    req.kernel_execution_type = KernelExecutionType.SAVE_AND_RUN_ALL

    body = req.to_json()
    if isinstance(body, str):
        body = body.encode('utf-8')
    elif not isinstance(body, bytes):
        body = json.dumps(body).encode('utf-8')
    token = _account(account)['token']
    last_err = None
    for path in ('/api/v1/kernels.KernelsApiService/SaveKernel', '/api/v1/kernels/push'):
        http = urllib.request.Request('http://127.0.0.1:80' + path,
            data=body, method='POST',
            headers={'Authorization': 'Bearer ' + token, 'Content-Type': 'application/json'})
        try:
            resp = urllib.request.urlopen(http, timeout=300)
            raw = resp.read().decode('utf-8', 'ignore')
            try:
                result = json.loads(raw)
            except Exception:
                result = {'raw': raw}
            # Push KHÔNG có đường cookie (SaveKernel không tồn tại trên /api/i/ — đã probe).
            # Giữ token path; thêm 'via' để UI biết.
            if isinstance(result, dict):
                result['via'] = 'token'
            return _attach_blocking_sessions(account, result)
        except urllib.error.HTTPError as e:
            last_err = (path, e.code, e.read(500).decode('utf-8', 'ignore'))
            if e.code not in (404, 405):
                break
    return _attach_blocking_sessions(account, {
        'error': 'push failed%s: %s' % (' (%s HTTP %s)' % (last_err[0], last_err[1]) if last_err else '',
                                        last_err[2] if last_err else ''), 'via': 'token'})


def _logs_stream(account, kernel_session_id, wait_seconds):
    """SSE real-time logs — trực tiếp kaggle.com bằng Bearer token (cookie bị 401 trên
    /api/v1/, và proxy không stream được vì đọc full body). Trả (lines, meta).
    meta['new_lines'] = số dòng mới nhận được SAU khi drain replay (khoảng 2s đầu)."""
    import socket
    token = _account(account)['token']
    req = urllib.request.Request(
        'https://www.kaggle.com/api/v1/kernels/sessions/%s/logs/stream' % int(kernel_session_id),
        headers={'Authorization': 'Bearer ' + token, 'Accept': 'text/event-stream, */*'})
    lines = []
    try:
        r = urllib.request.urlopen(req, timeout=wait_seconds + 15)
    except Exception as e:
        return lines, {'error': str(e)[:120], 'new_lines': 0}
    end = time.time() + wait_seconds
    replay_until = time.time() + min(2.0, max(0.5, wait_seconds * 0.2))
    new_lines = 0
    try:
        while time.time() < end:
            line = r.readline()
            if not line:
                break
            s = line.decode('utf-8', 'ignore').strip()
            if s.startswith('data:'):
                payload = s[5:].strip()
                try:
                    obj = json.loads(payload)
                    if isinstance(obj, dict) and 'data' in obj:
                        lines.append(str(obj['data']).rstrip('\n'))
                    else:
                        lines.append(payload)
                except Exception:
                    lines.append(payload)
                if time.time() > replay_until:
                    new_lines += 1
    except (socket.timeout, TimeoutError):
        pass
    finally:
        try:
            r.close()
        except Exception:
            pass
    return lines, {'new_lines': new_lines}


def _session_status_single(account, kernel_session_id):
    """Single-shot GetKernelStatus (existingStatus=0 — tránh long-poll)."""
    try:
        client = _client_for(account)
        _s, d = client.call('kernels.KernelsService/GetKernelStatus',
                            {'kernelSessionId': int(kernel_session_id), 'existingStatus': 0}, timeout=20)
        if isinstance(d, dict):
            v = d.get('status')
            return v.get('name') if isinstance(v, dict) else v
    except Exception:
        pass
    return None


def get_session_logs_core(account, kernel_session_id=None, kernel_ref=None, wait_seconds=30):
    """Đọc logs REAL-TIME:
      - kernel_ref -> resolve session id bằng WEB COOKIE (~1s, cả interactive/draft) rồi stream live
        (không còn phải đợi session chạy xong như kernels_logs(ref) cũ);
      - kernel_session_id -> stream live trực tiếp.
    Transport stream = Bearer token trực tiếp kaggle.com (cookie bị 401 trên /api/v1/; proxy
    không stream được). Kèm footer [status=.. sid=.. via=.. live=.. possibly_hung=..].
    Trả về plain string (giữ shape MCP cũ)."""
    if not kernel_session_id:
        if not kernel_ref:
            return 'Cần cung cấp kernel_ref (owner/slug) hoặc kernel_session_id'
        resolved = resolve_run_by_ref(account, kernel_ref)
        if resolved and resolved.get('kernel_session_id'):
            kernel_session_id = resolved['kernel_session_id']
            via = 'cookie-resolve'
        else:
            via = 'token-ref'
            # Fallback cũ: kernels_logs(ref) — chỉ có sau khi session chạy xong.
            try:
                log = _api(account).kernels_logs(kernel_ref)
                return (log if log else '(no logs)') + '\n[status=? via=token-ref]'
            except Exception as e:
                return '(no logs — %s)\n[via=token-ref]' % str(e)[:100]
    else:
        via = 'sid'

    lines, meta = _logs_stream(account, kernel_session_id, wait_seconds)
    status = _session_status_single(account, kernel_session_id)
    new_lines = meta.get('new_lines', 0)
    live = 'yes' if new_lines else 'no'
    possibly_hung = ''
    if status in ('RUNNING', 'QUEUED') and not new_lines:
        possibly_hung = ' possibly_hung=yes'
    footer = '[status=%s sid=%s via=%s live=%s%s]' % (status or '?', kernel_session_id, via, live, possibly_hung)
    body = '\n'.join(lines) if lines else '(no logs yet)'
    return body + '\n' + footer
