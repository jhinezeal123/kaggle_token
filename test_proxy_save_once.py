"""Offline regression: a SaveKernel with a lost response must not be replayed."""
import http.client
import sys
import pytest
from unittest.mock import patch
with patch.object(sys, 'argv', ['proxy.py']):
    import proxy


@pytest.mark.parametrize('path', [
    '/api/v1/kernels.KernelsApiService/SaveKernel',
    '/api/v1/kernels/push', '/v1/kernels.KernelsApiService/SaveKernel'])
def test_save_uses_fresh_connection_and_never_replays(path):
    pool = proxy._UpstreamPool('https://example.invalid')
    sent = []
    class Connection:
        def request(self, *args, **kwargs):
            sent.append(args)
        def getresponse(self):
            raise http.client.RemoteDisconnected('response lost after send')
        def close(self):
            self.closed = True
    fresh = Connection()
    pool._new = lambda: fresh
    idle = Connection()
    pool._idle.append(idle)
    with pytest.raises(http.client.RemoteDisconnected):
        pool.request('POST', path, b'fixture', {})
    assert len(sent) == 1
    assert fresh.closed and pool._idle == [idle]
