import unittest
from unittest.mock import Mock

import requests

from qbt import Qbt, QbtError


KEY = '1' * 40
BASE = 'http://127.0.0.1:32109'


def response(status, data=b''):
    r = requests.Response()
    r.status_code = status
    r._content = data
    return r


class TestQbt(unittest.TestCase):
    def client(self, *responses, **options):
        q = Qbt(BASE, **options)
        self.addCleanup(q.close)
        q._session.request = Mock(side_effect=responses)
        return q

    def test_expired_session_read_only_retry(self):
        q = self.client(
            response(204),
            response(403),
            response(204),
            response(200, b'[]'),
            username='user',
            password='secret',
        )
        self.assertEqual(q.tasks(), [])
        calls = q._session.request.call_args_list
        self.assertEqual([c.args[0] for c in calls], ['POST', 'GET', 'POST', 'GET'])
        self.assertTrue(all(not c.kwargs['allow_redirects'] for c in calls))
        self.assertFalse(q._session.trust_env)
        self.assertEqual(q._session.headers['Origin'], BASE)

    def test_login_denial_and_redirect(self):
        for r in [response(200, b'Fails.'), response(401), response(403), response(302)]:
            q = self.client(r, username='user', password='secret')
            with self.assertRaises(QbtError):
                q.tasks()
            self.assertEqual(q._session.request.call_count, 1)

    def test_write_denied_reconcile_without_replay(self):
        q = self.client(
            response(204),
            response(401),
            response(204),
            response(200, b'[]'),
            username='user',
            password='secret',
        )
        with self.assertRaises(QbtError):
            q.add_webseeds(KEY, ['http://127.0.0.1:1001/one'])
        self.assertEqual(q._session.request.call_count, 2)
        self.assertEqual(q.webseeds(KEY), [])
        self.assertEqual(q._session.request.call_count, 4)

    def test_timeout_hides_credentials_and_does_not_replay(self):
        q = self.client(requests.Timeout('url secret'), api_key='secret')
        with self.assertRaises(QbtError) as raised:
            q.stop(KEY)
        self.assertNotIn('secret', str(raised.exception))
        self.assertEqual(q._session.request.call_count, 1)

    def test_token_no_cookie_login(self):
        q = self.client(
            response(200, b'v5.3.2'),
            response(200, b'2.16.2'),
            response(403),
            username='admin',
            api_key='token',
        )
        self.assertEqual(q.version(), 'v5.3.2')
        self.assertEqual(q.api_version(), '2.16.2')
        self.assertEqual(q._session.headers['Authorization'], 'Bearer token')
        with self.assertRaises(QbtError):
            q.tasks()
        self.assertEqual(q._session.request.call_count, 3)

    def test_scope(self):
        for bad in ['http://example.org', 'http://localhost:80@remote', 'https://localhost/path']:
            with self.assertRaises(ValueError):
                Qbt(bad)
        q = self.client()
        with self.assertRaises(ValueError):
            q.delete('all')
        with self.assertRaises(ValueError):
            q.start(KEY + '|' + KEY)
        with self.assertRaises(ValueError):
            q.add_webseeds(KEY, ['http://example.org/a|b'])
        with self.assertRaises(ValueError):
            q.add('magnet:?xt=bad\nhttp://example.org', 'tag')
        self.assertFalse(q._session.request.called)

    def test_webseed_and_delete_fields(self):
        q = self.client(response(204), response(204), response(204))
        urls = ['https://example.org/first', 'https://example.org/next']
        q.add_webseeds(KEY, urls)
        q.remove_webseeds(KEY, urls)
        q.delete(KEY)
        post, rem, delete = q._session.request.call_args_list
        self.assertEqual(post.kwargs['data'], dict(hash=KEY, urls='|'.join(urls)))
        self.assertEqual(post.kwargs['data'], rem.kwargs['data'])
        self.assertEqual(delete.kwargs['data'], dict(hashes=KEY, deleteFiles='false'))

    def test_add_upload_magnet_and_peers(self):
        q = self.client(
            response(200, b'{"success_count":1}'),
            response(202, b'{"pending_count":1}'),
            response(200, b'{"id":{"added":1}}'),
        )
        self.assertEqual(q.add(b'torrentdata', 'dev', '/test')['success_count'], 1)
        self.assertEqual(q.add('magnet:?xt=urn:btih:' + KEY, 'dev')['pending_count'], 1)
        self.assertEqual(q.peers(KEY, ['127.0.0.1:4578'])['id']['added'], 1)
        upload, magnet, peers = q._session.request.call_args_list
        self.assertIn('torrents', upload.kwargs['files'])
        self.assertEqual(upload.kwargs['data']['savepath'], '/test')
        self.assertIn('urls', magnet.kwargs['data'])
        self.assertEqual(peers.kwargs['data'], dict(hashes=KEY, peers='127.0.0.1:4578'))

    def test_invalid_responses(self):
        for r in [response(200, b'Fails.'), response(200, b'{"failure_count":1}'), response(409)]:
            q = self.client(r)
            with self.assertRaises(QbtError):
                q.add(b'torrentdata', 'dev')
        for data in (b'<html>', b'{}'):
            with self.assertRaises(QbtError):
                self.client(response(200, data)).tasks()


if __name__ == '__main__':
    unittest.main()
