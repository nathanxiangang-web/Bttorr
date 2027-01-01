"""Find candidate torrents by one file's exact byte length using local BiglyBT.

Requires the xmwebui and aercm plugins, with RCM and its UI already enabled.
Optional environment variables: BIGLYBT_RPC_URL, BIGLYBT_USER, BIGLYBT_PASSWORD,
BIGLYBT_SESSION_ID. No client settings are changed. A real query can trigger
BiglyBT's public related-content lookup and disclose the requested file length.

Protocol references:
https://github.com/BiglySoftware/BiglyBT-plugin-aercm/blob/master/com/aelitis/plugins/rcmplugin/RCM_JSONServer.java
https://github.com/BiglySoftware/BiglyBT-plugin-xmwebui/blob/master/com/aelitis/azureus/plugins/xmwebui/XMWebUIPlugin.java
"""

from __future__ import annotations

import os
import re
import time
from urllib.parse import urlsplit

import requests


MIN_SIZE = 50 * 1024 * 1024
DEFAULT_URL = "http://127.0.0.1:9091/transmission/rpc"
SESSION_HEADER = "X-Transmission-Session-Id"


class _Failure(Exception):
    def __init__(self, status, detail):
        super().__init__(detail)
        self.status = status


def _endpoint():
    url = os.environ.get("BIGLYBT_RPC_URL", DEFAULT_URL)
    try:
        parsed = urlsplit(url)
        if (
            parsed.scheme in ("http", "https")
            and parsed.hostname in ("127.0.0.1", "::1", "localhost")
            and parsed.port != 0
            and parsed.username is None
            and parsed.password is None
            and parsed.path in ("/transmission/rpc", "/rpc")
            and not parsed.query
            and not parsed.fragment
            and not any(c.isspace() or c == "\\" for c in url)
        ):
            return url
    except ValueError:
        pass
    raise _Failure("error", "BIGLYBT_RPC_URL 必须是本机回环地址的 /transmission/rpc 或 /rpc。")


def _rpc(client, url, method, args, deadline):
    payload = {"method": method, "arguments": args}
    for attempt in range(2):
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise _Failure("timeout", "RCM 查询已超时。")
        response = client.post(url, json=payload, allow_redirects=False, timeout=min(8, remaining))
        if response.status_code == 409:
            token = response.headers.get(SESSION_HEADER)
            if not token or attempt:
                raise _Failure("unauthorized", "BiglyBT 会话头无效。")
            client.headers[SESSION_HEADER] = token
            continue
        if response.status_code in (401, 403):
            raise _Failure("unauthorized", "BiglyBT 拒绝访问，请核对本机 RPC 权限。")
        if response.status_code != 200:
            raise _Failure("unavailable", f"BiglyBT RPC 返回 HTTP {response.status_code}。")
        try:
            data = response.json()
        except ValueError as exc:
            raise _Failure("error", "本机 RPC 响应不是 JSON。") from exc
        if not isinstance(data, dict) or data.get("result") != "success":
            raise _Failure("error", f"BiglyBT 未成功处理 {method}。")
        if not isinstance(data.get("arguments"), dict):
            raise _Failure("error", "RPC 响应缺少 arguments。")
        return data["arguments"]


def _number(value):
    return value if type(value) is int and value >= 0 else None


def _candidate(item):
    # RCM_JSONServer uses ByteFormatter.encodeString (compact hexadecimal).
    # A 20-byte ID is a candidate only. Verify metadata before reusing bytes.
    if not isinstance(item, dict):
        return None
    value = item.get("hash")
    if not isinstance(value, str) or not re.fullmatch("[0-9a-fA-F]{40}", value):
        return None
    return dict(
        btih=value.lower(),
        title=item.get("title") if isinstance(item.get("title"), str) else "",
        size=_number(item.get("size")),  # torrent total, not queried file size
        seeds=_number(item.get("seeds")),
        peers=_number(item.get("peers")),
    )


def lookup(size: int, *, timeout: float = 75) -> dict:
    """Query exact file size. Empty results cannot establish absence of copies."""
    found = {}

    def result(status, detail):
        return dict(status=status, candidates=list(found.values()), detail=detail)

    if type(size) is not int or not 0 < size <= 2**63 - 1:
        return result("invalid_size", "需要正整数的单文件字节数。")
    if size < MIN_SIZE:
        return result("too_small", "BiglyBT 的文件大小查询只支持至少 50 MiB 的单个文件。")
    deadline = time.monotonic() + timeout
    try:
        url = _endpoint()
        with requests.Session() as client:
            client.trust_env = False  # do not send local credentials via environment proxies
            user = os.getenv("BIGLYBT_USER", "")
            password = os.getenv("BIGLYBT_PASSWORD", "")
            if user or password:
                client.auth = (user.encode("utf-8"), password.encode("utf-8"))
            session_id = os.getenv("BIGLYBT_SESSION_ID")
            if session_id:
                client.headers[SESSION_HEADER] = session_id

            def call(method, **kwargs):
                return _rpc(client, url, method, kwargs, deadline)

            flags = call("rcm-is-enabled")
            if not {"enabled", "ui-enabled"} <= flags.keys():
                return result("unavailable", "本机 RPC 未返回 RCM 插件状态。")
            if flags["enabled"] is not True or flags["ui-enabled"] is not True:
                return result("disabled", "RCM 或其界面功能未启用，设置保持原样。")
            lid = call("rcm-lookup-start", **{"file-size": size}).get("lid")
            if not isinstance(lid, str) or not lid:
                return result("error", "RCM 缺少查询编号。")
            # A size-derived lid can be shared with another caller. Do not remove it.
            while True:
                reply = call("rcm-lookup-get-results", lid=lid)
                items = reply.get("results", [])
                if type(reply.get("complete")) is not bool or not isinstance(items, list):
                    return result("error", "RCM 查询响应格式异常。")
                for item in items:
                    candidate = _candidate(item)
                    if candidate:
                        found[candidate["btih"]] = candidate
                if reply["complete"]:
                    if found:
                        return result("ok", "同大小候选尚需获取元数据并校验目标分片。")
                    return result("empty", "未返回可用的 20 字节候选，查询失败也可能显示为结束。")
                delay = deadline - time.monotonic()
                if delay <= 0:
                    return result("timeout", "RCM 查询已超时。")
                time.sleep(min(1, delay))
    except _Failure as exc:
        return result(exc.status, str(exc))
    except requests.Timeout:
        return result("timeout", "本机 RPC 请求超时。")
    except requests.RequestException:
        return result("unavailable", "无法访问本机 BiglyBT RPC。")
    except (ValueError, UnicodeError):
        return result("error", "本机 RPC 参数无效。")


if __name__ == "__main__":
    import argparse
    import json

    parser = argparse.ArgumentParser(description="按单文件字节数查询 BiglyBT RCM 候选")
    parser.add_argument("size", type=int)
    print(json.dumps(lookup(parser.parse_args().size), ensure_ascii=False, indent=2))
