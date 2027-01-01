"""Read-only BT v1 source discovery. No tracker announces and no client writes."""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import statistics
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from urllib.parse import urlsplit, parse_qs, urlencode, urljoin, quote

import libtorrent as lt
import requests

ARCH = 'https://archlinux.org/releng/releases/json/'
UBUNTU = 'https://torrent.ubuntu.com/tracker_index'
IA = 'https://archive.org/'
MIRRORS = (
    'archive.archlinux.org',
    'geo.mirror.pkgbuild.com',
    'mirrors.kernel.org',
    'mirrors.ustc.edu.cn',
    'mirrors.tuna.tsinghua.edu.cn',
)
ALLOWED = set(MIRRORS) | {
    'releases.ubuntu.com',
    'torrent.ubuntu.com',
    'archlinux.org',
    'archive.org',
    'mirrors.edge.kernel.org',
}
LIMIT = 4 << 20


def fetch(url, part=None):
    headers = {'Accept-Encoding': 'identity', 'User-Agent': 'PublicIsoDiscovery/1.0'}
    if part:
        start, end, size = part
        if not 0 <= start <= end < size or end - start + 1 > LIMIT:
            raise ValueError('bad interval')
        headers['Range'] = f'bytes={start}-{end}'
    for _ in range(5):
        u = urlsplit(url)
        if (
            u.scheme != 'https'
            or u.port not in (443, None)
            or u.username
            or not (u.hostname in ALLOWED or (u.hostname or '').endswith('.archive.org'))
        ):
            raise ValueError('unapproved host')
        with requests.get(
            url, headers=headers, timeout=(6, 14), stream=True, allow_redirects=False
        ) as r:
            if r.is_redirect:
                url = urljoin(url, r.headers['Location'])
                continue
            if part:
                if (
                    r.status_code != 206
                    or r.headers.get('Content-Range') != f'bytes {start}-{end}/{size}'
                ):
                    raise ValueError(f'HTTP {r.status_code} or mismatched Content-Range')
                raw = r.raw.read(end - start + 2)
                if len(raw) != end - start + 1:
                    raise ValueError('short range')
            else:
                r.raise_for_status()
                raw = r.raw.read(LIMIT + 1, decode_content=True)
                if len(raw) > LIMIT:
                    raise ValueError('oversized metadata')
            return raw
    raise ValueError('redirect limit')


def checked_torrent(raw, wanted):
    ti = lt.torrent_info(raw)
    if not ti.info_hashes().has_v1() or str(ti.info_hashes().v1) != wanted:
        raise ValueError('wrong infohash')
    return ti


def urls(raw):
    value = lt.bdecode(raw).get(b'url-list', [])
    if isinstance(value, bytes):
        value = [value]
    return [s.decode('utf-8', 'replace') for s in value if isinstance(s, bytes)]


def arch(key):
    for r in json.loads(fetch(ARCH))['releases']:
        if (r.get('torrent') or {}).get('info_hash') == key:
            return urljoin(ARCH, r['torrent_url'])


def ubuntu(key):
    html = fetch(UBUNTU).decode('utf8', 'replace')
    m = re.search(
        r'<code>' + key + r'</code></td><td><a [^>]*>(ubuntu-(\d+\.\d+)(?:\.\d+)?-[a-z0-9-]+\.iso)</a>',
        html,
    )
    if m:
        return f'https://releases.ubuntu.com/{m[2]}/{m[1]}.torrent'


def alternatives(ti, size):
    fs = ti.layout()
    return [
        i
        for i in range(fs.num_files())
        if fs.file_size(i) == size and not (fs.file_flags(i) & (fs.flag_pad_file | fs.flag_symlink))
    ]


