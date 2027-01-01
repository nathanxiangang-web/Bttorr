"""Opt-in cross-swarm metadata discovery. Never add a payload download here."""

from __future__ import annotations

import hashlib
import json
import re
import tempfile
import threading
import time
from contextlib import suppress
from ipaddress import ip_network
from urllib.parse import quote, urlencode

import libtorrent as lt

import catalog
import find
import rcm_lookup


_PUBLIC_ISO = re.compile(
    r"(?:archlinux-[0-9]{4}\.[0-9]{2}\.[0-9]{2}-x86_64"
    r"|ubuntu-[0-9]{2}\.[0-9]{2}(?:\.[0-9]{1,2})?-(?:[0-9]{4}\.[0-9]{2}\.[0-9]{2}-)?"
    r"(?:live-)?(?:desktop|server)-(?:amd64|arm64))\.iso"
)
_DHT_SECONDS = 25
_MAX_HASHES = 4


def _archive_item(item, size, cancel):
    info = json.loads(find.fetch(find.IA + "metadata/" + item))
    files = info["files"]
    names = {
        x["name"]
        for x in files
        if x["name"].lower().endswith(".iso") and str(x.get("size")) == str(size)
    }
    if not names or cancel.is_set():
        return
    entry = next(x for x in files if x["name"].endswith("_archive.torrent"))
    checksum = entry.get("sha1", "")
    if not re.fullmatch("[a-fA-F0-9]{40}", checksum):
        return
    base = find.IA + "download/" + item + "/"
    if re.fullmatch(r"ia\d+\.[a-z]+\.archive\.org", info.get("d1", "")) and re.fullmatch(
        r"/\d+/items/" + re.escape(item), info.get("dir", "")
    ):
        base = "https://" + info["d1"] + info["dir"] + "/"
    raw = find.fetch(base + quote(entry["name"], safe=""))
    if hashlib.sha1(raw).hexdigest() != checksum.lower():
        return
    ti = lt.torrent_info(raw)
    if any(ti.layout().file_name(i) in names for i in find.alternatives(ti, size)):
        return raw


def _archive(name, size, cancel, deadline):
    # Do not disclose arbitrary file names to a public search endpoint.
    prefix = name.removesuffix(".iso")
    query = urlencode(
        {"q": "identifier:" + prefix + "*", "fl[]": "identifier", "rows": 8, "output": "json"}
    )
    try:
        docs = json.loads(find.fetch(find.IA + "advancedsearch.php?" + query))["response"]["docs"]
    except Exception:
        docs = []
    if not docs:
        # Many releases have an exact identifier even when the search endpoint is unavailable.
        docs = [{"identifier": prefix}]
    seen = set()
    for doc in docs[:8]:
        if cancel.is_set() or time.monotonic() >= deadline:
            return
        try:
            item = doc["identifier"]
            if item in seen or not re.fullmatch(re.escape(prefix) + r"[A-Za-z0-9_.-]{0,64}", item):
                continue
            seen.add(item)
            raw = _archive_item(item, size, cancel)
            if raw and not cancel.is_set():
                yield raw
        except Exception:
            continue  # One unavailable or malformed item should not hide other candidates.


def _dht_session():
    session = lt.session(
        dict(
            listen_interfaces="0.0.0.0:0",
            enable_dht=True,
            enable_lsd=False,
            enable_natpmp=False,
            enable_upnp=False,
            ssrf_mitigation=True,
            max_metadata_size=find.LIMIT,
            connections_limit=32,
            apply_filter_to_dht=True,
            enable_incoming_tcp=False,
            enable_incoming_utp=False,
        )
    )
    fence = lt.ip_filter()
    for network in (
        "0.0.0.0/8",
        "10.0.0.0/8",
        "100.64.0.0/10",
        "127.0.0.0/8",
        "169.254.0.0/16",
        "172.16.0.0/12",
        "192.168.0.0/16",
        "198.18.0.0/15",
        "224.0.0.0/3",
        "::/0",
    ):
        net = ip_network(network)
        fence.add_rule(str(net.network_address), str(net.broadcast_address), 1)
    session.set_ip_filter(fence)
    return session


