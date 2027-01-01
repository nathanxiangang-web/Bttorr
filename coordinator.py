"""Connect the tag-scoped worker to the local index and auxiliary BT sessions."""

from concurrent.futures import ThreadPoolExecutor
import threading

from catalog import Catalog, match
from cross import Job, MAX_PIECE
from qbt import QbtError


class Coordinator:
    def __init__(self, inbox, runtime, online=True, rcm=False):
        self.index = Catalog(inbox)
        self.runtime = runtime
        self.online, self.rcm = online, rcm
        self.jobs = {}
        self.pending = {}
        self.pool = ThreadPoolExecutor(2)

    def cancel(self, key):
        if key in self.pending:
            cancel, future = self.pending.pop(key)
            cancel.set()
            future.cancel()
        if key in self.jobs:
            self.jobs.pop(key).close()

    def close(self):
        for key in set(self.pending) | set(self.jobs):
            self.cancel(key)
        self.pool.shutdown(wait=False, cancel_futures=True)

    def search(self, q, ti, raw, gaps, row, public, now, watched=None):
        key = str(ti.info_hashes().v1)
        if ti.priv() or ti.piece_length() > MAX_PIECE or not gaps:
            return
        if key in self.jobs or key in self.pending or len(set(self.jobs) | set(self.pending)) >= 2:
            return
        selected = {f['index'] for f in q.files(key) if f['priority'] and f['size']}
        absent = set()
        for piece in gaps:
            spans = ti.map_block(piece, 0, ti.piece_size(piece))
            if len(spans) == 1:
                absent.add(spans[0].file_index)
        selected.intersection_update(absent)
        if not selected:
            return
        candidates = self.index.search(ti, selected)
        sizes = {ti.layout().file_size(i) for i in selected}
        checked = 0
        for other, task in (watched or {}).items():
            if checked >= 32:
                break
            if (
                other == key
                or task.get('private') is not False
                or task.get('isPrivate')
                or task['state']
                not in ('stalledDL', 'downloading', 'forcedDL', 'uploading', 'stalledUP', 'forcedUP')
            ):
                continue
            checked += 1
            try:
                wanted = {f['index'] for f in q.files(other) if f['priority'] and f['size'] in sizes}
                if wanted:
                    candidates.extend(
                        m
                        for m in match(ti, selected, q.export(other))
                        if m.key == other and m.source_file in wanted
                    )
            except QbtError:
                continue
        candidates.sort(key=lambda m: -m.score)
        row['local_candidates'] = len({m.key for m in candidates})
        if candidates:
            self.jobs[key] = Job(raw, key, gaps, self.runtime, public, candidates)
        if public and self.online and now >= row.get('catalog_retry', 0):
            from remote_catalog import search

            event = threading.Event()
            self.pending[key] = event, self.pool.submit(search, ti, selected, event, use_rcm=self.rcm)
            row['catalog_retry'] = now + 1800

    def poll(self, q, key, row, active, get_gaps):
        job = self.jobs.get(key)
        if job:
            row['cross'] = job.report
        if not active:
            self.cancel(key)
            row.pop('cross_port', None)
            return
        extra = []
        if key in self.pending and self.pending[key][1].done():
            _, future = self.pending.pop(key)
            try:
                extra = future.result()
            except Exception as e:
                row['catalog_error'] = type(e).__name__
            row['remote_candidates'] = len({m.key for m in extra})
        if job and not job.thread.is_alive():
            self.jobs.pop(key)
            job = None
            row.pop('cross_port', None)
        if extra and not job:
            from find import checked_torrent

            raw = q.export(key)
            ti = checked_torrent(raw, key)
            gaps = get_gaps(q, key, ti)
            if gaps and not ti.priv():
                job = self.jobs[key] = Job(raw, key, gaps, self.runtime, True, extra)
        elif job:
            job.update(get_gaps(q, key, job.ti), extra)
        if job:
            row['cross'] = job.report
            if job.port and row.get('cross_port') != job.port:
                q.peers(key, [f'127.0.0.1:{job.port}'])
                row['cross_port'] = job.port
