"""Tag-scoped qBittorrent recovery worker, with an optional public mirror search."""

from __future__ import annotations

import argparse
import concurrent.futures as futures
import json
import os
import queue
import signal
import threading
import time
from pathlib import Path

import libtorrent as lt

from bridge import Bridge
from coordinator import Coordinator
from find import checked_torrent, discover
import meta_source
from prepare import ROOT, R, SECRET
from qbt import Qbt, QbtError


TAG = 'boost'
ACTIVE = {'downloading', 'stalledDL', 'forcedDL'}
BRIDGE_PORT = 18933


def write_json(path, obj):
    tmp = path.with_suffix('.tmp')
    with tmp.open('w', encoding='utf8') as stream:
        json.dump(obj, stream, ensure_ascii=False, indent=2)
        stream.flush()
        os.fsync(stream.fileno())
    os.replace(tmp, path)


def tagged(task):
    return TAG in {v.strip() for v in task.get('tags', '').split(',')}


def eligible(task):
    if task.get('private') or task.get('isPrivate'):
        return 'private'
    if task['state'] in ('metaDL', 'forcedMetaDL'):
        return 'awaiting_metadata'
    if task.get('progress') == 1 and task.get('amount_left') == 0:
        return 'complete'
    if task['state'] not in ACTIVE:
        return 'inactive'
    if task.get('infohash_v1') in ('', '0' * 40):
        return 'unsupported'
    return 'active'


def missing_indices(q, key, ti):
    states = q.pieces(key)
    files = q.files(key)
    # The client can return [] after BEP 9, before the first payload piece.
    if not states and files and all(f.get('progress') == 0 for f in files):
        states = [0] * ti.num_pieces()
    if len(states) != ti.num_pieces():
        raise ValueError('unexpected piece count')
    selected = set()
    for f in files:
        if f['priority'] > 0 and f['size'] > 0:
            first, last = f['piece_range']
            if not 0 <= first <= last < len(states):
                raise ValueError('invalid file range')
            selected.update(range(first, last + 1))
    return [i for i in sorted(selected) if states[i] != 2]


def public_sources(key, on_pass=None):
    # No private filename, tracker credentials or client data goes to the providers.
    result = discover('magnet:?xt=urn:btih:' + key, online=True, do_probe=True, on_pass=on_pass)
    seeds = [v['url'] for v in result['http'] if v['status'] == 'sample_pass']
    return seeds[:3], len(result['others']), len(result['errors'])


