"""Two incomplete qBittorrent tasks with different BT v1 piece boundaries."""

import hashlib
import json
import os
from pathlib import Path
import tempfile
import time

import libtorrent as lt

from e2e import P, PREFIX, TOTAL, status, wait
from prepare import R, SECRET
from qbt import Qbt, QbtError


def fixture(root, label, data, width, first, last):
    path = root / label
    path.mkdir()
    name = f'{root.name}-{label}.bin'
    size = P * width
    builder = lt.create_torrent([lt.create_file_entry(name, len(data))], size, lt.create_torrent.v1_only)
    for i in range(builder.num_pieces()):
        builder.set_hash(i, hashlib.sha1(data[i * size : (i + 1) * size]).digest())
    raw = lt.bencode(builder.generate())
    key = str(lt.torrent_info(raw).info_hashes().v1)
    with (path / name).open('xb') as file:
        file.truncate(len(data))
        file.seek(first * size)
        file.write(data[first * size : last * size])
    expected = [2 if first <= i < last else 0 for i in range(builder.num_pieces())]
    return key, raw, path, expected


def run(q, root):
    data = os.urandom(P * TOTAL)
    jobs = [fixture(root, 'A', data, 1, 0, PREFIX), fixture(root, 'B', data, 2, PREFIX // 2, TOTAL // 2)]
    keys = {j[0] for j in jobs}

    def tasks():
        return {t['hash']: t for t in q.tasks() if t['hash'] in keys}

    if len(keys) != 2 or tasks():
        raise RuntimeError('unexpected ID collision')
    submitted = []
    began = time.monotonic()
    result = {path.name: dict(id=key[:10], total=len(expected)) for key, _, path, expected in jobs}
    rechecked = set()
    try:
        for key, raw, path, expected in jobs:
            q.add(raw, 'boost', save_path=str(path))
            submitted.append(key)
        wait(lambda: len(tasks()) == 2, 'register both tasks')

        def ready():
            current = tasks()
            ok = True
            for key, _, path, expected in jobs:
                state = current[key]['state']
                pieces = q.pieces(key)
                row = result[path.name]
                row.update(initial=pieces.count(2), state=state)
                if pieces != expected or state.startswith('checking'):
                    ok = False
                    if (
                        state in ('downloading', 'stalledDL', 'forcedDL')
                        and key not in rechecked
                        and time.monotonic() - began > 3
                    ):
                        rechecked.add(key)
                        q._write('recheck', hashes=key)
            return ok

        wait(ready, 'verify initial 40/64 and 12/32 complementary ranges', 30)
        for key, _, path, expected in jobs:
            if q.webseeds(key) or q.files(key)[0]['progress'] >= 1:
                raise RuntimeError('unexpected initial WebSeed or entire file')
        print(json.dumps(dict(stage='initial', tasks=result)), flush=True)

        def finished():
            current = tasks()
            done = True
            for key, _, path, expected in jobs:
                info = status(key)
                row = result[path.name]
                row.update(
                    state=current[key]['state'],
                    worker=info.get('state'),
                    covered=info.get('covered'),
                    added=info.get('added'),
                    received=q.pieces(key).count(2),
                    webseeds=len(q.webseeds(key)),
                    progress=q.files(key)[0]['progress'],
                )
                if (
                    row['received'] != len(expected)
                    or row['webseeds']
                    or row['progress'] != 1
                    or row['worker'] != 'complete'
                ):
                    done = False
            return done

        wait(finished, 'two-task automatic repair and managed WebSeed cleanup', 120)
        current = tasks()
        for key, _, path, expected in jobs:
            target = Path(current[key]['content_path']).resolve()
            if not target.is_relative_to(path.resolve()) or target.read_bytes() != data:
                raise RuntimeError('unexpected output path or bytes')
            result[path.name]['bytes_equal'] = True
        print(
            json.dumps(
                dict(
                    stage='complete',
                    tasks=result,
                    bytes_each=len(data),
                    elapsed_s=round(time.monotonic() - began, 2),
                )
            ),
            flush=True,
        )
    except Exception as exc:
        print(
            json.dumps(
                dict(
                    stage='failed',
                    tasks=result,
                    error=str(exc) if isinstance(exc, (TimeoutError, QbtError)) else type(exc).__name__,
                )
            ),
            flush=True,
        )
        raise
    finally:
        live = tasks()
        for key in submitted:
            if key in live:
                q.delete(key)
        wait(lambda: not tasks(), 'remove only the two temporary tasks')


def main():
    config = json.loads(SECRET.read_bytes())
    q = Qbt('http://127.0.0.1:18932', config['username'], config['password'])
    try:
        with tempfile.TemporaryDirectory(dir=R / 'downloads', prefix='mb-donor-') as folder:
            run(q, Path(folder))
    finally:
        q.close()


if __name__ == '__main__':
    main()
