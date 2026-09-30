# AI Experiment Workspace — proposal tối giản cho team 3–4 người

Trạng thái: **REVISION 4 — accepted target, 2026-09-30**.
Owner đã chọn Python, SQLite, một máy cá nhân làm điều phối, không thuê server, GUI và CLI.
Cấu trúc revision 4 bổ sung CLI scoped, NotebookEnv, preflight/checkpoint/resume, multi-agent CLI,
Notion sync và W&B trong GUI. Owner xác nhận Notion paid/education. This is the accepted target;
acceptance of the target does not claim that all proposed features are implemented.
Chi tiết hợp đồng, giới hạn nền tảng và KRun review: [RUNTIME_AND_INTEGRATIONS.md](RUNTIME_AND_INTEGRATIONS.md).
Revision này thay thế PostgreSQL và các phần dư của thiết kế trước theo owner acceptance.
Tiến độ và bằng chứng thực tế: IMPLEMENTATION_PLAN.md.

## 1. Quyết định chính

Một app Python trên máy điều phối, một API dùng chung, một scheduler nền.
GUI, CLI và MCP là ba cửa vào cùng hệ thống. Giữ FastAPI/React hiện có;
training chủ yếu chạy Kaggle, local runner dùng cho smoke test, processing và việc phù hợp máy hiện có.
Dùng sqlite3 của Python và files local; không cần DB service hoặc server thuê.

Chỉ có **4 module nghiệp vụ backend**: Workspace, Research, Runs, Accounts.
Chúng là các nhóm trách nhiệm trong cùng app, không phải bốn service phải vận hành.
Adapters I/O được tách khỏi nghiệp vụ để dễ thay provider và kiểm thử.
LLM/compute dùng endpoint/quota đã có; owner cấp giới hạn trước khi cho phép tự chạy.
Dashboard hoạt động khi máy điều phối bật và có mạng.

## 2. Cây module

```mermaid
flowchart LR
    P["AI Experiment Workspace<br/>Một máy điều phối"]
    P --> I["Interfaces — chung API"]
    I --> GUI["GUI<br/>Thí nghiệm · Tài nguyên · Thiết lập"]
    I --> CLI["CLI<br/>ask · runs · logs · accounts · backup"]
    I --> MCP["MCP<br/>7 tools theo thao tác thực tế"]
    P --> B["Backend — 4 module"]
    B --> WS["Workspace<br/>Cuộc thi, baseline, data, đánh giá<br/>Lịch sử, comments, so sánh"]
    B --> AI["Research<br/>Plan → sửa code → kiểm tra<br/>Đọc kết quả → báo cáo"]
    B --> RUN["Runs<br/>Queue, launch, monitor, cancel<br/>Thu output, phục hồi sau restart"]
    B --> ACC["Accounts<br/>Account, auth, quota, trạng thái<br/>Refresh nền và lỗi gần nhất"]
    P --> A["Adapters — I/O cụ thể"]
    A --> DB["SQLite<br/>catalog + một file mỗi cuộc thi"]
    A --> FILE["Files / Git local<br/>Source, notebook, logs, metrics, report"]
    A --> EXEC["NotebookEnv<br/>Kaggle + Local; provider khác khi kiểm chứng"]
    A --> LLM["AgentRuntime / code tools<br/>ACP, CLI adapters hoặc model API"]
    P --> TEAM["Team và integrations"]
    TEAM --> TS["Tailscale Serve<br/>HTTPS, workspace roles, account grants"]
    TEAM --> NOTION["Notion<br/>Run database, notes/comments, delta logs"]
    TEAM --> WB["W&B<br/>Metrics/history/checkpoints qua backend cache"]
    TEAM --> GH["GitHub<br/>Code, Issues, report đã export"]
```

SSH/Colab/Vast là hướng mở rộng compute, chưa tạo adapter rỗng.
W&B/Notion có adapter sync cụ thể theo yêu cầu owner; outage của integration không chặn execution.
Không thêm server/broker cho sync. API/cursor/jobs nhỏ trong SQLite giữ trạng thái đồng bộ.

