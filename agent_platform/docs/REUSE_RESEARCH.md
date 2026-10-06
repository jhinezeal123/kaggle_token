# Nghiên cứu sản phẩm đi trước và quyết định tái sử dụng

Ngày khảo sát: **2026-10-06**, Asia/Saigon. Phạm vi theo [DESIGN_BRIEF.md](DESIGN_BRIEF.md).
Baseline repo nội bộ: **b16597527ec0710862aa5a3cb2fc1a4f94d0edc1**.

## 1. Kết luận để ra quyết định

**Quyết định hiện tại của user: fork AI Scientist/v2 và custom trực tiếp.**
Fork đã tạo: [jhinezeal123/AI-Scientist-v2](https://github.com/jhinezeal123/AI-Scientist-v2).
Kế hoạch: [CUSTOMIZATION_PLAN.md](../../../AI-Scientist-v2/docs/customization/CUSTOMIZATION_PLAN.md).
Khuyến nghị ban đầu phát triển trên repo Kaggle hiện tại đã được thay thế;
codebase Kaggle là nguồn tái sử dụng. Các phân tích component bên dưới giữ giá trị tham khảo,
không phải chỉ dẫn tiếp tục dùng kaggle_token làm nền tảng.
Trong 23 repository đã sàng lọc, chưa thấy một ứng viên đã chứng minh được toàn bộ hành trình:
Library theo project → idea của người dùng → duyệt proposal trước khi code → Codex CLI →
notebook chạy thật qua MCP Kaggle → report và lịch sử trong một GUI local.

Đây là đánh giá mức phù hợp qua tài liệu/code, không phải kết quả benchmark hay nghiệm thu tích hợp.
Khi custom fork, tái sử dụng có chọn lọc GUI, SQLite, runtime adapter, bundles và run lifecycle
từ repo Kaggle; tránh ghép hai hệ thống quản lý project/run thành hai nguồn trạng thái độc lập.

| Quyết định | Lựa chọn |
| --- | --- |
| Dùng ngay cho V0 | Adapter Codex CLI đang có; MCP Python SDK dòng v1; nbformat; SQLite và storage/UI hiện tại |
| Học rồi áp dụng một phần nhỏ | Ưu tiên workflow/journal AI Scientist/v2, đối chiếu AIDE; Open Notebook/AnythingLLM Library và context; KRun packaging/resume |
| Chỉ thêm khi V1 cần thực sự | pypdf, Docling, FTS5; adapter Claude SDK/OpenCode/ACP; một tích hợp MLflow nếu cần so sánh nhiều run |
| Nền tảng đã chọn | Fork AI Scientist/v2; custom workflow và các integration theo Brief |
| Chưa dùng làm nền tảng | OpenHands/AnythingLLM/Open Notebook/Vibe Kanban/Agent Orchestrator |
| Phải tự hoàn thiện trong app | Duyệt proposal trước code; gắn đúng tài nguyên competition; lifecycle Kaggle nhiều account; collector log; liên kết idea/run/report |

“Tự hoàn thiện” là phần nối nghiệp vụ, tận dụng service/storage sẵn có; không có nghĩa viết lại agent,
giao thức MCP, định dạng notebook, bộ trích PDF hay một experiment tracker hoàn chỉnh.

## 2. Cách nghiên cứu và giới hạn bằng chứng

Sàng lọc README, license và commit mới nhất trên default branch của 23 repo; đọc thêm các file
cốt lõi ở nhóm phù hợp nhất. Đối chiếu với code nội bộ để tìm phần trùng đã tồn tại.
Nguồn là tài liệu chính thức và repository chính chủ; các SHA trong phụ lục cố định snapshot.

Chưa cài/chạy thử các sản phẩm khảo sát, chưa gọi model, chưa chạy notebook Kaggle trong bước research.
Ngày commit cho biết snapshot, không tự chứng minh mức duy trì hay chất lượng.
Chi phí model, embedding và GPU không biến mất vì phần mềm có license permissive.
Ước lượng mức tích hợp dưới đây là nhận định thiết kế, chưa đo thời gian thực tế.

Không đọc giá trị credential. Probe read-only ở Python của shell hiện tại thấy mcp 1.28.1,
nbformat 5.10.4, pypdf 6.13.0 và SQLite 3.45.1 có FTS5. Đây chưa phải xác nhận môi trường app:
kagglesdk của shell là 0.1.30, khác 0.1.37 trong requirements-platform.

## 3. Agent implementation và điều phối

Theo định hướng user, **AI Scientist/v2 là nguồn tham khảo chính cho vòng thí nghiệm**.
Nghiên cứu sâu và quyết định adapt module cụ thể nằm trong [AI_SCIENTIST_STUDY.md](AI_SCIENTIST_STUDY.md).
V0 kết hợp vòng implement/run/feedback đơn giản của v1 với cách lưu journal/stage của v2,
giữ human approval trước code và execution Codex/MCP Kaggle của app.
Không giới hạn việc tham khảo AI Scientist ở Ideathon; journal và experiment feedback có giá trị ngay từ V0.

| Dự án | Điều đáng học/tái sử dụng | Cách áp dụng và giới hạn |
| --- | --- | --- |
| [Codex](https://github.com/openai/codex/blob/d63a9b8344cfe58bc78bbe319b560378fc8756ef/README.md) | CLI chạy non-interactive, stream sự kiện và structured output; app-server cho session/turn tương tác | V0 giữ CodexCliRuntime, không viết harness mới. App-server chỉ cân nhắc khi UI cần multi-turn/permission phong phú |
| [AIDE](https://github.com/WecoAI/aideml/blob/60b3978ddf65b71f86eb7c64506965048a1398cf/README.md) | Lưu plan/code, quan hệ phiên bản, execution output, metric và phân biệt draft/debug/improve | Học journal cho lịch sử thí nghiệm và vòng sửa lỗi có giới hạn. Không lấy toàn bộ vòng tự chọn ý tưởng/tối ưu metric làm flow mặc định |
| [OpenHands SDK](https://github.com/OpenHands/software-agent-sdk/blob/6f8c38d00e0468ac138447be905f07a8a0cd7af8/README.md) | Conversation, events, tools, confirmation policy và workspace được tách trách nhiệm | Dùng làm đối chiếu interface/events. SDK có thể chạy local; không bắt buộc Docker. Nó là một agent engine khác, không phải wrapper Codex CLI có thể thay ngay |
| [OpenCode](https://github.com/anomalyco/opencode/blob/772392050500e0ddcd2ad2193411a22a3824372f/README.md) | Harness đa provider, agent plan/build có quyền khác nhau | Ứng viên harness thứ hai, kể cả model DeepSeek khi cấu hình phù hợp. Provider/model là một lựa chọn bên trong harness, không đồng nghĩa một harness riêng |
| [Aider](https://github.com/Aider-AI/aider/blob/5dc9490bb35f9729ef2c95d00a19ccd30c26339c/README.md) | Repo context, chỉnh code, chạy kiểm tra và vòng phản hồi trong Git | Học giới hạn context và sửa lỗi theo test. Không thay được Library và Kaggle lifecycle; vẫn phải kiểm tra model/auth phù hợp |
| [Claude Agent SDK Python](https://github.com/anthropics/claude-agent-sdk-python/blob/7bb2753754c9725bccc972a5530ae8d572921658/README.md) | SDK native để stream message, duy trì client, interrupt và quản lý quyền tool | Sau V0 có thể làm ClaudeAdapter nhỏ thay vì tự phân tích terminal. SDK có license MIT; quyền truy cập model/account cần kiểm riêng |
| [ACP Python SDK](https://github.com/agentclientprotocol/python-sdk/blob/9d07d7871ef4b220b8507e15fc4b1560f0950a64/README.md) và [Codex ACP](https://github.com/agentclientprotocol/codex-acp/blob/ca1d97173ad37b471d5a4e5847725a4657d34e29/README.md) | Client/agent qua stdio, session/progress/permission; bridge Codex dùng app-server | Hữu ích khi nhiều harness dùng ACP. V0 chưa cần thêm bridge TypeScript; giữ AgentRuntime. ACP nối app với agent, MCP nối agent/app với tools |
| [Vibe Kanban](https://github.com/BloopAI/vibe-kanban/blob/d5cbb5380fa0b32e98ef9b8d987f63decce4be3a/README.md) | Executor theo harness, normalize event/log, GUI giám sát công việc | Học contract và UX; README hiện thông báo sunsetting, nên không chọn làm dependency cốt lõi |
| [Agent Orchestrator](https://github.com/OrchestratorInc/agent-orchestrator/blob/9a1cb73134ac4f994efb1cd944ea1c17309708d8/README.md) | Desktop UI điều phối coding agents/worktrees, trạng thái công việc và chỗ cần người dùng | Tham khảo UI cá nhân rồi team. Điều phối coding worker chưa thay cho quản lý thí nghiệm ML/Kaggle của mình |
| [AI Scientist](https://github.com/SakanaAI/AI-Scientist/blob/1de1dbc1f4ee2c5f61e9c94348d55eb51d7fa2eb/README.md) / [v2](https://github.com/SakanaAI/AI-Scientist-v2/blob/96bd51617cfdbb494a9fc283af00fe090edfae48/README.md) | Ideation, experiments, phản hồi và viết báo cáo; v2 có tree search | Có thể đánh giá tái sử dụng module cho thí nghiệm cá nhân nếu tuân thủ license. Không loại vì license riêng; việc chưa lấy whole stack cho V0 chủ yếu do scope, model/runtime và công tích hợp |

### 3.1. Ba bài học cần áp dụng

1. **Đặt phê duyệt ở ranh giới nghiệp vụ.** OpenCode plan/build và quyền tool chỉ giúp giới hạn thao tác;
   app vẫn phải lưu phiên bản proposal đã được người dùng duyệt trước khi gọi coder.
   Nếu sửa đổi ý tưởng, split hoặc mục tiêu đánh giá ngoài phạm vi đã duyệt, cần proposal mới.
   Sửa lỗi triển khai trong phạm vi có thể tự động với số lần thử và thời gian giới hạn.
2. **Lưu bằng chứng thí nghiệm, không chỉ transcript.** [AIDE journal](https://github.com/WecoAI/aideml/blob/60b3978ddf65b71f86eb7c64506965048a1398cf/aide/journal.py)
   gắn code/plan với parent, output, metric và lỗi. App có thể áp dụng bằng các bảng/run hiện có:
   mục đích, proposal version, bundle hash, data/split/seed, parent run, kết quả và lý do sửa.
   Không cần triển khai cây tìm kiếm tự động cho V0.
3. **Chuẩn hóa event tại adapter.** [Executor contract](https://github.com/BloopAI/vibe-kanban/blob/d5cbb5380fa0b32e98ef9b8d987f63decce4be3a/crates/executors/src/executors/mod.rs)
   là tham khảo cho spawn/follow-up/log normalization. AgentRuntime nội bộ đã là ranh giới tương đương
   AgentPort mà user muốn; chỉ thêm capability thực sự cần, tránh dựng port thứ hai trùng trách nhiệm.

Codex official hỗ trợ [exec với JSONL và output schema](https://learn.chatgpt.com/docs/non-interactive-mode);
[app-server](https://learn.chatgpt.com/docs/app-server) phục vụ tích hợp có session và tương tác phong phú hơn.
V0 ưu tiên exec qua adapter hiện tại. Schema giúp kiểm hình dạng proposal/output, không chứng minh
code đúng ý tưởng hay không data leak. Permission của harness cũng không thay human approval trong GUI.

[Claude client](https://github.com/anthropics/claude-agent-sdk-python/blob/7bb2753754c9725bccc972a5530ae8d572921658/src/claude_agent_sdk/client.py) có lifecycle/interrupt;
[option types](https://github.com/anthropics/claude-agent-sdk-python/blob/7bb2753754c9725bccc972a5530ae8d572921658/src/claude_agent_sdk/types.py) cần đọc đúng:
allowed_tools là cấu hình quyền tự cho phép, không phải cách bảo đảm agent chỉ có từng đó tool.
Nếu làm pha planning read-only, phải kiểm chứng permission/disallowed tools thực tế.

## 4. Project Library, paper và tìm kiếm

| Dự án/thành phần | Điều đáng học/tái sử dụng | Quyết định |
| --- | --- | --- |
| [Open Notebook](https://github.com/lfnovo/open-notebook/blob/a0f6f3081ae06328f0a451b3a3ef2959ca25721d/README.md) | Notebook/Source/Note, chọn source làm context, ingestion và retrieval | Học domain/UI. Đây là notebook tri thức, không phải môi trường thực thi Jupyter. Không đem cả SurrealDB/backend vào V0 |
| [AnythingLLM](https://github.com/Mintplex-Labs/anything-llm/blob/ead123f07befc7167d05f160dade56aed5fa7c10/README.md) | Workspace documents, ingestion, retrieval và citation; local/cloud model options | Học tách tài liệu gốc, trạng thái xử lý và kết quả tìm kiếm có nguồn. Whole app thêm backend/state và cấu hình model/embedding |
| [pypdf](https://github.com/py-pdf/pypdf/blob/7e25ccb60bb6721df6d563e64ffe03d3b519d755/README.md) | Trích text PDF bằng Python | Ưu tiên PDF có text ở V1. Không có OCR; phải kiểm chứng các trang công thức/bảng trước khi agent dùng |
| [Docling](https://github.com/docling-project/docling/blob/d15cf10c26cf33c54ef2779a1fd9d4e3066d07e0/README.md) | Chuyển tài liệu có layout/bảng/OCR sang nội dung có cấu trúc | Dùng converter khi pypdf không đủ. Tải model và runtime nặng hơn, trì hoãn khỏi V0; license code và model weights cần xem riêng |
| [SQLite FTS5](https://sqlite.org/fts5.html) | MATCH, ranking và snippet/highlight | Tái sử dụng lexical retrieval trước embedding nếu cần. FTS5 không phải semantic search và không tự giải quyết mọi truy vấn tiếng Việt |

[Open Notebook domain](https://github.com/lfnovo/open-notebook/blob/a0f6f3081ae06328f0a451b3a3ef2959ca25721d/open_notebook/domain/notebook.py)
tách nguồn/ghi chú và xây context từ nội dung được chọn.
[Compose chính thức](https://github.com/lfnovo/open-notebook/blob/a0f6f3081ae06328f0a451b3a3ef2959ca25721d/docker-compose.yml) có SurrealDB và app;
đó là lý do ghép nguyên hệ thống chưa hợp timebox hiện tại.
[AnythingLLM document model](https://github.com/Mintplex-Labs/anything-llm/blob/ead123f07befc7167d05f160dade56aed5fa7c10/server/models/documents.js)
là một nguồn đối chiếu cho metadata và liên kết tài liệu với workspace.

**Thiết kế nhỏ nên áp dụng:** LibraryItem thuộc một project, có type/title/source URI,
nội dung text hoặc file reference, ngày import và trạng thái xử lý.
Dataset lớn lưu reference và metadata, không nhét binary vào SQLite.
Context gửi agent ghi rõ nguồn nào đã được đọc và nguồn nào chỉ là link chưa truy cập được.
Không đánh dấu “đã hiểu paper” chỉ vì đã lưu URL.

V0 chỉ cần import text đề bài và link dataset, chọn nguồn để đi vào proposal.
V1 bổ sung PDF → text/chunk → full-text → retrieval có source/page/chunk.
Chỉ thêm embedding/hybrid/reranker sau khi bộ truy vấn thật chỉ ra tìm lexical chưa đủ;
ưu tiên thử local model nếu tài nguyên đáp ứng, không mặc định phát sinh API trả phí.
Học cách grounding/citation từ các sản phẩm trên; không cần lấy cả framework RAG.
[pypdf giải thích giới hạn trích text và OCR](https://pypdf.readthedocs.io/en/stable/user/extract-text.html).

## 5. Theo dõi thí nghiệm, notebook và Kaggle

| Dự án/thành phần | Giá trị | Quyết định |
| --- | --- | --- |
| [MLflow Tracking](https://mlflow.org/docs/latest/ml/tracking/) | Params, metrics, artifacts, search và so sánh run; có thể lưu local không cần server riêng | V0 học model dữ liệu, xuất artifacts đơn giản. V1 chỉ thêm một adapter khi khả năng so sánh hiện tại không đủ; không thay authority của Kaggle lifecycle |
| [Aim](https://github.com/aimhubio/aim/blob/6e098e38065364c76b2bb7c028f266e53b647642/README.md) | UI quan sát/so sánh curves, grouping và query theo params | Tham khảo UX hoặc lựa chọn thay MLflow nếu hợp môi trường. Chưa cài cả hai tracker để dùng cá nhân |
| [KRun](https://github.com/nhminh107/KRun-PyProjectOnKaggle/blob/b1dae46a39d568ee0e722345e974e613ae21a549/README.md) | Đóng gói project local thành workload Kaggle, job record, resume theo dõi và download artifacts | Có thể học/tách phần packaging nếu code nội bộ thiếu. Không thay multi-account manager đang có |
| [Kaggle CLI chính thức](https://github.com/Kaggle/kaggle-cli/blob/51b64b0fba360f97298178893010fe02c8da0519/README.md) | Push/status/output và metadata kernel | Dùng nguồn chính thức đối chiếu khả năng và thu artifacts. Tránh tự viết wire protocol; không đồng nhất metadata CLI với proto kagglesdk |
| [nbformat](https://github.com/jupyter/nbformat/blob/4346f97c9d435f41ddfe76d28758b23796fdcf5a/README.md) | Tạo cells/notebook và kiểm schema | Tái sử dụng V0 thay vì ghép JSON notebook bằng tay. Validate format chỉ là bước đầu, vẫn phải chạy thật |
| [MCP Python SDK](https://github.com/modelcontextprotocol/python-sdk/blob/91941ed4d3985d59def99e090baa3f880c626cc8/README.md) | ClientSession và stdio transport ở dòng v1 | Dùng SDK đã có, quản lý lifecycle session tập trung. Repo main hiện mô tả v2, không lấy sample v2 áp vào dependency mcp<2 |

### 5.1. KRun không giải quyết sẵn hai vấn đề hiện tại

[Packaging](https://github.com/nhminh107/KRun-PyProjectOnKaggle/blob/b1dae46a39d568ee0e722345e974e613ae21a549/krun/packaging.py) đáng học cách chuẩn bị workspace/archive.
Nhưng [kernel metadata](https://github.com/nhminh107/KRun-PyProjectOnKaggle/blob/b1dae46a39d568ee0e722345e974e613ae21a549/krun/kaggle.py) trong snapshot
đặt competition_sources rỗng. Không thể coi nó là đường chạy competition đã hoàn chỉnh.

[Monitor loop](https://github.com/nhminh107/KRun-PyProjectOnKaggle/blob/b1dae46a39d568ee0e722345e974e613ae21a549/krun/cli.py)
gọi client.logs mỗi vòng, so sánh chuỗi đầy đủ rồi chỉ in suffix.
Đó là delta ở hiển thị, chưa giảm tải log từ upstream.
Tối ưu cần cho repo mình là collector/cache chung theo session, cursor cho client và tránh nhiều người gọi
tạo nhiều stream/poll giống nhau. Nếu upstream replay toàn bộ snapshot, báo rõ giới hạn đó.
Đo số request, byte nhận upstream, byte trả client và latency trước/sau bằng một run nhỏ;
không tuyên bố giảm băng thông upstream chỉ vì response gửi GUI ngắn hơn.

### 5.2. Metrics là dữ liệu đo, lifecycle là trạng thái thực thi

V0 để notebook ghi metrics theo step/epoch, config và report vào artifacts; GUI đọc artifacts sau run,
và có thể cập nhật curve trong run nếu đường log đã hỗ trợ.
Không mở tracking server local ra internet chỉ để Kaggle ghi trực tiếp.
MLflow/Aim về sau có thể nhận dữ liệu đã thu; metric absence không có nghĩa run thành công/thất bại.

ETA dựa trên các bước đã đo và tổng bước biết được; có thể hiển thị “chưa đủ dữ liệu”.
Training metric phải gắn split/seed/data version; score tốt chưa chứng minh không leak.
Paper reproduction cũng cần đối chiếu giả thiết/implementation với nguồn, không chỉ notebook chạy xong.

MCP SDK dòng v1 phù hợp dependency hiện tại:
[README v1.28.1](https://github.com/modelcontextprotocol/python-sdk/blob/777b8d06710c140e3606b0d4598e2aa48546c266/README.md)
và [stdio client](https://github.com/modelcontextprotocol/python-sdk/blob/777b8d06710c140e3606b0d4598e2aa48546c266/src/mcp/client/stdio/__init__.py).
Pin này là nguồn nghiên cứu, chưa phải quyết định tự nâng dependency của app.

## 6. Áp dụng vào codebase hiện tại

| Nhu cầu | Đã có để dùng lại | Phần phải hoàn thiện | Tham khảo |
| --- | --- | --- | --- |
| AgentPort | [AgentRuntime](../ports/agent_runtime.py), [CodexCliRuntime](../infrastructure/agent_runtime.py) | Context Library, proposal contract và pha approval trước coder | Codex; ACP/Claude SDK cho V1 |
| Idea → proposal → code | [Research service](../application/research_service.py) đã gọi planner/coder/checker/analyst | Hiện planner và coder nằm trong cùng flow; phải tách trước-code approval, không chỉ approve chạy | OpenCode plan/build; AIDE journal |
| Notebook/Kaggle | [Notebook environment](../infrastructure/kaggle_notebook_env.py), [MCP cũ](../../mcp_server.py), [pool](../../kaggle_pool.py) | Mount competition đúng, route V0 qua MCP cũ, thu output thật, giữ identity/run liên kết | nbformat; Kaggle CLI; KRun |
| Logs | Cursor/cache logic ở notebook adapter; pool có log stream | Collector chung, client delta và kiểm chứng replay/upstream cost | KRun là ví dụ giới hạn của cắt suffix |
| Library/search | Workspace SQLite, catalog và GUI | LibraryItem/selected sources; PDF/retrieval V1 | Open Notebook; AnythingLLM; pypdf/FTS5 |
| Run history/report | Jobs/runs/events, bundles và storage hiện có | Gắn purpose/proposal/data/metrics/report, restart không submit lại | AIDE; MLflow/Aim |

Cụ thể ở snapshot nội bộ: nghiên cứu runtime bắt đầu quanh research_service.py:776;
CodexCliRuntime ở infrastructure/agent_runtime.py:133;
metadata submit trong kaggle_notebook_env.py đang có dataset_data_sources và competition_data_sources rỗng.
Các điểm này là vị trí cần kiểm tra khi triển khai, không phải bằng chứng chúng đã được sửa.

## 7. Quyết định V0 và tiêu chí kiểm chứng

Giữ [timebox V0 trong roadmap](COMPLETION_ROADMAP.md). Research này chọn hướng;
fork đã được tạo theo lựa chọn user; không bắt cài mọi thư viện đã khảo sát.

| Lựa chọn cần chốt trong triển khai | Bằng chứng tối thiểu để chấp nhận | Tiêu chí Brief |
| --- | --- | --- |
| Codex exec qua adapter hiện có | Proposal parse được; chưa duyệt thì coder không chạy; sau duyệt tạo notebook đúng scope | MVP-02, MVP-03 |
| Library nhỏ trong SQLite | Import đề bài/link từ GUI, restart giữ nguyên; proposal dùng đúng source của project | MVP-01, MVP-08 |
| nbformat + MCP SDK v1 + MCP Kaggle cũ | Notebook validate; competition mount được; một run thật đạt terminal success và thu artifacts | MVP-03, MVP-04 |
| Collector/cursor logs | Hai lần gọi liên tiếp không lặp/mất dòng; GUI không treo; phân biệt rõ mức giảm tải client/upstream | MVP-05 |
| Artifacts/metrics trong storage hiện tại | Loss curve lấy từ dữ liệu đo nếu có; report chỉ ra run/artifact; restart không submit trùng | MVP-06, MVP-07 |

Trong S0, kiểm phiên bản/runtime thực của app, Codex auth/profile và readiness của một account Kaggle.
Đọc competition rules/data/evaluation từ nguồn truy cập được trước khi chọn split/metric:
[soil-grain-size-from-photos](https://www.kaggle.com/competitions/soil-grain-size-from-photos).
Web công khai trong khảo sát chưa cung cấp đủ nội dung động để xác nhận schema/metric/rules;
chưa được giả định quyền mount hoặc cấu trúc dataset.
Nếu phát hiện block, báo block và scope thực tế, không dùng synthetic run để ghi đạt MVP.

## 8. Thứ tự tái sử dụng sau V0

1. Dùng cá nhân vài hành trình thật để xác định phần còn thiếu: Library/retrieval, history/compare,
   chất lượng proposal, debugging và context khi nghiên cứu paper.
2. Paper text PDF dùng pypdf trước; Docling cho nguồn khó nếu chất lượng trích thực tế yêu cầu.
   Retrieval bắt đầu metadata/full-text có provenance, rồi đo nhu cầu semantic search.
3. Chọn đúng một harness thứ hai: Claude SDK hoặc OpenCode; nếu cần interoperability ACP,
   dùng SDK/bridge được duy trì thay vì viết giao thức. Không triển khai tất cả cùng lúc.
4. Nếu compare run trong app thiếu, chọn một tích hợp MLflow hoặc Aim; giữ project/run ID và
   kết quả canonical trong app, tránh split-brain giữa hai tracker.
5. Ideathon mặc định tắt, nghiên cứu AIDE/AI Scientist như workflow; người dùng vẫn quyết định proposal.
6. Chỉ sau cá nhân thành công mới mở shared workspace/team 3–4; tham khảo UX supervision của
   Agent Orchestrator, không đưa orchestration nhiều worker vào V0.

## 9. License, trạng thái duy trì và snapshot nguồn

License dưới đây được đối chiếu file của snapshot, không chỉ nhãn GitHub.
Nếu lấy code về sau, giữ license/attribution/NOTICE theo điều khoản của nguồn.
Research hiện chỉ tạo tài liệu, chưa vendor hoặc copy code bên thứ ba vào sản phẩm.

Ba điểm ảnh hưởng lựa chọn:
- Vibe Kanban có thông báo sunsetting dù repository chưa archived.
- AI Scientist/v2 dùng **AI Scientist Source Code License v1.0, December 2025**, có điều kiện riêng,
  gồm disclosure khi tạo/phổ biến manuscript/paper/report bằng hệ thống đó. Không xếp chung nhóm
  license permissive. Điều này không tự cấm tái sử dụng cho mục đích cá nhân.
- zed-industries/codex-acp đã archived và README chỉ sang agentclientprotocol/codex-acp;
  không chọn repo/package cũ cho adapter mới.

**Làm rõ theo use case cá nhân của user:** hai file license tại snapshot có cùng nội dung.
Điều 2 cho phép sao chép, sửa và phân phối không thu royalty; không có điều khoản chỉ cho
phi thương mại. Với thí nghiệm ML về ảnh đất, chưa thấy xung đột với các giới hạn mục đích ở 3.2.
Tuy nhiên, 3.2(e) áp dụng cả khi tạo manuscript/paper/technical report, không chỉ khi công bố:
nếu AI Scientist tạo report nội bộ thì vẫn ghi rõ việc sử dụng hệ thống đó ở vị trí dễ thấy.
Phân phối code cần kèm đầy đủ license (3.1); nếu có thỏa thuận điều chỉnh sử dụng/phân phối,
phải đưa các hạn chế 3.2 vào thỏa thuận theo 3.3. Đây là đối chiếu văn bản với nhu cầu đã nêu,
không phải xác nhận cho mọi code/module hoặc mọi mục đích sử dụng tương lai.
Lựa chọn fork của user thay đánh giá tích hợp ban đầu; kiểm dependencies và chất lượng
trên workflow thực tế, không coi toàn bộ upstream đã sẵn dùng trong môi trường Codex/Kaggle.

Bảng sau ghi commit gần nhất trên default branch tại thời điểm khảo sát; các link README/license
được pin cùng commit. Nó không phải bảng phiên bản release nên không dùng SHA để tự nâng dependency.

| Repository / README | Commit | Ngày commit UTC | License tại snapshot | Ghi chú |
| --- | --- | --- | --- | --- |
| [openai/codex](https://github.com/openai/codex/blob/d63a9b8344cfe58bc78bbe319b560378fc8756ef/README.md) | [d63a9b83](https://github.com/openai/codex/commit/d63a9b8344cfe58bc78bbe319b560378fc8756ef) | 2026-10-06 | [Apache-2.0](https://github.com/openai/codex/blob/d63a9b8344cfe58bc78bbe319b560378fc8756ef/LICENSE) | — |
| [BloopAI/vibe-kanban](https://github.com/BloopAI/vibe-kanban/blob/d5cbb5380fa0b32e98ef9b8d987f63decce4be3a/README.md) | [d5cbb538](https://github.com/BloopAI/vibe-kanban/commit/d5cbb5380fa0b32e98ef9b8d987f63decce4be3a) | 2026-09-19 | [Apache-2.0](https://github.com/BloopAI/vibe-kanban/blob/d5cbb5380fa0b32e98ef9b8d987f63decce4be3a/LICENSE) | README: sunsetting |
| [WecoAI/aideml](https://github.com/WecoAI/aideml/blob/60b3978ddf65b71f86eb7c64506965048a1398cf/README.md) | [60b3978d](https://github.com/WecoAI/aideml/commit/60b3978ddf65b71f86eb7c64506965048a1398cf) | 2026-09-03 | [MIT](https://github.com/WecoAI/aideml/blob/60b3978ddf65b71f86eb7c64506965048a1398cf/LICENSE) | — |
| [SakanaAI/AI-Scientist](https://github.com/SakanaAI/AI-Scientist/blob/1de1dbc1f4ee2c5f61e9c94348d55eb51d7fa2eb/README.md) | [1de1dbc1](https://github.com/SakanaAI/AI-Scientist/commit/1de1dbc1f4ee2c5f61e9c94348d55eb51d7fa2eb) | 2025-12-19 | [Custom AI Scientist v1.0](https://github.com/SakanaAI/AI-Scientist/blob/1de1dbc1f4ee2c5f61e9c94348d55eb51d7fa2eb/LICENSE) | — |
| [SakanaAI/AI-Scientist-v2](https://github.com/SakanaAI/AI-Scientist-v2/blob/96bd51617cfdbb494a9fc283af00fe090edfae48/README.md) | [96bd5161](https://github.com/SakanaAI/AI-Scientist-v2/commit/96bd51617cfdbb494a9fc283af00fe090edfae48) | 2025-12-19 | [Custom AI Scientist v1.0](https://github.com/SakanaAI/AI-Scientist-v2/blob/96bd51617cfdbb494a9fc283af00fe090edfae48/LICENSE) | — |
| [OpenHands/software-agent-sdk](https://github.com/OpenHands/software-agent-sdk/blob/6f8c38d00e0468ac138447be905f07a8a0cd7af8/README.md) | [6f8c38d0](https://github.com/OpenHands/software-agent-sdk/commit/6f8c38d00e0468ac138447be905f07a8a0cd7af8) | 2026-10-06 | [MIT](https://github.com/OpenHands/software-agent-sdk/blob/6f8c38d00e0468ac138447be905f07a8a0cd7af8/LICENSE) | — |
| [anomalyco/opencode](https://github.com/anomalyco/opencode/blob/772392050500e0ddcd2ad2193411a22a3824372f/README.md) | [77239205](https://github.com/anomalyco/opencode/commit/772392050500e0ddcd2ad2193411a22a3824372f) | 2026-10-05 | [MIT](https://github.com/anomalyco/opencode/blob/772392050500e0ddcd2ad2193411a22a3824372f/LICENSE) | — |
| [Aider-AI/aider](https://github.com/Aider-AI/aider/blob/5dc9490bb35f9729ef2c95d00a19ccd30c26339c/README.md) | [5dc9490b](https://github.com/Aider-AI/aider/commit/5dc9490bb35f9729ef2c95d00a19ccd30c26339c) | 2026-05-22 | [Apache-2.0](https://github.com/Aider-AI/aider/blob/5dc9490bb35f9729ef2c95d00a19ccd30c26339c/LICENSE.txt) | — |
| [Mintplex-Labs/anything-llm](https://github.com/Mintplex-Labs/anything-llm/blob/ead123f07befc7167d05f160dade56aed5fa7c10/README.md) | [ead123f0](https://github.com/Mintplex-Labs/anything-llm/commit/ead123f07befc7167d05f160dade56aed5fa7c10) | 2026-10-05 | [MIT](https://github.com/Mintplex-Labs/anything-llm/blob/ead123f07befc7167d05f160dade56aed5fa7c10/LICENSE) | — |
| [lfnovo/open-notebook](https://github.com/lfnovo/open-notebook/blob/a0f6f3081ae06328f0a451b3a3ef2959ca25721d/README.md) | [a0f6f308](https://github.com/lfnovo/open-notebook/commit/a0f6f3081ae06328f0a451b3a3ef2959ca25721d) | 2026-10-05 | [MIT](https://github.com/lfnovo/open-notebook/blob/a0f6f3081ae06328f0a451b3a3ef2959ca25721d/LICENSE) | — |
| [docling-project/docling](https://github.com/docling-project/docling/blob/d15cf10c26cf33c54ef2779a1fd9d4e3066d07e0/README.md) | [d15cf10c](https://github.com/docling-project/docling/commit/d15cf10c26cf33c54ef2779a1fd9d4e3066d07e0) | 2026-10-05 | [MIT](https://github.com/docling-project/docling/blob/d15cf10c26cf33c54ef2779a1fd9d4e3066d07e0/LICENSE) | — |
| [py-pdf/pypdf](https://github.com/py-pdf/pypdf/blob/7e25ccb60bb6721df6d563e64ffe03d3b519d755/README.md) | [7e25ccb6](https://github.com/py-pdf/pypdf/commit/7e25ccb60bb6721df6d563e64ffe03d3b519d755) | 2026-10-05 | [BSD-3-Clause (đọc file)](https://github.com/py-pdf/pypdf/blob/7e25ccb60bb6721df6d563e64ffe03d3b519d755/LICENSE) | — |
| [aimhubio/aim](https://github.com/aimhubio/aim/blob/6e098e38065364c76b2bb7c028f266e53b647642/README.md) | [6e098e38](https://github.com/aimhubio/aim/commit/6e098e38065364c76b2bb7c028f266e53b647642) | 2025-12-31 | [Apache-2.0](https://github.com/aimhubio/aim/blob/6e098e38065364c76b2bb7c028f266e53b647642/LICENSE) | — |
| [mlflow/mlflow](https://github.com/mlflow/mlflow/blob/f0b891df6fbcfe600b7a5c854e1063afda962d13/README.md) | [f0b891df](https://github.com/mlflow/mlflow/commit/f0b891df6fbcfe600b7a5c854e1063afda962d13) | 2026-10-06 | [Apache-2.0](https://github.com/mlflow/mlflow/blob/f0b891df6fbcfe600b7a5c854e1063afda962d13/LICENSE.txt) | — |
| [modelcontextprotocol/python-sdk](https://github.com/modelcontextprotocol/python-sdk/blob/91941ed4d3985d59def99e090baa3f880c626cc8/README.md) | [91941ed4](https://github.com/modelcontextprotocol/python-sdk/commit/91941ed4d3985d59def99e090baa3f880c626cc8) | 2026-10-05 | [MIT](https://github.com/modelcontextprotocol/python-sdk/blob/91941ed4d3985d59def99e090baa3f880c626cc8/LICENSE) | Main v2; app cần dòng v1 |
| [jupyter/nbformat](https://github.com/jupyter/nbformat/blob/4346f97c9d435f41ddfe76d28758b23796fdcf5a/README.md) | [4346f97c](https://github.com/jupyter/nbformat/commit/4346f97c9d435f41ddfe76d28758b23796fdcf5a) | 2026-08-24 | [BSD-3-Clause](https://github.com/jupyter/nbformat/blob/4346f97c9d435f41ddfe76d28758b23796fdcf5a/LICENSE) | — |
| [Kaggle/kaggle-cli](https://github.com/Kaggle/kaggle-cli/blob/51b64b0fba360f97298178893010fe02c8da0519/README.md) | [51b64b0f](https://github.com/Kaggle/kaggle-cli/commit/51b64b0fba360f97298178893010fe02c8da0519) | 2026-10-05 | [Apache-2.0](https://github.com/Kaggle/kaggle-cli/blob/51b64b0fba360f97298178893010fe02c8da0519/LICENSE.txt) | kaggle-api redirect về repo này |
| [nhminh107/KRun-PyProjectOnKaggle](https://github.com/nhminh107/KRun-PyProjectOnKaggle/blob/b1dae46a39d568ee0e722345e974e613ae21a549/README.md) | [b1dae46a](https://github.com/nhminh107/KRun-PyProjectOnKaggle/commit/b1dae46a39d568ee0e722345e974e613ae21a549) | 2026-10-01 | [MIT](https://github.com/nhminh107/KRun-PyProjectOnKaggle/blob/b1dae46a39d568ee0e722345e974e613ae21a549/LICENSE) | — |
| [agentclientprotocol/python-sdk](https://github.com/agentclientprotocol/python-sdk/blob/9d07d7871ef4b220b8507e15fc4b1560f0950a64/README.md) | [9d07d787](https://github.com/agentclientprotocol/python-sdk/commit/9d07d7871ef4b220b8507e15fc4b1560f0950a64) | 2026-09-21 | [Apache-2.0](https://github.com/agentclientprotocol/python-sdk/blob/9d07d7871ef4b220b8507e15fc4b1560f0950a64/LICENSE) | — |
| [zed-industries/codex-acp](https://github.com/zed-industries/codex-acp/blob/296069e841634cd4bb9bc4515602d836e49231ec/README.md) | [296069e8](https://github.com/zed-industries/codex-acp/commit/296069e841634cd4bb9bc4515602d836e49231ec) | 2026-07-22 | [Apache-2.0 (đọc file)](https://github.com/zed-industries/codex-acp/blob/296069e841634cd4bb9bc4515602d836e49231ec/LICENSE) | Archived; đã chuyển repo |
| [agentclientprotocol/codex-acp](https://github.com/agentclientprotocol/codex-acp/blob/ca1d97173ad37b471d5a4e5847725a4657d34e29/README.md) | [ca1d9717](https://github.com/agentclientprotocol/codex-acp/commit/ca1d97173ad37b471d5a4e5847725a4657d34e29) | 2026-10-02 | [Apache-2.0 (đọc file)](https://github.com/agentclientprotocol/codex-acp/blob/ca1d97173ad37b471d5a4e5847725a4657d34e29/LICENSE) | — |
| [OrchestratorInc/agent-orchestrator](https://github.com/OrchestratorInc/agent-orchestrator/blob/9a1cb73134ac4f994efb1cd944ea1c17309708d8/README.md) | [9a1cb731](https://github.com/OrchestratorInc/agent-orchestrator/commit/9a1cb73134ac4f994efb1cd944ea1c17309708d8) | 2026-10-06 | [Apache-2.0](https://github.com/OrchestratorInc/agent-orchestrator/blob/9a1cb73134ac4f994efb1cd944ea1c17309708d8/LICENSE) | Untrivial-ai redirect về repo này |
| [anthropics/claude-agent-sdk-python](https://github.com/anthropics/claude-agent-sdk-python/blob/7bb2753754c9725bccc972a5530ae8d572921658/README.md) | [7bb27537](https://github.com/anthropics/claude-agent-sdk-python/commit/7bb2753754c9725bccc972a5530ae8d572921658) | 2026-10-05 | [MIT](https://github.com/anthropics/claude-agent-sdk-python/blob/7bb2753754c9725bccc972a5530ae8d572921658/LICENSE) | — |

Nguồn khảo sát trước của repo: [RUNTIME_AND_INTEGRATIONS.md](RUNTIME_AND_INTEGRATIONS.md).
Bản nghiên cứu này bổ sung snapshot hiện tại, license và quyết định phù hợp Design Brief mới;
không đổi trạng thái nghiệm thu của tài liệu cũ.
