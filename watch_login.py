"""watch_login.py — poll cookie file của các profile, emit 1 dòng stdout mỗi khi trạng thái đổi.

Dùng làm command cho Monitor tool (mỗi stdout line = 1 event):
  GUEST <alias>             profile lưu cookie KHÁCH (cửa sổ đóng sớm / đăng nhập chưa xong)
  LOGIN OK <alias> <user>   profile đã có login thật (user = username Kaggle)
  ALL DONE                  mọi alias đều có user
  TIMEOUT                   hết 30 phút mà chưa đủ

Usage: python watch_login.py <alias>...
"""
import os
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import web_session as ws

DEADLINE_SECONDS = 1800


def classify(alias):
    f = os.path.join(ws.PROFILES_DIR, alias, 'web-session.json')
    if not os.path.exists(f):
        return ('absent', None)
    user = ws.identify_user(f)
    return ('user', user) if user else ('guest', None)


def main():
    aliases = sys.argv[1:]
    if not aliases:
        print('ERROR no aliases', flush=True)
        return 2
    seen = {}
    done = set()
    deadline = time.time() + DEADLINE_SECONDS
    while time.time() < deadline:
        for a in aliases:
            state = classify(a)
            prev = seen.get(a)
            if prev != state:
                seen[a] = state
                kind, user = state
                if kind == 'guest':
                    print('GUEST %s' % a, flush=True)
                elif kind == 'user':
                    print('LOGIN OK %s %s' % (a, user), flush=True)
                    done.add(a)
            elif state[0] == 'user':
                done.add(a)
        if done >= set(aliases):
            print('ALL DONE', flush=True)
            return 0
        time.sleep(3)
    print('TIMEOUT', flush=True)
    return 1


if __name__ == '__main__':
    sys.exit(main())
