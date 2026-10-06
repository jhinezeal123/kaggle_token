# Roadmap — General Implementation Agent, cá nhân trước

**Đã được thay thế:** roadmap chính trên fork là
[PRODUCT_ROADMAP.md](../../../AI-Scientist-v2/docs/customization/PRODUCT_ROADMAP.md),
gồm MVP 0 prototype đến MVP 7 team, bài toán/deliverables/checkpoint/acceptance từng MVP.
Phần dưới là bản kế hoạch trước khi user yêu cầu chia rõ các MVP; không dùng nó làm lịch bàn giao hiện hành.

Ngày sửa: **2026-10-06**, Asia/Saigon. Revision: **4**.
Nguồn ưu tiên và phạm vi: [DESIGN_BRIEF.md](DESIGN_BRIEF.md), dựa trên câu trả lời trực tiếp của user.
Baseline fork AI Scientist/v2: **96bd51617cfdbb494a9fc283af00fe090edfae48**.
Repo kaggle_token tại **b16597527ec0710862aa5a3cb2fc1a4f94d0edc1** là nguồn tái sử dụng.
Đây là kế hoạch; chưa có nghiệm thu V0/V1/team.

Revision này thay thứ tự/phạm vi bàn giao của revision 2.
Ước lượng 24–41 ngày công và 48 tiêu chí của bản A cũ không phải gate cho lần sử dụng đầu tiên.
Tài liệu/receipt lịch sử trong [IMPLEMENTATION_PLAN.md](IMPLEMENTATION_PLAN.md) và
[Issue #2](https://github.com/jhinezeal123/kaggle_token/issues/2) giữ nguyên trạng thái bằng chứng.
Ưu tiên mới là General Implementation Agent với Library và approval-before-code.

Nghiên cứu trước implementation: [REUSE_RESEARCH.md](REUSE_RESEARCH.md).
User đã chọn fork AI Scientist/v2 và custom trực tiếp. Workflow/journal của fork là nền tảng;
Codex/Kaggle/storage/GUI từ repo cũ được chuyển khi phù hợp. Readiness/tích hợp vẫn cần kiểm trong S0.
Research này không thay đổi 8 tiêu chí nghiệm thu hoặc mở thêm scope team/RAG đầy đủ cho V0.
Nguồn tham khảo chính cho workflow thí nghiệm: [AI_SCIENTIST_STUDY.md](AI_SCIENTIST_STUDY.md).
S2–S5 áp dụng vòng proposal được duyệt → implement → run → feedback/report và journal liên kết,
không bắt chạy hết các stage tuning/research/ablation để đạt V0.
Kế hoạch thao tác trên fork: [CUSTOMIZATION_PLAN.md](../../../AI-Scientist-v2/docs/customization/CUSTOMIZATION_PLAN.md).

## 1. Ba cửa bàn giao

| Cửa | Kết quả sử dụng | Điều kiện hoàn thành |
| --- | --- | --- |
| V0: lần dùng đầu tiên | GUI → Library/idea → human approval → Codex → notebook → MCP Kaggle → kết quả/report | 8 tiêu chí MVP trong Design Brief đạt bằng flow thật; mục tiêu dưới 8 giờ |
| V1: cá nhân dùng thường xuyên | Workshop/paper khác, Library/retrieval, run history/curves/search và harness thay được | Các hành trình cá nhân cần dùng đã đạt; kết quả và provenance được giữ |
| V2: workspace team 3–4 người | Dùng chung project với identity/quyền/collaboration phù hợp | Cá nhân vẫn dùng được, dữ liệu nâng cấp được và shared access đã kiểm chứng |

Chỉ bắt đầu V2 sau khi bản cá nhân thành công trong sử dụng thực tế.
Ideathon là tính năng tùy chọn của V1, không bắt chạy để đạt V0.
Notion/W&B, full checkpoint transfer, vendor matrix rộng và team không chặn V0.

## 2. V0 — timebox dưới 8 giờ

Kế hoạch tính từ lúc bắt đầu triển khai V0; gồm kiểm readiness và thời gian chạy Kaggle.
Các khoảng dưới đây là timebox, không phải khẳng định các phần đã có hoặc đã làm xong.
Custom fork, tận dụng có chọn lọc UI/SQLite/agent adapter/MCP cũ; một project, một account và một run nhỏ.

| Chặng | Khoảng giờ | Kết quả cụ thể | Tiêu chí liên quan |
| --- | --- | --- | --- |
| S0 | 0–0.5 | Kiểm app/CLI thực, account/session, competition rules/data/evaluation; chốt phạm vi run miễn phí nhỏ | MVP-03, MVP-04 |
| S1 | 0.5–1.25 | Library GUI lưu đề bài/nội dung và link data; context đọc lại được theo project | MVP-01 |
| S2 | 1.25–2.25 | Nhập idea → diễn giải/hỏi lại → proposal; backend gate trước coder và submit | MVP-02 |
| S3 | 2.25–3.75 | Duyệt proposal → Codex tạo notebook; checks nhỏ; MCP submit lần đầu và lưu exact identity | MVP-03, MVP-04 |
| S4 | 3.75–5 | Status/log collector/cache/cursor và output collection của chính run đó | MVP-04, MVP-05 |
| S5 | 5–6 | GUI hiển thị outputs/metric/loss khi có; agent viết measured report; lưu lịch sử | MVP-06, MVP-07 |
| S6 | 6–7 | Focused regression/build và hoàn tất golden path thật; kiểm restart không submit lại | MVP-01 đến MVP-08 |
| S7 | 7–7.75 | Sửa lỗi chặn hành trình, hướng dẫn chạy ngắn và bàn giao | MVP-08 |

Lần submit đầu phải đến sớm ở S3 để thời gian queue/run nằm trong cửa bàn giao.
Training dùng dữ liệu thật, subset/steps nhỏ phù hợp proposal; không tối ưu leaderboard.
Nếu readiness chưa đạt ở S0, giải quyết đúng login/rules/data/runtime blocker trước khi xây thêm tính năng.
Không dùng fixture để tuyên bố đã đạt lần sử dụng thành công.

### Golden path

1. Tạo project cho [soil-grain-size-from-photos](https://www.kaggle.com/competitions/soil-grain-size-from-photos).
2. Nhập nội dung đề bài, nguồn data, split/evaluation và một idea/baseline rõ vào Library/GUI.
3. Codex chỉ diễn giải và lập proposal. Idea chưa rõ thì hỏi; chưa duyệt thì chưa viết code.
4. User duyệt proposal gồm implementation và một run miễn phí theo account/resource scope.
5. Codex sinh notebook; kiểm syntax/input/split và preprocessing trên train.
6. MCP Kaggle chạy notebook, trả đúng session/version; app theo dõi và thu output thật.
7. GUI hiển thị kết quả/report và lưu mọi liên kết cần tra lại; user không copy code giữa công cụ.

Report phải phân biệt validation/subset metric với official competition score.
Mất phản hồi submit giữ outcome chưa rõ và reconcile đúng attempt; không tự push lần nữa.

### Kiểm chứng tối thiểu có giá trị

- Before approval: không coder/file implementation/submit; approval cũ không dùng cho proposal mới.
- Library/project context: nội dung đã đọc và nguồn được giữ đúng, không trộn project.
- Data: split disjoint; preprocessing fit train; grouping được kiểm nếu dataset có nhóm/mẫu lặp.
- Delta logs: request cursor tiếp không trả toàn bộ log cũ; repeated lines hợp lệ được giữ.
- Run/report: đúng account/version/session; kết quả thật; restart và double click không launch trùng.
- Affected tests và frontend build đạt; một flow Codex/Kaggle thật cung cấp bằng chứng sử dụng.

Không benchmark toàn bộ hệ thống hoặc chạy lặp full suite không liên quan để chặn V0.
Lỗi quyền/dữ liệu/submit/metric làm sai hành trình vẫn phải sửa.
Nếu cần refactor, làm tối thiểu, tách diff và chứng minh behavior preservation trước behavior change.

## 3. V1 — cá nhân dùng thường xuyên

Làm theo thứ tự sau, điều chỉnh bằng vấn đề quan sát được sau V0.
Chưa có deadline được user chốt cho V1; không biến tất cả backlog thành điều kiện V0.

| Packet | Kết quả | Nghiệm thu |
| --- | --- | --- |
| P1 Library | Import paper/files, source/version, context theo project; data lớn giữ reference | Một workshop và một research project có context đọc/tìm lại; agent dẫn đúng nguồn đã đọc |
| P2 General implement | Nhiều loại idea/workload; thảo luận và checks theo idea; bounded bug repair | Một implementation theo paper và một processing/EDA task qua cùng flow, duyệt trước code, chạy thật |
| P3 Run management | Mục đích, trạng thái, loss curves, ETA có cơ sở, history/compare | Tìm lại run và lý do; curves khớp dữ liệu, ETA unknown khi thiếu mẫu; restart giữ kết quả |
| P4 Retrieval/RAG | Query paper/run theo ngôn ngữ tự nhiên, text, metadata và scope; bổ sung semantic retrieval khi cần | Bộ query thực tế tìm đúng nguồn/run, trả evidence refs; không nhầm project hoặc bịa số liệu |
| P5 AgentPort | Nghiệp vụ dùng boundary hiện có; thêm harness khác theo nhu cầu | Codex và một adapter khác đi cùng flow không phải sửa logic Library/proposal/run |
| P6 Ideathon, tùy chọn | HumanAdapter/AgentAdapter, bật/tắt, lưu nguồn idea | Tắt thì không gọi idea agent; bật có suggestions; chọn idea vẫn cần human approval trước code |
| P7 Dùng và bảo trì | Setup/stop/restart/export/backup, source dễ đọc, các bug gây mất thời gian được sửa | User tự vận hành được; backup/restore giữ Library và run history; không agent sửa SQL hộ |

Keyword/metadata retrieval + context có nguồn là bước đầu; không cần mua embeddings/vector service.
Semantic indexing chỉ triển khai khi có nhu cầu đo được và tài nguyên không phát sinh chi phí mới.
Không tạo Claude/DeepSeek adapter stub để báo đã hỗ trợ; dùng harness có executable/API contract thực.

## 4. Tối ưu MCP Kaggle theo vấn đề thực tế

1. Đo một lần các action đang chặn flow: account/session resolution, submit, status, logs và collection.
2. Ưu tiên đúng session ID, cache local, cursor và một collector dùng chung cho cùng run.
3. Giữ tool cũ tương thích; thêm delta/collection tool nhỏ nếu cần.
4. Nếu upstream hỗ trợ stream/cursor thì dùng đúng contract đã kiểm.
5. Nếu upstream replay toàn bộ snapshot, không gọi delta phía app là tiết kiệm bytes upstream.
   Giảm request/reconnect bằng collector/cache và polling hợp lý; giữ giới hạn này trong report.
6. Không chuyển sang rewrite toàn bộ account manager trước khi flow V0 chạy được.

## 5. V2 — team sau khi cá nhân thành công

- Nâng cấp Library/proposals/run history của V1 giữ nguyên dữ liệu và provenance.
- Shared identity và quyền workspace/account theo nhu cầu 3–4 người; backend không tin actor tự khai.
- Shared Library, source/idea/approval và edits giữ được tác giả; xử lý sửa đồng thời theo scope thực.
- Harness/credential riêng nếu cần; không phát credential owner tới member.
- Code member chạy trên coordinator phải có isolation phù hợp hoặc bị từ chối; venv không thay isolation.
- Kiểm luồng cộng tác thực trên ít nhất hai máy; bản cá nhân vẫn hoạt động sau upgrade.

Thiết kế chi tiết team sau V1, không dựng RBAC/framework/fleet để chuẩn bị giả định ở V0.

## 6. Theo dõi và bàn giao

- Mỗi packet ghi một kết quả sử dụng được, source, affected checks và phần chưa kiểm chứng.
- Receipt/report nhỏ từ run/job/artifact hiện có; không xây quy trình nghiệm thu mới.
- Ghi thời gian idea/proposal/code/run/report và thao tác manual còn lại để đánh giá giá trị.
- Chi phí mới: 0; dùng tài nguyên đã có. User cho phép kiểm thử Codex CLI, các quota/bounds vẫn được giữ.
- V0 hoàn thành không đồng nghĩa M3/M4/M5 của mục tiêu lịch sử đã hoàn thành.
- Bàn giao tại mỗi cửa đã đạt, dùng thực tế rồi mới mở rộng; không làm packet team thay cho blocker cá nhân.
