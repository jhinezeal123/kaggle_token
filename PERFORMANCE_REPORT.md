# Báo cáo hiệu năng MCP tools + Hướng dẫn khởi động UI

## Nguyên nhân MCP tools chậm (đã xác minh trong code)

| # | Nguyên nhân | Nơi | Mức ảnh hưởng |
|---|-------------|-----|----------------|
| 1 | Không tái sử dụng kết nối upstream: mỗi request mở `urllib.request.urlopen` mới tới `https://www.kaggle.com` → TCP+TLS handshake mới mỗi lần (~0.3–1s từ VN); đồng thời proxy trả `Connection: close` về client | `proxy.py:60-66,124-127` (cũ) | **Lớn nhất** — nhân lên mọi request |
| 2 | `list_sessions` N+1: 1× `kernels_list` rồi 1× `kernels_status`/kernel (tới 50 request) | `mcp_server.py:298-317` (cũ) | ~~Cao~~ **đã sửa 2026-09-13** |
| 3 | `get_quota` chạy tuần tự từng account | `mcp_server.py:276-294` (cũ) | Cao |
| 4 | `_api()` rebuild `KaggleApi()` mỗi lần + mutate env `KAGGLE_API_TOKEN` toàn cục (vừa chậm vừa race khi song song) | `mcp_server.py:37-42` (cũ) | Trung bình + chặn song song |
| 5 | `_username()` chỉ cache trong bộ nhớ → mỗi lần restart MCP server phải introspect N lần | `mcp_server.py:24-34` (cũ) | Thấp sau restart |
| 6 | `resolve_session_id` luôn GET nguyên trang `kaggle.com` chỉ để seed XSRF cookie dù cookie file đã có XSRF | `web_session.py:412-413` | Trung bình |
| 7 | Poll `ListKernelVersions` mỗi 3s tới `wait_seconds` (mặc định 120) + hồi phục cookie hết hạn bằng subprocess Playwright (~10–30s) | `web_session.py:247-248,432-446` | By-design (không phải bug) |

> Lưu ý đã hiệu chỉnh: `KaggleApi()` của kagglesdk 2.2.3 **KHÔNG** authenticate trong `__init__`.
> Token được đọc từ env `KAGGLE_API_TOKEN` trong `KaggleHttpClient` (fallback khi `api_token=None`,
> `kaggle_http_client.py:272-274`). Mỗi method call build client mới. Vì vậy đúng fix là set thẳng
> `config_values` + cache object, không cần đụng env.

## Kết quả đo (trước / sau)

| Thao tác | Trước | Sau | Ghi chú |
|----------|-------|-----|---------|
| `get_quota` (4 account) | 9.22s (tuần tự) | **2.76s** (song song + cache) | **~3.3× nhanh hơn** |
| `list_accounts` (sau restart) | N introspect tuần tự | **0.00s** (username lưu trong registry) | Không còn storm introspect |
| `list_sessions` | 1× `kernels_list` (page_size=20, sort HOTNESS) + 1× `kernels_status`/kernel + 1× `resolve_run_by_ref`/kernel (**~20s**, chỉ thấy 1 session/kernel) | **0.9s** — 1 request `ListKernelSessions` (nguồn chuẩn, kèm quota) + 1 `GetKernel`/session | Xem mục cuối |
| Proxy upstream | 1 handshake/request | **reuse** (log hiện `, reuse`) | Tái sử dụng TCP+TLS |

## Thay đổi đã làm

- **`proxy.py`** — thêm `_UpstreamPool` (pool `http.client.HTTPSConnection` persistent, retry 1 lần khi
  stale). Bỏ `Connection: close` về client (luôn Content-Length → HTTP/1.1 keep-alive). Giữ nguyên
  logic fallback token khi hết quota (429/403). Thêm cờ log `reuse`.
- **`kaggle_pool.py`** (mới) — core dùng chung: cache `KaggleApi`/account (không env race), username
  persist vào `accounts.json`, `quota_all()` song song, `running_sessions`, add/remove/login/cancel/push/logs.
- **`mcp_server.py`** — thành wrapper mỏng, delegate sang `kaggle_pool`. Tên tool, chữ ký, shape JSON đầu
  ra **giữ nguyên** (đã verify diff).
- **`web_session.py`** — `resolve_session_id` bỏ GET homepage khi cookie đã có `XSRF-TOKEN`/`CSRF-TOKEN`;
  registry update atomic (`update_registry` + lock) — tránh mất field khi get_quota song song ghi username.
