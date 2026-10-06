# AI Scientist/v2 — nguồn tham khảo chính cho vòng thí nghiệm

Ngày: **2026-10-06**, Asia/Saigon.
Theo định hướng user: tham khảo sâu AI Scientist vì tinh thần gần General Implementation Agent.
Phạm vi vẫn theo [DESIGN_BRIEF.md](DESIGN_BRIEF.md): cá nhân trước, proposal được duyệt trước code,
Codex CLI và Kaggle MCP cho lần sử dụng đầu tiên dưới 8 giờ.

## 1. Thay đổi kết luận nghiên cứu

**User đã chọn fork AI Scientist/v2 làm nền tảng và custom trực tiếp.**
Fork: [jhinezeal123/AI-Scientist-v2](https://github.com/jhinezeal123/AI-Scientist-v2).
Kế hoạch: [CUSTOMIZATION_PLAN.md](../../../AI-Scientist-v2/docs/customization/CUSTOMIZATION_PLAN.md).
Nhận định trước đó chỉ tham khảo/adapt từng phần được thay bằng quyết định phát triển trên fork.
Các điểm cần điều chỉnh trong workflow bên dưới vẫn áp dụng, đặc biệt human approval và Kaggle execution.

Trong các nguồn đã khảo sát, họ AI Scientist gần định hướng của user ở việc biến hypothesis thành
thí nghiệm có code, kết quả, phân tích và bước tiếp theo. Đây là nhận định về mức phù hợp.
Sản phẩm của mình bổ sung Library theo project, GUI hằng ngày, approval-before-code và Kaggle execution;
đồng thời giữ người dùng quyết định hướng nghiên cứu, Ideathon mặc định tắt.

Nguồn cố định: AI Scientist v1 **1de1dbc1f4ee2c5f61e9c94348d55eb51d7fa2eb**, v2 **96bd51617cfdbb494a9fc283af00fe090edfae48**.
Đã tải 16 file code/config/dependencies, đọc các entrypoint và phần lõi liên quan.
Chỉ phân tích tĩnh; chưa chạy upstream, model hay GPU; chưa chứng minh module có thể import nguyên trạng.

## 2. V1 và v2 đóng góp khác nhau

| Nguồn | Cách làm đã đọc | Điều áp dụng |
| --- | --- | --- |
| [V1 experiment loop](https://github.com/SakanaAI/AI-Scientist/blob/1de1dbc1f4ee2c5f61e9c94348d55eb51d7fa2eb/ai_scientist/perform_experiments.py) | Coder sửa experiment.py, chạy lệnh cố định, nhận stderr hoặc final_info.json, rồi tiếp tục; giới hạn run/iteration | V0 học vòng implement → run → phản hồi → sửa lỗi, với workload/artifact contract rõ |
| [V1 launcher](https://github.com/SakanaAI/AI-Scientist/blob/1de1dbc1f4ee2c5f61e9c94348d55eb51d7fa2eb/launch_scientist.py) | Copy template thành thư mục thí nghiệm, lưu baseline/notes và dùng Aider Coder | Chuẩn bị baseline/workspace tốt trước khi thay đổi; thay Aider bằng AgentRuntime/Codex đang có |
| [V2 AgentManager](https://github.com/SakanaAI/AI-Scientist-v2/blob/96bd51617cfdbb494a9fc283af00fe090edfae48/ai_scientist/treesearch/agent_manager.py) | Bốn stage: initial implementation, baseline tuning, creative research, ablation; goals, journals và stage transition | Học cách phân biệt “chạy được”, “tốt hơn” và “có bằng chứng giải thích”; V0 chỉ bắt hành trình đầu |
| [V2 Journal](https://github.com/SakanaAI/AI-Scientist-v2/blob/96bd51617cfdbb494a9fc283af00fe090edfae48/ai_scientist/treesearch/journal.py) | Node lưu plan/code/parent, execution, metric, analysis, plots và seed/ablation metadata | Lịch sử thí nghiệm có cấu trúc, truy được vì sao run tồn tại và nó kế thừa run nào |
| [V2 summary](https://github.com/SakanaAI/AI-Scientist-v2/blob/96bd51617cfdbb494a9fc283af00fe090edfae48/ai_scientist/treesearch/log_summarization.py) | Tập hợp thông tin node, artifact, metric và kết quả nhiều seed thành summary | Report và context lần sau dựa trên bằng chứng, không gửi lại toàn bộ transcript |

V0 nên kết hợp **vòng chạy đơn giản của v1** với **cách lưu thí nghiệm/stage của v2**.
Không cần nhiều worker hoặc tree search để đạt lần chạy thật đầu tiên.
Bốn stage của upstream là cấu trúc nghiên cứu tham khảo, không trở thành bốn gate bắt buộc của V0.

## 3. Flow đề xuất cho sản phẩm

Đây là thiết kế suy ra từ nghiên cứu và nhu cầu user, chưa triển khai:

```mermaid
flowchart TD
    L["Library của project + idea người dùng"] --> P["Làm rõ và lập proposal"]
    P --> H["Người dùng duyệt phiên bản proposal"]
    H --> C["Codex implement và kiểm tra"]
    C --> K["Notebook chạy qua MCP Kaggle"]
    K --> E["Thu trạng thái, logs, metrics, artifacts"]
    E --> R["Lưu lịch sử và báo cáo có bằng chứng"]
    E --> D["Chẩn đoán lỗi trong scope đã duyệt"]
    D --> C
    R --> N["Đề xuất thí nghiệm tiếp theo"]
    N --> P
    I["Ideathon bật khi người dùng muốn"] --> P
```

Trong vòng sửa lỗi, budget và scope phải được kiểm tra trước lần chạy tiếp theo.
Nếu status submit chưa xác định, reconcile run đang có trước; không coi timeout của app là lỗi training
rồi tự submit thêm. Khi thay hypothesis, dataset/split hoặc evaluation contract ngoài scope,
quay về proposal và human approval.

## 4. Những điểm không lấy nguyên trạng

### 4.1. Tách planning khỏi code generation

[MinimalAgent.plan_and_code_query](https://github.com/SakanaAI/AI-Scientist-v2/blob/96bd51617cfdbb494a9fc283af00fe090edfae48/ai_scientist/treesearch/parallel_agent.py)
sinh outline và code trong cùng một lần gọi model; draft/debug/improve dùng chung cơ chế này.
Không đáp ứng yêu cầu duyệt trước code nếu ghép trực tiếp.

Đề xuất: planner chỉ trả proposal; approval lưu theo version; coder nhận proposal đã duyệt.
Có thể adapt nội dung prompt phản hồi nhưng giữ hai bước gọi riêng trong service hiện có.

### 4.2. Dataset và hypothesis thuộc phạm vi project

AgentManager đặt goals thêm dataset HuggingFace ở stage sau.
Một số prompt draft cho phép tạo synthetic data.
Các lựa chọn này phục vụ nghiên cứu mở của upstream, không tự áp dụng cho competition của user.

Đề xuất: context bắt đầu từ Library; ghi đúng dataset reference, split và metric đã duyệt.
Synthetic chỉ dùng kiểm tra kỹ thuật nếu cần, gắn nhãn rõ; không dùng làm bằng chứng nghiệm thu Kaggle.
Nguồn: [stage goals](https://github.com/SakanaAI/AI-Scientist-v2/blob/96bd51617cfdbb494a9fc283af00fe090edfae48/ai_scientist/treesearch/agent_manager.py)
và [draft prompt](https://github.com/SakanaAI/AI-Scientist-v2/blob/96bd51617cfdbb494a9fc283af00fe090edfae48/ai_scientist/treesearch/parallel_agent.py).

### 4.3. “Node tốt nhất” không thay tiêu chí nghiệm thu

[get_best_node](https://github.com/SakanaAI/AI-Scientist-v2/blob/96bd51617cfdbb494a9fc283af00fe090edfae48/ai_scientist/treesearch/journal.py)
có nhánh chọn theo metric và nhánh gọi LLM cân nhắc nhiều bằng chứng.

Đề xuất: competition dùng evaluation contract xác định, metric có direction và cùng split/data version.
LLM có thể giải thích kết quả, không tự đổi cách xếp hạng để chọn model mình thích.
Report tách số đo, diễn giải và điều chưa kiểm chứng; run không lỗi chưa chứng minh đúng idea hoặc không leak.

### 4.4. Execution local khác execution Kaggle

[Interpreter](https://github.com/SakanaAI/AI-Scientist-v2/blob/96bd51617cfdbb494a9fc283af00fe090edfae48/ai_scientist/treesearch/interpreter.py)
thực thi Python trong process local với timeout/output metadata.
Không dùng nó để thay vòng submit/status/log/output của Kaggle.

Đề xuất: reuse execution adapter/pool hiện tại và kiểm hợp đồng artifacts.
Tận dụng cùng cấu trúc run để sau này hỗ trợ môi trường khác; không dựng interpreter mới cho V0.
[README](https://github.com/SakanaAI/AI-Scientist-v2/blob/96bd51617cfdbb494a9fc283af00fe090edfae48/README.md) hướng tới Linux/NVIDIA/CUDA; app của user là Windows và GPU ở Kaggle,
nên “chạy được upstream local” không phải kiểm chứng tích hợp cho môi trường này.

### 4.5. Số worker không phải số thành viên team

[Config snapshot](https://github.com/SakanaAI/AI-Scientist-v2/blob/96bd51617cfdbb494a9fc283af00fe090edfae48/bfts_config.yaml) có worker count, stage iteration budgets,
debug depth và multi-seed count; đây là parallelism thí nghiệm, không phải workspace collaboration.
Các model backend cũng được cấu hình riêng cho code/feedback/report.

Đề xuất V0 chạy một nhánh trước, giới hạn repair/time theo budget đã duyệt.
V1 thêm multi-seed, ablation hoặc search khi nhu cầu/tài nguyên đủ.
Không tự chạy cả 7 account vì upstream hỗ trợ parallel; không phải cài toàn bộ
[requirements](https://github.com/SakanaAI/AI-Scientist-v2/blob/96bd51617cfdbb494a9fc283af00fe090edfae48/requirements.txt) chỉ để học workflow.

## 5. Chọn phần tái sử dụng cụ thể

| Phần | Quyết định hiện tại | Điều cần kiểm trước khi lấy code |
| --- | --- | --- |
| Idea/proposal fields | Adapt: hypothesis, experiment plan, risks, source references; form workshop/paper khác nhau | Không bắt người dùng viết abstract hội nghị cho một workshop; ambiguity phải hiện ra trước approval |
| Node/journal serialization | Ưu tiên adapt phần tối thiểu vào run/storage hiện có | Module upstream còn phụ thuộc metric/backend; không import nguyên rồi thêm database lịch sử thứ hai |
| Draft/debug feedback | Adapt prompt và bounded loop qua AgentRuntime | Không sinh code ở planner; lỗi lấy từ run thật; repair giữ scope |
| Summary payload | Adapt tập thông tin cần cho báo cáo và context | Mỗi claim về kết quả truy được run/artifact; giữ raw evidence |
| Tree visualization | Học UI trước, xem xét adapt khi có branching thực tế | GUI React hiện tại dùng được; V0 một chuỗi run chưa cần tree renderer đầy đủ |
| Multi-seed/ablation | V1: thiết kế khi user cần kiểm chứng hypothesis | Giữ data/split/protocol cố định và liên kết các run; không chỉ prepend seed rồi coi đã tái lập hoàn toàn |
| Ideation + novelty search | V1 Ideathon, mặc định tắt | Human idea và Agent idea cùng vào proposal; agent không tự mở thêm scope/budget |
| Full writeup/citation/review | Chưa cần cho V0 | Báo cáo experiment ngắn trước, không bắt cài LaTeX/paper-generation pipeline |

[Ideation](https://github.com/SakanaAI/AI-Scientist-v2/blob/96bd51617cfdbb494a9fc283af00fe090edfae48/ai_scientist/perform_ideation_temp_free.py)
định nghĩa hypothesis, related work, experiments và risk fields, có literature search và reflection.
[Tree export](https://github.com/SakanaAI/AI-Scientist-v2/blob/96bd51617cfdbb494a9fc283af00fe090edfae48/ai_scientist/treesearch/utils/tree_export.py)
tạo visualization tổng hợp các stage.
[Multi-seed](https://github.com/SakanaAI/AI-Scientist-v2/blob/96bd51617cfdbb494a9fc283af00fe090edfae48/ai_scientist/treesearch/parallel_agent.py)
chạy biến thể seed và lưu node liên quan; đây là nguồn đối chiếu cho V1, chưa phải bảo đảm reproducibility.

Nếu thực sự copy/adapt code, ghi source SHA và giữ license/notice phù hợp ngay tại module.
License đã được làm rõ trong [REUSE_RESEARCH.md](REUSE_RESEARCH.md);
sử dụng cá nhân không bị loại. Khi hệ thống tạo technical report bằng phần AI Scientist,
ghi rõ sự hỗ trợ đó trong report. Không thêm permission gate riêng chỉ vì license là custom.

## 6. Nội dung nhỏ nên đưa vào proposal và lịch sử

Đây là đề xuất nghiệp vụ, không phải tạo thêm lớp AgentPort hoặc service mới:

- Proposal: mục tiêu/hypothesis, nguồn Library, dataset/split/evaluation, cách implement,
  run dự kiến, giới hạn thời gian/tài nguyên, điểm còn mơ hồ, điều cần duyệt.
- Run: proposal version đã duyệt, purpose, parent run, code/bundle hash, data/split/seed,
  account/kernel/session/version, trạng thái, logs/artifacts/metrics và phân tích.
- Report: đã thử gì, kết quả đo, so với baseline nào, hạn chế/lỗi và bước tiếp theo được đề xuất.
- Mọi thí nghiệm phải giữ code và dữ liệu kết quả tham chiếu được, kể cả run thất bại.

Các trường có thể dùng lại hoặc bổ sung vào schema hiện có khi triển khai; không phải lý do
thiết kế lại toàn bộ persistence trước V0. Giữ 8 tiêu chí MVP của Brief; thêm tính năng nghiên cứu
sau khi hành trình đầu tiên thành công.

## 7. Cách kiểm chứng lựa chọn

V0: một idea của user, proposal duyệt trước code, một notebook competition thật qua Codex/MCP Kaggle,
metrics/artifacts/report liên kết vào project. Nếu cần debug, lưu quan hệ phiên bản và lý do sửa.

V1: thêm một thí nghiệm đối chiếu/ablation do user duyệt; có thể so sánh với baseline trong cùng protocol,
đọc lại lịch sử để giải thích phần thay đổi và nguồn kết quả. Sau đó mới xét multi-seed/tree search.

Research hoàn thành ở mức code reading và quyết định thiết kế; chưa copy module, chưa chạy upstream.
Tiếp tục trên fork theo [kế hoạch custom](../../../AI-Scientist-v2/docs/customization/CUSTOMIZATION_PLAN.md)
và [COMPLETION_ROADMAP.md](COMPLETION_ROADMAP.md). Giữ bản cá nhân trước team.
