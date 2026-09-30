"""login_probe.py — gắn vào cửa sổ login đang mở (qua --remote-debugging-port)
để kiểm tra trạng thái trang và chụp màn hình khi cần chẩn đoán.

Cách dùng:
  python login_probe.py [--port 9223] [--out logs/live.png]
"""
import argparse
import os
import sys

HERE = os.path.dirname(os.path.abspath(__file__))


def probe(port, out):
    # ưu tiên patchright như web_session.py, fallback playwright
    try:
        from patchright.sync_api import sync_playwright
    except ImportError:
        from playwright.sync_api import sync_playwright
    with sync_playwright() as pw:
        b = pw.chromium.connect_over_cdp('http://127.0.0.1:%d' % port)
        try:
            ctx = b.contexts[0]
            page = ctx.pages[0]
            print('URL    :', page.url)
            print('TITLE  :', page.title())
            try:
                text = page.inner_text('body')
                # thu gọn nhiều dòng trống
                lines = [ln.strip() for ln in text.splitlines()]
                compact = '\n'.join(ln for ln in lines if ln)
                if out:
                    with open(os.path.splitext(out)[0] + '.txt', 'w', encoding='utf-8') as f:
                        f.write('URL: %s\nTITLE: %s\n\n%s' % (page.url, page.title(), compact))
                print('BODY   :')
                print(compact[:4000].encode('ascii', 'replace').decode('ascii'))
            except Exception as exc:
                print('BODY READ FAIL:', exc)
            if out:
                os.makedirs(os.path.dirname(out) or '.', exist_ok=True)
                try:
                    page.screenshot(path=out)
                    print('SCREENSHOT SAVED:', out)
                except Exception as exc:
                    print('SCREENSHOT FAIL:', exc)
        finally:
            try:
                b.close()
            except Exception:
                pass


if __name__ == '__main__':
    ap = argparse.ArgumentParser(description='probe cửa sổ login đang mở qua CDP')
    ap.add_argument('--port', type=int, default=9223)
    ap.add_argument('--out', default=os.path.join(HERE, 'logs', 'login_live.png'))
    args = ap.parse_args()
    probe(args.port, args.out)
