"""位置、诊断与编辑计划使用的共享数据结构。"""
from __future__ import annotations

from bisect import bisect_left
from dataclasses import dataclass, field
from typing import Any, Dict, Optional


@dataclass(frozen=True, order=True)
class Position:
    line: int  # 0 起
    column: int  # 0 起，按 Unicode 字符计

    def to_dict(self) -> Dict[str, int]:
        return {"line": self.line, "column": self.column}


@dataclass(frozen=True)
class Span:
    """文档内的半开区间，偏移以 Unicode 字符计。"""
    start: int
    end: int

    def __post_init__(self) -> None:
        if self.start < 0 or self.end < self.start:
            raise ValueError("无效区间")

    def to_dict(self) -> Dict[str, int]:
        return {"start": self.start, "end": self.end}


class SourceText:
    """字符偏移与行列位置之间的换算，并记录换行符的原始写法。"""

    def __init__(self, text: str) -> None:
        self.text = text
        self._line_starts = [0]
        for index, character in enumerate(text):
            if character == "\n":
                self._line_starts.append(index + 1)

    def __len__(self) -> int:
        return len(self.text)

    def position(self, offset: int) -> Position:
        offset = max(0, min(offset, len(self.text)))
        line = bisect_left(self._line_starts, offset + 1) - 1
        return Position(line, offset - self._line_starts[line])

    def offset(self, line: int, column: int) -> int:
        if line < 0 or line >= len(self._line_starts):
            raise ValueError("行号超出范围")
        return self._line_starts[line] + column

    def line_text(self, line: int) -> str:
        start = self._line_starts[line]
        end = self._line_starts[line + 1] if line + 1 < len(self._line_starts) else len(self.text)
        return self.text[start:end].rstrip("\r\n")

    def line_blocks(self) -> list:
        blocks = []
        for index, start in enumerate(self._line_starts):
            if index + 1 < len(self._line_starts):
                end = self._line_starts[index + 1]
            else:
                end = len(self.text)
            content = self.text[start:end]
            newline = ""
            body = content
            if body.endswith("\r\n"):
                body, newline = body[:-2], "\r\n"
            elif body.endswith("\n"):
                body, newline = body[:-1], "\n"
            blocks.append((body, newline))
        return blocks


@dataclass(frozen=True)
class Diagnostic:
    code: str
    message: str
    span: Span
    severity: str = "error"

    def with_module(self, module: str) -> Dict[str, Any]:
        return {
            "code": self.code,
            "message": self.message,
            "module": module,
            "severity": self.severity,
            "span": self.span.to_dict(),
        }


def make_diagnostic(code: str, message: str, start: int, end: Optional[int] = None) -> Diagnostic:
    return Diagnostic(code, message, Span(start, start if end is None else end))


@dataclass(frozen=True)
class Edit:
    """基于某文档版本的一次区间替换。"""
    module: str
    baseRev: int
    span: Span
    old_text: str
    new_text: str
    reason: str = ""

    def to_dict(self) -> Dict[str, Any]:
        return {
            "module": self.module,
            "baseRev": self.baseRev,
            "span": self.span.to_dict(),
            "oldText": self.old_text,
            "newText": self.new_text,
            "reason": self.reason,
        }


@dataclass
class PlanProblem:
    """阻止计划安全应用的原因。position 在无法定位时可省略。"""
    code: str
    message: str
    module: Optional[str] = None
    position: Optional[Position] = None
    configuration: Optional[str] = None
    details: Dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> Dict[str, Any]:
        value: Dict[str, Any] = {"code": self.code, "message": self.message}
        if self.module is not None:
            value["module"] = self.module
        if self.position is not None:
            value["position"] = self.position.to_dict()
        if self.configuration is not None:
            value["configuration"] = self.configuration
        value.update(self.details)
        return value


class LanguageServiceError(Exception):
    """对外接口的参数或状态错误；携带机器可读的代码。"""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(f"{code}: {message}")
        self.code = code
        self.message = message