## 3. Bốn module backend

### Workspace

Một workspace tương ứng một cuộc thi/workshop, có database riêng.
Quản lý thông tin cuộc thi, baseline, data/evaluation config, experiments, notes, comments,
lịch sử và so sánh. Team có owner/member/viewer, membership workspace và account grants nhỏ,
không dựng policy engine/ma trận quyền tùy biến. Runtime/result giữ SQLite làm nguồn sự thật.
Dataset đăng ký bằng nguồn, version/hash, split và mô tả; không nhét data/weights lớn vào DB.
So sánh kiểm tra metric, scope, split, data version và cấu hình đánh giá;
khác subset/full hoặc synthetic data hiển thị ngay cạnh kết quả.

### Research

Một coordinator chạy các bước plan, prepare code, check và analyze.
Planner/Coder/Analyst là vai trò với input/output rõ, dùng các AgentRuntime đã đăng ký.
ACP/CLI adapter hoặc model API được chọn theo profile; CLI cá nhân có thể chạy trên máy thành viên
qua connector bật chủ động. Không agent daemon/fleet/message bus/framework riêng.
Lưu request và progress từng bước để interface thấy đang làm gì và phục hồi khi app mở lại.

Request gắn workspace, baseline/context và budget. Agent sửa source trong thư mục riêng,
lưu diff, tạo notebook/script, chạy checks, rồi đưa bundle đã pin cho Runs.
Notebook được renderer sinh theo 4 cell được bảo vệ: CONFIG, INSTALL, RUN, RESULT.
Agent sửa modules Python/config/dependency manifest được phép; không viết lại launcher/result harness.
RunSpec mô tả Notebook Type Training/ETC, entrypoint, dependencies, inputs, outputs, timeout,
preflight, checkpoint/resume và evaluation khi có.
Training/fine-tune/evaluation có metric contract; processing có thể chỉ kiểm tra output/schema/hash,
không cần metric giả để khớp workflow training.
Owner đặt provider/accounts được phép, token, số run, timeout và số lần sửa code.
Tự tiếp tục trong phạm vi đã cấp; thiếu data/credential hoặc vượt policy thì WAITING_USER
với action cụ thể. Analyst đọc kết quả đo, tạo Markdown report và đề xuất lượt tiếp theo.
Chưa cần search/sweep vô hạn hoặc agent riêng cho mỗi capability.

### Runs

Một scheduler trong app xử lý job cụ thể: research, submit, cancel, refresh, export.
Handler rõ ràng, job queue bền vững; không workflow DSL/DAG/plugin engine.
Ban đầu một job agent tạo/sửa code hoạt động; monitor/cancel có luồng I/O riêng và timeout
để LLM/provider chậm không chặn API hoặc việc theo dõi.
Run lifecycle: QUEUED → SUBMITTING → REMOTE_QUEUED/RUNNING → COLLECTING → SUCCEEDED/FAILED.
Có CANCEL_REQUESTED, CANCELLED, SUBMISSION_UNCERTAIN khi cần; freshness là trường riêng.
Training mặc định preflight nhỏ; ETC có task_kind/schema/resource limits riêng, mặc định CPU.
Resume/migration tạo run mới nối bằng logical_run_id/parent_run_id; không thay account của run đã submit.
Checkpoint đầy đủ do training recipe tạo, kiểm hash và durable-copy trước khi chuyển môi trường.

Lưu run + job + timeline event cùng transaction trước external launch; pin code/data/evaluation,
account và provider handle chính xác. Idempotency chống double click/chạy trùng.
Launch mất response phải reconcile, không retry mù. Cancel ack chưa phải terminal.
Chỉ success sau khi output bắt buộc đã thu và validate. Không suy terminal từ active-list absence.
Single scheduler lock ngăn hai app điều phối. Claim token/deadline phát hiện handler cũ sau restart;
không dựng distributed worker lease service. Retry các action an toàn có backoff/giới hạn.
Network I/O nằm ngoài transaction. PC offline không được dùng làm bằng chứng run đã chết.

