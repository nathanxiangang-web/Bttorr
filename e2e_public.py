"""Small live download. No BT peers, seed URL or filename in the input."""

import hashlib
import json
import tempfile
import time
from pathlib import Path

from boost import client, peer_mode
from e2e import status, wait
from find import checked_torrent
from prepare import R

KEY = 'cdf37bb22c748fa8cb1594bdc39efed1bcd5cc31'  # Arch Linux 2025.12.01


def run(q, folder):
    def task():
        return next((t for t in q.tasks() if t['hash'] == KEY), None)

    if peer_mode(q) != 'local' or task():
        raise RuntimeError('requires isolated local peers and no existing task with the test ID')
    started = time.monotonic()
    submitted = False
    try:
        q.add('magnet:?xt=urn:btih:' + KEY, 'boost', save_path=str(folder))
        submitted = True
        wait(task, 'register magnet')
        wait(lambda: task()['state'] not in ('metaDL', 'forcedMetaDL'), 'obtain metadata', 100)
        ti = checked_torrent(q.export(KEY), KEY)
        print(
            json.dumps(
                dict(
                    stage='metadata',
                    name=ti.name(),
                    size=ti.total_size(),
                    elapsed_s=round(time.monotonic() - started, 2),
                )
            ),
            flush=True,
        )
        wait(lambda: q.pieces(KEY).count(2) >= 2, 'receive two complete public pieces', 180)
        completed = [i for i, v in enumerate(q.pieces(KEY)) if v == 2]
        before = status(KEY)
        q.stop(KEY)
        wait(lambda: task()['state'] == 'stoppedDL', 'stop sample')
        wait(lambda: not q.webseeds(KEY) and status(KEY).get('state') == 'inactive', 'clean WebSeeds')
        report = status(KEY)
        target = Path(task()['content_path']).resolve()
        if not target.is_relative_to(folder.resolve()) or not before.get('metadata_offered'):
            raise RuntimeError('unverified task path or metadata origin')
        size = 0
        with target.open('rb') as stream:
            for i in completed:
                stream.seek(i * ti.piece_length())
                data = stream.read(ti.piece_size(i))
                if hashlib.sha1(data).digest() != ti.hash_for_piece(i):
                    raise RuntimeError('disk piece mismatch')
                size += len(data)
        if report.get('served_bytes', 0) < size or not report.get('probed'):
            raise RuntimeError('missing mirror transfer evidence')
        print(
            json.dumps(
                dict(
                    stage='sample',
                    verified_pieces=completed,
                    verified_bytes=size,
                    served_bytes=report['served_bytes'],
                    mirrors=report['probed'],
                    alternate_torrents=report.get('candidates'),
                    webseeds=0,
                    elapsed_s=round(time.monotonic() - started, 2),
                )
            ),
            flush=True,
        )
    finally:
        if submitted and task():
            q.delete(KEY)
            wait(lambda: not task(), 'remove test task')


if __name__ == '__main__':
    q = client()
    try:
        with tempfile.TemporaryDirectory(prefix='mb-arch-', dir=R / 'downloads') as out:
            run(q, Path(out))
    finally:
        q.close()
