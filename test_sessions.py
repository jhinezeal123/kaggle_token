"""test_sessions.py — self-check cho list_sessions / cancel_session (kaggle_pool).

    python test_sessions.py                 # assert thuần, KHÔNG cần mạng
    python test_sessions.py --live sample-owner    # + kiểm tra thật (chỉ ĐỌC, không hủy gì)

Bám đúng 2 bug đã gây kẹt 80 phút:
  - list_sessions chỉ thấy version mới nhất -> mất session cũ còn sống;
  - cancel_session hardcode cancelled=true -> báo thành công khi không hủy được gì.
"""
import json
import sys

sys.path.insert(0, __file__.rsplit('\\', 1)[0])
import kaggle_pool as pool
import web_session

FAIL = []


def check(name, cond, extra=''):
    print('%s  %s%s' % ('PASS' if cond else 'FAIL', name,
                        ('  <- %s' % extra) if (extra and not cond) else ''))
    if not cond:
        FAIL.append(name)


def test_is_live():
    check('is_live RUNNING/QUEUED', pool.is_live('RUNNING') and pool.is_live('QUEUED'))
    for s in ('COMPLETE', 'ERROR', 'CANCEL_REQUESTED', 'CANCEL_ACKNOWLEDGED', 'NEW_SCRIPT', None, ''):
        check('không tính là sống: %r' % s, not pool.is_live(s))


def test_parse_runs():
    """ListKernelVersions: xét MỌI version, không chỉ version mới nhất (bug #2)."""
    items = [
        {'version': {'versionNumber': 5}, 'run': {'id': 1005, 'status': 'RUNNING', 'kernelVersionType': 'BATCH'}},
        {'version': {'versionNumber': 6}, 'run': {'id': 1006, 'status': 'COMPLETE', 'kernelVersionType': 'BATCH'}},
        {'version': {'versionNumber': 7}, 'run': {'id': 1007, 'status': 'QUEUED', 'kernelVersionType': 'BATCH'}},
        {'version': {'versionNumber': 8}, 'run': {'id': 0, 'status': 'NEW_SCRIPT'}},
    ]
    rows = pool.parse_runs('sample-owner/k', 'K', items)
    live = [r for r in rows if r['live']]
    check('parse_runs: đủ mọi version có run (bỏ run id=0)', len(rows) == 3, rows)
    check('parse_runs: session sống phải là v5 + v7 (v5 bị che = bug #2)',
          [r['kernel_session_id'] for r in live] == [1005, 1007], live)
    check('parse_runs: có kernel_version_number + status',
          live[0]['kernel_version_number'] == 5 and live[1]['status'] == 'QUEUED', live)


def test_cancel_verdict():
    """cancelled phải là kết quả THẬT, không hardcode true (bug #1)."""
    v = pool.cancel_verdict('COMPLETE', 'COMPLETE', True)
    check('run đã COMPLETE -> noop, cancelled=False, verified_gone=True',
          v['cancelled'] is False and v['noop'] is True and v['verified_gone'] is True, v)
    v = pool.cancel_verdict('NOT_ACTIVE', 'NOT_ACTIVE', True)
    check('id không còn trong danh sách session -> noop, không báo cancelled giả',
          v['cancelled'] is False and v['noop'] is True and v['verified_gone'] is True, v)
    v = pool.cancel_verdict('RUNNING', 'CANCEL_ACKNOWLEDGED', True)
    check('hủy OK + đọc lại thấy đã chết -> verified_gone=True',
          v['cancelled'] is True and v['verified_gone'] is True, v)
    v = pool.cancel_verdict('RUNNING', 'RUNNING', True)
    check('server nhận lệnh nhưng vẫn RUNNING -> verified_gone=False',
          v['cancelled'] is True and v['verified_gone'] is False, v)
    v = pool.cancel_verdict('RUNNING', None, True)
    check('không đọc lại được trạng thái -> "unverified" (không bao giờ true)',
          v['verified_gone'] == 'unverified', v)
    v = pool.cancel_verdict('RUNNING', 'RUNNING', False, 'Permission denied')
    check('server từ chối -> cancelled=False + giữ lỗi',
          v['cancelled'] is False and v['verified_gone'] is False and 'Permission' in v['error'], v)


def test_parse_active_sessions():
    """Nguồn chuẩn ListKernelSessions: thấy MỌI session (kể cả version cũ) + trần session."""
    resp = {'totalCount': 2,
            'quotaLimits': {'gpuInteractive': 1, 'gpuBatch': 2, 'tpuBatch': 1},
            'sessions': [
                {'kernelId': 800001, 'kernelRunId': 900005, 'versionNumber': 5, 'type': 'BATCH',
                 'title': 'sample-kernel', 'dateCreated': '2026-09-12T21:55:07Z', 'accelerator': 'NVIDIA_TESLA_T4'},
                {'kernelId': 800001, 'kernelRunId': 900007, 'versionNumber': 7, 'type': 'BATCH',
                 'title': 'sample-kernel', 'dateCreated': '2026-09-12T22:26:36Z', 'accelerator': 'NVIDIA_TESLA_T4'},
            ]}
    out = pool.parse_active_sessions(resp, {800001: 'sample-owner/sample-training-kernel'})
    check('parse_active_sessions: thấy CẢ 2 version cùng kernel (bug #2)',
          [s['kernel_version_number'] for s in out['sessions']] == [5, 7], out)
    check('parse_active_sessions: giữ session id + ref + type',
          out['sessions'][0]['kernel_session_id'] == 900005
          and out['sessions'][0]['ref'] == 'sample-owner/sample-training-kernel'
          and out['sessions'][1]['version_type'] == 'BATCH', out)
    check('parse_active_sessions: total_count + quota gpuBatch=2 (đúng lỗi push)',
          out['total_count'] == 2 and out['quota_limits']['gpuBatch'] == 2, out)
    check('parse_active_sessions: session luôn live', all(s['live'] for s in out['sessions']), out)


