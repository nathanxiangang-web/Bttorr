"""Archive and BiglyBT fixtures, plus a real offline libtorrent metadata exchange."""

import hashlib
import json
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

import libtorrent as lt

import meta_source
import remote_catalog as rc


NAME = "ubuntu-24.04.3-live-server-amd64.iso"
SIZE = 64 << 20
ITEM = NAME[:-4] + "-mirror"
PIECE = b"x" * 65536


def torrent(name, private=False, digest=hashlib.sha1(PIECE).digest()):
    info = {
        b"name": name.encode(),
        b"length": SIZE,
        b"piece length": 65536,
        b"pieces": digest * (SIZE // 65536),
    }
    if private:
        info[b"private"] = 1
    return lt.bencode(
        {
            b"info": info,
            b"announce": b"https://example.invalid/tracker",
            b"url-list": [b"https://example.invalid/file"],
        }
    )


def key(raw):
    return str(lt.torrent_info(raw).info_hashes().v1)


def encode(data):
    return json.dumps(data).encode()


def archive(raw, checksum=None):
    metadata = {
        "files": [
            {"name": "copy.iso", "size": str(SIZE)},
            {
                "name": ITEM + "_archive.torrent",
                "sha1": hashlib.sha1(raw).hexdigest() if checksum is None else checksum,
            },
        ]
    }
    docs = [{"identifier": name} for name in ("../bad", ITEM + "-missing", ITEM, ITEM)]
    return [encode({"response": {"docs": docs}}), OSError("404"), encode(metadata), raw]


class RemoteCatalog(unittest.TestCase):
    def setUp(self):
        self.ti = lt.torrent_info(torrent(NAME))
        self.raw = torrent("copy.iso")
        self.stop = threading.Event()

    def test_archive_checked_and_matched(self):
        with patch("find.fetch", side_effect=archive(self.raw)) as fetch, patch(
            "rcm_lookup.lookup"
        ) as lookup:
            (result,) = rc.search(self.ti, {0}, self.stop)
            self.assertEqual(
                (result.key, result.raw, result.confidence), (key(self.raw), self.raw, "full")
            )
            self.assertEqual(fetch.call_count, 4)
            self.assertIn(
                "identifier%3Aubuntu-24.04.3-live-server-amd64%2A", fetch.call_args_list[0].args[0]
            )
            self.assertEqual(
                fetch.call_args.args[0],
                f"https://archive.org/download/{ITEM}/{ITEM}_archive.torrent",
            )
            lookup.assert_not_called()

    def test_bad_checksum_private_or_conflicting_copy(self):
        for raw, digest in [
            (self.raw, "0" * 40),
            (self.raw, ""),
            (torrent("copy.iso", True), None),
            (torrent("copy.iso", digest=b"z" * 20), None),
        ]:
            with self.subTest(digest=digest), patch("find.fetch", side_effect=archive(raw, digest)):
                self.assertEqual(rc.search(self.ti, {0}, self.stop), [])

    def test_no_leaks(self):
        with patch("find.fetch") as fetch, patch("rcm_lookup.lookup") as lookup, patch.object(
            rc, "_dht_session"
        ) as start:
            for name in ("family.zip", "ubuntu-secret.iso", "archlinux-private.iso"):
                self.assertEqual(rc.search(lt.torrent_info(torrent(name)), {0}, self.stop), [])
            self.assertEqual(rc.search(self.ti, {1}, self.stop, use_rcm=True), [])
            self.assertEqual(
                rc.search(lt.torrent_info(torrent(NAME, True)), {0}, self.stop, use_rcm=True), []
            )
            self.stop.set()
            self.assertEqual(rc.search(self.ti, {0}, self.stop, use_rcm=True), [])
            fetch.assert_not_called()
            lookup.assert_not_called()
            start.assert_not_called()

    def test_public_filename_formats(self):
        for name in (
            "archlinux-2025.12.01-x86_64.iso",
            "ubuntu-22.04.5-2025.07.01-desktop-amd64.iso",
        ):
            with self.subTest(name=name), patch("find.fetch", side_effect=OSError) as fetch:
                self.assertEqual(rc.search(lt.torrent_info(torrent(name)), {0}, self.stop), [])
                self.assertEqual(fetch.call_count, 2)
                self.assertEqual(fetch.call_args.args[0], rc.find.IA + "metadata/" + name[:-4])

    def test_rcm_failure_keeps_archive(self):
        with patch("find.fetch", side_effect=archive(self.raw)), patch(
            "rcm_lookup.lookup", side_effect=OSError
        ):
            (result,) = rc.search(self.ti, {0}, self.stop, use_rcm=True)
            self.assertEqual(result.key, key(self.raw))

    def test_rcm_limit_reject_wrong_hash_and_cleanup(self):
        session = Mock()
        handle = session.add_torrent.return_value
        handle.status.return_value.has_metadata = True
        handle.torrent_file.return_value = lt.torrent_info(self.raw)
        items = [{"btih": s * 40, "seeds": n} for n, s in enumerate("12345")]
        items.extend([{"btih": "x&tr=evil"}, {"btih": str(self.ti.info_hashes().v1), "seeds": 50}])
        with patch("find.fetch", side_effect=OSError), patch.object(
            rc, "_dht_session", return_value=session
        ), patch("rcm_lookup.lookup", return_value={"candidates": items}) as lookup:
            self.assertEqual(rc.search(self.ti, {0}, self.stop, use_rcm=True), [])
            lookup.assert_called_once_with(SIZE, timeout=12)
            self.assertEqual(session.add_torrent.call_count, 4)
            self.assertEqual(session.remove_torrent.call_count, 4)
            params = session.add_torrent.call_args_list[0].args[0]
            self.assertEqual(str(params.info_hashes.v1), "5" * 40)
            self.assertFalse(Path(params.save_path).exists())

    def test_cancel_during_metadata(self):
        session = Mock()
        handle = session.add_torrent.return_value
        handle.status.side_effect = lambda: (self.stop.set(), Mock(has_metadata=False))[1]
        with patch.object(rc, "_dht_session", return_value=session):
            self.assertEqual(rc._dht([key(self.raw)], self.stop), [])
            session.remove_torrent.assert_called_once_with(handle)

    def test_dht_timeout_cleanup(self):
        session = Mock()
        handle = session.add_torrent.return_value
        with patch.object(rc, "_dht_session", return_value=session), patch.object(rc, "_DHT_SECONDS", 0):
            self.assertEqual(rc._dht([key(self.raw)], self.stop), [])
            session.remove_torrent.assert_called_once_with(handle)

    def test_real_loopback_metadata_only(self):
        with tempfile.TemporaryDirectory() as tmp:
            src = meta_source.Source(self.raw, key(self.raw), Path(tmp))
            self.addCleanup(src.close)
            src.publish(0, PIECE)
            deadline = time.monotonic() + 3
            while not src._handle.have_piece(0) and time.monotonic() < deadline:
                time.sleep(0.03)
            self.assertTrue(src._handle.have_piece(0))
            local = meta_source._session()
            observed = {}

            def connect(params):
                observed["params"] = params
                handle = local.add_torrent(params)
                handle.connect_peer(("127.0.0.1", src.port))
                return handle

            def remove(handle):
                observed["bytes"] = handle.status().total_payload_download
                observed["seeds"] = list(handle.url_seeds()) + handle.trackers()
                local.remove_torrent(handle)

            session = Mock(add_torrent=connect, remove_torrent=remove)
            with patch("find.fetch", side_effect=OSError), patch.object(
                rc, "_DHT_SECONDS", 8
            ), patch.object(rc, "_dht_session", return_value=session), patch(
                "rcm_lookup.lookup", return_value={"candidates": [{"btih": key(self.raw)}]}
            ):
                (result,) = rc.search(self.ti, {0}, self.stop, use_rcm=True)
            self.assertEqual(result.key, key(self.raw))
            self.assertEqual(set(lt.bdecode(result.raw)), {b"info"})
            self.assertEqual(observed["bytes"], 0)
            self.assertEqual(src.uploaded(), 0)
            self.assertEqual(observed["seeds"], [])
            self.assertFalse(Path(observed["params"].save_path).exists())
            f = lt.torrent_flags
            required = (
                f.default_dont_download | f.upload_mode | f.override_trackers | f.override_web_seeds
            )
            self.assertEqual(observed["params"].flags & required, required)
            src.close()


if __name__ == "__main__":
    unittest.main()