- **`ui_server.py`** + **`ui/index.html`** (mới) — web UI quản lý account.
- **Fix badge `proxy DOWN` nhầm:** health check trước coi HTTP 400 (proxy trả `Invalid field '{}'` cho
  body `{}` của introspect) là "DOWN". Giờ mọi phản hồi HTTP từ proxy (kể cả 4xx/5xx) = đang chạy;
  chỉ lỗi kết nối mới là DOWN.
- **Hiển thị interactive session:** Kaggle v1 API KHÔNG track interactive/draft notebook
  (`GetKernelSessionStatus` trả 404 "No runs found", view model redirect về /edit). Trước đây
  `list_sessions` bỏ qua các kernel 404 → UI báo "không có session" dù có notebook đang mở.
  Giờ `running_sessions`: `kernels_list(mine=True)` (gồm private/draft), check status top-15 kernel
  gần nhất (tránh rate limit); `/api/sessions` cache 30s.
- **Status interactive session qua web cookie (CHÍNH XÁC):** tìm được pipeline từ JS bundle của
  Kaggle web (app.js): `kernels.KernelsService/GetKernelIdByUrl {url: .../edit}` → `kernelId`,
  `GetKernel {kernelId}` → `mostRecentRunId` (= kernel_session_id), `GetKernelStatus {kernelSessionId}`
  → status thật (RUNNING/QUEUED/COMPLETE/ERROR/CANCEL_*). `kaggle_pool.interactive_session_status()`
  dùng cookie web-session của account; draft giờ hiển thị status THẬT (vd `CANCEL_ACKNOWLEDGED
  (không đang chạy)`) thay vì heuristic. Nếu cookie hết hạn → fallback heuristic last_run ≤24h.
  Interactive session RUNNING/QUEUED giờ có `kernel_session_id` → UI có thể Cancel được.

## Khởi động (cần restart proxy để áp dụng thay đổi proxy.py)

**Cách 1 — desktop shortcut (nhanh nhất):** double-click **`Kaggle UI`** trên Desktop
→ tự khởi động `proxy.py` (port 80) + `ui_server.py` (port 8765) nếu chưa chạy, rồi mở
trình duyệt vào `http://127.0.0.1:8765/`. Shortcut chạy `start_kaggle_ui.py` bằng
`pythonw.exe` (không hiện cửa sổ console); log ở `logs/proxy.log`, `logs/ui.log`.
Muốn tạo lại shortcut: `powershell -ExecutionPolicy Bypass -File create_shortcut.ps1`.

**Cách 2 — thủ công:**
```bash
# 1. Proxy (port 80) — bắt buộc để MCP tools + UI hoạt động
python proxy.py

# 2. UI server (port 8765, localhost-only)
python ui_server.py            # hoặc: python ui_server.py 9000

# 3. MCP server (nếu dùng CLI/MCP)
python mcp_server.py
```

Mở trình duyệt: **http://127.0.0.1:8765/**

**Dừng UI server:** bấm nút **`⏻ Dừng server`** trong header của UI (POST `/api/shutdown`,
server tự kill chính process của nó; proxy vẫn chạy — khởi động lại bằng shortcut desktop).

## UI endpoints

| Method | Path | Mô tả |
|--------|------|-------|
| GET | `/api/accounts` | list account: alias, username, cookie expiry, has_profile, proxy status |
| GET | `/api/quota?refresh=0\|1` | quota tất cả account (cache 60s) |
| GET | `/api/sessions?account=<key>` | session đang chạy + notebook interactive/draft gần đây (status INTERACTIVE) — cache 30s |
| POST | `/api/accounts` | thêm account `{token, alias, browser, open_login}` |
| DELETE | `/api/accounts/<key>?delete_profile=&delete_token=` | gỡ account |
| POST | `/api/accounts/<key>/login` | mở cửa sổ headed đăng nhập |
| POST | `/api/accounts/<key>/refresh-cookie` | extract web-session headless |
| POST | `/api/sessions/cancel` | hủy session `{account, kernel_ref \| kernel_session_id}` |
| POST | `/api/shutdown` | kill chính process ui_server (trả response rồi `os._exit`) |

> Bảo mật: UI chỉ bind `127.0.0.1`; KHÔNG bao giờ trả `token` / cookie value trong response.

## Checklist hoàn thành

- [x] Baseline timings (trước/sau) ghi trong report này
- [x] proxy.py: keep-alive pool + không `Connection: close`; fallback quota giữ nguyên
- [x] KaggleApi cache/account, không env race
- [x] get_quota song song, cùng shape output
- [x] username persist vào accounts.json
- [x] list_sessions workers 20, dùng cache client
- [x] resolve_session_id bỏ homepage GET khi có XSRF
- [x] kaggle_pool.py tách core; mcp_server.py wrapper mỏng; output không đổi (verify)
- [x] ui_server.py: mọi endpoint chạy, localhost-only, không lộ secret
- [x] index.html: quota bars, sessions + cancel, add form, delete có options, login/refresh, auto-refresh

