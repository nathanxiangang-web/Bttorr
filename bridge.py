"""Local BEP 19 bridge. Serve only bytes validated against a registered BT v1 task."""

from __future__ import annotations

import hashlib
import hmac
import itertools
import os
import re
import secrets
import stat
import threading
from collections import OrderedDict
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import unquote, urlsplit

import find


def _link(p):
    return p.is_symlink() or getattr(p, "is_junction", lambda: False)()


def _read(source, offset, length):
    if source is None:  # a virtual padding span in the target torrent
        return bytes(length)
    root, path = source
    # Re-open on each read to handle partially written or replaced candidates.
    # On Linux pin the directory chain and reject symlinks even during races.
    parts = path.relative_to(root).parts
    if os.open in os.supports_dir_fd and hasattr(os, "O_NOFOLLOW"):
        dirs = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
        directory = os.open(root, dirs)
        try:
            for item in parts[:-1]:
                child = os.open(item, dirs, dir_fd=directory)
                os.close(directory)
                directory = child
            fd = os.open(parts[-1], os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=directory)
        finally:
            os.close(directory)
        stream = os.fdopen(fd, "rb")
    else:
        if _link(root):
            raise OSError("linked library")
        current = root
        for part in parts:
            current = current / part
            if _link(current):
                raise OSError("link")
        if not current.resolve(strict=True).is_relative_to(root):
            raise OSError("outside library")
        stream = current.open("rb")
    with stream:
        if not stat.S_ISREG(os.fstat(stream.fileno()).st_mode):
            raise OSError("not regular")
        stream.seek(offset)
        data = stream.read(length)
        if len(data) != length:
            raise OSError("short read")
        return data


def _bytes(spans, expected):
    try:
        payload = b"".join(_read(*s) for s in spans)
    except OSError:
        return None
    return payload if hashlib.sha1(payload).digest() == expected else None


def _index(root, sizes, downloads, donors):
    matches = {}
    if downloads and not _link(downloads):
        for path in dict.fromkeys(map(Path, donors)):
            if not path.is_absolute():
                path = downloads / path
            if ".." in path.parts or not path.is_relative_to(downloads):
                continue
            try:
                current = downloads
                for component in path.relative_to(downloads).parts:
                    current = current / component
                    if _link(current):
                        raise OSError("linked donor")
                s = path.lstat()
                if (
                    stat.S_ISREG(s.st_mode)
                    and s.st_size in sizes
                    and path.resolve(strict=True).is_relative_to(downloads)
                ):
                    matches.setdefault(s.st_size, []).append((downloads, path))
            except (OSError, RuntimeError):
                continue
    if _link(root) or (downloads and root.is_relative_to(downloads)):
        return matches
    for directory, subdirs, files in os.walk(root, followlinks=False):
        folder = Path(directory)
        subdirs[:] = sorted(d for d in subdirs if folder / d != downloads and not _link(folder / d))
        for name in sorted(files):
            path = folder / name
            try:
                s = path.lstat()
                if s.st_size in sizes and stat.S_ISREG(s.st_mode) and not _link(path):
                    matches.setdefault(s.st_size, []).append((root, path))
            except OSError:
                continue
    return matches


def _interval(value, size):
    if value is None:
        return 0, size
    match = re.fullmatch(r"bytes=(\d*)-(\d*)", value.strip(), re.I)
    if not match:
        raise ValueError()
    start, last = match.groups()
    if not start:
        if not last or not int(last):
            raise ValueError()
        return max(0, size - int(last)), size
    a = int(start)
    b = min(size, int(last) + 1) if last else size
    if a >= b:
        raise ValueError()
    return a, b


