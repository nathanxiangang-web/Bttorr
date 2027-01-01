"""Find public BT v1 files by size and comparable, file-relative piece hashes."""

from __future__ import annotations

import heapq
import os
import stat
import threading
from dataclasses import dataclass, field
from pathlib import Path

import libtorrent as lt

from find import LIMIT


MAX_TORRENTS = 512
MAX_BYTES = 32 << 20
MAX_FILES = 32768
MAX_PAIRS = 32768  # bound products of large sets of equal-sized files


@dataclass(frozen=True)
class Candidate:
    key: str
    raw: bytes = field(repr=False)
    target_file: int
    source_file: int
    confidence: str
    score: int


@dataclass(eq=False)
class _Entry:
    key: str
    raw: bytes
    ti: lt.torrent_info
    files: list[tuple[int, int]]


def _entry(raw):
    if not 0 < len(raw) <= LIMIT:
        return None
    try:
        ti = lt.torrent_info(raw)
        if ti.priv() or not ti.info_hashes().has_v1() or ti.num_files() > MAX_FILES:
            return None
        fs = ti.layout()
        files = []
        for i in range(fs.num_files()):
            flags = fs.file_flags(i)
            if flags & fs.flag_symlink:
                return None
            if fs.file_size(i) and not flags & fs.flag_pad_file:
                files.append((fs.file_size(i), i))
        return _Entry(str(ti.info_hashes().v1), raw, ti, files)
    except (ValueError, RuntimeError, OverflowError):
        return None


def _index(entries):
    by_size = {}
    seen = set()
    for entry in entries:
        if not entry or entry.key in seen:
            continue
        seen.add(entry.key)
        for size, index in entry.files:
            by_size.setdefault(size, []).append((entry, index))
    return by_size


def _coverage(t, a, s, b, size):
    """Return matching bytes, or -1 on any conflict. a/b are file offsets."""
    p, q = t.piece_length(), s.piece_length()
    covered = 0
    if p == q and a % p == b % p:
        # Only complete pieces inside both files, never bytes of a neighbour.
        skip = (-a) % p
        count = max(0, (size - skip) // p)
        i, j = (a + skip) // p, (b + skip) // p
        for k in range(count):
            if t.hash_for_piece(i + k) != s.hash_for_piece(j + k):
                return -1
        covered = count * p

    # A short last torrent piece can match even across different piece lengths.
    i, j = (a + size - 1) // p, (b + size - 1) // q
    n = t.piece_size(i)
    if (
        n < max(p, q)
        and n <= size
        and n == s.piece_size(j)
        and i * p + n == a + size
        and j * q + n == b + size
    ):
        if t.hash_for_piece(i) != s.hash_for_piece(j):
            return -1
        covered += n
    return covered


def _candidates(ti, selected, by_size):
    if ti.priv() or not ti.info_hashes().has_v1():
        return
    key = str(ti.info_hashes().v1)
    fs = ti.layout()
    remaining = MAX_PAIRS
    sources = {}
    for i in sorted(selected):
        if not 0 <= i < fs.num_files() or fs.file_flags(i) & (fs.flag_symlink | fs.flag_pad_file):
            continue
        size = fs.file_size(i)
        if size not in sources:
            # The original torrent may itself contain thousands of equal-size files.
            sources[size] = [(e, j) for e, j in by_size.get(size, ()) if e.key != key]
        for entry, j in sources[size]:
            if remaining <= 0:
                return
            remaining -= 1
            source = entry.ti.layout()
            covered = _coverage(ti, fs.file_offset(i), entry.ti, source.file_offset(j), size)
            if covered < 0:
                continue
            if covered == size:
                confidence, score = "full", 100
            elif covered:
                confidence, score = "partial", 51 + covered * 49 // size
            else:
                same = fs.file_name(i).casefold() == source.file_name(j).casefold()
                confidence, score = "size", 15 if same else 10
            yield Candidate(entry.key, entry.raw, i, j, confidence, score)


def _rank(c):
    return -c.score, c.target_file, c.key, c.source_file


def match(target_ti, selected: set[int], raw: bytes) -> list[Candidate]:
    """Match a fetched torrent without network access or changes to the inbox."""
    return sorted(_candidates(target_ti, selected, _index([_entry(raw)])), key=_rank)


def _stamp(st):
    # Windows lstat and fstat can disagree on whether ctime means creation or change.
    change = getattr(st, "st_birthtime_ns", None) if os.name == "nt" else st.st_ctime_ns
    return st.st_dev, st.st_ino, st.st_size, st.st_mtime_ns, change


def _read(path, stamp):
    flags = os.O_RDONLY | getattr(os, "O_BINARY", 0)
    flags |= getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
    with os.fdopen(os.open(path, flags), "rb") as stream:
        if _stamp(os.fstat(stream.fileno())) != stamp:
            raise OSError("changed torrent")
        raw = stream.read(LIMIT + 1)
        if _stamp(os.fstat(stream.fileno())) != stamp:
            raise OSError("changed torrent")
    return _entry(raw)


class Catalog:
    """Bounded, top-level inbox. Reparse only new or changed regular files."""

    def __init__(self, inbox: Path):
        self.inbox = Path(inbox)
        self._cache = {}
        self._by_size = {}
        self._lock = threading.Lock()

    def _paths(self):
        if self.inbox.is_symlink() or getattr(self.inbox, "is_junction", lambda: False)():
            return []
        try:
            with os.scandir(self.inbox) as entries:
                return heapq.nsmallest(
                    MAX_TORRENTS,
                    (
                        Path(e.path)
                        for e in entries
                        if e.name.lower().endswith(".torrent") and e.is_file(follow_symlinks=False)
                    ),
                )
        except OSError:
            return []

    def _refresh(self):
        current = {}
        space, slots = MAX_BYTES, MAX_FILES
        for path in self._paths():
            if not slots or not space:
                break
            try:
                st = path.lstat()
                if not stat.S_ISREG(st.st_mode) or not 0 < st.st_size <= min(space, LIMIT):
                    continue
                key = (path, _stamp(st))
                entry = self._cache[key] if key in self._cache else _read(*key)
                if entry:
                    if entry.ti.num_files() > slots:
                        continue
                    slots -= entry.ti.num_files()
                    space -= st.st_size
                current[key] = entry
            except OSError:
                continue
        if current != self._cache:
            self._cache = current
            self._by_size = _index(current.values())

    def search(self, ti, selected: set[int], limit=12) -> list[Candidate]:
        if not selected or limit <= 0 or ti.priv() or not ti.info_hashes().has_v1():
            return []
        with self._lock:
            self._refresh()
            by_size = self._by_size
        return heapq.nsmallest(limit, _candidates(ti, selected, by_size), key=_rank)
