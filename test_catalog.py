"""Offline checks of file-relative piece matching and the inbox index."""

import hashlib
import random
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import libtorrent as lt

import catalog
from catalog import Catalog, match


P = 16384
BODY = random.Random(113).randbytes(P * 4 + 37)


def torrent(*files, piece=P, private=False, name=b"root"):
    data = b"".join(body for _, body in files)
    info = {
        b"name": name,
        b"piece length": piece,
        b"pieces": b"".join(
            hashlib.sha1(data[i : i + piece]).digest() for i in range(0, len(data), piece)
        ),
        b"files": [{b"path": [path], b"length": len(body)} for path, body in files],
    }
    if private:
        info[b"private"] = 1
    return lt.bencode({b"info": info})


TARGET = torrent((b"original", BODY))
RENAMED = torrent((b"new", BODY))


class Matching(unittest.TestCase):
    def test_renamed_after_aligned_prefix_and_short_final_piece(self):
        target = lt.torrent_info(TARGET)
        prefix = b"p" * P
        raw = torrent((b"front", prefix), (b"other", BODY))
        (c,) = match(target, {0}, raw)
        self.assertEqual(c.raw, raw)
        self.assertEqual(c.key, str(lt.torrent_info(raw).info_hashes().v1))
        self.assertEqual((c.target_file, c.source_file), (0, 1))
        self.assertEqual((c.confidence, c.score), ("full", 100))
        for i in (0, P, P * 3 + 2, len(BODY) - 1):
            bad = BODY[:i] + bytes([BODY[i] ^ 1]) + BODY[i + 1 :]
            self.assertFalse(match(target, {0}, torrent((b"other", bad))))

    def test_shared_boundary_pieces_do_not_disqualify(self):
        target = lt.torrent_info(torrent((b"A", b"a"), (b"B", BODY), (b"C", b"c")))
        raw = torrent((b"d", b"x" * (P + 1)), (b"e", BODY), (b"f", b"y"))
        (c,) = match(target, {1}, raw)
        self.assertEqual((c.target_file, c.source_file, c.confidence), (1, 1, "partial"))
        self.assertTrue(50 < c.score < 100)
        self.assertFalse(match(target, {1}, torrent((b"d", b"x"), (b"e", bytes(len(BODY))))))
        shifted = torrent((b"e", BODY), (b"f", b"y"))
        self.assertEqual(match(target, {1}, shifted)[0].confidence, "size")

    def test_different_granularity_compares_only_identical_extents(self):
        target = lt.torrent_info(TARGET)
        alternate = torrent((b"other", BODY), piece=P * 2)
        self.assertEqual(match(target, {0}, alternate)[0].confidence, "partial")
        tail_change = torrent((b"other", BODY[:-1] + bytes([BODY[-1] ^ 1])), piece=P * 2)
        self.assertFalse(match(target, {0}, tail_change))
        body = BODY[: P * 4]
        target = lt.torrent_info(torrent((b"A", body)))
        alt = match(target, {0}, torrent((b"B", body), piece=P * 2))
        self.assertEqual((alt[0].confidence, alt[0].score), ("size", 10))
        short = lt.torrent_info(torrent((b"A", b"small")))
        self.assertEqual(match(short, {0}, torrent((b"B", b"small"), piece=P * 2))[0].score, 100)

    def test_unsupported_torrents_and_selections(self):
        target = lt.torrent_info(TARGET)
        private = torrent((b"other", BODY), private=True)
        for raw in (
            b"",
            b"broken",
            TARGET,
            private,
            torrent((b"other", BODY[:-1])),
            RENAMED + bytes(catalog.LIMIT),
        ):
            self.assertEqual(match(target, {0}, raw), [])
        self.assertFalse(match(lt.torrent_info(private), {0}, RENAMED))
        self.assertFalse(match(target, set(), RENAMED))
        self.assertFalse(match(target, {-1, 1, 2}, RENAMED))

    def test_no_v2_only(self):
        leaf = {b"length": 5, b"pieces root": hashlib.sha256(b"small").digest()}
        info = {
            b"name": b"test",
            b"meta version": 2,
            b"piece length": P,
            b"file tree": {b"x": {b"": leaf}},
        }
        v2 = lt.bencode({b"info": info})
        self.assertTrue(lt.torrent_info(v2).info_hashes().has_v2())
        v1 = torrent((b"x", b"small"))
        self.assertFalse(match(lt.torrent_info(v1), {0}, v2))
        self.assertFalse(match(lt.torrent_info(v2), {0}, v1))

    def test_no_pad_or_symlink(self):
        info = lt.bdecode(RENAMED)
        files = info[b"info"][b"files"]
        files[0][b"attr"] = b"p"
        self.assertFalse(match(lt.torrent_info(TARGET), {0}, lt.bencode(info)))
        del files[0][b"attr"]
        files.append({b"path": [b"link"], b"length": 0, b"attr": b"l", b"symlink path": [b"new"]})
        self.assertFalse(match(lt.torrent_info(TARGET), {0}, lt.bencode(info)))