class Worker:
    def __init__(self, q, bridge, runtime, stall=8, online=True, relay=False, cross=None):
        self.cross = cross
        self.q, self.bridge, self.runtime = q, bridge, Path(runtime)
        self.stall, self.online = stall, online
        self.relay = relay
        self.rows = {}
        self.owned_path = self.runtime / 'managed.json'
        self.owned = json.loads(self.owned_path.read_text()) if self.owned_path.exists() else {}
        self.pool = futures.ThreadPoolExecutor(max_workers=2)
        self.lookup = {}
        self.early = {}
        self.meta_pending = {}
        self.sources = {}
        self.watched = {}

    def close(self):
        if self.cross:
            self.cross.close()
        for key in list(self.owned):
            try:
                self.cleanup(key)
            except QbtError:
                pass  # Keep the persisted ownership record for the next run.
        for key in list(self.sources):
            self.stop_meta(key)
        self.pool.shutdown(wait=False, cancel_futures=True)
        self.bridge.close()
        self.q.close()

    def _persist(self):
        write_json(self.owned_path, self.owned)

    def cleanup(self, key, exists=True):
        if self.cross:
            self.cross.cancel(key)
        # Remove only addresses recorded as added by this worker. Never delete user data.
        self.stop_meta(key)
        self.bridge.unregister(key)
        self.early.pop(key, None)
        if key in self.lookup:
            self.lookup.pop(key).cancel()
        if key not in self.owned:
            return
        if exists:
            current = set(self.q.webseeds(key))
            remove = [u for u in self.owned[key] if u in current]
            if remove:
                self.q.remove_webseeds(key, remove)
                if set(remove).intersection(self.q.webseeds(key)):
                    raise QbtError('WebSeed removal not confirmed')
        del self.owned[key]
        self._persist()

    def stop_meta(self, key):
        if key in self.meta_pending:
            self.meta_pending.pop(key).cancel()
        if key in self.sources:
            self.sources.pop(key).close()

    def metadata(self, key, row, now):
        row['state'] = 'awaiting_metadata'
        if now - row.setdefault('waiting_since', now) < self.stall:
            return
        if key in self.sources:
            if now >= row['source_expiry']:
                self.stop_meta(key)
            return
        if key not in self.meta_pending:
            if now >= row.get('metadata_retry', 0) and len(self.meta_pending) + len(self.sources) < 2:
                self.meta_pending[key] = self.pool.submit(
                    meta_source.lookup, key, ROOT / 'inbox', self.online
                )
                row['metadata_retry'] = now + 60
            return
        if not self.meta_pending[key].done():
            return
        raw = self.meta_pending.pop(key).result()
        if raw is None:
            return
        latest = next((t for t in self.q.tasks() if t['hash'] == key), None)
        if not latest or not tagged(latest) or eligible(latest) != 'awaiting_metadata':
            return
        source = self.sources[key] = meta_source.Source(raw, key, self.runtime)
        row['source_expiry'] = now + 30
        source.connect(18934)
        self.q.peers(key, [f'127.0.0.1:{source.port}'])
        row['metadata_offered'] = True

    def donors(self, key, ti):
        layout = ti.layout()
        sizes = {layout.file_size(i) for i in range(ti.num_files())}
        root = self.runtime / 'downloads'
        for other, task in self.watched.items():
            if (
                other == key
                or task.get('private') is not False
                or eligible(task) in ('private', 'awaiting_metadata', 'unsupported')
            ):
                continue
            if not task.get('progress') or not task.get('save_path'):
                continue
            try:
                files = self.q.files(other)
            except QbtError:
                continue
            for f in files:
                if f['size'] not in sizes or not f['priority'] or f['progress'] <= 0:
                    continue
                path = Path(task['save_path']) / f['name']
                if path.is_relative_to(root) and '..' not in path.parts:
                    yield path
                    yield path.with_name(path.name + '.!qB')

    def attach(self, key, urls):
        if not urls:
            return 0
        latest = next((t for t in self.q.tasks() if t['hash'] == key), None)
        if not latest or not tagged(latest) or eligible(latest) != 'active':
            return 0
        existing = set(self.q.webseeds(key))
        add = [u for u in dict.fromkeys(urls) if u not in existing]
        if not add:
            return 0
        # Persist intent first. A lost response is reconciled against the client's actual list.
        self.owned[key] = list(dict.fromkeys(self.owned.get(key, []) + add))
        self._persist()
        self.q.add_webseeds(key, add)
        if not set(add).issubset(self.q.webseeds(key)):
            raise QbtError('WebSeed addition not confirmed')
        return len(add)

    def add_mirrors(self, key, row, seeds):
        if seeds and self.relay:
            ti = checked_torrent(self.q.export(key), key)
            relay = self.bridge.register_mirrors(ti, seeds)
            seeds = [relay] if relay else []
        row['added'] += self.attach(key, seeds)
        row['state'] = 'supplemented' if key in self.owned else 'no_source'

    def step(self, t, now):
        key = t['hash']
        row = self.rows.setdefault(key, dict(covered=0, added=0))
        state = eligible(t)
        row.update(
            progress=t['progress'],
            speed=t['dlspeed'],
            left=t['amount_left'],
            served_bytes=max(row.get('served_bytes', 0), self.bridge.served(key)),
        )
        if self.cross:
            self.cross.poll(self.q, key, row, state == 'active', missing_indices)
        if state == 'awaiting_metadata':
            self.metadata(key, row, now)
            return
        self.stop_meta(key)
        row.pop('waiting_since', None)
        if state != 'active':
            self.cleanup(key)
            row.pop('search_at', None)
            row.pop('metadata_retry', None)
            row.update(state=state, last_progress=now, retry_at=0, previous=t['amount_left'])
            if state == 'complete':
                row['missing'] = 0
            return
        if row.get('previous') != t['amount_left']:
            row.update(previous=t['amount_left'], last_progress=now, retry_at=0)
        quiet = now - row['last_progress']
        if quiet < self.stall:
            row['state'] = 'watching'
            return
        if self.cross and key in self.cross.jobs:
            row['state'] = 'cross_downloading'
        if key in self.lookup:
            pending = self.lookup[key]
            if pending.done():
                self.lookup.pop(key)
                self.early.pop(key, None)
                seeds, others, errors = pending.result()
                row.update(candidates=others, probed=len(seeds), provider_errors=errors)
                self.add_mirrors(key, row, seeds)
            elif key in self.early and not self.early[key].empty():
                first = self.early.pop(key).get_nowait()
                row['probed'] = 1
                self.add_mirrors(key, row, [first])
        if now < row.get('retry_at', 0):
            return
        row['retry_at'] = now + 45
        raw = self.q.export(key)
        ti = checked_torrent(raw, key)
        if ti.priv():
            self.cleanup(key)
            row['state'] = 'private'
            return
        gaps = missing_indices(self.q, key, ti)
        if not gaps:
            row['state'] = 'no_wanted_gaps'
            return
        local = self.bridge.register(ti, gaps, donors=self.donors(key, ti))
        row.update(covered=local['covered_pieces'] if local else 0, missing=len(gaps))
        if local:
            row['added'] += self.attach(key, [local['url']])
        row['state'] = 'supplemented' if key in self.owned else 'no_source'
        if self.cross and row['covered'] < len(gaps):
            mode = peer_mode(self.q)
            if mode in ('standard', 'local'):
                self.cross.search(
                    self.q, ti, raw, gaps, row, mode == 'standard' and self.online, now, self.watched
                )
                if key in self.cross.jobs:
                    row['state'] = 'cross_downloading'
        if key in self.lookup and key not in self.owned:
            row['state'] = 'probing'
        if (
            self.online
            and row['covered'] < len(gaps)
            and ti.num_files() == 1
            and (
                not self.cross
                or key not in self.cross.jobs
                or ti.name().startswith(('archlinux-', 'ubuntu-'))
            )
            and key not in self.lookup
            and now >= row.get('search_at', 0)
            and len(self.lookup) < 2
        ):
            row.update(search_at=now + 1800, state='probing')
            if self.relay:
                first = self.early[key] = queue.SimpleQueue()
                self.lookup[key] = self.pool.submit(public_sources, key, first.put)
            else:
                self.lookup[key] = self.pool.submit(public_sources, key)

    def tick(self):
        now = int(time.time())
        tasks = self.q.tasks()
        live = {t['hash']: t for t in tasks}
        watched = {k: t for k, t in live.items() if tagged(t)}
        self.watched = watched
        for key in (set(self.rows) | set(self.owned)) - set(watched):
            try:
                self.cleanup(key, exists=key in live)
                self.rows.pop(key, None)
            except QbtError:
                self.rows.setdefault(key, {})['state'] = 'cleanup_pending'
        for key, t in watched.items():
            old = self.rows.get(key, {}).get('state')
            try:
                self.step(t, now)
                if self.rows[key].get('state') != 'error':
                    self.rows[key].pop('error', None)
            except Exception as e:
                row = self.rows.setdefault(key, {})
                row.update(state='error', error=type(e).__name__, retry_at=now + 15)
                if isinstance(e, QbtError):
                    row['error'] = str(e)
            row = self.rows[key]
            if old != row['state']:
                print('task', key[:10], row['state'], 'covered', row.get('covered', 0), flush=True)
        snapshot = dict(updated=now, client='connected', tasks=self.rows)
        write_json(self.runtime / 'status.json', snapshot)
        return snapshot


