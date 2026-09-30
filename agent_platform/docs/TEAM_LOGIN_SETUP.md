# G2 — cấu hình và kiểm chứng đăng nhập team

Trạng thái: **WAITING_USER — chưa có OAuth App, HTTPS origin và danh sách GitHub của team**.
Đây là manual gate trong kiến trúc đã chấp nhận và IMPLEMENTATION_PLAN.md; không phải yêu cầu
xin lại quyền code/push. Phần implementation có thể review và kiểm thử độc lập đã được chuẩn bị.

## Đã chuẩn bị

- API `/auth/github/start`, `/auth/github/callback`, `/auth/logout` và `/v1/me`.
- PKCE S256, state một lần có thời hạn và cookie flow gắn với trình duyệt.
- Server session: chỉ hash token trong DB; cookie HttpOnly/Secure/SameSite; CSRF cho write.
- Allowlist GitHub login để vào deployment; grant owner/member/viewer riêng ở từng workspace.
- GUI có link đăng nhập khi API trả 401 và dùng cookie/CSRF để gọi API.
- API phục vụ frontend build cùng origin, phù hợp callback trở về GUI.
- Tests verify OAuth through an HTTP transport fixture, session expiry, CSRF and RBAC with temporary SQLite files.

Các test này chưa xác minh OAuth App hoặc phiên đăng nhập trên GitHub thật.

## Owner cần thao tác

1. Chọn HTTPS origin dùng chung, ví dụ `https://lab.example.org`, và host/reverse proxy phục vụ
   GUI cùng API ở origin đó. Không thêm subpath ở cuối origin. Chưa có host thì báo lại lựa chọn
   triển khai mong muốn; không cần thuê compute để làm bước này.
2. Vào [GitHub — OAuth Apps](https://github.com/settings/developers), chọn **New OAuth App**.
   - Application name: tên workspace team.
   - Homepage URL: HTTPS origin đã chọn.
   - Authorization callback URL: `<HTTPS origin>/auth/github/callback`.
3. Lấy Client ID và tạo Client Secret. Ghi trực tiếp vào environment của host hoặc file
   `.env.platform` bị Git ignore. Không gửi secret/token/cookie qua chat hoặc issue.
4. Chọn danh sách GitHub login được phép vào deployment; dùng tên login, cách nhau bằng dấu phẩy.
   Allowlist chỉ cho phép đăng nhập; không tự cấp quyền đọc mọi workspace.

```dotenv
AGENT_AUTH_MODE=github
AGENT_PUBLIC_URL=https://lab.example.org
AGENT_GITHUB_CLIENT_ID=<OAuth App client ID>
AGENT_GITHUB_CLIENT_SECRET=<OAuth App client secret>
AGENT_GITHUB_ALLOWED_LOGINS=<owner-login,member-login>
```

Giữ `AGENT_CATALOG_PATH` trỏ tới catalog file của deployment. Chuyển local mode sang team mode
không đổi danh tính `local-user` thành owner GitHub: workspace thử local vẫn thuộc local-user.
Tạo workspace team bằng tài khoản GitHub sau khi đăng nhập; migration quyền lịch sử phải có
thao tác chuyển quyền riêng, không tự chiếm dữ liệu của local user.

Build frontend và restart API theo README. Reverse proxy cần chuyển các route `/`, `/assets/`,
`/auth/`, `/v1/` và `/health` tới cùng API, giữ Host của origin và tắt buffering cho SSE.
Entrypoint mặc định bind 127.0.0.1:8780, phù hợp reverse proxy trên cùng host.
Không publish deployment khi `AGENT_AUTH_MODE=local`.

GitHub OAuth đang xin scope `read:user`; không xin quyền repository cho đăng nhập.
GitHub source integration ở M5 sẽ được cấu hình riêng. Tham khảo
[GitHub OAuth web flow](https://docs.github.com/en/apps/oauth-apps/building-oauth-apps/authorizing-oauth-apps).

## Checklist acceptance thật sau cấu hình

- [ ] `/health` báo `auth_mode: github`; mở GUI khi chưa đăng nhập thấy link GitHub.
- [ ] Owner đăng nhập, callback trở lại GUI, `/v1/me` trả `github:<numeric-id>`.
- [ ] Tài khoản ngoài allowlist nhận lỗi 403, không có phiên được cấp.
- [ ] Owner tạo workspace; thành viên khác đăng nhập chưa thấy workspace đó.
- [ ] Thành viên lấy ID của mình qua `/v1/me`; owner cấp role `viewer` ở
      `POST /v1/workspaces/{workspace_id}/members` với body `{user_id, role}` và CSRF header.
- [ ] Viewer đọc được workspace, không tạo experiment/comment/cancel được.
- [ ] Chuyển thành viên thành `member`; member comment được và không cancel run của owner.
- [ ] Cookie team vẫn dùng được khi restart API; SSE reconnect nhận event theo cursor.
- [ ] Logout làm phiên cũ không dùng được; write thiếu CSRF bị từ chối.

Không chạy notebook thật trong G2. M2 kiểm chứng runner local, M3 mới có gate Kaggle credentials/quota.
Ghi bằng chứng live login vào implementation checklist trước khi đánh dấu mục G2 hoàn tất.
