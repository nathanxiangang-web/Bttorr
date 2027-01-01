"""Verify the scheduling, acceptance, and revocation boundaries independently of live swarms."""

from collections import OrderedDict
from concurrent.futures import Future
from pathlib import Path
import tempfile
import threading
import unittest
from unittest.mock import Mock, patch

import libtorrent as lt

from catalog import match
from coordinator import Coordinator
from cross import Feed, Job, _trackers, allocate, regions
from e2e_parallel import torrent


P = 65536
DATA = bytes(range(128)) * 32768
TARGET = torrent("target", DATA, P)
TI = lt.torrent_info(TARGET)
KEY = str(TI.info_hashes().v1)


def fake(raw):
    source = lt.torrent_info(raw)
    feed = object.__new__(Feed)
    feed.mapping = regions(TI, source, match(TI, {0}, raw), range(64))
    feed.key = str(source.info_hashes().v1)
    feed.piece_size = source.piece_length()
    feed.available = [1] * source.num_pieces()
    feed.have = [False] * source.num_pieces()
    feed.stat = dict(verified=0, verified_bytes=0, rejected=0, confidence='full')
    return feed


class SchedulerTests(unittest.TestCase):
    def test_split_without_duplicate_requests_and_reassign(self):
        a, b = fake(torrent("a", DATA, P)), fake(torrent("b", DATA, 2 * P))
        wanted = set(range(64))
        routes = allocate([a, b], wanted, P)
        second = {2 * i + j for i in routes[b] for j in (0, 1)}
        self.assertEqual(len(second), 32)
        self.assertFalse(routes[a] & second)
        self.assertEqual(routes[a] | second, wanted)
        a.available = [0] * 64
        self.assertEqual(allocate([a, b], {0, 1, 4, 5}, P), {a: set(), b: {0, 2}})
        b.stat['rejected'] = 2
        a.available = [1] * 64
        self.assertEqual(allocate([a, b], {0, 1, 4, 5}, P), {a: {0, 1, 4, 5}, b: set()})

    def test_unknown_source_samples_available_tail_first(self):
        f = fake(torrent("other", DATA, 2 * P))
        f.stat['confidence'] = 'size'
        f.available = [0] * 16 + [1] * 16
        self.assertEqual(allocate([f], set(range(64)), P)[f], {16})
        f.stat['verified'] = 1
        self.assertEqual(allocate([f], set(range(64)), P)[f], set(range(16, 32)))

    def test_misleading_equal_size_is_never_published(self):
        raw = torrent('bad', bytes(len(DATA)), 2 * P)
        self.assertEqual(match(TI, {0}, raw)[0].confidence, 'size')
        feed = fake(raw)
        feed.have = [True] * 32
        job = object.__new__(Job)
        job.stop = threading.Event()
        job.lock = threading.Lock()
        job.ti = TI
        job.wanted = {0, 1, 2, 3}
        job._read = Mock(return_value=bytes(2 * P))
        output = Mock()
        job._consume(None, [feed], output, OrderedDict())
        output.publish.assert_not_called()
        self.assertEqual(feed.stat['rejected'], 2)
        self.assertEqual(job.wanted, {0, 1, 2, 3})

    def test_ordinary_inbox_cannot_call_loopback(self):
        with tempfile.TemporaryDirectory() as root:
            url = 'http://127.0.0.1:4567/announce'
            src = torrent('other', DATA, P, url)
            self.assertEqual(_trackers(src, False, Path(root)), [])
            self.assertEqual(_trackers(src, True, Path(root)), [])
            (Path(root) / 'test-tracker-port').write_text('4567')
            self.assertEqual(_trackers(src, False, Path(root)), [url])
            self.assertEqual(_trackers(src, True, Path(root)), [])

    def test_target_boundary_excluded_and_donor_offset_translated(self):
        raw = torrent('packed', DATA, 2 * P, prefix=b'x' * 12345)
        src = lt.torrent_info(raw)
        mapping = regions(TI, src, match(TI, {0}, raw), [1, 63])
        self.assertEqual(list(mapping[1].pieces()), [0, 1])
        self.assertEqual(mapping[1].offset, P + 12345)
        self.assertEqual(list(mapping[63].pieces()), [31, 32])
        self.assertNotIn(0, regions(src, TI, match(src, {1}, TARGET), [0, 1]))


class ControlTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.controller = Coordinator(Path(temp.name), Path(temp.name))
        self.addCleanup(self.controller.close)
        self.q = Mock()
        self.q.files.return_value = [dict(priority=1, index=0, size=len(DATA))]

    def test_only_enrolled_active_task_supplies_metadata(self):
        other = torrent('donor', DATA, P)
        key = str(lt.torrent_info(other).info_hashes().v1)
        self.q.export.return_value = other
        watched = {
            key: dict(state='stalledDL', private=False),
            'c' * 40: dict(state='stalledDL', private=True),
            'd' * 40: dict(state='stoppedDL', private=False),
        }
        with patch('coordinator.Job') as start:
            row = {}
            self.controller.search(self.q, TI, TARGET, [5, 6], row, False, 123, watched)
            self.assertEqual(row['local_candidates'], 1)
            self.q.export.assert_called_once_with(key)
            self.assertEqual(start.call_args.args[-1][0].key, key)
            self.controller.cancel(KEY)
            start.return_value.close.assert_called_once()

    def test_stopping_while_remote_result_arrives_does_not_start_download(self):
        pending = Future()
        pending.set_result(match(TI, {0}, torrent('b', DATA, P)))
        signal = threading.Event()
        self.controller.pending[KEY] = signal, pending
        self.controller.poll(self.q, KEY, {}, False, Mock())
        self.assertTrue(signal.is_set())
        self.assertFalse(self.controller.jobs)
        self.q.export.assert_not_called()
        self.q.peers.assert_not_called()

    def test_public_candidate_uses_current_gaps_and_local_mode_avoids_network(self):
        row = {}
        with patch('coordinator.Job') as start, patch.object(self.controller.pool, 'submit') as submit:
            self.controller.search(self.q, TI, TARGET, [0, 1], row, False, 100)
            submit.assert_not_called()
            self.controller.search(self.q, TI, TARGET, [0, 1], row, True, 101)
            submit.assert_called_once()
            pending = Future()
            pending.set_result(match(TI, {0}, torrent('b', DATA, P)))
            self.controller.pending[KEY] = threading.Event(), pending
            self.q.export.return_value = TARGET
            start.return_value.port = None
            self.controller.poll(self.q, KEY, row, True, lambda *_: [1])
            self.assertEqual(start.call_args.args[2], [1])
            self.assertEqual(row['remote_candidates'], 1)


if __name__ == '__main__':
    unittest.main()
