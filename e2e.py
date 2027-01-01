"""Run against the isolated dev instance. No external tracker or public peers."""

import hashlib
import json
import os
import tempfile
import time
from pathlib import Path

import libtorrent as lt

from prepare import R, ROOT, SECRET
from qbt import Qbt, QbtError

P = 64 * 1024
TOTAL = 64
PREFIX = 40


def wait(check, label, timeout=20):
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        result = check()
        if result:
            return result
        time.sleep(0.25)
    raise TimeoutError(label)


def partial_peer(folder, name, content):
    builder = lt.create_torrent([lt.create_file_entry(name, len(content))], P, lt.create_torrent.v1_only)
    for i in range(TOTAL):
        builder.set_hash(i, hashlib.sha1(content[i * P : (i + 1) * P]).digest())
    ti = lt.torrent_info(builder.generate())
    ses = lt.session(
        dict(
            listen_interfaces='127.0.0.1:0',
            outgoing_interfaces='127.0.0.1',
            enable_natpmp=False,
            enable_upnp=False,
            enable_dht=False,
            dht_bootstrap_nodes='',
            enable_lsd=False,
            min_reconnect_time=1,
        )
    )
    p = lt.add_torrent_params()
    p.ti, p.save_path = ti, str(folder)
    f = lt.torrent_flags
    p.flags &= ~(f.paused | f.auto_managed)
    p.flags |= f.disable_pex | f.disable_dht | f.disable_lsd
    h = ses.add_torrent(p)
    wait(lambda: h.status().state == lt.torrent_status.downloading, 'partial peer start')
    for i in range(PREFIX):
        h.add_piece(i, content[i * P : (i + 1) * P], 0)
    wait(lambda: h.status().num_pieces == PREFIX and ses.listen_port(), 'prepare 40 pieces')
    return ses, h, str(ti.info_hashes().v1)


def status(key):
    try:
        return json.loads((R / 'status.json').read_bytes())['tasks'].get(key, {})
    except (FileNotFoundError, KeyError, ValueError):
        return {}


def run(q, out, library):
    data = os.urandom(P * TOTAL)
    name = out.name + '.bin'
    session, source, key = partial_peer(out / 'peer', name, data)
    dest = out / 'client'
    dest.mkdir()

    def task():
        return next((t for t in q.tasks() if t['hash'] == key), None)

    if task():
        raise RuntimeError('unexpected task ID collision')
    report = dict(qbt=q.version(), api=q.api_version(), test_id=key[:10])
    submitted = False
    last = 0.0
    began = time.monotonic()
    try:
        q.add('magnet:?xt=urn:btih:' + key, 'boost', save_path=str(dest))
        submitted = True
        wait(task, 'magnet registration')

        def prefix_received():
            nonlocal last
            bits = q.pieces(key)
            report['received'] = bits.count(2)
            if bits == [2] * PREFIX + [0] * (TOTAL - PREFIX):
                return True
            now = time.monotonic()
            if now - last > 2:
                last = now
                q.peers(key, [f'127.0.0.1:{session.listen_port()}'])
                if now - began > 3:
                    source.connect_peer(('127.0.0.1', 18934))
            return False

        wait(prefix_received, 'receive metadata and 40 pieces', 45)
        source.pause()
        wait(lambda: source.status().paused, 'pause partial peer')
        if source.status().num_pieces != PREFIX or q.webseeds(key):
            raise RuntimeError('unexpected initial coverage')
        report.update(metadata=True, initial=PREFIX, missing=TOTAL - PREFIX)
        print(json.dumps(report), flush=True)
        (library / '00-wrong.bin').write_bytes(os.urandom(len(data)))
        for a, b in [(40, 52), (52, 64)]:
            with (library / f'fragment-{a}.bin').open('wb') as f:
                f.truncate(len(data))
                f.seek(a * P)
                f.write(data[a * P : b * P])

        def finished():
            info = status(key)
            bits = q.pieces(key)
            report.update(
                received=bits.count(2),
                worker=info.get('state'),
                covered=info.get('covered'),
                webseeds=len(q.webseeds(key)),
            )
            return (
                report['received'] == TOTAL
                and report['worker'] == 'complete'
                and not report['webseeds']
                and q.files(key)[0]['progress'] == 1
            )

        wait(finished, 'auto-boost, verification and WebSeed cleanup', 100)
        target = Path(task()['content_path']).resolve()
        if not target.is_relative_to(dest.resolve()) or target.read_bytes() != data:
            raise RuntimeError('unexpected destination or bytes')
        report.update(bytes_equal=True, bytes=len(data), elapsed_s=round(time.monotonic() - began, 2))
        print(json.dumps(report), flush=True)
    except Exception as exc:
        report['failed'] = type(exc).__name__
        if isinstance(exc, (TimeoutError, QbtError)):
            report['reason'] = str(exc)
        try:
            current = task() or {}
            report.update(
                state=current.get('state'),
                peers=current.get('num_leechs'),
                worker=status(key).get('state'),
                webseeds=len(q.webseeds(key)) if current else 0,
            )
        except Exception:
            pass
        print(json.dumps(report), flush=True)
        raise
    finally:
        if submitted and task():
            q.delete(key)
            wait(lambda: not task(), 'test task cleanup')
        session.remove_torrent(source)


def main():
    cfg = json.loads(SECRET.read_bytes())
    q = Qbt('http://127.0.0.1:18932', username=cfg['username'], password=cfg['password'])
    try:
        with tempfile.TemporaryDirectory(prefix='mb-e2e-', dir=R) as out, tempfile.TemporaryDirectory(
            prefix='mb-e2e-', dir=ROOT / 'library'
        ) as library:
            run(q, Path(out), Path(library))
    finally:
        q.close()


if __name__ == '__main__':
    main()