def _dht(keys, cancel):
    if not keys or cancel.is_set():
        return []
    deadline = time.monotonic() + _DHT_SECONDS
    raw_list = []
    with tempfile.TemporaryDirectory(prefix="boost-meta-") as tmp:
        session = _dht_session()
        handles = {}
        try:
            for key in keys[:_MAX_HASHES]:
                if cancel.is_set():
                    break
                try:
                    # Only the validated hash crosses the RPC boundary. No imported URLs or peers.
                    p = lt.parse_magnet_uri("magnet:?xt=urn:btih:" + key)
                    p.save_path = tmp
                    f = lt.torrent_flags
                    p.flags &= ~(f.auto_managed | f.paused | f.disable_dht)
                    # libtorrent 2.1 pauses a magnet before metadata if stop_when_ready is set.
                    p.flags |= (
                        f.upload_mode
                        | f.default_dont_download
                        | f.disable_lsd
                        | f.disable_pex
                        | f.override_trackers
                        | f.override_web_seeds
                        | f.apply_ip_filter
                    )
                    handles[key] = session.add_torrent(p)
                except Exception:
                    continue
            while handles and not cancel.is_set() and time.monotonic() < deadline:
                for key, handle in list(handles.items()):
                    try:
                        if not handle.status().has_metadata:
                            continue
                        raw = b"d4:info" + bytes(handle.torrent_file().info_section()) + b"e"
                        if len(raw) <= find.LIMIT and not find.checked_torrent(raw, key).priv():
                            raw_list.append(raw)
                    except Exception:
                        pass
                    with suppress(Exception):
                        session.remove_torrent(handles.pop(key))
                if handles:
                    cancel.wait(0.2)
        finally:
            for handle in handles.values():
                with suppress(Exception):
                    session.remove_torrent(handle)
            del session
    return raw_list


def search(
    ti, selected: set[int], cancel: threading.Event, *, use_rcm: bool = False
) -> list[catalog.Candidate]:
    """Return ranked alternate torrents, with public size lookup off by default."""
    if cancel.is_set() or ti.priv() or not ti.info_hashes().has_v1():
        return []
    fs = ti.layout()
    files = {
        (fs.file_size(i), fs.file_name(i))
        for i in selected
        if 0 <= i < fs.num_files()
        and fs.file_size(i)
        and not fs.file_flags(i) & (fs.flag_pad_file | fs.flag_symlink)
    }
    seen = {str(ti.info_hashes().v1)}
    matches = []

    def add(raw):
        if not cancel.is_set():
            found = catalog.match(ti, selected, raw)
            if found and found[0].key not in seen:
                seen.add(found[0].key)
                matches.extend(found)

    deadline = time.monotonic() + 30
    public = sorted((size, name) for size, name in files if _PUBLIC_ISO.fullmatch(name))
    for size, name in public[-2:]:
        if cancel.is_set() or time.monotonic() >= deadline:
            break
        with suppress(Exception):
            for raw in _archive(name, size, cancel, deadline):
                add(raw)

    if use_rcm:
        candidates = {}
        for size in sorted({s for s, _ in files if s >= rcm_lookup.MIN_SIZE}, reverse=True)[:2]:
            if cancel.is_set():
                return []
            with suppress(Exception):
                for item in rcm_lookup.lookup(size, timeout=12)["candidates"]:
                    if not isinstance(item, dict):
                        continue
                    key = item.get("btih")
                    if isinstance(key, str) and key not in seen and re.fullmatch("[a-f0-9]{40}", key):
                        seeds = item.get("seeds")
                        candidates[key] = seeds if isinstance(seeds, int) else 0
        keys = sorted(candidates, key=candidates.get, reverse=True)
        with suppress(Exception):
            for raw in _dht(keys, cancel):
                add(raw)
    return (
        []
        if cancel.is_set()
        else sorted(matches, key=lambda c: (-c.score, c.target_file, c.key, c.source_file))
    )