### Accounts

Quản lý account đang có, auth, quota, running sessions, lỗi và thời điểm quan sát.
GET trả snapshot local, không mở browser/chờ Kaggle. Refresh là job nền có progress/error.
Dùng lại legacy Kaggle đã hoạt động; đo latency từng action trước tối ưu.
API/SDK khi hỗ trợ action, browser khi thực sự cần; session có kiểm soát và timeout.
Cache nhanh không phải bằng chứng upstream action đã xong.

Execution làm việc với NotebookEnv; registry dùng mapping nhỏ ở bootstrap. Execution và inventory có contract riêng;
capability thiếu trả lỗi rõ thay vì giả thành công. Không thay account sau submission/né quota.
Credential dùng kho local đang có ngoài Git; response/log/CLI/MCP không xuất token/cookie.

## 4. Storage tối thiểu

```text
.runtime/platform/
  catalog.sqlite3
  workspaces/<workspace-id>.sqlite3
  artifacts/<workspace-id>/<run-id>/
    bundle/       # pinned source, notebook/script, config, input/output manifest
    logs.jsonl
    metrics.jsonl
    result.json
    report.md
  backups/
```

Catalog giữ workspace directory và account references/snapshots.
Workspace có requests, experiments, runs, jobs, comments, events, log_chunks và sync state tối thiểu.
Config/data/evaluation là JSON được validate; metric summary ở run cho dashboard,
curves/artifact manifest ở files. Log cursor/records được commit trong DB và export Notion theo delta;
không thêm DB/broker hoặc bảng cho mỗi agent role/metric.

