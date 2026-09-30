# Đề xuất kiến trúc AI Experiment Workspace

Trạng thái: **ACCEPTED — mục tiêu kiến trúc chung để triển khai**.

Ngày: 2026-09-30. Người dùng đã chấp nhận kiến trúc và cho phép triển khai. Tài liệu này thay thế các quyết định xung đột trong ARCHITECTURE.md, MIGRATION.md và UI_SPEC.md của PR #1. Implementation có thể chưa đạt kiến trúc đích; tiến độ và bằng chứng nằm trong IMPLEMENTATION_PLAN.md.

Ngôn ngữ backend: Python, theo lựa chọn của người dùng. `ports/` là hợp đồng tương đương vai trò `.h`; adapter là triển khai tương đương `.cpp`. Không thêm C++ bridge.

## 1. Mục tiêu sản phẩm và điều chỉnh draft

Sản phẩm là một workspace nghiên cứu có khả năng thực hiện, theo dõi và so sánh thí nghiệm cho team. Người dùng gửi yêu cầu; hệ thống tạo kế hoạch có thể kiểm tra, sửa code từ baseline, kiểm chứng, chạy trong ngân sách, thu kết quả và báo cáo dựa trên bằng chứng.

Đầu ra có ích của hệ thống là một kết luận có thể truy nguyên và một thí nghiệm có thể chạy lại. Một notebook chạy thành công là một bước trong quá trình đó.

Các điều chỉnh cần thiết:

| Ý trong draft | Định hướng đề xuất | Lý do |
|---|---|---|
| Tự động tạo và chạy bất kỳ notebook nào | Thực hiện workload Python từ codebase, data contract và compute capability đã xác định | Thiếu baseline, data hoặc môi trường thì không thể đánh giá thay đổi có đúng hoặc có cải thiện |
| Notebook là trung tâm | Experiment specification và execution bundle là trung tâm; notebook là một entrypoint/artifact | Training, fine-tune, preprocessing và evaluation có thể dùng chung runner; hỗ trợ script và SSH thuận lợi |
| Quản lý nhiều agent | Ba vai trò có input/output rõ; scheduler và lifecycle chạy bằng code xác định | Tránh agent tự quyết định trạng thái, retry, quota, chi phí hoặc cancellation |
| Notion + W&B + GitHub là nền tảng team | Dashboard riêng là nơi điều phối; các nền tảng ngoài có trách nhiệm riêng | Team có một nơi xem trạng thái và lỗi; không có ba bản trạng thái cạnh tranh |
| Một DB cho mỗi cuộc thi | Một PostgreSQL instance, một catalog DB, một database riêng cho mỗi workspace | Giữ tách biệt lịch sử/data metadata; vẫn điều phối được account và tài nguyên dùng chung |
| Tăng tốc MCP | UI/MCP đọc DB/cache và gửi job; worker thực hiện I/O provider | Giảm thời gian chờ mà vẫn biểu diễn trung thực tác vụ còn đang xử lý |
| Tất cả provider có cùng chức năng | Hợp đồng execution chung, capability rõ, provisioning là hợp đồng tùy chọn | Kaggle, SSH và Vast có vòng đời tài nguyên khác nhau |

Giả định thiết kế ban đầu: một team nhỏ, khoảng 2–15 người, vài workspace đang hoạt động và hàng chục run đồng thời. Đây là phạm vi thiết kế, chưa là kết quả load test. Khi vượt phạm vi này mới xem xét tách dispatcher hoặc thêm broker.

## 2. Kiến trúc và công nghệ

Chọn **modular monolith, ports/adapters**, một codebase với hai tiến trình chính:

- API phục vụ UI/MCP, xác thực, đọc dữ liệu và chấp nhận yêu cầu.
- Worker chạy agent task, build/validate bundle, submit, monitor, collect và synchronize integration.

Worker đầu tiên có một scheduler chủ động, thực hiện I/O bằng concurrency có giới hạn. Số tiến trình triển khai không làm thay đổi ranh giới module. Agent task chậm và monitor có nhóm thực thi riêng để một lần gọi LLM không chặn cập nhật tất cả run.

```mermaid
flowchart TD
    U[Thành viên team] --> UI[Web UI React]
    MCP[MCP client] --> API[Application API]
    UI --> API
    API --> CAT[Catalog DB: identity, workspace, compute]
    API --> CDB[Database riêng từng workspace]
    API --> FEED[SSE event feed]
    FEED --> UI
    CDB --> W[Worker và scheduler]
    W --> A[Coordinator / Code / Analyst]
    W --> E[Deterministic execution services]
    E --> P[Compute adapters]
    P --> K[Kaggle]
    P --> S[Local / SSH]
    P --> V[Vast provisioner + SSH]
    W --> STORE[Artifact storage]
    W --> G[Git / GitHub]
    W --> WB[W&B sync]
    W --> N[Notion report export]
```