def ia_item(item, size, cache):
    if not re.fullmatch(r'[A-Za-z0-9_.-]{3,110}', item):
        return None
    info = cache.get(item) or json.loads(fetch(IA + 'metadata/' + item))
    listing = info.get('files', [])
    files = [x for x in listing if x['name'].lower().endswith('.iso') and int(x.get('size', -1)) == size]
    torrents = [x for x in listing if x['name'].endswith('_archive.torrent')]
    if not files or not torrents:
        return None
    base = IA + 'download/' + item + '/'
    if re.fullmatch(r'ia\d+\.[a-z]+\.archive\.org', info.get('d1', '')) and re.fullmatch(
        r'/\d+/items/' + re.escape(item), info.get('dir', '')
    ):
        base = 'https://' + info['d1'] + info['dir'] + '/'
    uri = base + quote(torrents[0]['name'], safe='')
    raw = fetch(uri)
    if torrents[0].get('sha1') and hashlib.sha1(raw).hexdigest() != torrents[0]['sha1']:
        raise ValueError('catalog torrent checksum changed')
    ti = lt.torrent_info(raw)
    for i in alternatives(ti, size):
        name = ti.layout().file_name(i)
        if any(name == x['name'] for x in files):
            return (
                dict(
                    id=item,
                    btih=str(ti.info_hashes().v1),
                    torrent=uri,
                    index=i,
                    offset=ti.layout().file_offset(i),
                    piece_size=ti.piece_length(),
                    http=base + quote(name, safe=''),
                ),
                ti,
            )


def archive_matches(name, size, errors, cache):
    prefix = name.removesuffix('.iso')
    if not re.fullmatch(r'(archlinux|ubuntu)-[a-zA-Z0-9_.-]+', prefix):
        return []
    q = urlencode({'q': 'identifier:' + prefix + '*', 'fl[]': 'identifier', 'rows': 8, 'output': 'json'})
    if cache:
        ids = [i for i in cache if i.startswith(prefix)][:8]
    else:
        ids = [
            i['identifier']
            for i in json.loads(fetch(IA + 'advancedsearch.php?' + q))['response']['docs']
        ]

    def try_item(item):
        try:
            return ia_item(item, size, cache)
        except Exception as e:
            errors.append([item, str(e)[:130]])

    with ThreadPoolExecutor(4) as ex:
        return [r for r in ex.map(try_item, ids) if r]


def compare(raw, start, ti, offset=0):
    # Only compare complete BT pieces strictly contained in this interval.
    plen = ti.piece_length()
    start += offset
    first = (start + plen - 1) // plen
    verified = 0
    for i in range(first, ti.num_pieces()):
        pos = i * plen - start
        n = ti.piece_size(i)
        if pos + n > len(raw):
            break
        if hashlib.sha1(raw[pos : pos + n]).digest() != ti.hash_for_piece(i):
            raise ValueError('piece mismatch')
        verified += 1
    return verified


