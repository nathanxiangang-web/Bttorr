import hashlib
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch, MagicMock

import libtorrent as lt
import find as f


def data(raw, name='fixture.bin', private=False):
    plen = 65536
    tf = lt.create_torrent([lt.create_file_entry(name, len(raw))], plen, lt.create_torrent.v1_only)
    if private:
        tf.set_priv(True)
    for i in range(tf.num_pieces()):
        tf.set_hash(i, hashlib.sha1(raw[i * plen : (i + 1) * plen]).digest())
    return lt.bencode(tf.generate())


class Checks(unittest.TestCase):
    def setUp(self):
        self.raw = b'0123456789abcdef' * 262144
        self.meta = data(self.raw)
        self.ti = lt.torrent_info(self.meta)
        self.key = str(self.ti.info_hashes().v1)
        self.link = 'magnet:?xt=urn:btih:' + self.key

    def test_unresolved(self):
        with patch.object(f, 'fetch') as net:
            r = f.discover(self.link + '&ws=https://example.org/not-used')
            self.assertEqual(r['state'], 'no_metadata')
            self.assertEqual(r['hint_counts']['ws'], 1)
            net.assert_not_called()

    def test_folder_and_false_candidate(self):
        with tempfile.TemporaryDirectory() as d:
            p = Path(d)
            (p / 'a.torrent').write_bytes(self.meta)
            (p / 'b.torrent').write_bytes(data(b'b' * len(self.raw), 'other'))
            (p / 'c.torrent').write_bytes(data(b'c' * 65536, 'small'))
            r = f.discover(self.link, folder=p)
            self.assertEqual(len(r['others']), 1)
            self.assertEqual(r['others'][0]['match'], 'length_only')
            with self.assertRaises(ValueError):
                f.checked_torrent((p / 'b.torrent').read_bytes(), self.key)

    def test_probe_wrong_bytes(self):
        with patch.object(f, 'fetch', return_value=b'x' * (1 << 20)):
            self.assertEqual(f.probe('archive', self.ti)['status'], 'failed')

    def test_alternate_wrong_bytes(self):
        other = lt.torrent_info(data(b'w' * len(self.raw), 'other'))
        with patch.object(f, 'fetch', return_value=self.raw[: 1 << 20]):
            self.assertEqual(f.probe('archive', self.ti, other)['status'], 'failed')

    def test_qbt_read_only(self):
        with patch.dict(
            os.environ, {'QBT_API_KEY': 'dummy', 'QBT_URL': 'http://127.0.0.1:8181'}
        ), patch.object(f.requests, 'Session') as mock:
            sess = mock.return_value.__enter__.return_value
            a, b = MagicMock(), MagicMock()
            for wrapper, contents in [(a, self.meta), (b, b'[{"url":"https://example.org/old"}]')]:
                resp = wrapper.__enter__.return_value
                resp.status_code = 200
                resp.raw.read.return_value = contents
            sess.get.side_effect = [a, b]
            r = f.discover(self.link, qbt=True)
            self.assertEqual(r['metadata'], 'qbittorrent')
            self.assertEqual(r['qbt_existing_urls'], 1)
            self.assertEqual(sess.get.call_count, 2)
            self.assertNotIn('dummy', json.dumps(r))
            sess.post.assert_not_called()

    def test_preview_excludes_known_source(self):
        with patch.object(
            f, 'qbt_export', return_value=(self.meta, {'https://releases.ubuntu.com/24.04/fixture.bin'})
        ), patch.object(
            f, 'ubuntu', return_value='https://releases.ubuntu.com/24.04/fixture.bin.torrent'
        ), patch.object(
            f, 'arch', return_value=None
        ), patch.object(
            f,
            'fetch',
            side_effect=lambda u, part=None: (
                self.meta if part is None else self.raw[part[0] : part[1] + 1]
            ),
        ):
            out = f.discover(self.link, online=True, do_probe=True, qbt=True)
            self.assertEqual(len(out['http']), 4)
            self.assertNotIn('releases.ubuntu.com', out['qbt_preview_only']['form']['urls'])
            self.assertEqual(out['qbt_preview_only']['form']['hash'], self.key)

    def test_private(self):
        with tempfile.TemporaryDirectory() as folder:
            buf = data(self.raw, private=True)
            Path(folder, 'private.torrent').write_bytes(buf)
            with patch.object(f, 'fetch') as net:
                result = f.discover(lt.make_magnet_uri(lt.torrent_info(buf)), folder, True, True, True)
                self.assertEqual(result['state'], 'private_skipped')
                net.assert_not_called()

    def test_untrusted_redirect(self):
        with patch.object(f.requests, 'get') as m:
            resp = m.return_value.__enter__.return_value
            resp.is_redirect = True
            resp.headers = {'Location': 'https://example.org/redirect'}
            with self.assertRaises(ValueError):
                f.fetch('https://archlinux.org/example')
            self.assertEqual(m.call_count, 1)

    def test_reject_partial(self):
        with patch.object(f.requests, 'get') as m:
            resp = m.return_value.__enter__.return_value
            resp.is_redirect = False
            resp.status_code = 206
            resp.headers = {'Content-Range': 'bytes 0-15/110'}
            with self.assertRaises(ValueError):
                f.fetch('https://archlinux.org/example', (0, 15, 105))


if __name__ == '__main__':
    unittest.main()