| Thành phần | Chọn | Ghi chú |
|---|---|---|
| Backend | Python + FastAPI | Phù hợp hệ sinh thái ML và repo hiện tại |
| GUI | React + TypeScript, Vite | Web dùng chung cho team; chưa cần desktop wrapper |
| Persistence | PostgreSQL, SQLAlchemy, Alembic | Dùng cùng engine khi kiểm thử local và triển khai team |
| Queue | Bảng jobs trong PostgreSQL | Claim có lock, lease và backoff; chưa cần Redis/Celery |
| Realtime | SSE từ API, resume bằng event cursor | UI chủ yếu nhận event một chiều; write qua HTTP; không cần đồng thời SSE và WebSocket |
| Source | Git local, GitHub remote | Commit/branch và diff; không đưa model weights vào Git |
| Artifact storage | Filesystem local; S3-compatible khi triển khai team | DB giữ manifest, checksum và URI |
| Tracking | W&B adapter tùy chọn | Curves, visualizations và artifact links; lỗi sync không chặn lifecycle |
| Team login | GitHub OAuth + server session | RBAC thuộc ứng dụng; account compute là danh tính riêng |
| Triển khai team | Một host luôn hoạt động, API + worker + PostgreSQL | Docker Compose phù hợp trên host Linux; Windows là môi trường phát triển/kiểm thử |

PostgreSQL được chọn ngay từ đầu vì mục tiêu team. Không triển khai thêm SQLite runtime ở MVP rồi viết lại persistence. Unit tests có thể dùng memory fake; integration tests phải dùng PostgreSQL thật.

Ứng dụng không cần Kafka, Kubernetes, service mesh, generic workflow DSL, vector DB, marketplace plugin hoặc một framework agent phân tán ở giai đoạn đầu.

## 3. Ranh giới module

| Module | Trách nhiệm sở hữu | Không được làm |
|---|---|---|
| Workspace & identity | Membership, role, policy, competition settings | Chạy training hoặc giữ metrics chi tiết |
| Research | Requests, ideas, experiment specifications, baseline relations, reports | Gọi Kaggle hay tự thay đổi trạng thái run |
| Agent execution | Agent tasks, tool scope, context, structured results, token budget | Trực tiếp lấy secret compute hoặc tự thuê tài nguyên |
| Data & artifacts | Dataset versions, split manifests, lineage, artifact integrity | Tự chọn metric hoặc thay đổi evaluation contract |
| Compute & scheduling | Accounts/resources, reservations, fairness, provider capability, quotas | Tạo code mô hình hoặc kết luận thí nghiệm |
| Run execution | Submit/status/cancel/collect, recovery, telemetry projection | Dùng notebook slug thay cho định danh run cụ thể |
| Collaboration | Comments, human notes, activity feed | Sửa kết quả đo đã chốt |
| Integrations | GitHub, W&B, Notion sync | Trở thành điều kiện bắt buộc để một run được xác nhận đã xong |

Đây là module trong cùng ứng dụng, không phải tám microservice. Domain giữ dataclass/value object và invariants. Application giữ use case. Adapter giữ HTTP/SQL/SDK/provider behavior. Composition root ở lớp ngoài nối các implementation vào hợp đồng.

## 4. Mô hình dữ liệu và isolation

Quan hệ nghiên cứu:

```text
Workspace
  Request -> Idea -> Experiment specification
                          | baseline_experiment_id
                          +-> Run 1 -> result manifest + artifacts + comments
                          +-> Run 2 -> result manifest + artifacts + comments
                          +-> Run 3 -> result manifest + artifacts + comments
```

Một `Experiment` là một biến thể được xác định bằng code, data, evaluation và config. Một `Run` là một lần thực thi biến thể đó. Cùng experiment có thể chạy nhiều seed, nhiều lần hoặc trên provider khác nhau.

Sau khi đã launch, phần specification của experiment là bất biến. Sửa code/data/config/evaluation tạo experiment mới có liên kết tới bản trước. Comment và ghi chú của người dùng vẫn có thể bổ sung. Mỗi lần chủ động rerun tạo run mới; resume lưu liên kết run/checkpoint trước. Retry giao nhận job không tạo run mới.

**Catalog DB** chứa:

- users, sessions, team/workspace memberships;
- workspace directory: ID, DB reference, provisioning state, schema version;
- provider connections, account owners, grants, secret references;
- resource snapshots, global resource leases và team budget policy;
- audit về identity, permission và quản trị resource.

**Database riêng từng workspace** chứa:

- requests, ideas, experiments và immutable execution specifications;
- dataset versions, split manifests và transform lineage;
- runs, run observations, current metric summaries;
- artifacts, reports, comments và agent tasks;
- jobs, append-only events và integration outbox.

Raw data, checkpoint, source archive, notebook output và full log là artifact; không nhét vào relational DB. Không tạo FK xuyên database. Service kiểm tra workspace/account grants và lưu reference/snapshot cần thiết.

Quy tắc routing:

