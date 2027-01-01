"""Feed a verified public BT v1 info dictionary to an existing local magnet."""

from __future__ import annotations

import re
import tempfile
from pathlib import Path

import libtorrent as lt

import find


def _public(raw, key):
    if len(raw) > find.LIMIT:
        raise ValueError("oversized metadata")
    ti = find.checked_torrent(raw, key)
    if ti.priv():
        raise ValueError("private torrent")
    return ti


def lookup(key: str, inbox: Path, online: bool) -> bytes | None:
    if not re.fullmatch("[0-9a-f]{40}", key):
        raise ValueError("expected lowercase BT v1 hash")
    for path in inbox.glob("*.torrent"):
        try:
            if path.is_symlink() or not path.is_file():
                continue
            with path.open("rb") as stream:
                raw = stream.read(find.LIMIT + 1)
            _public(raw, key)
            return raw
        except (OSError, ValueError, RuntimeError):
            continue
    if online:
        for resolve in (find.arch, find.ubuntu):
            try:
                url = resolve(key)
                if url:
                    raw = find.fetch(url)
                    _public(raw, key)
                    return raw
            except (OSError, RuntimeError, ValueError, KeyError, TypeError, AttributeError):
                continue
    return None


def _session():
    ses = lt.session(
        dict(
            listen_interfaces="127.0.0.1:0",
            outgoing_interfaces="127.0.0.1",
            enable_upnp=False,
            enable_natpmp=False,
            enable_lsd=False,
            enable_dht=False,
            dht_bootstrap_nodes="",
            min_reconnect_time=1,
        )
    )
    fence = lt.ip_filter()
    fence.add_rule("0.0.0.0", "255.255.255.255", 1)
    fence.add_rule("::", "ffff:ffff:ffff:ffff:ffff:ffff:ffff:ffff", 1)
    fence.add_rule("127.0.0.1", "127.0.0.1", 0)
    ses.set_ip_filter(fence)
    return ses


class Source:
    def __init__(self, raw: bytes, key: str, runtime: Path):
        original = _public(raw, key)
        # Preserve the original encoded bytes; never inherit outside URLs or peers.
        p = lt.add_torrent_params()
        p.ti = _public(b"d4:info" + bytes(original.info_section()) + b"e", key)
        f = lt.torrent_flags
        p.flags &= ~(f.auto_managed | f.paused)
        p.flags |= (
            f.upload_mode
            | f.disable_dht
            | f.disable_lsd
            | f.disable_pex
            | f.override_trackers
            | f.override_web_seeds
            | f.apply_ip_filter
        )
        runtime.mkdir(parents=True, exist_ok=True)
        self._tmp = tempfile.TemporaryDirectory(dir=runtime, prefix="metadata-")
        self._handle = self._session = None
        try:
            p.save_path = self._tmp.name
            self._session = _session()
            self._handle = self._session.add_torrent(p)
            self.port = self._session.listen_port()
            if not self.port:
                raise RuntimeError("no local metadata listener")
        except Exception:
            self.close()
            raise

    def connect(self, port):
        if not 1 <= port <= 65535:
            raise ValueError("invalid peer port")
        self._handle.connect_peer(("127.0.0.1", port))

    def publish(self, index, data):
        """Make an already checked piece available on the isolated target swarm."""
        self._handle.add_piece(index, data, 0)

    def uploaded(self):
        return self._handle.status().total_payload_upload

    def close(self):
        if self._handle is not None:
            self._session.remove_torrent(self._handle)
            self._handle = None
        self._session = None
        self._tmp.cleanup()
