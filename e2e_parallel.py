"""One bare magnet, two complementary swarms and an unrelated same-size torrent."""

from contextlib import ExitStack
import argparse
import hashlib
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import struct
import tempfile
import threading
import time
from urllib.parse import unquote_to_bytes, urlsplit

import libtorrent as lt

from boost import TAG, client, peer_mode
from e2e import P, TOTAL, status, wait
from meta_source import _session
from prepare import R, ROOT


class Announce(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def do_GET(self):
        url = urlsplit(self.path)
        if url.path != '/announce':
            return self.send_error(404)
        query = dict(field.partition('=')[::2] for field in url.query.split('&'))
        key = unquote_to_bytes(query.get('info_hash', '').replace('+', ' ')).hex()
        self.server.announced.add(key)
        peers = self.server.endpoints.get(key, b'')
        body = lt.bencode({b'interval': 30, b'peers': peers})
        self.send_response(200)
        self.send_header('Content-Type', 'text/plain')
        self.send_header('Content-Length', str(len(body)))
        self.end_headers()
        self.wfile.write(body)


def torrent(name, data, piece, tracker=None, prefix=b''):
    files = [lt.create_file_entry(name, len(data))]
    if prefix:
        files = [
            lt.create_file_entry('box/00.txt', len(prefix)),
            lt.create_file_entry('box/' + name, len(data)),
        ]
        data = prefix + data
    builder = lt.create_torrent(files, piece, lt.create_torrent.v1_only)
    for i in range(builder.num_pieces()):
        builder.set_hash(i, hashlib.sha1(data[i * piece : (i + 1) * piece]).digest())
    if tracker:
        builder.add_tracker(tracker)
    return lt.bencode(builder.generate())


def partial(stack, root, raw, data, second):
    session = _session()  # Loopback listener, outgoing interface and IP filter.
    p = lt.add_torrent_params()
    p.ti, p.save_path = lt.torrent_info(raw), str(root)
    p.upload_limit = 320 * 1024
    f = lt.torrent_flags
    p.flags &= ~(f.paused | f.auto_managed)
    p.flags |= f.disable_pex | f.disable_dht | f.disable_lsd | f.apply_ip_filter | f.upload_mode
    p.flags |= f.override_trackers  # Only the downloader should contact the tracker.
    h = session.add_torrent(p)
    stack.callback(session.remove_torrent, h)
    wait(lambda: h.status().state == lt.torrent_status.downloading, 'start partial peer')
    piece, half = p.ti.piece_length(), p.ti.num_pieces() // 2
    indices = range(half, p.ti.num_pieces()) if second else range(half)
    for i in indices:
        h.add_piece(i, data[i * piece : (i + 1) * piece], 0)
    wait(lambda: h.status().num_pieces == len(indices) and session.listen_port(), 'verify partial peer')
    return h, struct.pack('!4BH', 127, 0, 0, 1, session.listen_port())


def setup(stack, root, data, inbox, runtime=R, packed=False):
    tracker = stack.enter_context(ThreadingHTTPServer(('127.0.0.1', 0), Announce))
    tracker.endpoints, tracker.announced = {}, set()
    url = f'http://127.0.0.1:{tracker.server_port}/announce'
    thread = threading.Thread(target=tracker.serve_forever, daemon=True)
    thread.start()
    stack.callback(thread.join)
    stack.callback(tracker.shutdown)
    permit = runtime / 'test-tracker-port'
    port = str(tracker.server_port)

    def revoke():
        if permit.exists() and permit.stat().st_ino == inode and permit.read_text() == port:
            permit.unlink()

    with permit.open('x') as file:
        inode = os.fstat(file.fileno()).st_ino
        stack.callback(revoke)
        file.write(port)
    keys, peers = {}, {}
    for label in ('target', 'first', 'last', 'wrong'):
        source = os.urandom(len(data)) if label == 'wrong' else data
        name = f'{root.name}-{label}'
        prefix = b'x' * 12345 if label == 'last' and packed else b''
        raw = torrent(
            name + '.bin',
            source,
            2 * P if label == 'last' else P,
            None if label == 'target' else url,
            prefix,
        )
        key = keys[label] = str(lt.torrent_info(raw).info_hashes().v1)
        if label in ('first', 'last'):
            peers[label], tracker.endpoints[key] = partial(
                stack, root / label, raw, prefix + data, label == 'last'
            )
        path = inbox / (name + '.torrent')
        with path.open('xb') as file:
            stack.callback(path.unlink, missing_ok=True)
            file.write(raw)
    return keys, peers, tracker


def run(q, root, stack, packed=False):
    if peer_mode(q) != 'local':
        raise RuntimeError('requires isolated local peer mode')
    data = os.urandom(P * TOTAL)
    keys, peers, tracker = setup(stack, root, data, ROOT / 'inbox', packed=packed)
    dest = root / 'client'
    dest.mkdir()
    key = keys['target']

    def task():
        return next((t for t in q.tasks() if t['hash'] == key), None)

    if len(set(keys.values())) != 4 or any(t['hash'] in keys.values() for t in q.tasks()):
        raise RuntimeError('unexpected task ID collision')
    report = dict(
        test_id=key[:10], packed=packed, simultaneous_samples=0, uploaded={label: 0 for label in peers}
    )
    windows = {}

    def finished():
        sent = {label: h.status().total_payload_upload for label, h in peers.items()}
        changed = {k for k in sent if sent[k] > report['uploaded'][k]}
        if len(changed) > 1:
            report['simultaneous_samples'] += 1
        windows.setdefault(int(time.monotonic() - began), set()).update(changed)
        report['overlap_seconds'] = sum(len(v) == 2 for v in windows.values())
        info = status(key)
        report.update(
            uploaded=sent,
            announced=[label for label, k in keys.items() if k in tracker.announced],
            worker=info.get('state'),
            cross=info.get('cross'),
            metadata_offered=info.get('metadata_offered', False),
            received=q.pieces(key).count(2),
        )
        return (
            report['received'] == TOTAL
            and info.get('state') == 'complete'
            and not q.webseeds(key)
            and q.files(key)[0]['progress'] == 1
        )

    began = time.monotonic()
    try:
        q.add('magnet:?xt=urn:btih:' + key, TAG, save_path=str(dest))
        wait(task, 'register bare magnet')
        wait(finished, 'recover from two independent swarms and release WebSeeds', 150)
        target = Path(task()['content_path']).resolve()
        if not target.is_relative_to(dest.resolve()) or target.read_bytes() != data:
            raise RuntimeError('unexpected destination or bytes')
        if report['announced'] != ['first', 'last'] or min(report['uploaded'].values()) < len(data) // 2:
            raise RuntimeError('unexpected swarms or incomplete peer contributions')
        cross = report.get('cross') or {}
        if (
            not report['metadata_offered']
            or report['overlap_seconds'] < 2
            or cross.get('parallel_seconds', 0) < 2
            or cross.get('verified') != TOTAL
            or set(cross['sources']) != {keys['first'], keys['last']}
            or any(v['verified'] != TOTAL // 2 for v in cross['sources'].values())
        ):
            raise RuntimeError('parallel transfer evidence incomplete')
        report.update(bytes_equal=True, webseeds=0, elapsed_s=round(time.monotonic() - began, 2))
        print(json.dumps(report), flush=True)
    except Exception as exc:
        report.update(error=type(exc).__name__, cross=status(key).get('cross'))
        print(json.dumps(report), flush=True)
        raise
    finally:
        current = task()
        if current and Path(current['save_path']).resolve() == dest.resolve():
            q.delete(key)
            wait(lambda: not task(), 'remove temporary magnet')


if __name__ == '__main__':
    parser = argparse.ArgumentParser()
    parser.add_argument('--packed', action='store_true')
    args = parser.parse_args()
    with ExitStack() as stack:
        q = client()
        stack.callback(q.close)
        folder = stack.enter_context(tempfile.TemporaryDirectory(dir=R, prefix='mb-parallel-'))
        run(q, Path(folder), stack, args.packed)
