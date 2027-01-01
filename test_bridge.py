"""End-to-end requests for the local, read-only WebSeed bridge."""

import hashlib
import http.client
import random
import tempfile
import time
import unittest
from pathlib import Path
from urllib.parse import urlsplit, quote

import libtorrent as lt
from bridge import Bridge


P = 65536
BODY = random.Random(57).randbytes(P * 4 + 13)


def torrent(files, private=False):
    builder = lt.create_torrent(
        [lt.create_file_entry(n, len(b)) for n, b in files], P, lt.create_torrent.v1_only
    )
    data = b"".join(b for _, b in files)
    for i in range(builder.num_pieces()):
        builder.set_hash(i, hashlib.sha1(data[i * P : (i + 1) * P]).digest())
    builder.set_priv(private)
    return lt.torrent_info(builder.generate())


def request(url, byte_range=None, method="GET"):
    addr = urlsplit(url)
    c = http.client.HTTPConnection(addr.hostname, addr.port, timeout=5)
    try:
        c.request(method, addr.path, headers={} if not byte_range else {"Range": byte_range})
        reply = c.getresponse()
        return reply.status, reply.read(), reply.getheader('Content-Range')
    finally:
        c.close()


class Tests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.folder = Path(self.tmp.name) / 'library'
        self.folder.mkdir()
        self.bridge = Bridge(self.folder).start()
        self.addCleanup(self.bridge.close)
        self.ti = torrent([('target.bin', BODY)])
        self.all = list(range(self.ti.num_pieces()))
        self.other = self.folder / 'different-name.data'

    def test_full_and_invalid_ranges(self):
        self.other.write_bytes(BODY)
        r = self.bridge.register(self.ti, self.all)
        self.assertEqual((r['covered_pieces'], r['total_missing']), (5, 5))
        url = r['url']
        self.assertEqual(request(url), (200, BODY, None))
        self.assertEqual(request(url, method='HEAD'), (200, b'', None))
        self.assertEqual(
            request(url, 'bytes=300-66000'), (206, BODY[300:66001], f'bytes 300-66000/{len(BODY)}')
        )
        self.assertEqual(request(url, 'bytes=-7')[1], BODY[-7:])
        self.assertEqual(request(url, 'bytes=200000-')[1], BODY[200000:])
        for header in ('bytes=999999-', 'bytes=-0', 'bytes=1-0', 'bytes=0-1,3-4', 'bad'):
            self.assertEqual(request(url, header), (416, b'', f'bytes */{len(BODY)}'))
        self.assertEqual(request(url + '/../different-name.data')[0], 404)
        self.bridge.unregister(str(self.ti.info_hashes().v1))
        self.assertEqual(request(url)[0], 404)

    def test_wrong_changed_and_restricted(self):
        self.other.write_bytes(bytes(len(BODY)))
        self.assertIsNone(self.bridge.register(self.ti, self.all))
        self.other.write_bytes(BODY[:P] + bytes(len(BODY) - P))
        r = self.bridge.register(self.ti, [0, 1, 2])
        self.assertEqual((r['covered_pieces'], r['total_missing']), (1, 3))
        self.assertEqual(request(r['url'], 'bytes=0-4')[1], BODY[:5])
        self.assertEqual(request(r['url'], f'bytes={P}-')[0], 503)
        self.other.write_bytes(bytes(len(BODY)))
        self.assertEqual(request(r['url'], 'bytes=0-4')[0], 503)
        self.other.write_bytes(BODY)
        self.assertIsNone(self.bridge.register(torrent([('private.bin', BODY)], True), self.all))
        self.assertIsNone(self.bridge.register(self.ti, []))

    def test_link(self):
        target = self.folder.parent / 'outside'
        target.write_bytes(BODY)
        try:
            self.other.symlink_to(target)
        except OSError:
            self.skipTest('no symlink permission')
        self.assertIsNone(self.bridge.register(self.ti, self.all))

    def test_complementary_halves(self):
        self.other.write_bytes(BODY[:P] + bytes(len(BODY) - P))
        more = self.folder / 'inner'
        more.mkdir()
        (more / 'later').write_bytes(bytes(P) + BODY[P:])
        r = self.bridge.register(self.ti, self.all)
        self.assertEqual(request(r['url'])[1], BODY)

    def test_cross_file_boundary(self):
        data = BODY[:12000]
        self.other.write_bytes(data)
        (self.folder / 'two').write_bytes(BODY)
        ti = torrent([('pack/one', data), ('pack/二 文件.bin', BODY)])
        r = self.bridge.register(ti, list(range(ti.num_pieces())))
        self.assertEqual(request(r['url'] + 'pack/one')[1], data)
        self.assertEqual(
            request(r['url'] + quote('pack/二 文件.bin'), 'bytes=300-66000')[1], BODY[300:66001]
        )

    def test_explicit_qb_donors_and_meter(self):
        downloads = self.folder / 'downloads'
        downloads.mkdir()
        path = downloads / 'part.bin.!qB'
        path.write_bytes(bytes(P) + BODY[P:])
        (downloads / 'other.bin').write_bytes(BODY)
        wrong = downloads / 'wrong.bin'
        wrong.write_bytes(bytes(len(BODY)))
        bridge = Bridge(self.folder, downloads=downloads).start()
        self.addCleanup(bridge.close)
        key = str(self.ti.info_hashes().v1)
        self.assertIsNone(bridge.register(self.ti, self.all))
        self.assertIsNone(bridge.register(self.ti, self.all, donors=[wrong]))
        rec = bridge.register(self.ti, self.all, donors=iter([path]))
        self.assertEqual(rec['covered_pieces'], 4)
        self.assertEqual(request(rec['url'], method='HEAD')[0], 200)
        self.assertEqual(request(rec['url'], 'bytes=0-5')[0], 503)
        self.assertEqual(bridge.served(key), 0)
        self.assertEqual(request(rec['url'], f'bytes={P}-')[1], BODY[P:])
        deadline = time.monotonic() + 1
        while bridge.served(key) < len(BODY) - P and time.monotonic() < deadline:
            time.sleep(0.01)
        self.assertEqual(bridge.served(key), len(BODY) - P)
        self.other.write_bytes(BODY[:P] + bytes(len(BODY) - P))
        rec = bridge.register(self.ti, self.all, donors=[path])
        self.assertEqual(rec['covered_pieces'], 5)
        self.assertEqual(bridge.served(key), len(BODY) - P)
        self.assertEqual(request(rec['url'])[1], BODY)
        self.assertEqual(path.read_bytes(), bytes(P) + BODY[P:])
        bridge.unregister(key)
        self.assertEqual(bridge.served(key), 0)

    def test_donor_path_boundaries(self):
        downloads = self.folder.parent / 'downloads'
        downloads.mkdir()
        donor = downloads / 'candidate.!qB'
        donor.write_bytes(BODY)
        outside = downloads.parent / 'outside'
        outside.write_bytes(BODY)
        self.assertIsNone(self.bridge.register(self.ti, self.all, donors=[donor]))
        bridge = Bridge(self.folder, downloads=downloads).start()
        self.addCleanup(bridge.close)
        self.assertIsNone(
            bridge.register(self.ti, self.all, donors=[outside, downloads / '..' / 'outside'])
        )
        self.assertIsNone(bridge.register(self.ti, self.all, donors=[downloads]))
        rec = bridge.register(self.ti, self.all, donors=[donor])
        donor.unlink()
        try:
            donor.symlink_to(outside)
            (downloads / 'alias').symlink_to(outside.parent, target_is_directory=True)
        except OSError:
            self.skipTest('no symlink permission')
        self.assertEqual(request(rec['url'])[0], 503)
        self.assertIsNone(
            bridge.register(self.ti, self.all, donors=[donor, downloads / 'alias' / 'outside'])
        )

    def test_real_webseed(self):
        self.other.write_bytes(BODY)
        r = self.bridge.register(self.ti, self.all)
        session = lt.session(
            dict(
                enable_upnp=False,
                enable_natpmp=False,
                enable_lsd=False,
                enable_dht=False,
                dht_bootstrap_nodes='',
                ssrf_mitigation=True,
                listen_interfaces='127.0.0.1:0',
                outgoing_interfaces='127.0.0.1',
                alert_mask=lt.alert.category_t.error_notification
                | lt.alert.category_t.status_notification,
            )
        )
        p = lt.add_torrent_params()
        p.ti, p.save_path = self.ti, self.tmp.name
        p.flags &= ~(lt.torrent_flags.auto_managed | lt.torrent_flags.paused)
        h = session.add_torrent(p)
        h.add_url_seed(r['url'])
        end = time.monotonic() + 13
        while not h.status().is_seeding and time.monotonic() < end:
            time.sleep(0.1)
        self.assertTrue(
            h.status().is_seeding,
            [(a.what(), a.message().replace(r['url'], '...')) for a in session.pop_alerts()],
        )
        self.assertEqual((Path(self.tmp.name) / 'target.bin').read_bytes(), BODY)
        h.pause()


if __name__ == '__main__':
    unittest.main()
