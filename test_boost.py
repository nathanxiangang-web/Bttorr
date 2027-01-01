"""Worker policy tests. Use temporary state and a simulated qBittorrent only."""

import json
import tempfile
import unittest
from concurrent.futures import Future
from pathlib import Path
from unittest.mock import Mock, patch

import boost


KEY = '1' * 40
OTHER = '2' * 40
USER_SEED = 'https://user.example.org/file'
BOOST_SEED = 'https://boost.example.org/file'


def task(key=KEY, **overrides):
    result = dict(
        hash=key,
        tags='personal, boost',
        state='stalledDL',
        progress=0.5,
        amount_left=100,
        dlspeed=0,
        infohash_v1=key,
        private=False,
    )
    result.update(overrides)
    return result


class WorkerTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.clock = self.enterContext(patch('boost.time.time', return_value=100))
        self.enterContext(patch('builtins.print'))
        self.ti = self.enterContext(patch('boost.checked_torrent')).return_value
        self.ti.priv.return_value = False
        self.ti.num_files.return_value = 1
        self.ti.num_pieces.return_value = 4
        self.ti.layout.return_value.file_size.return_value = 200
        self.q = Mock(spec=boost.Qbt)
        self.q.tasks.return_value = [task()]
        self.q.pieces.return_value = [2, 2, 0, 0]
        self.q.files.return_value = [dict(size=200, priority=1, piece_range=[0, 3])]
        self.seeds = {USER_SEED}
        self.q.webseeds.side_effect = lambda key: list(self.seeds)
        self.q.add_webseeds.side_effect = lambda key, urls: self.seeds.update(urls)
        self.q.remove_webseeds.side_effect = lambda key, urls: self.seeds.difference_update(urls)
        self.bridge = Mock(spec=boost.Bridge)
        self.bridge.served.return_value = 0
        self.bridge.register.return_value = None
        self.worker = boost.Worker(self.q, self.bridge, self.root, stall=8, online=True)
        self.addCleanup(self.worker.close)
        self.submit = self.enterContext(patch.object(self.worker.pool, 'submit', return_value=Future()))

    def tick(self, now=100):
        self.clock.return_value = now
        return self.worker.tick()['tasks']

    def test_exact_tag_and_stall_after_last_progress(self):
        self.q.tasks.return_value.extend(
            [task(OTHER, tags='preboost,boost-old'), task('3' * 40, tags='')]
        )
        self.assertEqual(set(self.tick()), {KEY})
        self.q.tasks.return_value[0]['amount_left'] -= 1
        self.tick(107)
        self.tick(114)
        self.q.export.assert_not_called()
        self.assertEqual(self.tick(115)[KEY]['state'], 'probing')
        self.q.export.assert_called_once_with(KEY)
        self.submit.assert_called_once_with(boost.public_sources, KEY)

    def test_private_inactive_and_unsupported_not_supplemented(self):
        self.q.tasks.return_value = [
            task(private=True),
            task(OTHER, isPrivate=True),
            task('3' * 40, state='stoppedDL'),
            task('4' * 40, state='error'),
            task('5' * 40, infohash_v1='0' * 40),
        ]
        self.tick()
        rows = self.tick(110)
        self.assertEqual(
            [rows[k]['state'] for k in (KEY, OTHER, '3' * 40, '4' * 40, '5' * 40)],
            ['private', 'private', 'inactive', 'inactive', 'unsupported'],
        )
        self.q.export.assert_not_called()
        self.q.add_webseeds.assert_not_called()
        self.bridge.register.assert_not_called()
        self.submit.assert_not_called()

    def test_private_bit_from_metadata(self):
        self.ti.priv.return_value = True
        self.tick()
        self.assertEqual(self.tick(108)[KEY]['state'], 'private')
        self.q.files.assert_not_called()
        self.bridge.register.assert_not_called()
        self.submit.assert_not_called()

    def test_missing_indices_skip_unselected_and_zero_size(self):
        self.q.files.return_value = [
            dict(size=50, priority=1, piece_range=[0, 1]),
            dict(size=50, priority=4, piece_range=[1, 2]),
            dict(size=100, priority=0, piece_range=[2, 3]),
            dict(size=0, priority=1, piece_range=[3, 3]),
        ]
        self.q.pieces.return_value = [2, 1, 0, 0]
        self.assertEqual(boost.missing_indices(self.q, KEY, self.ti), [1, 2])
        self.q.files.return_value[0]['piece_range'] = [0, 4]
        with self.assertRaises(ValueError):
            boost.missing_indices(self.q, KEY, self.ti)

    def test_empty_bitfield_after_metadata(self):
        self.q.pieces.return_value = []
        self.q.files.return_value[0]['progress'] = 0
        self.assertEqual(boost.missing_indices(self.q, KEY, self.ti), [0, 1, 2, 3])
        self.q.files.return_value[0]['progress'] = 0.5
        with self.assertRaises(ValueError):
            boost.missing_indices(self.q, KEY, self.ti)

    def test_donors_scope_path_and_selected_files(self):
        directory = self.root / 'downloads' / 'incoming'
        self.q.tasks.return_value = [
            task(),
            task(OTHER, save_path=str(directory)),
            task('3' * 40, save_path=str(directory), tags='boost-test'),
            task('4' * 40, save_path=str(directory), private=True),
            task('5' * 40, save_path=str(directory), progress=0),
            task('6' * 40, save_path=str(self.root / 'elsewhere')),
            task('7' * 40, save_path=str(directory), private=None),
        ]
        self.tick()
        self.q.files.return_value = [
            dict(name='good.bin', size=200, priority=1, progress=0.5),
            dict(name='../other.bin', size=200, priority=1, progress=1),
            dict(name='skipped.bin', size=200, priority=0, progress=1),
            dict(name='empty.bin', size=200, priority=1, progress=0),
            dict(name='short.bin', size=10, priority=1, progress=1),
        ]
        self.assertEqual(
            list(self.worker.donors(KEY, self.ti)), [directory / 'good.bin', directory / 'good.bin.!qB']
        )
        self.assertTrue(all(c.args[0] in (OTHER, '6' * 40) for c in self.q.files.call_args_list))

    def test_untag_releases_only_owned_seeds_and_cancels_lookup(self):
        self.tick()
        self.tick(108)
        pending = self.worker.lookup[KEY]
        self.assertEqual(self.worker.attach(KEY, [USER_SEED, BOOST_SEED, BOOST_SEED]), 1)
        self.assertEqual(json.loads((self.root / 'managed.json').read_bytes()), {KEY: [BOOST_SEED]})
        self.q.tasks.return_value = [task(tags='other')]
        self.assertFalse(self.tick(109))
        self.assertTrue(pending.cancelled())
        self.bridge.unregister.assert_called_with(KEY)
        self.q.remove_webseeds.assert_called_once_with(KEY, [BOOST_SEED])
        self.assertEqual(self.seeds, {USER_SEED})
        self.assertEqual(json.loads((self.root / 'managed.json').read_bytes()), {})
        self.q.delete.assert_not_called()

    def test_task_gone_no_client_mutations(self):
        self.worker.attach(KEY, [BOOST_SEED])
        self.q.tasks.return_value = []
        self.assertEqual(self.tick(), {})
        self.q.remove_webseeds.assert_not_called()
        self.assertFalse(self.worker.owned)

    def test_cleanup_failed_readback_retains_ownership_until_retry(self):
        self.worker.attach(KEY, [BOOST_SEED])
        self.q.tasks.return_value = [task(tags='')]
        self.q.remove_webseeds.side_effect = None
        self.assertEqual(self.tick()[KEY]['state'], 'cleanup_pending')
        self.assertIn(KEY, self.worker.owned)
        self.q.remove_webseeds.side_effect = lambda key, urls: self.seeds.difference_update(urls)
        self.assertEqual(self.tick(102), {})
        self.assertEqual(self.seeds, {USER_SEED})

    def test_probe_result_rechecks_current_task_before_write(self):
        self.tick()
        self.tick(108)
        for latest in (
            [],
            [task(tags='')],
            [task(private=True)],
            [task(state='stoppedDL')],
            [task(progress=1, amount_left=0)],
        ):
            with self.subTest(latest=latest):
                completed = Future()
                completed.set_result(([BOOST_SEED], 1, 0))
                self.worker.lookup[KEY] = completed
                self.q.tasks.side_effect = [[task()], latest]
                row = self.tick(110)[KEY]
                self.assertEqual(row['state'], 'no_source')
                self.assertNotIn(KEY, self.worker.lookup)
                self.assertNotIn(KEY, self.worker.owned)
                self.q.add_webseeds.assert_not_called()

    def test_first_verified_mirror_before_full_catalog(self):
        self.worker.relay = True
        self.bridge.register_mirrors.return_value = BOOST_SEED
        self.tick()
        self.tick(108)
        self.assertEqual(self.tick(154)[KEY]['state'], 'probing')
        self.submit.call_args.args[-1]('https://archive.archlinux.org/file')
        self.assertEqual(self.tick(156)[KEY]['state'], 'supplemented')
        self.assertFalse(self.worker.lookup[KEY].done())
        self.worker.lookup[KEY].set_result((['https://archive.archlinux.org/file'], 2, 0))
        self.assertEqual(self.tick(158)[KEY]['candidates'], 2)
        self.q.add_webseeds.assert_called_once_with(KEY, [BOOST_SEED])

    def test_accepted_probe_result_and_completion(self):
        self.tick()
        self.tick(108)
        self.worker.lookup[KEY].set_result(([USER_SEED, BOOST_SEED], 2, 0))
        row = self.tick(110)[KEY]
        self.assertEqual(row['added'], 1)
        self.q.add_webseeds.assert_called_once_with(KEY, [BOOST_SEED])
        self.q.tasks.return_value = [task(progress=1, amount_left=0, state='uploading')]
        self.assertEqual(self.tick(112)[KEY]['state'], 'complete')
        self.assertEqual(self.seeds, {USER_SEED})

    def test_metadata_probe_rechecks_tag(self):
        self.q.tasks.return_value = [task(state='metaDL')]
        self.tick()
        self.tick(108)
        self.worker.meta_pending[KEY].set_result(b'metadata')
        self.q.tasks.side_effect = [[task(state='metaDL')], [task(state='metaDL', tags='')]]
        with patch('boost.meta_source.Source') as source:
            self.tick(110)
            source.assert_not_called()
        self.q.peers.assert_not_called()

    def test_profile_switch_requires_empty_queue_and_preserves_web_ui(self):
        with self.assertRaises(SystemExit):
            boost.peer_mode(self.q, 'standard')
        self.q._request.assert_not_called()
        self.q.tasks.return_value = []
        prefs = dict(web_ui_address='127.0.0.1', ssrf_mitigation=True)

        def api(method, path, **kwargs):
            if method == 'POST':
                self.assertEqual(path, 'app/setPreferences')
                changes = json.loads(kwargs['data']['json'])
                self.assertEqual(
                    set(changes),
                    {
                        'current_network_interface',
                        'current_interface_name',
                        'current_interface_address',
                        'dht',
                        'pex',
                        'lsd',
                        'upnp',
                    },
                )
                prefs.update(changes)
            else:
                self.assertEqual(path, 'app/preferences')
                return Mock(**{'json.return_value': prefs})

        self.q._request.side_effect = api
        for mode in ('standard', 'local'):
            self.assertEqual(boost.peer_mode(self.q, mode), mode)
            self.assertFalse(prefs['upnp'])
            self.assertFalse(prefs['lsd'])
        prefs['web_ui_address'] = '0.0.0.0'
        with self.assertRaises(SystemExit):
            boost.peer_mode(self.q)


if __name__ == '__main__':
    unittest.main()