def test_cancel_one_flow():
    """cancel_one (điều phối thật): session SỐNG -> gọi hủy -> đọc lại -> kết luận.
    Không đụng Kaggle: thay transport bằng hàm giả."""
    saved = {n: getattr(pool, n) for n in ('_session_state', 'cancel_session_cookie',
                                           '_wait_session_end', 'cancel_via_token')}
    try:
        def run(before, cookie, wait, token=None):
            pool._session_state = lambda a, s: before
            pool.cancel_session_cookie = cookie
            pool._wait_session_end = lambda a, s: wait
            pool.cancel_via_token = token or (lambda a, s: {'cancelled': True})
            return pool.cancel_one('acct', 123)

        ok = lambda a, s: {'via': 'cookie', 'cancelled': True, 'kernel_session_id': s}
        boom = lambda msg: (lambda a, s: (_ for _ in ()).throw(RuntimeError(msg)))

        r = run('RUNNING', ok, 'CANCEL_ACKNOWLEDGED')
        check('cancel_one: session sống -> hủy -> đọc lại thấy chết => verified_gone=True',
              r['cancelled'] is True and r['verified_gone'] is True and r['was_live'] is True, r)
        r = run('RUNNING', ok, 'RUNNING')
        check('cancel_one: hủy xong vẫn RUNNING => verified_gone=False (không nói dối)',
              r['cancelled'] is True and r['verified_gone'] is False, r)
        r = run('RUNNING', boom('HTTP 403'), 'RUNNING', token=boom('token 403'))
        check('cancel_one: cookie + token đều bị từ chối => cancelled=False + giữ lỗi',
              r['cancelled'] is False and r['verified_gone'] is False and 'token' in r['error'], r)
        r = run('NOT_ACTIVE', boom('phải KHÔNG được gọi'), None)
        check('cancel_one: id đã kết thúc => noop, KHÔNG gọi API hủy',
              r['noop'] is True and r['cancelled'] is False, r)
    finally:
        for n, f in saved.items():
            setattr(pool, n, f)


def test_cookie_rejected():
    """403 'Permission denied' là lỗi theo tài nguyên, KHÔNG được coi là cookie hỏng."""
    check('400 -> cookie hỏng (đo thật: __Host-KAGGLEID rác => 400)',
          web_session.cookie_rejected(400, ''))
    check('401 -> cookie hỏng', web_session.cookie_rejected(401, ''))
    check('403 Permission -> cookie VẪN tốt',
          not web_session.cookie_rejected(403, '{"error":{"message":"Permission \'kernelSessions.cancel\' was denied"}}'))
    check('403 Unauthenticated -> cookie hỏng', web_session.cookie_rejected(403, 'Unauthenticated'))
    check('200 -> bình thường', not web_session.cookie_rejected(200, '{}'))


def live(account):
    print('\n== LIVE %s (chỉ đọc) ==' % account)
    import time
    t = time.time()
    res = pool.running_sessions(account)
    print(json.dumps(res, indent=1, ensure_ascii=False))
    print('(%.1fs)' % (time.time() - t))
    sess = res['sessions']
    check('mọi dòng là session đang hoạt động', all(s['live'] for s in sess), sess)
    check('mọi dòng có kernel_session_id + version + ref',
          all(s['kernel_session_id'] and s['kernel_version_number'] and s['ref'] for s in sess), sess)
    check('total_count khớp số session', res['total_count'] == len(sess), res)
    check('có quota_limits (trần session)', bool(res['quota_limits']), res)
    t = time.time()
    allr = pool.running_sessions(account, include_finished=True)
    print('include_finished=True: %d dòng finished (%.1fs)' % (len(allr.get('finished') or []), time.time() - t))
    check('include_finished thấy lịch sử run đã kết thúc', bool(allr.get('finished')), allr.get('note'))


if __name__ == '__main__':
    test_is_live()
    test_parse_runs()
    test_parse_active_sessions()
    test_cancel_verdict()
    test_cancel_one_flow()
    test_cookie_rejected()
    if '--live' in sys.argv:
        live(sys.argv[sys.argv.index('--live') + 1])
    print('\n%s (%d fail)' % ('OK' if not FAIL else 'FAILED: ' + ', '.join(FAIL), len(FAIL)))
    sys.exit(1 if FAIL else 0)
