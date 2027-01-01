import hashlib
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

import libtorrent as lt

import find
from meta_source import Source, _session, lookup


def sample(private=False):
    # A multi-block metadata exchange without creating any payload files.
    info = {
        b"name": b"test.bin",
        b"length": 1025 * 65536,
        b"piece length": 65536,
        b"pieces": hashlib.sha1(b"x" * 65536).digest() * 1025,
    }
    if private:
        info[b"private"] = 1
    raw = lt.bencode(
        {
            b"info": info,
            b"announce": b"https://example.invalid/announce",
            b"url-list": [b"https://example.invalid/test.bin"],
        }
    )
    return raw, hashlib.sha1(lt.bencode(info)).hexdigest()


class MetadataTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.raw, self.key = sample()

    def test_lookup(self):
        (self.root / "bad.torrent").write_bytes(b"malformed")
        (self.root / "big.torrent").write_bytes(self.raw + bytes(find.LIMIT))
        with patch("find.arch") as arch, patch("find.ubuntu") as ubuntu, patch("find.fetch") as fetch:
            self.assertIsNone(lookup(self.key, self.root, False))
            arch.assert_not_called()
            ubuntu.assert_not_called()
            (self.root / "renamed.torrent").write_bytes(self.raw)
            self.assertEqual(lookup(self.key, self.root, True), self.raw)
            arch.assert_not_called()
            self.assertIsNone(lookup("0" * 40, self.root, False))
            (self.root / "renamed.torrent").unlink()
            arch.side_effect = OSError()
            ubuntu.return_value = "https://releases.ubuntu.com/test.torrent"
            fetch.return_value = self.raw
            self.assertEqual(lookup(self.key, self.root, True), self.raw)
            fetch.assert_called_once_with(ubuntu.return_value)

    def test_private_mismatch(self):
        raw, key = sample(True)
        (self.root / "private.torrent").write_bytes(raw)
        self.assertIsNone(lookup(key, self.root, False))
        with self.assertRaises(ValueError):
            Source(raw, key, self.root)
        with self.assertRaises(ValueError):
            Source(self.raw, key, self.root)

    def test_real_magnet(self):
        for outbound in (True, False):
            with self.subTest(outbound=outbound):
                self.transfer(outbound)

    def transfer(self, outbound):
        client = _session()
        p = lt.parse_magnet_uri("magnet:?xt=urn:btih:" + self.key)
        p.flags &= ~(lt.torrent_flags.auto_managed | lt.torrent_flags.paused)
        p.save_path = str(self.root / "client")
        h = client.add_torrent(p)
        self.assertFalse(h.status().has_metadata)
        runtime = self.root / "runtime"
        src = Source(self.raw, self.key, runtime)
        try:
            self.assertEqual(src._handle.trackers(), [])
            self.assertFalse(src._handle.url_seeds())
            f = lt.torrent_flags
            expected = f.upload_mode | f.disable_pex | f.disable_lsd | f.disable_dht | f.apply_ip_filter
            self.assertEqual(src._handle.flags() & expected, expected)
            settings = src._session.get_settings()
            self.assertEqual(settings["listen_interfaces"], "127.0.0.1:0")
            self.assertEqual(settings["outgoing_interfaces"], "127.0.0.1")
            for option in ("enable_upnp", "enable_natpmp", "enable_dht", "enable_lsd"):
                self.assertFalse(settings[option])
            fence = src._session.get_ip_filter()
            self.assertTrue(fence.access("192.0.2.1"))
            self.assertTrue(fence.access("::1"))
            self.assertFalse(fence.access("127.0.0.1"))
            if outbound:
                src.connect(client.listen_port())
            else:
                h.connect_peer(("127.0.0.1", src.port))
            end = time.monotonic() + 8
            while not h.status().has_metadata and time.monotonic() < end:
                time.sleep(0.025)
            self.assertTrue(h.status().has_metadata)
            self.assertEqual(
                bytes(h.torrent_file().info_section()), bytes(lt.torrent_info(self.raw).info_section())
            )
            for handle in (h, src._handle):
                self.assertEqual(handle.status().total_payload_download, 0)
                self.assertEqual(handle.status().total_payload_upload, 0)
                self.assertEqual(handle.status().num_pieces, 0)
        finally:
            src.close()
            src.close()
            client.remove_torrent(h)
        self.assertFalse(list(runtime.iterdir()))
