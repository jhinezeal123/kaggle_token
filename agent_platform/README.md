# AI Experiment Workspace — M1 foundation

Mục tiêu chung: [kiến trúc đã chấp nhận](docs/ARCHITECTURE_PROPOSAL.md),
[checklist cho agent](docs/IMPLEMENTATION_PLAN.md) và [tracking issue #2](https://github.com/jhinezeal123/kaggle_token/issues/2).
Tiến độ hiện tại là **M1 chưa hoàn tất**; checkpoint G2 cần kiểm chứng đăng nhập GitHub thật.

## Chức năng đã kiểm chứng

- PostgreSQL catalog và database vật lý riêng cho mỗi workspace; migration Alembic.
- Lịch sử experiment/run/comment/event giữ được khi restart API.
- Enqueue run/job/event trong một transaction; idempotency và optimistic concurrency.
- Queue có lease, fencing token, backoff và lưu job thất bại; chưa có worker chạy notebook.
- API phân quyền owner/member/viewer và suy ra actor từ phiên đăng nhập.
- Local mode chỉ cho client loopback; GitHub OAuth có PKCE, state một lần, session cookie và CSRF.
- GUI tạo/chọn workspace, xem experiment/run, hiển thị pending/error và nhận cập nhật SSE.
- MCP mỏng với năm tool đọc workspace/experiment/run và yêu cầu cancel.

**Chưa bật execution:** API launch nhận và lưu intent `QUEUED`; không gọi provider.
Cancel lưu `CANCEL_REQUESTED` và chờ worker xác minh ở M2.
Agent ngôn ngữ tự nhiên trả lỗi cấu hình rõ ràng; Kaggle parity, W&B/Notion và SSH/Vast còn trong roadmap.
Các executor/provider/SDK của draft cũ chưa được nối vào production runtime.

## Chạy local trên Windows

Cần Python 3.12+, Docker Desktop đang chạy và Node 20.19+ hoặc 22.12+.
Từ thư mục root của repository:

```powershell
python -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements-platform.txt
.\.venv\Scripts\python.exe -m agent_platform.apps.setup_local
docker compose --project-name ai-experiment-workspace --env-file .env.platform -f compose.platform.yml up -d --wait
Push-Location agent_platform/frontend
npm.cmd ci --include=optional
npm.cmd run build
Pop-Location
.\.venv\Scripts\python.exe -m agent_platform.apps.api
```

Mở http://127.0.0.1:8780 để dùng GUI; API docs ở /docs, health ở /health.
API phục vụ build GUI cùng origin. Sau khi build lần đầu hãy restart API để mount assets.
Trong phát triển UI, chạy `npm.cmd run dev` tại frontend; Vite bind 127.0.0.1:5173.

Setup tạo password ngẫu nhiên trong `.env.platform`, không ghi đè file đã tồn tại.
File này và PostgreSQL volume cần được giữ khi restart. Không commit secrets hoặc dùng
`docker compose down -v` để restart; thao tác đó xóa lịch sử.
Local mode dùng danh tính `local-user`; không đưa mode này sau reverse proxy dùng chung cho team.

## API và MCP

Mọi route experiment/run/comment/event thuộc
`/v1/workspaces/{workspace_id}/...`. Client không gửi actor_id để chọn danh tính.
Launch nhận header `Idempotency-Key`; dùng cùng key khi kiểm tra/retry cùng một intent.

```powershell
$body = @{name="Competition A"; slug="competition-a"} | ConvertTo-Json
Invoke-RestMethod -Method Post -Uri http://127.0.0.1:8780/v1/workspaces -ContentType application/json -Body $body
.\.venv\Scripts\python.exe -m agent_platform.apps.mcp.server
```

MCP mặc định gọi API local trên cổng 8780. Đăng nhập team của MCP chưa có flow riêng;
server hiện nhận session/CSRF từ environment nếu client đã có phiên hợp lệ.
Không chia sẻ cookie team hoặc ghi chúng vào configuration được commit.

## Kiểm thử

Bộ PostgreSQL tạo catalog test UUID và workspace DB riêng, rồi chỉ xóa các DB của fixture.
Không dùng endpoint chứa dữ liệu cá nhân/production.

```powershell
$env:AGENT_TEST_DATABASE_URL = (.\.venv\Scripts\python.exe -c "from agent_platform.apps.settings import Settings; from sqlalchemy.engine import make_url; print(make_url(Settings.from_env().catalog_url).set(database='ailab_test_acceptance').render_as_string(hide_password=False))")
.\.venv\Scripts\python.exe -m pytest -q agent_platform/tests
.\.venv\Scripts\python.exe -m compileall -q agent_platform
```

Browser acceptance (optional dependency) kiểm tra với PostgreSQL thật và API process riêng:

```powershell
.\.venv\Scripts\python.exe -m pip install "playwright>=1.51,<2"
.\.venv\Scripts\python.exe -m agent_platform.tests.browser_smoke --browser-channel msedge
```

Máy không có Edge: `python -m playwright install chromium`, rồi bỏ `--browser-channel`.
Screenshot/log test nằm trong `.runtime/browser-smoke` và được ignore.
Fixture chỉ lưu intent chạy; không thực hiện training hoặc dùng account Kaggle.

## Tiếp tục triển khai

[G2 — hướng dẫn đăng nhập team](docs/TEAM_LOGIN_SETUP.md) ghi thao tác owner cần làm,
cấu hình cụ thể và checklist kiểm chứng thật. Sau đó tiếp tục M1 còn mở và M2 theo
[IMPLEMENTATION_PLAN.md](docs/IMPLEMENTATION_PLAN.md). Các entrypoint Kaggle ở root còn dùng được trong thời gian migration.
