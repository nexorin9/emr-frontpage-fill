#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""本地模型协议替身：离线跑通「主要诊断候选」这条模型链路。

**这不是真模型**：它只把一份写死的候选按 OpenAI-compatible 的对话补全协议回出去，
用来在没有院内模型端点的机器上验证「网关 → HTTP → 结构化校验 → 候选 → 待确认清单」
这条链路本身是通的。

产品代码走的是真实协议（真实 ``ModelGateway``、真实 HTTP、真实 JSON schema 严格模式），
本脚本只替代**服务端**。院内自建端点配好后，把 ``CF_MODEL_BASE_URL`` 指向它即可，
同一套产品代码不用改。

用法（两条终端）：

    # 终端 1：起替身（127.0.0.1:8765）
    python3 scripts/local_model_stub.py --port 8765

    # 终端 2：跑主要诊断候选
    CF_MODEL_BASE_URL=http://127.0.0.1:8765/v1 \\
    CF_MODEL_API_KEY=local-stub \\
    CF_MODEL_NAME=local-stub \\
    python3 -m frontpage_fill.cli primary-diagnosis \\
        --case tests/fixtures/case_pack_demo --out out/
"""

from __future__ import annotations

import argparse
import json
import re
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

#: 替身回包的候选（锚点对着 tests/fixtures/case_pack_demo 的出院记录）。
STUB_CANDIDATE: dict[str, Any] = {
    "value": "急性化脓性阑尾炎（穿孔性）",
    "reason": "出院记录「三、出院诊断」第 1 条即急性化脓性阑尾炎（穿孔性），为本次住院的主要诊断",
    "source_doc": "出院记录.txt",
    "quote": "急性化脓性阑尾炎（穿孔性）",
    "line_no": 25,
    "char_start": 472,
    "char_end": 485,
    "confidence": 0.86,
}

#: 替身从请求里抄来的出处片段（模型真实情况下是读原文后自己给的）。
SOURCE_LINE_RE = re.compile(r"\[E\d+\][^\n]*?「([^」]*)」")


class _StubHandler(BaseHTTPRequestHandler):
    """按对话补全协议回一份结构化候选。"""

    def do_POST(self) -> None:  # noqa: N802 - BaseHTTPRequestHandler 的约定
        length = int(self.headers.get("Content-Length", "0"))
        raw = self.rfile.read(length).decode("utf-8")
        try:
            body = json.loads(raw)
        except ValueError:
            body = {}
        prompt = "\n".join(
            str(message.get("content", "")) for message in body.get("messages", [])
        )
        hit = SOURCE_LINE_RE.search(prompt)
        candidate = dict(STUB_CANDIDATE)
        if hit:
            candidate["quote"] = hit.group(1)
            candidate["value"] = hit.group(1)
        payload = {
            "id": "local-stub-1",
            "model": body.get("model", "local-stub"),
            "choices": [
                {
                    "index": 0,
                    "message": {
                        "role": "assistant",
                        "content": json.dumps(
                            {"candidates": [candidate], "note": "本地协议替身，仅用于离线验证"},
                            ensure_ascii=False,
                        ),
                    },
                    "finish_reason": "stop",
                }
            ],
            "usage": {"prompt_tokens": 0, "completion_tokens": 0, "total_tokens": 0},
        }
        data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def log_message(self, *args: Any) -> None:  # noqa: D102 - 静音访问日志
        return


def main() -> int:
    parser = argparse.ArgumentParser(description="本地模型协议替身（仅供离线验证）")
    parser.add_argument("--port", type=int, default=8765, help="监听端口（默认 8765）")
    args = parser.parse_args()

    server = ThreadingHTTPServer(("127.0.0.1", args.port), _StubHandler)
    host, port = server.server_address[0], server.server_address[1]
    print(f"本地模型协议替身已启动：http://{host}:{port}/v1")
    print(f"产品侧配置：CF_MODEL_BASE_URL=http://{host}:{port}/v1 CF_MODEL_API_KEY=local-stub CF_MODEL_NAME=local-stub")
    print("按 Ctrl+C 停止。")
    try:
        server.serve_forever(poll_interval=0.05)
    except KeyboardInterrupt:
        print("\n已停止。")
    finally:
        server.server_close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
