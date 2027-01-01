"""Fetch complementary pieces from distinct swarms and offer them to the original BT task."""

from __future__ import annotations

import hashlib
import shutil
import tempfile
import threading
import time
from collections import OrderedDict
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import urlsplit

import libtorrent as lt

import meta_source
from find import checked_torrent


MAX_SWARMS = 4
MAX_PIECE = 16 << 20
RESERVE = 256 << 20


@dataclass(frozen=True)
class Region:
    first: int
    last: int
    offset: int
    length: int

    def pieces(self):
        return range(self.first, self.last + 1)


def regions(target, source, matches, gaps):
    """Translate file-relative positions, including non-aligned files in the donor."""
    src, dst = source.layout(), target.layout()
    offsets = {}
    for m in matches:
        if src.file_size(m.source_file) == dst.file_size(m.target_file):
            offsets.setdefault(m.target_file, src.file_offset(m.source_file))
    result = {}
    for index in gaps:
        spans = target.map_block(index, 0, target.piece_size(index))
        # A boundary shared with a second file must not be guessed.
        if len(spans) != 1 or spans[0].file_index not in offsets:
            continue
        span = spans[0]
        pos = offsets[span.file_index] + span.offset
        first, start = divmod(pos, source.piece_length())
        last = (pos + span.size - 1) // source.piece_length()
        result[index] = Region(first, last, start, span.size)
    return result


def _network():
    ses = lt.session(
        dict(
            enable_lsd=False,
            enable_natpmp=False,
            enable_upnp=False,
            ssrf_mitigation=True,
            listen_interfaces='0.0.0.0:0',
            enable_dht=True,
            connections_limit=60,
            apply_filter_to_dht=True,
        )
    )
    fence = lt.ip_filter()
    for low, high in [
        ('0.0.0.0', '0.255.255.255'),
        ('10.0.0.0', '10.255.255.255'),
        ('100.64.0.0', '100.127.255.255'),
        ('127.0.0.0', '127.255.255.255'),
        ('169.254.0.0', '169.254.255.255'),
        ('172.16.0.0', '172.31.255.255'),
        ('192.168.0.0', '192.168.255.255'),
        ('224.0.0.0', '255.255.255.255'),
        ('::', 'ffff:ffff:ffff:ffff:ffff:ffff:ffff:ffff'),
    ]:
        fence.add_rule(low, high, 1)
    ses.set_ip_filter(fence)
    return ses


def _trackers(raw, public, runtime):
    trackers = lt.load_torrent_buffer(raw).trackers
    if not public:
        # Test-only loopback tracker requires an independent, short-lived allowlist.
        try:
            port = int((runtime / 'test-tracker-port').read_text())
        except (OSError, ValueError):
            return []
        url = f'http://127.0.0.1:{port}/announce'
        return [url] if 1024 <= port <= 65535 and url in trackers else []
    # No third-party passkeys, arbitrary announce hosts, or WebSeeds from candidate files.
    allowed = {'tracker.opentrackr.org', 'tracker.openbittorrent.com', 'tracker.torrent.eu.org'}
    result = []
    for entry in trackers:
        try:
            u = urlsplit(entry)
            if (
                u.hostname in allowed
                and u.scheme in ('udp', 'https')
                and u.path == '/announce'
                and not (u.username or u.password or u.query or u.fragment)
                and u.port in (None, 443, 1337, 451, 80)
            ):
                result.append(entry)
        except ValueError:
            continue
    return result[:3]