- API có `workspace_id` trong route cho mọi tài nguyên workspace.
- Backend xác thực membership trước khi chọn connection; client không gửi connection string hoặc database name.
- Connection pool mở theo nhu cầu, giới hạn số pool đang sống; workspace archived không tiếp tục polling liên tục.
- Workspace provisioning có trạng thái CREATING/READY/FAILED, có thể retry; không giả định CREATE DATABASE cùng transaction với catalog.
- Backup/restore theo workspace; catalog và artifact manifests phải có kế hoạch phục hồi tương ứng.

Tạo run, enqueue job và ghi event nằm trong **một transaction của database workspace**. Tránh lỗi có run mà mất job sau crash. Artifact được lưu và kiểm tra checksum trước transaction; artifact chưa được tham chiếu có thể dọn sau grace period.

Resource lease nằm ở catalog nên không có transaction xuyên DB. Scheduler ghi lease gắn với run ID, sau đó ghi execution intent vào workspace DB trước khi submit. Recovery đối chiếu hai nơi; lease quá hạn không đồng nghĩa remote compute đã dừng. Chỉ giải phóng slot khi reconciliation xác nhận an toàn.

## 5. Evaluation contract: điều kiện để kết quả có ý nghĩa

Workspace setup phải xác định:

- baseline repository, branch và commit;
- task type, dataset references, input/output schema;
- dataset version và split/fold manifest;
- primary metric, chiều tối ưu, metric implementation/version;
- chính sách synthetic/external data và các ràng buộc cuộc thi do owner thiết lập;
- compute allowlist, quota/cost limits và các thao tác cần human action.

Mỗi experiment pin một **EvaluationSpec**:

| Trường | Ví dụ/ý nghĩa |
|---|---|
| dataset_version | ID/version đã định danh; fingerprint khi kiểm tra được |
| split_manifest | File sample IDs hoặc fingerprint fold |
| scope | smoke/subset/full-fold/full-evaluation |
| sample_count | Số mẫu thực tế được đo |
| metrics | Tên, direction, version của metric code |
| seeds | Seed hoặc danh sách seed |
| synthetic_data | Có dùng không, nguồn, tỷ lệ, transform |
| budget_profile | Epoch/step limit, batch và resource envelope |
| baseline_ref | Experiment và run được dùng để so sánh |

Nếu dữ liệu remote chưa kiểm chứng nội dung thì lưu mức xác minh yếu; không gọi một remote label là content hash. Dataset processing sinh dataset version mới với input references, transform commit và output manifest.

`ComparisonService` xác định comparability bằng code. Khác subset, fold, dataset hoặc metric version thì UI cảnh báo và không xếp vào cùng leaderboard như kết quả tương đương. Có thể xem cạnh nhau như exploratory comparison.

Primary metric không phải tiêu chí duy nhất. Thời gian, peak VRAM, throughput, chi phí và độ biến thiên theo seed là secondary metrics. Hệ thống ghi mục tiêu đánh đổi; chưa triển khai optimizer đa mục tiêu tự động nếu chưa có use case.

## 6. Agent: ba vai trò, quyền và vòng đời rõ

| Vai trò | Input | Output bắt buộc |
|---|---|---|
| Coordinator | User request, baseline, workspace constraints, kết quả trước | ExperimentPlan có hypothesis, changes, EvaluationSpec, resource/budget requirements, acceptance checks |
| Code agent | Plan, repository snapshot, dataset schema | Source diff, revision, dependency manifest, execution bundle, validation evidence |
| Analyst | Result manifest, baseline result, logs và comparison verdict | Report có observed facts, caveats, interpretation và đề xuất bước tiếp theo |

Coordinator có thể thực hiện research khi cần. Chưa thêm một agent riêng cho mọi thao tác nhỏ. Một model/runner có thể đảm nhiệm cả ba vai trò với context và tools khác nhau. Concurrency giữa các experiment có thể mở rộng độc lập với số tên agent.

Luồng mặc định:

1. API nhận request, lưu và trả `202 + request_id`.
2. Coordinator kiểm tra context. Nếu thiếu baseline/data/budget quan trọng: WAITING_USER, chỉ rõ thiếu gì; không đoán âm thầm.
3. Plan lưu lại, kiểm tra workspace policy và capabilities.
4. Code agent sửa code trong worktree/sandbox riêng từ commit đã pin.
5. Deterministic checks: parse/import phù hợp, dependency compatibility, shape/dtype tests tại phần thay đổi, data schema, smoke run, output contract.
6. Lưu code revision, diff, bundle hash và kết quả validation.
7. Scheduler chọn resource phù hợp và launch.
8. Worker monitor, ingest telemetry, collect, xác minh result manifest.
9. ComparisonService kiểm tra khả năng so sánh; Analyst lập report.
10. Team xem report, comment, rerun hoặc tạo experiment tiếp theo.

