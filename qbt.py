"""Single-user qBittorrent 5.3 Web API client for a loopback control plane."""

from __future__ import annotations

import re
import requests


class QbtError(RuntimeError):
    """Sanitized diagnostic. Never expose request URLs, credentials or response bodies."""


def _key(value: str) -> str:
    # qBittorrent accepts "all" and pipe-separated IDs for bulk writes. Never send either.
    if not re.fullmatch(r'[a-fA-F0-9]{40}', value):
        raise ValueError("Expected one 40-digit qBittorrent task ID")
    return value.lower()


def _join(items: list[str]) -> str:
    if not items or isinstance(items, str) or any(not i or re.search(r'[|\r\n]', i) for i in items):
        raise ValueError("Expected non-empty values without separators")
    return '|'.join(items)


class Qbt:
    def __init__(self, url, username='', password='', api_key=''):
        base = url.rstrip('/')
        if not re.fullmatch(r'https?://(?:localhost|127\.0\.0\.1|\[::1\])(?::\d{1,5})?', base):
            raise ValueError("QBT_URL must be a loopback origin")
        self._base = base + '/api/v2/'
        self._session = requests.Session()
        self._session.trust_env = False
        self._session.headers.update({'Origin': base, 'Referer': base + '/'})
        if api_key:
            self._session.headers['Authorization'] = 'Bearer ' + api_key
        self._login_data = (
            None if api_key or not username else dict(username=username, password=password)
        )
        self._needs_login = bool(self._login_data)

    def close(self):
        self._session.close()

    def _send(self, method, path, **kwargs):
        try:
            return self._session.request(
                method, self._base + path, allow_redirects=False, timeout=(4, 20), **kwargs
            )
        except requests.RequestException:
            raise QbtError(f"{path}: qBittorrent request failed") from None

    def _login(self):
        self._session.cookies.clear()
        r = self._send('POST', 'auth/login', data=self._login_data)
        if r.status_code != 204 and not (r.status_code == 200 and r.content.strip() == b'Ok.'):
            raise QbtError(f"auth/login: rejected (HTTP {r.status_code})")
        self._needs_login = False

    def _request(self, method, path, **kwargs):
        if self._needs_login:
            self._login()
        r = self._send(method, path, **kwargs)
        if r.status_code in (401, 403) and self._login_data:
            self._needs_login = True
            # On writes only mark the session stale. Reconcile the state before any retry.
            if method == 'GET':
                self._login()
                r = self._send(method, path, **kwargs)
        if r.status_code not in (200, 202, 204):
            raise QbtError(f"{path}: HTTP {r.status_code}")
        if r.content.strip() in (b'Fails.', b'Fail.'):
            raise QbtError(f"{path}: qBittorrent rejected request")
        return r

    def _list(self, action, key=None):
        params = {'hash': _key(key)} if key is not None else {}
        r = self._request('GET', 'torrents/' + action, params=params)
        try:
            result = r.json()
        except ValueError:
            raise QbtError(f"{action}: invalid JSON") from None
        if not isinstance(result, list):
            raise QbtError(f"{action}: expected a list")
        return result

    def _write(self, action, **data):
        return self._request('POST', 'torrents/' + action, data=data)

    def version(self) -> str:
        return self._request('GET', 'app/version').text.strip()

    def api_version(self) -> str:
        return self._request('GET', 'app/webapiVersion').text.strip()

    def tasks(self) -> list[dict]:
        return self._list('info')

    def export(self, key) -> bytes:
        return self._request('GET', 'torrents/export', params={'hash': _key(key)}).content

    def webseeds(self, key) -> list[str]:
        return [item['url'] for item in self._list('webseeds', key)]

    def pieces(self, key) -> list[int]:
        return self._list('pieceStates', key)

    def availability(self, key) -> list[int]:
        return self._list('pieceAvailability', key)

    def files(self, key) -> list[dict]:
        return self._list('files', key)

    def add_webseeds(self, key, urls: list[str]):
        self._write('addWebSeeds', hash=_key(key), urls=_join(urls))

    def remove_webseeds(self, key, urls: list[str]):
        self._write('removeWebSeeds', hash=_key(key), urls=_join(urls))

    def add(self, data: bytes | str, tag: str, save_path: str = '') -> dict:
        form = dict(tags=tag, stopped='false')
        if save_path:
            form.update(savepath=save_path, autoTMM='false')
        if isinstance(data, bytes) and data:
            files = {'torrents': ('sample.torrent', data, 'application/x-bittorrent')}
            r = self._request('POST', 'torrents/add', files=files, data=form)
        elif isinstance(data, str) and data.startswith('magnet:?') and not re.search(r'[\r\n]', data):
            r = self._write('add', urls=data, **form)
        else:
            raise ValueError("Expected one magnet or torrent bytes")
        return self._result(r, 'add')

    @staticmethod
    def _result(r, action):
        if r.content.strip() in (b'', b'Ok.'):
            return {}
        try:
            obj = r.json()
        except ValueError:
            raise QbtError(f"{action}: invalid result") from None
        if not isinstance(obj, dict) or obj.get('failure_count'):
            raise QbtError(f"{action}: operation failed")
        return obj

    def delete(self, key, delete_files=False):
        if type(delete_files) is not bool:
            raise ValueError("delete_files must be a boolean")
        self._write('delete', hashes=_key(key), deleteFiles=str(delete_files).lower())

    def start(self, key):
        self._write('start', hashes=_key(key))

    def stop(self, key):
        self._write('stop', hashes=_key(key))

    def peers(self, key, endpoints: list[str]) -> dict:
        return self._result(
            self._write('addPeers', hashes=_key(key), peers=_join(endpoints)), 'addPeers'
        )
