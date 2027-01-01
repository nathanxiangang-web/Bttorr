"""An untagged bare magnet must wait. Tagging it recovers it without an initial peer."""

import hashlib
import json
import os
import tempfile
import time
from pathlib import Path

import libtorrent as lt

from boost import client, TAG
from e2e import P, status, wait
from prepare import ROOT, R


def run(q, out, library):
    data = os.urandom(16 * P + 13)
    name = out.name + '.bin'
    builder = lt.create_torrent([lt.create_file_entry(name, len(data))], P, lt.create_torrent.v1_only)
    for i in range(builder.num_pieces()):
        builder.set_hash(i, hashlib.sha1(data[i * P : (i + 1) * P]).digest())
    raw = lt.bencode(builder.generate())
    key = str(lt.torrent_info(raw).info_hashes().v1)
    metadata = ROOT / 'inbox' / (out.name + '.torrent')
    (library / 'different-name.bin').write_bytes(data)

    def task():
        return next((t for t in q.tasks() if t['hash'] == key), None)

    if task() or metadata.exists():
        raise RuntimeError('unexpected ID collision')
    submitted = False
    with metadata.open('xb') as stream:
        stream.write(raw)
    try:
        q.add('magnet:?xt=urn:btih:' + key, 'mb-control', save_path=str(out))
        submitted = True
        wait(task, 'register test magnet')
        time.sleep(11)
        if status(key) or task()['state'] not in ('metaDL', 'forcedMetaDL'):
            raise RuntimeError('unexpected action on untagged task')
        print(json.dumps(dict(stage='control', state=task()['state'], untouched=True)), flush=True)
        began = time.monotonic()
        q._write('addTags', hashes=key, tags=TAG)
        wait(lambda: status(key).get('state') == 'complete', 'metadata and data recovery', 65)
        info = status(key)
        target = Path(task()['content_path']).resolve()
        if not target.is_relative_to(out.resolve()) or target.read_bytes() != data:
            raise RuntimeError('unexpected path or bytes')
        if not info.get('metadata_offered') or info['served_bytes'] < len(data) or q.webseeds(key):
            raise RuntimeError('metadata, payload or cleanup not verified')
        print(
            json.dumps(
                dict(
                    stage='complete',
                    metadata_offered=True,
                    bytes_equal=True,
                    pieces=q.pieces(key).count(2),
                    served_bytes=info['served_bytes'],
                    webseeds=0,
                    elapsed_s=round(time.monotonic() - began, 2),
                )
            ),
            flush=True,
        )
    finally:
        metadata.unlink(missing_ok=True)
        if submitted and task():
            q.delete(key)
            wait(lambda: not task(), 'remove test task')


if __name__ == '__main__':
    q = client()
    try:
        with tempfile.TemporaryDirectory(
            prefix='mb-meta-', dir=R / 'downloads'
        ) as out, tempfile.TemporaryDirectory(prefix='mb-meta-', dir=ROOT / 'library') as lib:
            run(q, Path(out), Path(lib))
    finally:
        q.close()