def probe(url, target, other=None, offset=0):
    size = target.total_size()
    span = max(target.piece_length(), other.piece_length() if other else 0, 1048576)
    count = size // span
    samples = []
    record = dict(url=url, status='failed', samples=samples)
    try:
        if count < 3 or span > LIMIT or span % target.piece_length():
            raise ValueError('sample geometry unsupported')
        for idx in [0, count // 2, count - 1]:
            begin = idx * span
            then = time.perf_counter()
            raw = fetch(url, (begin, begin + span - 1, size))
            seconds = time.perf_counter() - then
            checks = compare(raw, begin, target)
            if checks != span // target.piece_length():
                raise ValueError('incomplete target check')
            donor = compare(raw, begin, other, offset) if other else 0
            if other and not donor:
                raise ValueError('cannot validate alternate torrent within sample')
            samples.append(
                dict(
                    start=begin,
                    bytes=len(raw),
                    target_pieces=checks,
                    alternate_pieces=donor,
                    seconds=round(seconds, 4),
                    MiB_s=round(len(raw) / (1024**2 * seconds), 4),
                )
            )
        record.update(status='sample_pass', median_MiB_s=statistics.median(x['MiB_s'] for x in samples))
    except Exception as e:
        record['error'] = str(e)[:140]
    return record


def qbt_export(key):
    """Only GET on loopback. Never log or forward the API key."""
    base = os.environ.get('QBT_URL', 'http://127.0.0.1:8080').rstrip('/')
    if not re.fullmatch(r'https?://(?:127\.0\.0\.1|localhost|\[::1\])(?::\d{1,5})?', base):
        raise ValueError('QBT_URL must be a local origin')
    token = os.environ.get('QBT_API_KEY')
    if not token:
        raise ValueError('QBT_API_KEY required')
    with requests.Session() as s:
        s.trust_env = False
        s.headers.update({'Authorization': 'Bearer ' + token, 'Origin': base})

        def get(endpoint):
            with s.get(
                base + '/api/v2/torrents/' + endpoint,
                params={'hash': key},
                timeout=10,
                stream=True,
                allow_redirects=False,
            ) as r:
                if r.status_code != 200:
                    raise ValueError(f'qBittorrent {endpoint} HTTP {r.status_code}')
                b = r.raw.read(LIMIT + 1, decode_content=True)
                if len(b) > LIMIT:
                    raise ValueError('too large')
                return b

        raw = get('export')
        checked_torrent(raw, key)
        existing = {v['url'] for v in json.loads(get('webseeds'))}
        return raw, existing


def discover(
    magnet,
    folder=None,
    online=False,
    do_probe=False,
    rcm=False,
    qbt=False,
    index=None,
    archive_index=None,
    on_pass=None,
):
    p = lt.parse_magnet_uri(magnet)
    if not p.info_hashes.has_v1():
        raise ValueError('BT v1 or hybrid BTIH required')
    key = str(p.info_hashes.v1)
    hints = parse_qs(urlsplit(magnet).query)
    out = dict(
        btih=key,
        hint_counts={k: len(hints.get(k, [])) for k in ('ws', 'xs', 'as', 'dn', 'tr')},
        errors=[],
        state='no_metadata',
        others=[],
        http=[],
    )
    catalog = {}
    if folder:
        for path in Path(folder).glob('*.torrent'):
            try:
                if path.stat().st_size > LIMIT:
                    raise ValueError('over size limit')
                data = path.read_bytes()
                t = lt.torrent_info(data)
                if t.info_hashes().has_v1():
                    catalog[str(t.info_hashes().v1)] = (path, t)
            except Exception:
                out['errors'].append([path.name, 'unreadable .torrent'])
    origin = None
    from_qbt = None
    existing = set()
    if qbt:
        from_qbt, existing = qbt_export(key)
        out['qbt_existing_urls'] = len(existing)
        if checked_torrent(from_qbt, key).priv():
            out['state'] = 'private_skipped'
            return out
    if key in catalog and catalog[key][1].priv():
        out['state'] = 'private_skipped'
        return out
    if online:
        with ThreadPoolExecutor(2) as ex:
            for f in [ex.submit(fn, key) for fn in (arch, ubuntu)]:
                try:
                    link = f.result()
                    if link and not origin:
                        raw = fetch(link)
                        target = checked_torrent(raw, key)
                        origin = link
                except Exception as e:
                    out['errors'].append(['publisher', str(e)[:130]])
    if not origin:
        if from_qbt is not None:
            raw = from_qbt
            target = checked_torrent(raw, key)
        elif key in catalog:
            path, target = catalog[key]
            raw = path.read_bytes()
        else:
            return out
    out['metadata'] = origin or ('qbittorrent' if qbt else 'local')
    if target.priv():
        out['state'] = 'private_skipped'
        return out
    fs = target.layout()
    if index is None and target.num_files() != 1:
        out['state'] = 'choose_file_index'
        out['files'] = [
            dict(index=i, path=fs.file_path(i), bytes=fs.file_size(i))
            for i in range(target.num_files())
            if not fs.file_flags(i) & fs.flag_pad_file
        ]
        return out
    index = 0 if index is None else index
    if (
        not 0 <= index < target.num_files()
        or not fs.file_size(index)
        or fs.file_flags(index) & (fs.flag_pad_file | fs.flag_symlink)
    ):
        raise ValueError('invalid target index')
    name, size = fs.file_name(index), fs.file_size(index)
    out.update(
        state='metadata_found',
        file=name,
        bytes=size,
        piece_bytes=target.piece_length(),
        webseed_entries=len(urls(raw)),
    )
    for k, (path, t) in catalog.items():
        if k == key or t.priv():
            continue
        for i in alternatives(t, size):
            out['others'].append(dict(source='local', btih=k, index=i, match='length_only'))
    if rcm:
        from rcm_lookup import lookup

        out['biglybt'] = lookup(size)
        out['biglybt']['candidates'] = [r for r in out['biglybt']['candidates'] if r['btih'] != key]
    if not origin:
        return out
    sources = []
    for hint in hints.get('ws', [])[:4]:
        u = urlsplit(hint)
        if (
            u.scheme == 'https'
            and u.hostname in MIRRORS
            and not u.query
            and not u.fragment
            and not u.username
            and not u.password
            and u.path.endswith('/' + name)
        ):
            sources.append((hint, None, 0))
    if origin.startswith('https://archlinux.org/'):
        for host in MIRRORS:
            for base in urls(raw):
                if (
                    urlsplit(base).hostname == host
                    and base.startswith('https://')
                    and base.endswith('/')
                ):
                    sources.append((urljoin(base, quote(name, safe='')), None, 0))
                    break
    else:
        sources.append((urljoin(origin, quote(name, safe='')), None, 0))
        for host in MIRRORS[2:]:
            sources.append(
                (
                    'https://'
                    + host
                    + '/ubuntu-releases/'
                    + origin.split('/')[-2]
                    + '/'
                    + quote(name, safe=''),
                    None,
                    0,
                )
            )

    def check(source):
        answer = probe(source[0], target, source[1], source[2])
        if on_pass and answer['status'] == 'sample_pass':
            on_pass(answer['url'])
        return answer

    # Publisher mirrors can supply data while the archive catalog is still loading.
    with ThreadPoolExecutor(4) as ex:
        jobs = (
            {s[0]: ex.submit(check, s) for s in {s[0]: s for s in sources}.values()} if do_probe else {}
        )
        try:
            cache = json.loads(Path(archive_index).read_bytes()) if archive_index else {}
            out['archive_search'] = 'saved public item metadata' if cache else 'live search'
            for record, ti in archive_matches(name, size, out['errors'], cache):
                if record['btih'] != key and not ti.priv():
                    record.update(source='archive.org', match='length_only')
                    out['others'].append(record)
                    source = (record['http'], ti, record['offset'])
                    sources.append(source)
                    if do_probe and source[0] not in jobs:
                        jobs[source[0]] = ex.submit(check, source)
        except Exception as e:
            out['errors'].append(['archive.org', str(e)[:120]])
    if do_probe:
        out['http'] = [job.result() for job in jobs.values()]
        out['http'].sort(key=lambda r: -r.get('median_MiB_s', 0))
        for rec in out['others']:
            if any(x['url'] == rec.get('http') and x['status'] == 'sample_pass' for x in out['http']):
                rec['match'] = 'sample_pass'
    else:
        out['http'] = [dict(url=url, status='unprobed') for url in dict.fromkeys(s[0] for s in sources)]
    valid = [s['url'] for s in out['http'] if s['status'] == 'sample_pass' and s['url'] not in existing]
    if valid:
        out['qbt_preview_only'] = {
            'method': 'POST',
            'path': '/api/v2/torrents/addWebSeeds',
            'form': {'hash': key, 'urls': '|'.join(valid)},
        }
    return out


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('magnet')
    parser.add_argument('--folder', type=Path, help='local .torrent directory')
    parser.add_argument('--online', action='store_true', help='check public Linux publisher catalogs')
    parser.add_argument(
        '--probe', action='store_true', help='sample known publisher mirrors and archive.org'
    )
    parser.add_argument('--rcm', action='store_true', help='query already configured BiglyBT by size')
    parser.add_argument(
        '--qbt', action='store_true', help='read existing metadata and seeds from local qBittorrent'
    )
    parser.add_argument('--index', type=int, help='file index for a multi-file target')
    parser.add_argument(
        '--archive-index',
        type=Path,
        help='use previously collected public archive metadata instead of live search',
    )
    args = parser.parse_args()
    print(
        json.dumps(
            discover(
                args.magnet,
                args.folder,
                args.online,
                args.probe,
                args.rcm,
                args.qbt,
                args.index,
                args.archive_index,
            ),
            ensure_ascii=False,
            indent=2,
        )
    )