## Rủi ro còn lại

- `proxy.py` chạy lâu trên port 80 → áp dụng thay đổi cần restart (downtime ngắn cho MCP).
- `push_notebook` non-JSON response giờ bọc trong `{'raw': ...}` (rare, JSON path không đổi).
- Smoke test add/delete thật ĐÃ CHẠY (scratch account `scratch-account` từ token account-b): add → list → quota → delete
  (cả profile + token file) → xác nhận sạch. Mọi bước PASS.
---

# Cookie-first migration (push/run/cancel) — bổ sung sau

## Trả lời trực tiếp câu hỏi user

1. **Cancel interactive session bằng web cookie: ĐƯỢC.** `/api/i/ kernels.KernelsService/CancelKernelSession`
   `{kernelSessionId}` — verified 200 trên session thật (900001). Interactive session id lấy từ
   `GetKernel.mostRecentRunId` (đã có sẵn trong `interactive_session_status`).
2. **Push non-interactive bằng web cookie: KHÔNG.** `/api/i/` KHÔNG có `SaveKernel` (probe 404) — push
   vẫn đi token (v1 SaveKernel qua proxy). Web editor dùng `CreateKernelWithSettings`/`UpdateKernelDraft`/
   `CommitAndRun` (luồng interactive editor, semantics khác — không áp dụng).
3. **Cancel non-interactive bằng cookie: ĐƯỢC** (cùng endpoint CancelKernelSession, hoạt động với mọi session id).
4. **Quota bằng cookie: ĐƯỢC** (bonus) — `GetAcceleratorQuotaStatistics` trên /api/i/ (200, đủ dữ liệu).

## Đã triển khai (kaggle_pool.py)

- `_IClient`: kết nối HTTPS PERSISTENT/account cho /api/i/ (không mở mới mỗi request) + cache.
- `cancel_session_cookie(account, kernel_session_id)` → `{'via':'cookie','cancelled':True}`.
- `cancel_interactive_by_ref(account, kernel_ref)` → GetKernelIdByUrl → GetKernel.mostRecentRunId → cancel.
- `cancel_core` giờ COOKIE-FIRST, fallback token khi cookie lỗi; kết quả kèm `via: cookie|token`.
- `quota_all` cookie-first (`GetAcceleratorQuotaStatistics`), fallback token; output shape KHÔNG đổi.
- `push_notebook_core` giữ token, thêm `via:'token'`.
- UI: toast cancel hiện `(cookie)` / `(token)`.

## Token-diet (mục tiêu của user)

Sau migration, token chỉ còn dùng cho:
- **push_notebook** (SaveKernel chỉ tồn tại ở /api/v1 — không có đường cookie),
- **kernels_logs** theo ref (v1),
- **introspect username** 1 lần (đã persist vào accounts.json),
- **fallback tự động** khi cookie hết hạn/lỗi.

Còn lại (cancel, quota, interactive status, list_sessions hybrid) đều cookie-first.

## Bug phát hiện trong quá trình làm

- **proxy.py**: `print()` message lỗi chứa ký tự Unicode (tiếng Việt) làm crash console cp1252
  → thêm `sys.stdout/stderr.reconfigure(encoding='utf-8', errors='replace')`.
- **`_IClient`**: phải ưu tiên cookie **XSRF-TOKEN** (không phải CSRF-TOKEN — giá trị khác nhau,
  dùng nhầm bị server trả 400).
- **`GetKernelStatus`**: param `existingStatus` là long-poll — truyền status khớp trạng thái hiện tại
  thì server TREO chờ đổi; truyền `existingStatus: 0` để lấy single-shot.

## Bằng chứng live (account account-a)

```
interactive_session_status(sample-notebook) = {'kernel_id':130000458, 'kernel_session_id':900002, 'status':'RUNNING'}
running_sessions(account-a) -> [{'ref':'sample-owner/sample-notebook','status':'RUNNING','kernel_session_id':900002}]
cancel_core(account-a, sid=900001) -> {'via':'cookie','cancelled':True}
```

### Xác nhận cuối (đã user duyệt): cancel interactive session THẬT bằng cookie

```
trước: {'kernel_id':130000458, 'kernel_session_id':900002, 'status':'RUNNING'}
cancel_interactive_by_ref(sample-notebook) = 1.24s -> {'via':'cookie','cancelled':True}
sau  : {'kernel_id':130000458, 'kernel_session_id':900002, 'status':'CANCEL_REQUESTED'}
```

