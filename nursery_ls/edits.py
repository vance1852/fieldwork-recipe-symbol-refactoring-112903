"""编辑计划的应用：逐条比较原文字，任何位置不一致都拒绝，而不是错改后面的片段。

本模块只做“把计划落到给定缓冲区”这一件事，不判断计划是否安全；安全性由
:mod:`nursery_ls.rename` 的捕获检测和 :mod:`nursery_ls.compat` 的兼容规则负责。
"""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Dict, Iterable, List, Optional, Sequence

from .diagnostics import Edit, LanguageServiceError, Span
from .rename import valid_identifier
from .workspace import Project


@dataclass
class RejectedEdit:
    edit: Edit
    code: str
    message: str

    def to_dict(self) -> Dict[str, object]:
        value = self.edit.to_dict()
        value.update({"code": self.code, "message": self.message})
        return value


@dataclass
class EditResult:
    ok: bool
    applied: List[Edit] = field(default_factory=list)
    rejected: List[RejectedEdit] = field(default_factory=list)
    texts: Dict[str, str] = field(default_factory=dict)
    problems: List[Dict[str, object]] = field(default_factory=list)

    def to_dict(self) -> Dict[str, object]:
        return {
            "ok": self.ok,
            "applied": [edit.to_dict() for edit in self.applied],
            "rejected": [item.to_dict() for item in self.rejected],
            "problems": self.problems,
        }


def validate_edit(project: Project, edit: Edit) -> Optional[RejectedEdit]:
    """单条编辑的前置检查。返回 None 表示可应用。"""
    try:
        text = project.current_text(edit.module)
    except LanguageServiceError as error:
        return RejectedEdit(edit, error.code, error.message)
    revision = project.document_revision(edit.module)
    if edit.baseRev != revision:
        return RejectedEdit(
            edit, "stale-revision",
            f"编辑依据版本 {edit.baseRev}，当前版本是 {revision}")
    if edit.span.start < 0 or edit.span.end > len(text) or edit.span.end < edit.span.start:
        return RejectedEdit(edit, "stale-span", "区间超出当前缓冲区")
    actual = text[edit.span.start:edit.span.end]
    # 纯插入（old_text 为空）只要求区间是空插入点，文字比较无意义。
    if edit.old_text or edit.span.start != edit.span.end:
        if actual != edit.old_text:
            return RejectedEdit(
                edit, "stale-text",
                f"区间原文是 {actual!r}，与计划中的 {edit.old_text!r} 不一致")
    replacement_is_name = edit.reason.startswith("rename") or edit.reason.startswith("改名")
    if replacement_is_name and not valid_identifier(edit.new_text):
        return RejectedEdit(edit, "invalid-name", f"{edit.new_text!r} 不是合法名称")
    return None


def _group(edits: Iterable[Edit]) -> Dict[str, List[Edit]]:
    groups: Dict[str, List[Edit]] = {}
    for edit in edits:
        groups.setdefault(edit.module, []).append(edit)
    return groups


def _overlaps(left: Span, right: Span) -> bool:
    return left.start < right.end and right.start < left.end


def plan_edits(project: Project, edits: Sequence[Edit]) -> EditResult:
    """不修改工作区，返回每条编辑的可行性。"""
    result = EditResult(ok=True)
    for module, items in _group(edits).items():
        ordered = sorted(items, key=lambda edit: (edit.span.start, edit.span.end))
        for edit in ordered:
            rejected = validate_edit(project, edit)
            if rejected is not None:
                result.rejected.append(rejected)
                continue
            if any(_overlaps(edit.span, other.span) for other in ordered
                   if other is not edit and other.span != edit.span):
                result.rejected.append(RejectedEdit(edit, "overlapping-edit",
                                                    "同一文档的编辑区间重叠"))
                continue
            result.applied.append(edit)
    result.ok = not result.rejected
    return result


def apply_edits(project: Project, edits: Sequence[Edit], *, save: bool = False) -> EditResult:
    """应用一组编辑。

    默认只写进缓冲区，不落盘；``save=True`` 时才更新已保存版本。
    任何一条不能原样匹配都整体拒绝——绝不按旧偏移错改后面的有效片段。
    """
    result = plan_edits(project, edits)
    if not result.ok:
        result.problems.append({
            "code": "plan-rejected",
            "message": "有编辑无法在当前缓冲区内原样匹配，未应用任何改动",
        })
        return result
    # 再次确认版本一致后应用
    by_module: Dict[str, List[Edit]] = _group(result.applied)
    for module, items in by_module.items():
        text = project.current_text(module)
        for edit in sorted(items, key=lambda item: item.span.start, reverse=True):
            text = text[:edit.span.start] + edit.new_text + text[edit.span.end:]
        result.texts[module] = text
    for module, text in result.texts.items():
        revision = project.document_revision(module) + 1
        project.set_buffer(module, text, revision=revision, saved=False)
        if save:
            project.save_buffer(module)
    return result


def apply_edits_by_span(project: Project, edits: Sequence[Edit],
                        buffer_texts: Optional[Dict[str, str]] = None) -> EditResult:
    """面向“计划针对旧版本、当前已完成应用”的交接场景：按版本核对。

    * 文档版本等于编辑的 baseRev：正常应用；
    * 版本已更新但新文本恰好是计划结果：认定已经应用（幂等，不重复写）；
    * 其余：报 stale-revision，绝不按旧偏移改后面的有效片段。
    """
    result = EditResult(ok=True)
    by_module = _group(edits)
    for module, items in by_module.items():
        current_rev = project.document_revision(module)
        text = project.current_text(module)
        base_revs = {edit.baseRev for edit in items}
        if base_revs == {current_rev}:
            partial = apply_edits(project, items)
            result.applied.extend(partial.applied)
            result.rejected.extend(partial.rejected)
            result.problems.extend(partial.problems)
            result.ok = result.ok and partial.ok
            continue
        if all(_already_applied(text, edit) for edit in items):
            result.applied.extend(items)
            continue
        pending = [edit for edit in items if not _already_applied(text, edit)]
        for edit in pending:
            result.rejected.append(RejectedEdit(
                edit, "stale-revision",
                f"{module} 当前版本 {current_rev} 与编辑依据版本 {sorted(base_revs)} 不一致，"
                f"且该处文本不是计划结果"))
        result.ok = False
    result.ok = result.ok and not result.rejected
    return result


def _already_applied(text: str, edit: Edit) -> bool:
    """该处是否已经是新文本（且长度落在文档内）。"""
    span = Span(edit.span.start, edit.span.start + len(edit.new_text))
    return span.end <= len(text) and text[span.start:span.end] == edit.new_text


__all__ = ["validate_edit", "plan_edits", "apply_edits", "apply_edits_by_span",
           "EditResult", "RejectedEdit"]