class Feed:
    def __init__(self, session, job, matches, folder):
        first = matches[0]
        self.key = first.key
        original = checked_torrent(first.raw, self.key)
        if original.priv() or self.key == job.key or original.piece_length() > MAX_PIECE:
            raise ValueError('unsupported source')
        fs = original.layout()
        if any(fs.file_flags(i) & fs.flag_symlink for i in range(fs.num_files())):
            raise ValueError('linked source')
        self.mapping = regions(job.ti, original, matches, job.wanted)
        if not self.mapping:
            raise ValueError('no complete pieces')
        p = lt.add_torrent_params()
        p.ti = checked_torrent(b'd4:info' + bytes(original.info_section()) + b'e', self.key)
        p.save_path = str(folder / self.key)
        p.trackers = _trackers(first.raw, job.public, job.runtime)
        flags = lt.torrent_flags
        p.flags &= ~(flags.paused | flags.auto_managed)
        p.flags |= (
            flags.override_trackers
            | flags.override_web_seeds
            | flags.disable_lsd
            | flags.apply_ip_filter
        )
        if not job.public:
            p.flags |= flags.disable_dht | flags.disable_pex
        self.piece_size = original.piece_length()
        self.count = original.num_pieces()
        p.piece_priorities = [0] * self.count
        self.handle = session.add_torrent(p)
        self.available = []
        self.priorities = None
        self.stat = dict(
            confidence=first.confidence,
            received=0,
            verified=0,
            verified_bytes=0,
            rejected=0,
            first_ms=None,
            last_ms=None,
        )

    def sample(self, ms):
        status = self.handle.status()
        self.available = self.handle.piece_availability()
        self.have = status.pieces
        total = status.total_payload_download
        changed = total > self.stat['received']
        if changed:
            if self.stat['first_ms'] is None:
                self.stat['first_ms'] = ms
            self.stat.update(received=total, last_ms=ms)
        return changed

    def capable(self, region):
        return all(
            (i < len(self.have) and self.have[i]) or (i < len(self.available) and self.available[i])
            for i in region.pieces()
        )

    def schedule(self, desired):
        if self.priorities != desired:
            self.handle.prioritize_pieces([4 if i in desired else 0 for i in range(self.count)])
            self.priorities = desired


