"""Legacy add_account MCP contract."""
import json
import kaggle_pool as pool
from .common import _out

def register(mcp):
    @mcp.tool()
    def add_account(token: str, alias: str, browser: str = 'coccoc', timeout_minutes: int = 15,
                    kaggle_username: str = None, kaggle_password: str = None) -> str:
        """Thêm account mới: ghi token file, tạo browser profile riêng.
        - CÓ credential (kaggle_username+kaggle_password): lưu cred + thử đăng nhập headless;
          nếu cần xác minh bổ sung hoặc auto-login lỗi thì mở cửa sổ đăng nhập.
        - KHÔNG có credential: mở cửa sổ headed để đăng nhập tay 1 lần."""
        has_creds = bool(kaggle_username and kaggle_password)
        res = pool.add_account_core(token, alias, browser, timeout_minutes, open_login=not has_creds)
        if has_creds:
            key = alias + '.txt'
            pool.store_credentials_core(key, kaggle_username, kaggle_password)
            auto = pool.auto_login_core(key)
            res['auto_login'] = auto
            if auto.get('status') == 'ok':
                res['note'] = 'Đã lưu credential + TỰ đăng nhập thành công. Cookie hết hạn sẽ tự login lại.'
            else:
                res['note'] = ('Đã lưu credential nhưng auto-login chưa xong (%s). '
                               'Mở cửa sổ login tay 1 lần.' % auto.get('status'))
                try:
                    pool.login_account_core(key, timeout_minutes)
                except Exception:
                    pass
        return json.dumps(res, ensure_ascii=False)
