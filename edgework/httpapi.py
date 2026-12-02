"""边缘作业服务的本机 HTTP 读口。

在 ``feed.py`` 的消息读口契约之上增加分析端点：

* ``GET /health``            服务健康检查；
* ``GET /observations``      与 feed.py 相同的 cursor 续读契约；
* ``POST /outbox``           与 feed.py 相同的发件信封记录（202）；
* ``GET /analysis``          完整分析报告；
* ``GET /coverage``          覆盖分级台账；
* ``GET /dispatch``          调度决策与持有区；
* ``GET /handovers``         交验对账与签区间追溯账本；
* ``GET /season``            新季接续台账摘要。
"""

from __future__ import annotations

import json
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from threading import Lock
from typing import Any
from urllib.parse import parse_qs, urlsplit

from .service import run_analysis


class EdgeServer(ThreadingHTTPServer):
    def __init__(
        self,
        port: int,
        records: list[dict[str, Any]],
        report: dict[str, Any],
        outbox: str | Path = "sent.ndjson",
    ) -> None:
        super().__init__(("127.0.0.1", port), EdgeHandler)
        self.records = records
        self.report = report
        self.outbox = Path(outbox)
        self.lock = Lock()


class EdgeHandler(BaseHTTPRequestHandler):
    server: EdgeServer

    def log_message(self, *_args: Any) -> None:
        return

    def answer(self, code: int, document: Any) -> None:
        raw = json.dumps(document, ensure_ascii=False).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)

    def do_GET(self) -> None:  # noqa: N802
        url = urlsplit(self.path)
        path = url.path
        if path == "/health":
            self.answer(200, {"ok": True, "service": "edge-work-service"})
            return
        if path == "/observations":
            self._observations(parse_qs(url.query))
            return
        report = self.server.report
        if path == "/analysis":
            self.answer(200, report)
            return
        if path == "/coverage":
            self.answer(200, report["coverage"])
            return
        if path == "/dispatch":
            self.answer(200, report["dispatch"])
            return
        if path == "/handovers":
            self.answer(200, report["handovers"])
            return
        if path == "/season":
            self.answer(200, report.get("season") or {})
            return
        self.answer(404, {"error": "没有该读口", "known": [
            "/health", "/observations", "/analysis", "/coverage",
            "/dispatch", "/handovers", "/season",
        ]})

    def _observations(self, query: dict[str, list[str]]) -> None:
        try:
            cursor = int(query.get("after", ["0"])[0])
            limit = int(query.get("limit", ["100"])[0])
            if cursor < 0 or not 1 <= limit <= 250:
                raise ValueError
        except ValueError:
            self.answer(400, {"error": "游标应非负，取数限值为 1 至 250"})
            return
        records = self.server.records
        items = records[cursor:cursor + limit]
        self.answer(
            200,
            {"items": items, "after": items[-1]["cursor"] if items else cursor},
        )

    def do_POST(self) -> None:  # noqa: N802
        if urlsplit(self.path).path != "/outbox":
            self.answer(404, {"error": "没有该发件口"})
            return
        try:
            length = int(self.headers["Content-Length"])
            if not 0 < length <= 32768:
                raise ValueError
            message = json.loads(self.rfile.read(length))
            if not isinstance(message["device"], str) or not isinstance(
                message["command"], dict
            ):
                raise ValueError
        except (KeyError, TypeError, ValueError):
            self.answer(400, {"error": "发件应注明目标设备及指令对象"})
            return
        with self.server.lock, self.server.outbox.open("a", encoding="utf-8") as file:
            file.write(json.dumps(message, ensure_ascii=False) + "\n")
        self.answer(202, {"captured": True})


def build_server(
    *,
    trace_path: str | Path = "fixtures/shift.ndjson",
    site_path: str | Path = "fixtures/site.json",
    edge_path: str | Path | None = "config/edge.json",
    season_path: str | Path | None = "fixtures/season_2027.json",
    port: int = 9066,
    outbox: str | Path = "sent.ndjson",
) -> EdgeServer:
    from .model import load_config
    from .season import SeasonStore
    from .service import read_ndjson

    records = read_ndjson(trace_path)
    config = load_config(site_path, edge_path)
    season = (
        SeasonStore.load(season_path)
        if season_path and Path(season_path).exists()
        else None
    )
    report = run_analysis(records, config, season)
    return EdgeServer(port, records, report, outbox)