def allocate(feeds, wanted, piece_size):
    """Assign each target piece once. Prefer available data, distribute ties in stripes."""
    plans = {feed: set() for feed in feeds}
    stripe = max(1, (512 << 10) // piece_size)
    if sum(len(f.mapping) for f in feeds) < stripe * len(feeds):
        stripe = 1
    samples = {feed: 0 for feed in feeds}
    known = {f for f in feeds if any(f.available)}
    for index in sorted(wanted):
        candidates = [
            f
            for f in feeds
            if index in f.mapping and f.stat['rejected'] < 2 and len(plans[f]) * f.piece_size < 128 << 20
        ]
        if not candidates:
            continue
        ready = [f for f in candidates if f.capable(f.mapping[index])]
        choices = ready or candidates
        owner = choices[(index // stripe) % len(choices)]
        if not ready and owner in known:
            continue
        if owner.stat['confidence'] != 'full' and not owner.stat['verified']:
            # Probe a small sample before spending bandwidth on a size-only match.
            if samples[owner] >= 2:
                continue
            samples[owner] += 1
        plans[owner].update(owner.mapping[index].pieces())
    return plans


class Job:
    """One bounded background transfer, never writing into a qBittorrent data directory."""

    def __init__(self, raw, key, gaps, runtime, public, candidates):
        self.key, self.raw, self.runtime = key, raw, Path(runtime)
        self.ti = checked_torrent(raw, key)
        if self.ti.priv() or self.ti.piece_length() > MAX_PIECE:
            raise ValueError('unsupported target')
        self.public = public
        self.wanted = set(gaps)
        self.stop = threading.Event()
        self.pending = list(candidates)
        self.lock = threading.Lock()
        self.port = None
        self.report = dict(
            state='starting', sources={}, verified=0, parallel_ticks=0, parallel_seconds=0
        )
        self.thread = threading.Thread(target=self._run, name='cross-pieces', daemon=True)
        self.thread.start()

    def update(self, gaps, extra=()):
        with self.lock:
            self.wanted.intersection_update(gaps)
            self.pending.extend(extra)

    def close(self):
        self.stop.set()
        self.thread.join(timeout=3)

    def _read(self, ses, feed, index, cache):
        key = (feed.key, index)
        if key in cache:
            return cache[key]
        feed.handle.read_piece(index)
        deadline = time.monotonic() + 3
        while not self.stop.is_set() and time.monotonic() < deadline:
            ses.wait_for_alert(50)
            for alert in ses.pop_alerts():
                if (
                    isinstance(alert, lt.read_piece_alert)
                    and alert.handle == feed.handle
                    and alert.piece == index
                    and not alert.ec.value()
                ):
                    data = bytes(alert.buffer)
                    cache[key] = data
                    while sum(map(len, cache.values())) > MAX_PIECE:
                        cache.popitem(last=False)
                    return data
        return None

    def _consume(self, ses, feeds, output, cache):
        for feed in feeds:
            if feed.stat['rejected'] >= 2:
                continue
            for index, region in tuple(feed.mapping.items()):
                if self.stop.is_set():
                    return
                if index not in self.wanted or not all(
                    i < len(feed.have) and feed.have[i] for i in region.pieces()
                ):
                    continue
                blocks = [self._read(ses, feed, i, cache) for i in region.pieces()]
                if None in blocks:
                    continue
                data = b''.join(blocks)[region.offset : region.offset + region.length]
                if hashlib.sha1(data).digest() != self.ti.hash_for_piece(index):
                    feed.stat['rejected'] += 1
                    del feed.mapping[index]
                    if feed.stat['rejected'] >= 2:
                        break
                    continue
                if self.stop.is_set() or index not in self.wanted:
                    continue
                output.publish(index, data)
                with self.lock:
                    self.wanted.discard(index)
                feed.stat['verified'] += 1
                feed.stat['verified_bytes'] += len(data)

    def _run(self):
        try:
            with tempfile.TemporaryDirectory(prefix='swarm-', dir=self.runtime) as tmp:
                self._transfer(Path(tmp))
        except Exception as exc:
            self.report = {**self.report, 'state': 'error', 'error': type(exc).__name__}

    def _transfer(self, folder):
        ses = _network() if self.public else meta_source._session()
        output = meta_source.Source(self.raw, self.key, folder)
        started = last = time.monotonic()
        feeds, cache, seen = [], OrderedDict(), set()
        ticks = seconds = 0
        bucket, active = -1, set()
        try:
            while not self.stop.is_set():
                now = time.monotonic()
                if now - last > 120 or shutil.disk_usage(folder).free < RESERVE:
                    self.report = {**self.report, 'state': 'idle' if now - last > 120 else 'low_space'}
                    return
                with self.lock:
                    pending, self.pending = self.pending, []
                    wanted = self.wanted.copy()
                if pending:
                    for key in dict.fromkeys(c.key for c in pending):
                        if key in seen or len(feeds) >= MAX_SWARMS:
                            continue
                        seen.add(key)
                        try:
                            feeds.append(Feed(ses, self, [c for c in pending if c.key == key], folder))
                        except (ValueError, RuntimeError):
                            continue
                if not feeds:
                    self.report = {**self.report, 'state': 'no_mapping'}
                    return
                if int(now - started) != bucket:
                    bucket, active = int(now - started), set()
                changed = {f.key for f in feeds if f.sample(round((now - started) * 1000))}
                if len(changed) > 1:
                    ticks += 1
                if len(active) < 2 and len(active | changed) >= 2:
                    seconds += 1
                active.update(changed)
                for feed, desired in allocate(feeds, wanted, self.ti.piece_length()).items():
                    feed.schedule(desired)
                self._consume(ses, feeds, output, cache)
                stats = {f.key: dict(f.stat) for f in feeds}
                verified = sum(s['verified'] for s in stats.values())
                if verified > self.report['verified']:
                    last = now
                if verified and self.port is None:
                    self.port = output.port
                    output.connect(18934)
                self.report = dict(
                    state='fetching' if self.wanted else 'serving',
                    sources=stats,
                    verified=verified,
                    parallel_ticks=ticks,
                    parallel_seconds=seconds,
                    uploaded=output.uploaded(),
                )
                self.stop.wait(0.2)
        finally:
            for feed in feeds:
                ses.remove_torrent(feed.handle)
            output.close()
