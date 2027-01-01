"""Exercise prepared RPC requests without opening sockets or running BiglyBT."""

import base64
import json
import os
import unittest
from unittest.mock import patch

import requests

from rcm_lookup import DEFAULT_URL, MIN_SIZE, SESSION_HEADER, lookup


def response(args=None, *, status=200, token=None, result="success"):
    res = requests.Response()
    res.status_code = status
    if token:
        res.headers[SESSION_HEADER] = token
    res._content = json.dumps({"result": result, "arguments": args}).encode()
    return res


def enabled():
    return response({"enabled": True, "ui-enabled": True})


def started():
    return response({"lid": "f1416"})


class RcmTests(unittest.TestCase):
    def setUp(self):
        environment = patch.dict(os.environ, {}, clear=True)
        environment.start()
        self.addCleanup(environment.stop)
        interceptor = patch.object(requests.Session, "send")
        self.send = interceptor.start()
        self.addCleanup(interceptor.stop)

    def test_bounds_no_requests(self):
        for size in (-1, True, None, 5.2, "54444444", 1 << 63, 0):
            self.assertEqual(lookup(size)["status"], "invalid_size")
        self.assertEqual(lookup(MIN_SIZE - 1)["status"], "too_small")
        self.send.assert_not_called()

    def test_session_auth_poll_and_results(self):
        os.environ.update(
            BIGLYBT_USER="demo",
            BIGLYBT_PASSWORD="abc",
            BIGLYBT_SESSION_ID="expired",
            HTTP_PROXY="http://proxy.invalid",
        )
        item = {"hash": "BC" * 20, "title": "例子", "size": 9 * MIN_SIZE, "seeds": -1, "peers": 8}
        self.send.side_effect = [
            response(status=409, token="fresh"),
            enabled(),
            started(),
            response({"complete": False, "results": [item]}),
            response(
                {
                    "complete": True,
                    "results": [
                        dict(item, hash="bc" * 20),
                        {"hash": "FA" * 20},
                        {"hash": "12" * 32},
                        {"hash": "bad"},
                        None,
                    ],
                }
            ),
        ]
        with patch("rcm_lookup.time.sleep") as sleep:
            result = lookup(MIN_SIZE)
        sleep.assert_called_once()
        self.assertEqual(result["status"], "ok")
        self.assertEqual(len(result["candidates"]), 2)
        self.assertEqual(
            result["candidates"][0],
            dict(btih="bc" * 20, title="例子", size=9 * MIN_SIZE, seeds=None, peers=8),
        )
        self.assertNotIn("fresh", str(result))
        self.assertNotIn("abc", str(result))
        calls = self.send.call_args_list
        requests_sent = [entry.args[0] for entry in calls]
        expected_auth = "Basic " + base64.b64encode(b"demo:abc").decode()
        for i, req in enumerate(requests_sent):
            self.assertEqual(req.url, DEFAULT_URL)
            self.assertEqual(req.method, "POST")
            self.assertEqual(req.headers[SESSION_HEADER], "expired" if not i else "fresh")
            self.assertEqual(req.headers["Authorization"], expected_auth)
            self.assertFalse(calls[i].kwargs.get("proxies"))
            self.assertFalse(calls[i].kwargs["allow_redirects"])
        messages = [json.loads(req.body) for req in requests_sent]
        self.assertEqual(
            [m["method"] for m in messages],
            ["rcm-is-enabled"] * 2 + ["rcm-lookup-start"] + ["rcm-lookup-get-results"] * 2,
        )
        self.assertEqual(messages[2]["arguments"], {"file-size": MIN_SIZE})
        self.assertEqual(messages[3]["arguments"], {"lid": "f1416"})

    def test_local_only(self):
        for url in (
            "http://example.org/transmission/rpc",
            "http://127.0.0.1:abc/rpc",
            "http://user:pw@localhost/rpc",
            "http://localhost/path",
            "http://localhost/rpc?secret=foo",
            "http://localhost.evil/rpc",
        ):
            os.environ["BIGLYBT_RPC_URL"] = url
            self.assertEqual(lookup(MIN_SIZE)["status"], "error")
        self.send.assert_not_called()
        os.environ["BIGLYBT_RPC_URL"] = "http://[::1]:6789/rpc"
        self.send.side_effect = [response(status=302)]
        self.assertEqual(lookup(MIN_SIZE)["status"], "unavailable")
        self.send.assert_called_once()

    def test_plugin_settings_unchanged(self):
        for flags in ({"enabled": False, "ui-enabled": True}, {"enabled": True, "ui-enabled": False}):
            self.send.side_effect = [response(flags)]
            self.assertEqual(lookup(MIN_SIZE)["status"], "disabled")
        self.assertEqual(self.send.call_count, 2)

    def test_failures(self):
        for replies, expected in [
            ([response({})], "unavailable"),
            ([response(status=401)], "unauthorized"),
            ([response(status=409)], "unauthorized"),
            ([response(status=409, token="a"), response(status=409, token="b")], "unauthorized"),
            ([requests.ConnectionError("test")], "unavailable"),
            ([enabled(), response(result="error: test secret")], "error"),
            ([enabled(), response({})], "error"),
            ([enabled(), started(), response({"complete": True})], "empty"),
            ([enabled(), started(), response({"complete": 1})], "error"),
            ([enabled(), started(), requests.Timeout("test")], "timeout"),
        ]:
            self.send.side_effect = replies
            result = lookup(MIN_SIZE)
            self.assertEqual(result["status"], expected)
            self.assertNotIn("test secret", str(result))

    def test_timeout_preserves_partial(self):
        self.send.side_effect = [
            enabled(),
            started(),
            response({"complete": False, "results": [{"hash": "FE" * 20}]}),
            requests.Timeout(),
        ]
        with patch("rcm_lookup.time.sleep"):
            result = lookup(MIN_SIZE)
        self.assertEqual(result["status"], "timeout")
        self.assertEqual(result["candidates"][0]["btih"], "fe" * 20)


if __name__ == "__main__":
    unittest.main()
