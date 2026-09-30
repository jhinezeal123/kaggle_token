# Check cho _UpstreamPool: khi một kết nối trong chồng đã chết, lần thử lại phải
# mở kết nối MỚI chứ không vớ tiếp kết nối chết khác từ cùng chồng.
#
# Chạy: python test_proxy_pool.py
#
# Vì sao phải là HAI kết nối chết: với một cái thì cả code cũ lẫn code mới đều
# qua (lần 1 vớ cái chết, nó bị vứt đi, chồng rỗng -> lần 2 mở mới), test không
# phân biệt được gì. Đúng hai cái thì code cũ FAIL vì lần 2 vớ phải cái thứ hai.
import http.client
import sys

import proxy


class FakeConn:
    """Kết nối giả: dead=True thì request() ném RemoteDisconnected như thật."""

    def __init__(self, name, dead):
        self.name = name
        self.dead = dead
        self.closed = False

    def request(self, *a, **k):
        if self.dead:
            raise http.client.RemoteDisconnected('gia lap: ket noi da bi dong')

    def getresponse(self):
        class R:
            status = 200

            def read(self):
                return b'ok'

            def getheaders(self):
                return []

        return R()

    def close(self):
        self.closed = True


def main():
    p = proxy._UpstreamPool('https://example.invalid')

    opened = []

    def fake_new():
        c = FakeConn('moi%d' % (len(opened) + 1), dead=False)
        opened.append(c)
        return c

    p._new = fake_new

    dead1, dead2 = FakeConn('chet1', True), FakeConn('chet2', True)
    p._idle.extend([dead1, dead2])  # hai kết nối chết nằm sẵn trong chồng

    try:
        status, _headers, body, _reused = p.request('POST', '/x', b'{}', {})
    except Exception as ex:
        print('FAIL: request nem ra %s: %s' % (type(ex).__name__, ex))
        print('     -> lan thu lai da vo phai ket noi chet thu hai')
        return 1

    ok = True
    if status != 200 or body != b'ok':
        print('FAIL: status=%s body=%r' % (status, body))
        ok = False
    if not dead1.closed or not dead2.closed:
        print('FAIL: chua don het chong (chet1.closed=%s chet2.closed=%s)'
              % (dead1.closed, dead2.closed))
        ok = False
    if len(opened) != 1:
        print('FAIL: lan thu lai mo %d ket noi moi, ky vong dung 1' % len(opened))
        ok = False
    if p._idle != [opened[0]]:
        print('FAIL: chong phai chi chua ket noi MOI (request thanh cong tra no ve),'
              ' dang co %r' % [c.name for c in p._idle])
        ok = False

    if ok:
        print('PASS: lan thu lai dung ket noi MOI, ca chong chet da bi don')
        return 0
    return 1


if __name__ == '__main__':
    sys.exit(main())