Dùng `sqlite3`, SQL trực tiếp trong adapter, schema version và migration nhỏ trong app.
Thay PostgreSQL adapter, không giữ hai production DB engine. Bỏ SQLAlchemy/Alembic trong platform
sau parity tests; không thêm ORM cho các bảng nhỏ. Transaction ngắn, foreign_keys ON,
synchronous FULL, busy_timeout hữu hạn; rollback journal mặc định. Connection theo thao tác,
không pool server hoặc connection dùng chung cross-thread.
SQLite phù hợp metadata/app cùng PC, ít ghi đồng thời; chỉ một writer tại một thời điểm.
[SQLite use cases](https://www.sqlite.org/whentouse.html).

DB trên ổ local, không live DB trên OneDrive/SMB/Git để nhiều máy mở trực tiếp.
Backup từ CLI/GUI: quiesce workspace jobs/writes, SQLite backup API, copy manifest/files,
kiểm tra integrity/hash. Restore khi scheduler dừng. Catalog backup riêng;
không giả transaction atomic cross-DB. Retention owner chọn; không tự download weights lớn.
Volume PostgreSQL cũ giữ lại; import dữ liệu cũ chỉ là bước riêng nếu cần.

## 5. GUI, CLI và MCP

GUI có ba mục: **Thí nghiệm**, **Tài nguyên**, **Thiết lập**.
Thí nghiệm gồm workspace selector, Ask Agent, running board/history/compare;
data/baseline/evaluation là tab workspace. Run detail chứa metrics, code/diff/notebook,
logs, outputs, notes, comments và timeline. Tài nguyên chứa accounts/auth/quota/recovery.
Thiết lập chứa team, model/budget/policy, coordinator health và backup.

Running card: idea, launcher, phase/progress, ETA, metrics, account, notes
(subset/full, metric khác, synthetic data), updated_at và lỗi. ETA thiếu bằng chứng hiện chưa rõ.
Click phản hồi pending ngay; thao tác chậm trả persisted job ID. Error có reason/category,
chi tiết redacted mở rộng; không spinner vô hạn.

CLI cài trong venv project, kích hoạt rõ ràng bằng enter.ps1 hoặc đường dẫn Python/module.
Alias/PATH chỉ trong shell hiện tại; không global install, sửa profile, service hoặc autostart.
Một lệnh bình thường gọi API rồi thoát; serve/watch/follow/agent connector chỉ chạy khi user chủ động bật.
CLI trên PC điều phối hoặc máy thành viên gọi cùng API/identity/policy, không ghi trực tiếp DB.
Dùng argparse/client mỏng, bảng text, exit codes, --json cho scripts; --watch/--follow để theo dõi.
Không cần TUI framework. Current workspace/API URL lưu trong CLI config local.
Các lệnh đích minh họa, chưa phải lệnh đã có:

```text
ailab status
ailab workspace list
ailab workspace create <name>
ailab workspace use <id>
ailab ask "thay module X bằng gated DeltaNet" --workspace <id>
ailab runs list --watch
ailab run show <id> --json
ailab run logs <id> --follow
ailab run cancel <id>
ailab run note <id> "validate trên subset 10%"
ailab run comment <id> "thử thêm seed khác"
ailab accounts list
ailab accounts refresh <id>
ailab backup <workspace-id>
```

MCP giữ 7 tools: workspace_list, request_submit, run_list, run_get, run_cancel,
account_list, account_refresh. run_get có sections/log tail/pagination có giới hạn.
CLI/MCP chia sẻ API client. Agent nội bộ gọi application service, không vòng qua HTTP/MCP.
Legacy entrypoints giữ trong giai đoạn parity; profile platform không đăng ký tools trùng lặp.

GUI/CLI polling bounded: mặc định 3 giây run đang xem, chậm hơn history/accounts,
pause GUI tab không hoạt động; log tail theo cursor. Provider poll có lịch/timeout riêng
phù hợp quota. Bản đầu bỏ SSE/WebSocket/broadcast layer; events chỉ là timeline rows,
không event-sourced projections. Mục tiêu cần đo local: pending trong 100 ms,
API snapshot/command acceptance p95 dưới 300 ms với workload team; không hứa upstream cùng latency.

## 6. Team access và cộng tác

Tailscale Serve HTTPS riêng cung cấp danh tính thành viên. App bind localhost,
chỉ tin identity từ proxy đã cấu hình. Shared mode thiếu identity bị từ chối,
không fallback local owner. Solo local mode riêng, không expose qua team URL.
Actor do server lấy từ identity, không nhận actor trong payload. Browser writes kiểm tra Host/Origin.
Không Funnel/public dashboard; tagged device thiếu identity không tự gán tên người.
[Serve identity headers](https://tailscale.com/docs/features/tailscale-serve#identity-headers).

Owner/member/viewer: viewer chỉ đọc workspace được cấp; member gửi request/xem/comment,
cancel run của mình và dùng account/budget được cấp; owner quản accounts/budget/backup/membership.
Network grants chỉ TCP 443 đến coordinator; loại broad allow-all, không cấp SSH/RDP/SMB.
Local code execution shared mode mặc định owner-only; venv/subprocess không phải OS sandbox.
Allowlist và owner login trong config; bỏ password/OAuth/session service riêng.
CLI/MCP qua cùng auth mode, không bypass quyền owner trong shared mode.
Tailscale Personal hiện miễn phí tối đa 6 người, chỉ cho sử dụng phi thương mại;
team cần phù hợp điều kiện, không tự chuyển gói trả phí. [Pricing](https://tailscale.com/pricing).

GitHub chứa code, Issues/backlog và report Markdown đọc được khi PC offline; không sync DB/weights/secrets.
W&B history/metrics/artifacts được backend đọc theo watermark và cache cho GUI, không đưa API key ra browser.
Notion có data source từng cuộc thi: metadata, metrics, notes/comments, reports và delta logs dưới toggle.
SQLite giữ execution/results chuẩn; human notes/discussion đồng bộ có field ownership/conflict tracking.
GUI trình bày luôn nội dung này, dùng cùng run_id/page_id và links để không có hai lịch sử rời nhau.
Sync bằng jobs/versions/cursors nhỏ, outbound poll vì Notion webhooks cần public endpoint.
Notion lỗi/quota/rate-limit không chặn runner; không retry mù create/append có kết quả chưa rõ.

PC tắt/ngủ: dashboard/agent dừng, notebook đã được Kaggle nhận có thể tiếp tục.
Mở lại app reconcile run/lấy output, không submit lại intent mơ hồ.
Không failover/24-7 dashboard trong baseline. Chuyển PC qua backup/restore khi app cũ đã dừng.

## 7. Codebase và SOLID

```text
agent_platform/
  domain/                 # validated models/specs, state transitions
  ports/                  # actual narrow I/O contracts
  application/            # Workspace, Research, Runs, Accounts
  infrastructure/         # sqlite3, files/git, LLM/code tools
  providers/              # real Kaggle + Local
  apps/
    bootstrap.py          # compose concrete adapters
    api/                  # HTTP/auth/serve React; scheduler startup
    cli/                  # argparse + API client
    mcp/                  # same API client + MCP transport
  frontend/               # existing React GUI
  tests/                  # domain, real SQLite, runner/provider, CLI/API
```

Giữ layout đang có, chỉ tách file khi trách nhiệm/kích thước cần. Bốn module không phải bốn file lớn.
Core không import HTTP/SQL/vendor SDK; concrete adapter ghép ở bootstrap.
SRP theo bốn trách nhiệm; OCP provider mapping; LSP contract tests cho identity/cancel/output;
ISP client-specific execution/inventory/persistence/agent I/O; DIP dùng Protocol.
Không interface cho mỗi dataclass/helper, base class hierarchy hoặc plugin loader.
Timeline append nằm trong transaction, không cần EventPublisher chỉ trung chuyển callbacks.
Bỏ SourceControl/ExperimentTracker/agent hierarchy nếu chưa có client/implementation thực;
contract code tools định nghĩa theo bước thật đang triển khai.
Local subprocess có timeout/thư mục riêng, không coi là OS sandbox cho code không tin cậy.
Giữ legacy Kaggle entrypoints tới khi parity được kiểm chứng.

## 8. Loại bỏ khỏi baseline

| Bỏ | Thay bằng |
|---|---|
| Docker/PostgreSQL, SQLAlchemy/Alembic trong platform | sqlite3 + migration nhỏ |
| Worker daemon, Redis/Celery, distributed queue | scheduler nền + jobs table |
| Workflow framework/DAG, nhiều agent services | Research theo bước, lưu progress |
| SSE/WebSocket/event bus/event sourcing | snapshot polling + timeline rows |
| OAuth/password/session service, RBAC matrix | Tailscale identity + 3 roles/workspace/account grants nhỏ |
| Integration framework/outbox/broker chung | adapters Notion/W&B + jobs/cursors cụ thể trong SQLite |
| S3/vector DB/agent memory DB/auto weights download | SQLite metadata + files |
| Empty SSH/Colab/Vast adapters/plugin loader | provider khi có tài nguyên thật |

Vẫn giữ transaction, idempotency, fixed identity, submit uncertainty, verified cancellation,
output validation, pinned code/data/evaluation, secrets hygiene, restart/backup, pending/errors.
Đây là điều kiện tính đúng của thí nghiệm, không phải hạ tầng dư cho team nhỏ.

## 9. Checkpoints và manual gates

M0: owner accepts revision 4 target. M1: SQLite + one app + verified persistence/restart.
M2: GUI/CLI + local notebook/script/output/report. M3: Kaggle parity/latency/recovery.
M4: real agent request từ baseline. M5: shared access, backup/restore, GitHub export.
SSH/Colab/Vast/sweeps là opt-in sau baseline đủ dùng.

Manual gates: Tailscale login/Serve/logins; Kaggle credentials/data/quota/smoke authorization;
agent CLI profile/login hoặc model endpoint/budget và baseline/data/evaluation;
Notion page/comment grants, W&B key/checkpoint storage; GitHub push grant nếu cần.
Gate chỉ chặn bước phụ thuộc, không chặn local runner work. Không trả phí hoặc chạy training
ngoài policy owner cấp. Checklist chi tiết: IMPLEMENTATION_PLAN.md.
