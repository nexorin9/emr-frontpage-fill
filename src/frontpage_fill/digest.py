"""内容摘要哈希（SHA-256 前 16 位十六进制）。

放在包根而不是 ``agent/`` 里，是因为**网关层也要用它**：

- ``gateway/`` 要给每次模型调用算「输入摘要哈希 / 结构化结果哈希」；
- ``agent/trace.py`` 要给轨迹条目算同样的摘要。

若摘要函数留在 ``agent/trace.py``，网关就得反向 import 上层模块（网关比编排层
低一层，反向依赖会把协议层绑死在编排层上）。抽到包根后，两边都向下依赖它。

**为什么只存哈希、不存原文**：轨迹要能外发给信息科与厂商做质量复盘。轨迹里
带着住院号的原文片段，等于把病历内容再复制一份出去。哈希能证明「这次调用用的
就是这份输入」，又不带原文；原文本来就在病历包里，审计行的出处列指回去即可。

**为什么取前 16 位**：够用来区分「同一份输入 vs 另一份输入」，又不至于把
哈希本身当成某种可逆编码来用。碰撞概率在本产品规模（同一单内若干次调用）
下可忽略。
"""

from __future__ import annotations

import hashlib
import json
from typing import Any

#: 摘要哈希长度（SHA-256 前 16 位十六进制）。
DIGEST_LENGTH = 16


def digest_of(payload: Any) -> str:
    """内容的稳定摘要哈希（SHA-256 前 16 位十六进制）。

    同一份内容在任何机器、任何 Python 版本上都得同一个值 —— 因此排序固定、
    ``ensure_ascii=False``、不可序列化的对象走 ``default=str``。
    """
    if isinstance(payload, (bytes, bytearray)):
        raw = bytes(payload)
    elif isinstance(payload, str):
        raw = payload.encode("utf-8")
    else:
        raw = json.dumps(
            payload,
            ensure_ascii=False,
            sort_keys=True,
            default=str,
        ).encode("utf-8")
    return hashlib.sha256(raw).hexdigest()[:DIGEST_LENGTH]


__all__ = ["DIGEST_LENGTH", "digest_of"]
