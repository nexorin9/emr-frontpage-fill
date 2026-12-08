"""文书类型识别：文件名 → 文书类型。

抽出来单独放一个模块，是因为**两处都要用同一套口径**：

- 取数适配层（``adapters/file_drop.py``）按文件名认出文书类型，再决定放进
  ``CasePackage.documents`` 的哪一类；
- 取材工具（``tools/doc_extract.py``）在**文书没读出来**时，靠同一套口径把
  「读不动的那个文件」反查回「这一类文书」，从而把来源失败透传为字段级 failed。

口径不同步的代价很具体：适配层说「这是出院记录，读不动」，工具却找不到
「出院记录」这份文书，只能回答「来源中确无」—— 把一次可见的故障改写成
「病历里本来就没有」，编码员就会去翻病历，而不是去问信息科文件为什么读不动。
"""

from __future__ import annotations

from pathlib import Path

#: 文件名关键词 → 文书类型。
DOC_TYPE_KEYWORDS: tuple[tuple[str, str], ...] = (
    ("出院记录", "出院记录"),
    ("手术记录", "手术记录"),
    ("病理报告", "病理报告"),
    ("入院记录", "入院记录"),
    ("疑难讨论", "疑难讨论"),
)


def doc_type_for(filename: str) -> str:
    """按文件名认文书类型；认不出时回退到去掉扩展名的文件名主干。"""
    stem = Path(filename).stem
    for keyword, doc_type in DOC_TYPE_KEYWORDS:
        if keyword in stem:
            return doc_type
    return stem
