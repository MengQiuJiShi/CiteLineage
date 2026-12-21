"""针对 B 中每个引用位置，回到 A 中寻找相应依据。"""

from .pdf_reader import encode, prefix

TASK = """B 引用了 A。逐一分析 targets 里的每个 B 段落，找出 A 在此处的具体作用。
阅读笔记只是线索，须回到 A、B 原文核实。多人合引不能把所有贡献归于 A。
每项论断仅描述一个可验证的关系。方法不同不能直接推出改进。区分沿用、改动、对比、背景。
每个 target 必须返回一项。evidence 中必须包含该目标段和 A 中对应的段落，quote 是连续原文，
需要时再加其他 B 段。无法归因时 claims 为空，reason 用中文说明缺什么依据。
输出 JSON 示例 {"items":[{"target":"B:p2:8","reason":"","claims":[{"relation":"沿用",
"statement":"中文说明","evidence":[{"id":"B:p2:8","quote":"原文"},{"id":"A:p3:7","quote":"原文"}]}]}]}"""


class TargetMismatch(ValueError):
    """The model did not return exactly one record per requested paragraph."""


def Compare(A_full, B_full, B_citations, api, memory, expand=False):
    # 首轮只带引用上下各一段，依据不足时再回查 B 的全部正文。
    # 目标段在 B 全文里已有正文，因此只重复它的 ID，避免额外复制整段。
    targets = [p["id"] for p in B_citations]
    if not targets:
        raise ValueError("没有定位到 B 对 A 的直接引用，请检查输入顺序和参考文献格式。")
    selected = set()
    for index, paragraph in enumerate(B_full):
        if paragraph["id"] in targets:
            selected.update((index - 1, index, index + 1))
    context = B_full if expand else [p for index, p in enumerate(B_full) if index in selected]
    question = {"B": context, "targets": targets, "task": TASK}
    # 前两条消息与通读请求完全一致，随后带入已保存的笔记与本次具体问题。
    messages = prefix(A_full) + [
        {"role": "assistant", "content": encode(memory)},
        {"role": "user", "content": encode(question)},
    ]
    answer = api(messages)
    items = answer.get("items")
    if not isinstance(items, list) or not all(isinstance(row, dict) for row in items):
        raise TargetMismatch("比较结果缺少逐段记录。")
    returned = [row.get("target") for row in items]
    if len(returned) != len(targets) or any(target not in returned for target in targets):
        raise TargetMismatch("模型遗漏、重复或添加了引用位置。")
    return items