Agent sửa lỗi với giới hạn số lần và ngân sách cấu hình; ví dụ mặc định hai vòng sửa trong một task. Hết budget hoặc gặp lỗi cần credential/dataset thì dừng đúng task, lưu evidence. Không có vòng lặp sửa vô hạn và không tự mở sweep không giới hạn.

Agent task lưu role, input/output references, model/provider, prompt/template version, tool calls, token/cost summary, status và lỗi. Chain-of-thought không là dữ liệu hệ thống cần lưu. Context lấy từ baseline và kết quả đã định danh, không chuyển toàn bộ lịch sử hội thoại giữa mọi agent.

Execution services giữ quyền submit/cancel/provision. Agent nhận capability/tool scope theo nhiệm vụ; không được cấp raw provider token, quyền sửa main hoặc quyền bỏ qua budget policy. Code chạy trong môi trường thực thi cách ly phù hợp provider; một subprocess Python riêng không đủ để tuyên bố là security sandbox.

Mức tự động do workspace policy xác định:

- Soạn plan/code và CPU smoke có thể tự chạy trong budget đã cấp.
- GPU/cloud runs tự chạy khi nằm trong provider allowlist và budget đã được owner cấp.
- Thiếu quyền, vượt budget, rental mới ngoài policy, thay evaluation ngoài phạm vi cho phép hoặc thao tác xuất bản phải chuyển WAITING_USER với nội dung có thể review.

Đây là policy cho sản phẩm tương lai, không phải yêu cầu người dùng xác nhận từng thao tác nghiên cứu thường lệ.

## 7. Execution bundle và provider contract

Đơn vị giao cho provider là **RunBundle** có version/schema và hash:

- code revision/source archive;
- entrypoint: Python script hoặc notebook;
- dependency lock/environment requirements;
- input dataset/artifact bindings;
- config, EvaluationSpec và random seeds;
- output manifest contract;
- telemetry protocol version;
- resource requirements và runtime budget.

Core code của mô hình nên nằm trong module Python. Notebook orchestrate cài dependencies, load dữ liệu, gọi entrypoint và hiển thị kết quả. Notebook độc lập của người dùng vẫn có thể được nhập làm bundle; không bắt buộc refactor toàn bộ trước lần chạy đầu.

Artifact cần lưu gồm notebook/source ban đầu, diff, môi trường thực tế, notebook có output, logs, result.json, metrics summary, predictions/checkpoints theo policy và report. Mỗi artifact có kind, owner workspace, content hash, size và retention.

Hợp đồng tách theo nhu cầu client:

| Port | Hợp đồng chức năng |
|---|---|
| ComputeSubmitter | submit immutable bundle + execution intent -> handle hoặc submission-uncertain result |
| ComputeMonitor | get exact status, fetch incremental logs, collect outputs |
| ComputeController | request_cancel -> acknowledgement; không hứa đã dừng |
| ResourceInventory | capabilities, auth health, quota và active resource snapshots |
| ResourceProvisioner | acquire/release instance, chỉ cho provider có provisioning |
| TelemetryReader | đọc provider/native/log telemetry thành observation chuẩn |

Handle lưu provider/account, remote resource ID, notebook/kernel ID, exact version/session/run ID, bundle identity và provider metadata cần recovery. Notebook URL/slug là link hiển thị; không đủ làm identity cho một execution.

| Provider | Kế hoạch thực tế |
|---|---|
| Local | Runner kiểm thử, CPU smoke hoặc GPU của người dùng; opt-in và có resource limits |
| Kaggle | Bundle -> notebook/script + metadata; account được chọn cố định; bind exact version/session, theo dõi terminal status và collect output |
| SSH | Đóng gói/đồng bộ bundle, chuẩn bị môi trường, chạy job runner, checkpoint và telemetry |
| Vast.ai | Provisioner chọn/rent instance theo policy; SSH runner thực thi; quản lý export và release tài nguyên riêng |
| Colab | Đánh giá mode được hỗ trợ trước; có thể manual-assisted/export notebook hoặc runtime người dùng kiểm soát |

