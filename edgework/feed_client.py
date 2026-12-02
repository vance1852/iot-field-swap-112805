"""从 feed.py 的回环 HTTP 读口按 cursor 续读合成消息。

契约与 ``feed.Handler`` 一致：``GET /observations?after=&limit=``
返回 ``{items, after}``；本客户端自动翻页直到取完。
"""

from __future__ import annotations

import json
from typing import Any
from urllib.request import urlopen


def fetch_batch(
    base_url: str, after: int = 0, *, limit: int = 100, timeout: float = 10.0
) -> tuple[list[dict[str, Any]], int]:
    """按游标取一批观测，返回 ``(items, next_after)``。"""
    base = base_url.rstrip("/")
    url = f"{base}/observations?after={after}&limit={limit}"
    with urlopen(url, timeout=timeout) as reply:  # noqa: S310 - 本机演练读口
        document = json.load(reply)
    return list(document["items"]), int(document["after"])


def pull_observations(base_url: str, *, limit: int = 100, timeout: float = 10.0) -> list[dict[str, Any]]:
    """从 feed.py 的回环 HTTP 读口按 cursor 自动翻页取完所有消息。"""
    after = 0
    items: list[dict[str, Any]] = []
    while True:
        batch, next_after = fetch_batch(base_url, after, limit=limit, timeout=timeout)
        if not batch:
            break
        items.extend(batch)
        if next_after == after:
            break
        after = next_after
        if len(batch) < limit:
            break
    return items


def post_outbox(base_url: str, message: dict[str, Any], *, timeout: float = 10.0) -> dict[str, Any]:
    from urllib.request import Request

    base = base_url.rstrip("/")
    body = json.dumps(message, ensure_ascii=False).encode("utf-8")
    request = Request(
        f"{base}/outbox", data=body, headers={"Content-Type": "application/json"}, method="POST"
    )
    with urlopen(request, timeout=timeout) as reply:  # noqa: S310
        return json.load(reply)