→ Interactive session cancel 100% bằng web cookie, không cần token, không cần ListKernelVersions polling.

## Lưu ý vận hành

- Cookie **account-b** bị thu hồi phía server (401 trên /api/i/) dù file còn nguyên — cần
  `get_web_session`/`login_account` lại cho account-b; cookie-first tự fallback token nên không chặn
  cancel/quota non-interactive.
- `GetKernelStatus` nên luôn truyền `existingStatus: 0` (tránh long-poll treo).

---

# Cookie revocation warning + Real-time logs (bổ sung sau)

## Task 1 — Cảnh báo cookie bị thu hồi + nút Recovery trong UI

- `COOKIE_HEALTH` trong `kaggle_pool`: mỗi lần `GetAcceleratorQuotaStatistics` qua cookie ghi kết quả
  auth — **chỉ 401/403 = revoked** (network error/khác = giữ nguyên, không false-alarm).
- `/api/accounts` trả thêm `cookie_revoked` + `cookie_health_at`/account.
- `POST /api/accounts/<key>/recover`: (1) thử `get_web_session` headless (hồi phục im lặng nếu profile
  còn login) → (2) probe liveness → nếu vẫn lỗi **mở cửa sổ headed login** (`stage='login_window_opened'`).
- UI: badge đỏ **"bị thu hồi"** (riêng biệt với "hết hạn"), banner cảnh báo persistent kèm nút
  **Recovery**, nút Recovery từng dòng, poll 10s khi còn account lỗi (banner tự tắt sau khi đăng nhập lại).
- **Verified live:** account-b cookie bị thu hồi server-side → `cookie_revoked=True`; recover account-a →
  `stage='refreshed'` (headless + liveness 200); recover account-b → headless fail + liveness 401 → mở login window.

## Task 2 — Logs real-time qua web cookie (không đợi session chạy xong)

- **Transport stream = Bearer token trực tiếp kaggle.com** (`/api/v1/kernels/sessions/<sid>/logs/stream`):
  - cookie bị **401** trên endpoint này (token-auth);
  - proxy KHÔNG stream được (đọc full body) — đã bỏ proxy cho logs.
  - `GetKernelSessionLog` (/api/i/) bị **403** mọi field combo → không dùng được.
- **Cookie đảm nhiệm resolve**: `resolve_run_by_ref` = GetKernelIdByUrl → GetKernel.mostRecentRunId (~1s,
  cả interactive/draft) → stream live ngay, không phải đợi chạy xong như `kernels_logs(ref)` cũ.
- **Hang detection**: `possibly_hung=yes` khi status RUNNING/QUEUED mà **không có dòng mới** trong cửa
  sổ chờ (drain replay ~2s rồi đếm dòng mới — replay cũ không tính).
- Footer: `[status=.. sid=.. via=.. live=.. possibly_hung=..]`; output vẫn là plain string (shape MCP giữ nguyên).

### Bằng chứng live
```
sample-log-live (in mỗi 5s):  tick 54 @ 17:36:50 ... [status=RUNNING sid=900003 via=cookie-resolve live=yes]
sample-log-idle (im lặng):      (no logs yet) [status=RUNNING sid=900004 via=cookie-resolve live=no possibly_hung=yes]
```
Cả 2 test session đã cancel bằng cookie + xóa notebook.

## Lưu ý
- Proxy đã crash 1 lần (exit 3840, không traceback trong log) — đã restart; theo dõi nếu tái diễn.
- `get_session_logs` fallback khi cookie expired: `kernels_logs(ref)` cũ (chỉ sau khi chạy xong) —
  trường hợp hiếm vì cookie còn hạn.

### Fix: UI báo "bị thu hồi" mãi sau khi Recovery

- **Nguyên nhân:** `_client_for()` cache `_IClient` theo account mà KHÔNG kiểm tra cookie file.
  Sau khi recovery/login viết cookie MỚI, process UI server vẫn dùng `_IClient` cũ (cookie cũ
  bị thu hồi) → mọi probe liveness trả 401 → cờ revoked không bao giờ sạch dù đã đăng nhập lại.
- **Fix:** `_client_for()` cache theo `(cookie_file_mtime, _IClient)` — mtime đổi là rebuild client
  mới đọc cookie hiện tại. Recovery flow giờ tự đúng: sau khi save cookie mới, probe dùng client
  mới → 200 → banner tự tắt trong vòng poll 10s.