class Index(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.catalog = Catalog(self.root)
        self.target = lt.torrent_info(TARGET)
        self.path = self.root / "a.torrent"

    def test_refresh_only_changed_files(self):
        self.path.write_bytes(RENAMED)
        other = self.root / "b.torrent"
        other.write_bytes(b"invalid")
        with patch("catalog._read", wraps=catalog._read) as read:
            self.assertEqual(len(self.catalog.search(self.target, {0})), 1)
            self.assertEqual(len(self.catalog.search(self.target, {0})), 1)
            self.assertEqual(read.call_count, 2)
            other.write_bytes(torrent((b"other", BODY)))
            self.assertEqual(len(self.catalog.search(self.target, {0})), 2)
            self.assertEqual(read.call_count, 3)
            self.path.unlink()
            self.assertEqual(len(self.catalog.search(self.target, {0})), 1)
            self.assertEqual(read.call_count, 3)
            other.write_bytes(torrent((b"other", BODY[:P])))
            self.assertEqual(self.catalog.search(self.target, {0}), [])
            self.assertEqual(read.call_count, 4)

    def test_dedup_limit_and_best_first(self):
        weak = torrent((b"other", BODY), (b"footer", b"_"), piece=P * 8)
        self.path.write_bytes(weak)
        (self.root / "b.torrent").write_bytes(RENAMED)
        (self.root / "c.torrent").write_bytes(RENAMED)
        (self.root / "d.torrent").write_bytes(TARGET)
        results = self.catalog.search(self.target, {0})
        self.assertEqual([c.confidence for c in results], ["full", "size"])
        self.assertEqual(self.catalog.search(self.target, {0}, limit=1), results[:1])
        self.assertFalse(self.catalog.search(self.target, {0}, limit=0))

    def test_bounded_and_non_recursive(self):
        self.path.write_bytes(RENAMED)
        (self.root / "b.torrent").write_bytes(torrent((b"other", BODY)))
        (self.root / "big.torrent").write_bytes(RENAMED + bytes(catalog.LIMIT))
        (self.root / "sub").mkdir()
        (self.root / "sub" / "c.torrent").write_bytes(torrent((b"nested", BODY)))
        with patch("catalog.MAX_BYTES", len(RENAMED)):
            self.assertEqual(len(self.catalog.search(self.target, {0})), 1)
        with patch("catalog.MAX_TORRENTS", 1):
            self.assertEqual(len(self.catalog.search(self.target, {0})), 1)
        with patch("catalog.MAX_FILES", 1):
            self.assertEqual(len(self.catalog.search(self.target, {0})), 1)
        self.assertEqual(len(self.catalog.search(self.target, {0})), 2)

    def test_no_linked_file_or_root(self):
        outside = self.root / "outside"
        outside.mkdir()
        file = outside / "a.torrent"
        file.write_bytes(RENAMED)
        root_link = self.root / "link"
        try:
            self.path.symlink_to(file)
            root_link.symlink_to(outside, target_is_directory=True)
        except OSError:
            self.skipTest("symlink permission unavailable")
        self.assertFalse(self.catalog.search(self.target, {0}))
        self.assertFalse(Catalog(root_link).search(self.target, {0}))