def client():
    cred = json.loads(SECRET.read_text())
    return Qbt('http://127.0.0.1:18932', cred['username'], cred['password'])


def run(args):
    stop = threading.Event()
    for sig in (signal.SIGTERM, signal.SIGINT):
        signal.signal(sig, lambda *_: stop.set())
    token = json.loads(SECRET.read_text())['bridge']
    bridge = Bridge(ROOT / 'library', port=BRIDGE_PORT, token=token, downloads=R / 'downloads').start()
    search = Coordinator(ROOT / 'inbox', R, online=not args.local_only, rcm=args.rcm)
    service = Worker(
        client(), bridge, R, stall=args.stall, online=not args.local_only, relay=True, cross=search
    )
    try:
        while not stop.is_set():
            try:
                service.tick()
            except QbtError as e:
                write_json(
                    R / 'status.json',
                    dict(client='unavailable', error=str(e), updated=int(time.time()), tasks={}),
                )
            stop.wait(2)
    finally:
        service.close()


def peer_mode(q, mode=None):
    public = mode == 'standard'
    if mode:
        if q.tasks():
            raise SystemExit('Switch the development profile only when the task list is empty.')
        settings = dict(
            current_network_interface='' if public else 'lo',
            current_interface_address='' if public else '127.0.0.1',
            current_interface_name='' if public else 'lo',
            dht=public,
            pex=public,
            lsd=False,
            upnp=False,
        )
        q._request('POST', 'app/setPreferences', data=dict(json=json.dumps(settings)))
    prefs = q._request('GET', 'app/preferences').json()
    if prefs['web_ui_address'] != '127.0.0.1' or not prefs['ssrf_mitigation']:
        raise SystemExit('Unexpected WebUI or SSRF settings in this development profile.')
    interface = prefs['current_network_interface']
    if (
        interface == 'lo'
        and prefs['current_interface_address'] == '127.0.0.1'
        and not (prefs['dht'] or prefs['pex'])
    ):
        actual = 'local'
    elif not interface and not prefs['current_interface_address'] and prefs['dht'] and prefs['pex']:
        actual = 'standard'
    else:
        actual = 'custom'
    if mode and actual != mode:
        raise SystemExit('Mode change not confirmed. Check qBittorrent preferences.')
    return actual


