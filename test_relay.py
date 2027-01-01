"""Test the production HTTP handler with controlled upstream responses."""

import concurrent.futures
import tempfile
import threading
import unittest
from pathlib import Path
from unittest.mock import patch

from bridge import Bridge
from test_bridge import BODY, P, request, torrent

FIRST = 'https://archive.archlinux.org/first.iso'
SECOND = 'https://mirrors.ustc.edu.cn/second.iso'


class RelayTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.bridge = Bridge(Path(tmp.name)).start()
        self.addCleanup(self.bridge.close)
        self.ti = torrent([('target.bin', BODY)])
        self.key = str(self.ti.info_hashes().v1)
        self.fetch = self.enterContext(patch('bridge.find.fetch'))

    def test_retry_on_mismatch_cache_and_revoke(self):
        url = self.bridge.register_mirrors(self.ti, [FIRST, SECOND])
        self.assertEqual(request(url, method='HEAD')[0], 200)
        self.fetch.assert_not_called()

        def upstream(source, interval):
            a, b, size = interval
            self.assertEqual(size, len(BODY))
            if source == FIRST:
                return bytes(b - a + 1)
            return BODY[a : b + 1]

        self.fetch.side_effect = upstream
        self.assertIsNone(self.bridge.register(self.ti, [0, 1]))
        self.assertEqual(request(url, 'bytes=7-22')[1], BODY[7:23])
        self.assertEqual(request(url, 'bytes=23-24')[1], BODY[23:25])
        self.assertEqual(self.fetch.call_count, 2)
        self.assertEqual(request(url, f'bytes={P-4}-{P+4}')[1], BODY[P - 4 : P + 5])
        self.assertEqual(self.fetch.call_count, 3)
        self.assertEqual(request(url, 'bytes=-13')[1], BODY[-13:])
        self.assertEqual(self.bridge.served(self.key), 40)
        self.bridge.unregister(self.key)
        self.assertEqual(request(url)[0], 404)
        self.assertEqual(self.bridge.served(self.key), 0)

    def test_denied_mirrors_and_private_targets(self):
        bad = [
            'http://archive.archlinux.org/p',
            'https://127.0.0.1/file',
            'https://archive.archlinux.org:444/file',
            'https://other.example/file',
            'https://secret@mirrors.ustc.edu.cn/',
            'https://badarchive.org/test',
        ]
        self.assertIsNone(self.bridge.register_mirrors(self.ti, bad))
        self.assertIsNone(self.bridge.register_mirrors(torrent([('a', BODY)], True), [FIRST]))
        self.assertIsNone(self.bridge.register_mirrors(torrent([('x/a', BODY), ('x/b', BODY)]), [FIRST]))
        self.fetch.assert_not_called()

    def test_bad_bytes_and_outage_never_serve(self):
        url = self.bridge.register_mirrors(self.ti, [FIRST, SECOND])
        self.fetch.side_effect = [TimeoutError(), bytes(P)]
        self.assertEqual(request(url, 'bytes=0-12')[:2], (503, b''))
        self.assertEqual(self.bridge.served(self.key), 0)

    def test_unregister_during_blocked_fetch(self):
        url = self.bridge.register_mirrors(self.ti, [FIRST, SECOND])
        entered, release = threading.Event(), threading.Event()

        def blocked(*args):
            entered.set()
            release.wait(2)
            return BODY[:P]

        self.fetch.side_effect = blocked
        with concurrent.futures.ThreadPoolExecutor(1) as pool:
            read = pool.submit(request, url, 'bytes=0-42')
            self.assertTrue(entered.wait(2))
            self.bridge.unregister(self.key)
            release.set()
            self.assertEqual(read.result()[0], 503)
        self.fetch.assert_called_once()


if __name__ == '__main__':
    unittest.main()