Không thiết kế Colab free SSH thành backend batch mặc định. FAQ chính thức giới hạn SSH/remote control và distributed worker trên runtime miễn phí không có compute unit balance dương. Cần xác minh điều kiện sử dụng cụ thể trước adapter tự động. [Colab FAQ](https://research.google.com/colaboratory/faq.html).

Vast cần phân biệt cancel job, stop instance và destroy instance. Stop còn phí storage; destroy xóa dữ liệu. Worker export artifact cần thiết trước destroy và xác minh cleanup; UI biểu diễn cleanup/cost còn mở. [Vast instance lifecycle](https://docs.vast.ai/guides/instances/manage-instances).

Provider capability mô tả accelerator/memory, batch/interactive mode, networking, artifacts, checkpoints, runtime limits và provisioning. Scheduler kiểm tra preconditions trước launch. Hợp đồng không có no-op giả cho chức năng unsupported.

## 8. Scheduler, queue và recovery

Scheduler chọn resource bằng quy tắc xác định:

1. Filter workspace/account grants và provider allowlist.
2. Filter accelerator, memory, runtime, data/network và capability requirements.
3. Filter auth health, quota, slot availability và budget.
4. Áp dụng priority và fairness theo workspace/member; trong cùng mức ưu tiên dùng FIFO.
5. Reserve slot/budget và lưu execution intent.
6. Submit; lưu handle; reconciliation lấy trạng thái thật.

Không dùng LLM để quyết định lease/quota. Account không tự đổi danh tính sau submit. Quota/account snapshot có timestamp và freshness; không xem cache là cam kết capacity. Run không đủ resource tiếp tục QUEUED với waiting reason hiển thị.

Jobs lưu attempts, available_at, lease owner/expiry, last error, idempotency key và operation state. Worker claim có lock; PostgreSQL `SKIP LOCKED` phù hợp bảng queue nhiều consumer. [PostgreSQL SELECT](https://www.postgresql.org/docs/current/sql-select.html).

Vì mỗi workspace có queue riêng, scheduler duyệt các workspace READY đang hoạt động theo round-robin, có idle backoff và giới hạn batch. Đây là lựa chọn cho team nhỏ. Nếu số DB đang hoạt động làm polling quá tải, thay dispatch ở infrastructure; không sửa experiment/run domain.

Job delivery là **at least once**. Idempotency ở API và ứng dụng giữ request/run identity. Với provider không có idempotency key, không thể hứa exactly-once launch khi response bị mất.

Khi submit timeout sau khi gửi request:

- Giữ execution intent và trạng thái submission uncertain.
- Đối chiếu exact notebook version/session, correlation/bundle identity và khoảng submit nếu provider hỗ trợ.
- Khi chưa thể xác nhận: giữ UNKNOWN health, không submit lại và không giải phóng resource như chưa có run.
- Nếu provider không cung cấp đủ bằng chứng, chuyển task cần human resolution với thông tin đã gửi.

Ưu tiên cancel/monitor hơn agent research dài. HTTP/SDK operations có timeout riêng, bounded retries cho read/idempotent operation và backoff. Circuit breaker hoặc delay theo account ngăn một account lỗi chiếm mọi worker.

State machine run đề xuất:

```text
QUEUED -> SUBMITTING -> REMOTE_QUEUED -> RUNNING -> COLLECTING -> SUCCEEDED
   |           |                |          |           |
   +-----------+----------------+----------+-----------+-> FAILED
   +-----------+----------------+----------+-> CANCEL_REQUESTED -> CANCELLED
```

Provider có thể bỏ qua REMOTE_QUEUED nếu chạy ngay. Cancel racing với completion có thể kết thúc SUCCEEDED/FAILED theo bằng chứng cuối. `observation_health=OK/STALE/UNKNOWN` và `submission_uncertain` là thông tin bổ sung; mất kết nối không tự biến run thành FAILED.

Provider báo complete thì worker chuyển COLLECTING. Chỉ SUCCEEDED sau khi thu và validate các output bắt buộc theo task contract. Thu output lỗi phải ghi rõ lỗi collection và giữ các kết quả đã có; không giả là training chưa từng chạy.

Cancel API trả CANCEL_REQUESTED; CANCELLED cần provider terminal acknowledgement. Không có log mới chỉ là telemetry stale, chưa là bằng chứng notebook bị treo. Worker restart tiếp tục monitor/collect run hiện có và reclaim job hết lease; không chạy lại training mặc định.

## 9. Telemetry, ETA và độ phản hồi

Notebook/runner phát event có `run_id`, event sequence, timestamp, stage, step/total, metrics và optional resource observations. JSON-lines có prefix cố định để collector phân biệt log thông thường. Có file spool và result manifest làm fallback.

Kênh chính cho Kaggle là telemetry trong provider logs/output, được collector chuyển thành observation. Không giả định notebook remote gọi được API localhost trên máy người dùng. Khi có central HTTPS endpoint reachable, callback có token scoped theo run, thời hạn và duplicate-event handling. Một trong hai transport được chọn theo capability; business contract không đổi.

W&B có thể nhận curves qua SDK/worker sync; lỗi W&B vẫn giữ platform telemetry và pending sync. Dashboard dùng projection trong DB. Full raw telemetry/logs là artifact; DB giữ current summary và lịch sử downsample cần cho UI. Tránh ghi một row cho mọi training step vô hạn.

ETA hiển thị theo stage và nguồn:

- Training ETA từ steps và throughput đo được, smoothing sau warm-up.
- Download/build/evaluation ETA khi có progress thực; các stage còn lại ghi unknown.
- Historical estimate chỉ dùng workload đủ tương đồng, hiển thị là estimate và confidence/sample count.
- Queue wait ETA chỉ có khi biết resource schedule; không gộp vào training ETA bằng phỏng đoán.
- Hiển thị last signal time; stale estimate không tiếp tục như đang được đo mới.

Tách vòng refresh: active run status khoảng 5–15 giây; quota khoảng 30–60 giây; history không poll mỗi run; các khoảng là cấu hình thiết kế, cần đo provider trước khi chốt. Cache theo account và coalesce refresh để một tài nguyên chỉ có một upstream request đang chạy.

Mục tiêu kiểm thử UX/performance, chưa là benchmark đạt được:

- Click phản hồi visual trong khoảng 100 ms.
- API enqueue và cached reads p95 dưới 500 ms trên môi trường team đã xác định.
- Không có dashboard read phải chờ login, cookie refresh hoặc upstream notebook logs.
- Event feed gửi cursor; reconnect có replay và fallback poll, không mất event history.
- Metrics/log updates được batch; không refetch toàn bộ dashboard cho từng dòng log.

Đo riêng API acknowledgement, queue wait, provider response, cookie recovery và output collection. Tối ưu dựa trên timing/correlation ID. Giữ connection reuse, client cache, cookie health đã có khi migrate; API nội bộ Kaggle dựa trên cookie phải nằm trong adapter có tests và fallback vì không là contract public ổn định.

## 10. GUI và teamwork

Điều hướng cấp một:

| Màn hình | Nội dung chính |
|---|---|
| Overview | Running now, requests đang lập plan, attention needed, kết quả gần nhất |
| Experiments | Ideas/variants, lịch sử run, filters cố định, comparison |
| Data | Dataset versions, splits, lineage, artifacts và quyền sử dụng |
| Compute | Accounts/resources, quota, sessions, auth health, refresh/recovery |

Workspace switcher luôn hiển thị. Team, integration và policy ở Workspace settings. Ask Agent mở request panel có baseline/data/evaluation mặc định, người dùng chỉ sửa phần khác. Không bắt người dùng đi qua nhiều màn hình để gửi một ý tưởng.

Running card có:

- idea/change summary;
- launch member, experiment revision, provider/account/GPU;
- state và stage, progress, ETA/source, last signal;
- primary metric + selected secondary metrics;
- validation scope/sample count, synthetic/external data tags;
- notes quan trọng, blocking/error reason;
- view detail và cancel.

Run detail có direct URL, mở thành panel hoặc trang; bốn tab: Results, Code & artifacts, Logs, Discussion. Baseline diff và EvaluationSpec ở Results. Activity timeline hiển thị human actions và agent/task/run events. Code artifact ban đầu và notebook có outputs đều truy cập được.

Every action có idle/pending/success/error, disable trùng, optimistic feedback khi thích hợp và persistent actionable error. Task chậm hiển thị stage/elapsed/last update thay vì spinner không có thông tin. Error gồm category, hành động khôi phục và technical detail có thể mở; không lộ secret.

Compute page giữ thao tác account đang dùng: add/connect, auth health, quota, exact active session/version, login/recovery và refresh. Default đọc snapshot; Refresh tạo job rồi trả operation ID. Không hiển thị availability xanh chỉ dựa vào cookie file còn hạn. Tách auth health, quota health, connection health và usage.

Team roles gọn: owner, member, viewer. Member chỉ dùng resources đã được grant; có thể cancel run của mình. Owner quản lý credentials/budget và cancel run workspace. Actor lấy từ session xác thực, không tin `actor_id` do browser gửi. Comments giữ tác giả và timestamp; phần kết quả đo đã chốt không bị comment sửa.

## 11. GitHub, W&B, Notion và MCP

| Nơi | Dữ liệu/quyền sở hữu |
|---|---|
| Platform DB | Research/run identity, specifications, lifecycle, summary results, comments, grants/policy |
| Artifact store | Exact bundles, source snapshots, logs, results, notebooks và outputs theo retention |
| GitHub | Source revisions, experiment branches và code review |
| W&B | Training visualizations, curves, model/data artifact views và links |
| Notion | Knowledge pages: hypotheses, quyết định, report đã tổng hợp |

W&B hỗ trợ config, metrics theo thời gian và output artifacts nên phù hợp phần tracking. Platform run ID được truyền vào để liên kết; dashboard không suy ra lifecycle bằng trạng thái W&B. [W&B experiments](https://docs.wandb.ai/models/track), [W&B artifacts](https://docs.wandb.ai/models/artifacts).

Notion sync report sau milestones/completion, có backlink tới workspace/run. API có rate limits; từ đó tôi đề xuất tránh dùng Notion làm kênh cập nhật mỗi training step. [Notion request limits](https://developers.notion.com/reference/request-limits).

Git commit immutable được chốt trước launch, kèm source archive fallback khi remote không sẵn sàng. Một experiment branch chứa các thay đổi có ý nghĩa; PR chỉ tạo khi cần review/promote thay vì một PR cho mọi smoke run. Không tự merge main. GitHub không thay thế membership trong dashboard.

Integration jobs có outbox, retry và trạng thái sync riêng. Run complete không chờ Notion hoặc GitHub API online. Chọn nơi lưu file lớn chính cho workspace; nếu W&B quản lý artifact chính thì platform manifest lưu exact version/reference và availability, không upload bản trùng không cần thiết.

MCP là client của application API, cùng quyền với người gọi. Bộ tool ban đầu đề xuất:

1. workspace_list
2. request_submit
3. request_get
4. experiments_list
5. run_get
6. run_cancel
7. experiment_compare
8. compute_status

Log/metrics/artifact summary nằm trong run_get với giới hạn output. Notebook generation đi qua request_submit hoặc attach/import bundle trong GUI/API. Credentials/login/cookie/session-resolution không là public research tools; quản trị ở Compute UI. Không dùng tool chung `execute_anything` và không duplicate logic scheduling vào MCP.

## 12. Tổ chức codebase và SOLID

```text
agent_platform/
  domain/                  # Entities, value objects, state/comparison invariants
  ports/                   # Narrow Protocols; contracts, DTOs, errors
  application/             # Research/run/data/compute use cases and policy
  agents/                  # Coordinator, code, analyst implementations
  providers/
    kaggle/                # Transport/auth mapping, exact execution lifecycle
    local/                 # Local runner
    ssh/                   # Shared remote job runner
    vast/                  # Provisioning; reuses SSH execution
  infrastructure/
    persistence/           # Catalog/workspace repositories, UoW, jobs, migrations
    artifacts/             # Filesystem and later S3-compatible
    secrets/               # Secret resolution, not application-visible values
  integrations/            # GitHub, W&B; Notion when needed
  apps/
    api/                   # HTTP/auth/SSE
    worker/                # Job dispatch, bounded executors, scheduler entrypoint
    mcp/                   # Thin API client
    bootstrap.py           # Concrete composition root
  sdk/                     # Small telemetry/result helper for workloads
  frontend/                # Existing React app, evolved by workspace workflows
  tests/                   # Domain, contract, integration, recovery, UI tests
  docs/                    # Architecture, decisions, checklists, operating notes
```

Các thư mục provider/integration tương lai chỉ được tạo khi triển khai thực tế. Cây trên là bản đồ trách nhiệm, không là yêu cầu sinh hàng loạt class/file rỗng.

Dependency rule: `apps -> application -> domain`; application tham chiếu `ports`; adapters implement ports; bootstrap chọn implementation. `ports` có thể dùng domain value objects; domain không import application/SDK/HTTP/SQL. Tránh vòng dependency khi agent contracts dùng DTO thuộc application: DTO chung phải chuyển về contract layer.

| Nguyên tắc | Áp dụng cụ thể |
|---|---|
| SRP | Planner lập kế hoạch; scheduler chọn resource; executor quản lý lifecycle; collector thu kết quả; mỗi lớp có một lý do thay đổi |
| OCP | Thêm compute/tracker/storage adapter và đăng ký ở bootstrap; không sửa domain/use case nếu semantics vẫn phù hợp |
| LSP | Provider tuân cùng semantics status/cancel/collect; unsupported capability được báo trước; contract tests chạy chung |
| ISP | Execution, inventory, provisioning, telemetry, storage, source và tracking tách contract theo client |
| DIP | Service nhận Protocol/UoW qua constructor; không import kaggle_pool, wandb, GitHub SDK hoặc SQLAlchemy |

OCP không có nghĩa không bao giờ sửa core. Requirement mới thay đổi semantics thì cần version hợp đồng/migration; không ép abstractions cũ để tuyên bố tương thích. Không tạo base class nhiều inheritance hoặc một interface khổng lồ chứa mọi thứ. Function/dataclass phù hợp thì dùng trực tiếp; không tạo interface chỉ để gọi một hàm nội bộ duy nhất.

Unit of work đảm bảo transactional use case; optimistic entity version hoặc row lock tránh poll/heartbeat/cancel ghi đè nhau. Không dùng một lock global giữ qua network call.

## 13. Những điểm của PR #1 cần thiết kế lại trước khi phát triển

PR có các phần giữ được: domain cơ bản, application services, provider wrapper, ports, telemetry concept và React foundation. Chưa thể xem nó là production architecture hoàn chỉnh.

- Runtime hiện dùng memory; jobs/events/history mất khi restart.
- Worker chạy chung vòng đời API và tuần tự poll; chậm ở một provider có thể kéo dài vòng của tất cả run.
- Kaggle status adapter chỉ dò active sessions và fallback theo notebook ref; có thể ghép nhầm version và không biết trạng thái cuối khi run rời active list.
- Executor đánh dấu RUNNING ngay khi submit trả về; response submit không chứng minh code đã thực thi.
- Cancel contract trả None và executor đánh dấu CANCELLED sau lời gọi; cần acknowledgement và terminal confirmation riêng.
- Compute inventory gọi provider trực tiếp trên đường đọc; UI delay vẫn có thể xảy ra.
- Command path hiện disabled, thiếu agent-task orchestration/recovery và result-analysis lifecycle.
- Code revision/data/evaluation chưa đủ bất biến để đảm bảo comparability và reproduction.
- Workspace DB separation, auth/RBAC, shared quota reservations, UoW và output collection chưa được triển khai.
- Actor nhận từ payload và telemetry token chưa có verification tương ứng; chưa phù hợp shared team deployment.
- Current composition root ở application import infrastructure; agent ports tham chiếu application DTO, cần chỉnh dependency direction.

Các vấn đề này là kết quả đọc code, chưa là báo cáo sự cố live. Các tests nền hiện có không chứng minh các tình huống recovery/provider/team trên đã đúng.

## 14. MVP checkpoints sau khi kiến trúc được chấp nhận

Các checkpoint xác định đầu ra và điều kiện pass, không gán số tuần. Triển khai theo IMPLEMENTATION_PLAN.md; chỉ đánh dấu hoàn thành khi có bằng chứng kiểm thử.

| Checkpoint | Deliverable và checklist acceptance | Mốc thủ công |
|---|---|---|
| M0: chốt contract | Xác định baseline/data/evaluation/budget; chốt boundaries/identity/state semantics; duyệt UX flow; ghi ADR; không có skeleton provider giả | Owner chọn workspace thử nghiệm, baseline repository và mức autonomy |
| M1: workspace bền vững | Catalog + DB/workspace; migrations; auth/RBAC team; requests/experiments/runs/comments/events/jobs; API transaction; restart giữ dữ liệu; hai workspace không rò dữ liệu | Setup PostgreSQL/host nếu máy local chưa có; team OAuth app và callback trước kiểm thử shared login |
| M2: execution vertical slice local | Import bundle hoặc baseline notebook; enqueue -> run -> collect -> report; snapshot/hash; metrics/ETA; cancellation; retry/recovery; GUI detail/history thực sự hoạt động | Chọn local environment và dữ liệu kiểm thử nếu không có fixture phù hợp |
| M3: Kaggle parity | Account inventory cache; quota/auth/recovery feedback; exact version/session; remote terminal states; artifacts; submit uncertainty; restart không duplicate; cancel phải verified | Owner cung cấp credential/login, chấp nhận data/competition access và cấp quota cho smoke run thật |
| M4: natural-language research | Coordinator/Code/Analyst; scoped tools; frozen plan/diff; bounded repair; EvaluationSpec checks; một thay đổi mô hình thật có report và baseline comparison | Chọn LLM provider/credentials, baseline model và acceptance criteria; budget được owner cấp |
| M5: team research integrations | GitHub revision/review; W&B curves/artifacts; comparison UI; shared comments; sync outage không mất results; backups/restore | OAuth/token/grants cho repo và W&B team/project; Notion chỉ nếu team quyết định dùng |
| M6: SSH và Vast | Environment runner; checkpoint/resume; provisioning policy; budget enforcement; export-before-cleanup; exact resource tracking | SSH keys/host allowlist; Vast billing, budget, image và storage policy |
| M7: mở rộng nghiên cứu | Bounded sweeps, fairness, nhiều seed, historical ETA, retrieval từ kết quả thật khi có nhu cầu; load/recovery tests theo mục tiêu đo được | Owner chọn search objective và tổng compute budget |

Tại một mốc thủ công thiếu điều kiện, task liên quan chuyển WAITING_USER và cung cấp thao tác cụ thể, output đã chuẩn bị và cách xác minh. Có thể hoàn tất phần độc lập trong checkpoint; không vượt qua điều kiện bằng fake adapter hoặc kết quả giả.

Kiểm thử bắt buộc theo semantics: exact-run identity khi nhiều version cùng notebook; lost submit response; crash trước/sau enqueue/submit/collect; cancel-completion race; heartbeat/poll race; isolation/RBAC; integration outage; missing/stale telemetry; incompatible evaluation; artifact integrity; failed Vast cleanup. Dùng provider fakes cho lỗi có kiểm soát và smoke test thật riêng sau authorization.

## 15. Các quyết định cần owner bổ sung

Kiến trúc trên có thể review đầy đủ với các giả định đã nêu. Ba thông tin ảnh hưởng cấu hình và mức tự động nhiều nhất:

1. Team dự kiến bao nhiêu người, số run đồng thời và có host luôn bật hay không?
2. Khi plan nằm trong budget đã cấp, hệ thống được tự launch GPU/cloud hay mọi full run cần review plan trước?
3. Workspace đầu tiên sẽ dùng baseline repo/notebook, dữ liệu, metric và validation protocol nào?

Khuyến nghị mặc định: team nhỏ, một host trung tâm, tự launch trong resource/budget đã cấp; request đầu tiên là một ablation nhỏ từ baseline có sẵn. Gated DeltaNet là một use case kiểm chứng pipeline sau khi có baseline tương thích, không là feature hardcode của nền tảng.