def main():
    os.umask(0o077)
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest='command', required=True)
    serve = sub.add_parser('run')
    serve.add_argument('--stall', type=int, default=8)
    serve.add_argument('--local-only', action='store_true')
    serve.add_argument('--rcm', action='store_true', help='look up file sizes via a configured BiglyBT')
    sub.add_parser('status')
    mode = sub.add_parser('mode', help='Change peer connectivity for the project qBittorrent instance')
    mode.add_argument('value', choices=['local', 'standard'])
    add = sub.add_parser('add')
    add.add_argument('task', help='magnet URI or a .torrent path, use - for stdin')
    args = parser.parse_args()
    if args.command == 'run':
        return run(args)
    q = client()
    try:
        if args.command == 'status':
            doc = json.loads((R / 'status.json').read_text()) if (R / 'status.json').exists() else {}
            doc.update(
                qbittorrent=q.version(),
                api=q.api_version(),
                task_count=len(q.tasks()),
                peer_mode=peer_mode(q),
            )
            print(json.dumps(doc, ensure_ascii=False, indent=2))
            return
        if args.command == 'mode':
            print(peer_mode(q, args.value))
            return
        source = input().strip() if args.task == '-' else args.task
        if source.startswith('magnet:?'):
            ih = lt.parse_magnet_uri(source).info_hashes
            data = source
        else:
            data = Path(source).read_bytes()
            ti = lt.torrent_info(data)
            if ti.priv():
                parser.error('private torrents are not eligible')
            ih = ti.info_hashes()
        if not ih.has_v1():
            parser.error('BT v1 or hybrid expected')
        key = str(ih.v1)
        if any(t['hash'] == key for t in q.tasks()):
            parser.error('existing task, not modified')
        q.add(data, TAG)
        for attempt in range(30):
            item = next((t for t in q.tasks() if t['hash'] == key), None)
            if item and tagged(item):
                print(json.dumps(dict(hash=key, state=item['state'], tag=TAG)))
                return
            time.sleep(0.2)
        raise SystemExit('Submission unconfirmed. Check the task list before retrying.')
    finally:
        q.close()


if __name__ == '__main__':
    main()