class _Relay:
    """Small per-task piece cache. Only HTTP request threads perform remote I/O."""

    def __init__(self, ti, urls):
        self.ti, self.urls = ti, urls
        self.cancel = threading.Event()
        self.lock = threading.Lock()
        self.cache = OrderedDict()
        self.capacity = min(16, find.LIMIT // ti.piece_length())
        self.preferred = 0

    def piece(self, index):
        # Coalesce 16 KiB requests for the same piece. Cancellation never
        # acquires this lock, including while an upstream request is blocked.
        with self.lock:
            if self.cancel.is_set():
                return None
            if index in self.cache:
                self.cache.move_to_end(index)
                return self.cache[index]
            begin = index * self.ti.piece_length()
            length = self.ti.piece_size(index)
            interval = (begin, begin + length - 1, self.ti.total_size())
            for step in range(len(self.urls)):
                if self.cancel.is_set():
                    return None
                n = (self.preferred + step) % len(self.urls)
                try:
                    data = find.fetch(self.urls[n], interval)
                except Exception:
                    # Do not expose mirror URLs or transport errors to clients.
                    continue
                if self.cancel.is_set():
                    return None
                if len(data) != length or hashlib.sha1(data).digest() != self.ti.hash_for_piece(index):
                    continue
                self.preferred = n
                self.cache[index] = data
                if len(self.cache) > self.capacity:
                    self.cache.popitem(last=False)
                return data
            return None


class _Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def handle(self):
        try:
            super().handle()
        except (ConnectionError, TimeoutError):
            self.close_connection = True  # peers may cancel a pipelined request

    def setup(self):
        super().setup()
        self.connection.settimeout(15)

    def log_message(self, *args):
        pass  # capabilities and file paths must never appear in the access log

    def _end(self, code, content_range=None):
        self.send_response(code)
        if content_range:
            self.send_header("Content-Range", content_range)
        self.send_header("Content-Length", "0")
        self.send_header("Connection", "close")
        self.end_headers()
        self.close_connection = True

    def do_HEAD(self):
        self._serve(False)

    def do_GET(self):
        self._serve(True)

    def _serve(self, send):
        bridge = self.server.bridge
        try:
            route = unquote(self.path, errors="strict")
        except ValueError:
            return self._end(404)
        with bridge._lock:
            record = bridge._routes.get(route)
        if not record:
            return self._end(404)
        offset, size, plen, mapping, meter = record
        ranges = self.headers.get_all("Range", [])
        try:
            if len(ranges) > 1:
                raise ValueError()
            a, b = _interval(self.headers.get("Range"), size)
        except ValueError:
            return self._end(416, f"bytes */{size}")
        first, last = (offset + a) // plen, (offset + b - 1) // plen
        relay = isinstance(mapping, _Relay)
        if not relay and (send or ranges) and any(i not in mapping for i in range(first, last + 1)):
            return self._end(503)
        piece = mapping.piece if relay else lambda i: _bytes(*mapping[i])
        initial = piece(first) if send else None
        if send and initial is None:
            return self._end(503)
        self.send_response(206 if ranges else 200)
        self.send_header("Accept-Ranges", "bytes")
        self.send_header("Content-Type", "application/octet-stream")
        self.send_header("Content-Length", str(b - a))
        self.send_header("Cache-Control", "no-store")
        if ranges:
            self.send_header("Content-Range", f"bytes {a}-{b-1}/{size}")
        self.end_headers()
        if not send:
            return
        for i in range(first, last + 1):
            data = initial if i == first else piece(i)
            if data is None:
                self.close_connection = True
                return  # never send bytes from a changed piece
            start = i * plen
            written = self.wfile.write(data[max(0, offset + a - start) : offset + b - start])
            with bridge._lock:
                meter[0] += written


class Bridge:
    """Start before register(). The caller owns the library and target metadata."""

    def __init__(
        self, root: Path, host="127.0.0.1", port=0, token=None, *, downloads: Path | None = None
    ):
        if host not in ("127.0.0.1", "localhost"):
            raise ValueError("loopback only")
        if _link(Path(root)):
            raise ValueError("refusing linked library")
        if downloads is not None and _link(Path(downloads)):
            raise ValueError("refusing linked downloads")
        self.downloads = Path(downloads).resolve() if downloads is not None else None
        self.root = Path(root).resolve()
        self._secret = (token.encode() if isinstance(token, str) else token) or secrets.token_bytes(32)
        self._lock = threading.Lock()
        self._routes = {}
        self._meters = {}
        self._server = ThreadingHTTPServer(("127.0.0.1", port), _Handler)
        self._server.bridge = self
        self.port = self._server.server_port
        self._worker = threading.Thread(
            target=self._server.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True
        )

    def start(self):
        self._worker.start()
        return self

    def close(self):
        with self._lock:
            for record in self._routes.values():
                if isinstance(record[3], _Relay):
                    record[3].cancel.set()
            self._routes.clear()
            self._meters.clear()
        if self._worker.is_alive():
            self._server.shutdown()
            self._worker.join()
        self._server.server_close()

    def _prefix(self, key):
        return "/" + hmac.digest(self._secret, key.encode(), "sha256").hex() + "/"

    def _clear_local(self, key):
        prefix = self._prefix(key)
        with self._lock:
            self._routes = {k: v for k, v in self._routes.items() if not k.startswith(prefix)}

    def unregister(self, key):
        prefix = self._prefix(key)
        with self._lock:
            record = self._routes.pop(self._prefix("mirror-" + key) + "file", None)
            if record:
                record[3].cancel.set()
            self._routes = {k: v for k, v in self._routes.items() if not k.startswith(prefix)}
            self._meters.pop(key, None)

    def served(self, key):
        """Verified response bytes written, including retransmissions."""
        with self._lock:
            return self._meters.get(key, [0])[0]

    def register_mirrors(self, ti, urls):
        """Register pre-probed HTTPS mirrors. No upstream access until a GET."""
        if (
            not ti.info_hashes().has_v1()
            or ti.priv()
            or ti.num_files() != 1
            or not ti.total_size()
            or not 0 < ti.piece_length() <= find.LIMIT
        ):
            return None
        fs = ti.layout() if hasattr(ti, "layout") else ti.files()
        if fs.file_flags(0) & (fs.flag_symlink | fs.flag_pad_file):
            return None
        accepted = []
        for url in urls:
            try:
                u = urlsplit(url)
                if (
                    u.scheme != "https"
                    or u.username is not None
                    or u.port not in (443, None)
                    or not (u.hostname in find.ALLOWED or (u.hostname or "").endswith(".archive.org"))
                ):
                    continue
            except ValueError:
                continue
            if url not in accepted:
                accepted.append(url)
        if not accepted:
            return None
        key = str(ti.info_hashes().v1)
        path = self._prefix("mirror-" + key) + "file"
        with self._lock:
            prior = self._routes.get(path)
            if not prior or prior[3].urls != accepted:
                if prior:
                    prior[3].cancel.set()
                meter = self._meters.setdefault(key, [0])
                self._routes[path] = (0, ti.total_size(), ti.piece_length(), _Relay(ti, accepted), meter)
        return f"http://127.0.0.1:{self.port}{path}"

    def register(self, ti, missing: list[int], *, donors=()):
        if not ti.info_hashes().has_v1():
            return None
        key = str(ti.info_hashes().v1)
        if ti.priv() or not missing or ti.piece_length() > 32 << 20:
            self._clear_local(key)
            return None
        fs = ti.layout() if hasattr(ti, "layout") else ti.files()
        files = {}
        for i in range(fs.num_files()):
            if fs.file_flags(i) & fs.flag_symlink:
                return None
            if fs.file_flags(i) & fs.flag_pad_file or not fs.file_size(i):
                continue
            name = fs.file_path(i).replace(chr(92), "/")
            if any(part in ("", ".", "..") for part in name.split("/")):
                return None
            files[i] = (name, fs.file_offset(i), fs.file_size(i))
        if not files:
            return None
        catalog = _index(self.root, {value[2] for value in files.values()}, self.downloads, donors)
        pieces = sorted({i for i in missing if type(i) is int and 0 <= i < ti.num_pieces()})
        mapping = {}
        for i in pieces:
            expected = ti.hash_for_piece(i)
            choices = []
            for span in ti.map_block(i, 0, ti.piece_size(i)):
                j = span.file_index
                options = (
                    [None] if fs.file_flags(j) & fs.flag_pad_file else catalog.get(fs.file_size(j), [])
                )
                choices.append([(p, span.offset, span.size) for p in options])
            # Bound combinations when a boundary spans many same-size files.
            for spans in itertools.islice(itertools.product(*choices), 256):
                if _bytes(spans, expected) is not None:
                    mapping[i] = (spans, expected)
                    break
        if not mapping:
            self._clear_local(key)
            return None
        prefix = self._prefix(key)
        single = fs.num_files() == 1 and "/" not in files[0][0]
        with self._lock:
            self._routes = {k: v for k, v in self._routes.items() if not k.startswith(prefix)}
            meter = self._meters.setdefault(key, [0])
            for name, offset, length in files.values():
                path = prefix + ("file" if single else name)
                self._routes[path] = (offset, length, ti.piece_length(), mapping, meter)
        return dict(
            url=f"http://127.0.0.1:{self.port}{prefix}" + ("file" if single else ""),
            covered_pieces=len(mapping),
            total_missing=len(pieces),
        )