- **Verified:** sau khi user recovery account-b (cookie mới expires 2026-08-22) + restart UI → account-b
  hiển thị `revoked=False`; 3 account còn lại vẫn `False`.

## Fix 2026-09-13 — `list_sessions` thiếu session + `cancel_session` báo sai

Bối cảnh: account account-c kẹt 80 phút với lỗi `Maximum batch GPU session count of 2 reached.`
trong khi `list_sessions` chỉ báo 1 session.

### Nguyên nhân gốc (đã đo live, không phải phỏng đoán)

1. `running_sessions()` cũ đi đường `kernels_list` + `resolve_run_by_ref` (`GetKernel.mostRecentRunId`)
   → **mỗi kernel chỉ thấy 1 run**: session của version CŨ đang chạy bị che hoàn toàn. Đó đúng là
   thủ phạm: `sample-kernel` v5 (sid 900005) vẫn RUNNING nhưng không hề xuất hiện.
2. `kernels_list(mine=True)` mặc định `page_size=20` + sort HOTNESS → account có 24 kernel thì 4 kernel
   không bao giờ được xét, session của chúng vô hình.
3. `cancel_session_cookie()` **hardcode `cancelled: true`** và bỏ qua body → hủy một run đã kết thúc
   (không chiếm slot) vẫn báo thành công. `ApiCancelKernelSessionResponse` có field `errorMessage`,
   nên HTTP 200 chưa chắc là hủy được.
4. Nhánh `elif st:` gán nhãn `INTERACTIVE` cho **mọi** kernel có run gần nhất đã xong → sinh "session ma"
   kèm note mâu thuẫn ("Trạng thái web: COMPLETE"), bị đếm nhầm thành session thứ 2.
5. `_IClient.call()` gọi `invalidate_cookie(self._cookie_file, ...)` nhưng `__init__` **không set**
   `_cookie_file` → mọi phản hồi 400/401/403 ném `AttributeError`, tức cơ chế tự hồi phục cookie
   chưa từng chạy. `_ensure_cookie()` còn sai số `%s` (3 placeholder / 2 tham số) → `TypeError`
   đúng lúc cần báo "cookie hết hạn".

### Nguồn dữ liệu đúng: `kernels.KernelsService/ListKernelSessions`

1 request (0.4s), trả `totalCount` + `quotaLimits` (`gpuBatch: 2` — chính con số trong thông báo lỗi)
+ `sessions[]` với `kernelId`, `kernelRunId` (= kernel_session_id), `versionNumber`,
`type` (BATCH|INTERACTIVE), `accelerator`, `dateCreated`. Đây là nguồn Kaggle dùng để áp trần session.

### Đã sửa

- `list_sessions` dùng `ListKernelSessions` → thấy **mọi** session (mọi kernel, mọi version), kèm
  `quota_limits`; bỏ hẳn nhánh `INTERACTIVE` giả. `include_finished=True` quét thêm lịch sử
  `ListKernelVersions` từng kernel (chậm hơn, chỉ để chẩn đoán).
- `cancel_session`: đọc `errorMessage` thật, kiểm tra trạng thái trước khi hủy (run đã xong → `noop`,
  không gọi API vô ích), hủy xong **đọc lại** để trả `verified_gone: true|false|"unverified"`;
  `kernel_ref` không version = hủy mọi session đang sống của kernel đó; kèm danh sách `finished`.
- `push_notebook`: lỗi trần session kèm `blocking_sessions` + `quota_limits` + note
  (vd `1/2 session batch đang chiếm slot: account-c/sample-training-kernel v7=900007`).
- `web_session.cookie_rejected(status, body)`: chỉ coi 400/401 (và 403 không kèm `permission`) là
  cookie hỏng. Đo thực tế: `__Host-KAGGLEID` rác → **400**; 403 `Permission 'kernelSessions.cancel'
  was denied` là lỗi phân quyền theo tài nguyên — trước đây bị coi là cookie hỏng và tự đánh dấu
  revoked oan.
- Test: `python test_sessions.py` (30 assert, không cần mạng) và `python test_sessions.py --live account-c`.

### Bằng chứng live (account-c, 2026-09-13)

- `list_sessions` → `total_count: 1`, đúng `sample-kernel` v7 sid 900007, `quota_limits.gpuBatch: 2`, 0.9s.
- `cancel_session(kernel_ref='account-c/sample-cancel-probe')` → `cancelled: false, noop: true,
  verified_gone: true, finished: [v1 COMPLETE]` (trước đây trả `cancelled: true` giả).
- `kernel_runs('account-c/sample-training-kernel')` → thấy đủ 7 version, v5 = CANCEL_ACKNOWLEDGED
  (session từng bị che).
