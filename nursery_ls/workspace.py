"""工作区：文档版本、未保存缓冲区与规程束。

编辑器的文档状态不一定与磁盘或已部署版本相同：
* ``revision`` 是已落盘（或至少已由编辑器确认）的文档版本；
* ``buffers[模块]`` 是当前正在编辑、尚未保存的文本，带自己的 ``revision``；
* ``baseRev`` 是一次编辑计划所依据的版本。

分析始终用“这份确切文本”构造偏移，绝不把旧版本的位置套到新缓冲区上。
"""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Dict, List, Optional

from .analysis import ModuleAnalysis, analyze_module
from .diagnostics import LanguageServiceError, Span
from .values import EvaluationError, Program


@dataclass
class Document:
    """一份模块文档。分析偏移都相对于这份文档自己的 text。"""
    module: str
    text: str
    revision: int = 0
    path: Optional[str] = None
    saved_text: Optional[str] = None
    origin: int = 0  # 若从合并源码中拆出，该模块首字符在原文件中的偏移
    origin_end: int = 0  # 原文件中的结束偏移
    file: Optional[str] = None  # 所属原文件名（装载自目录时）
    file_text: Optional[str] = None  # 拆出该模块时的整份原文件文本

    @property
    def exact(self) -> str:
        return self.text

    def to_dict(self) -> Dict[str, object]:
        return {"module": self.module, "revision": self.revision, "path": self.path,
                "origin": self.origin, "saved": self.saved_text == self.text}


@dataclass
class Buffer:
    text: str
    revision: int
    saved: bool = False


@dataclass
class Project:
    """一组模块文档；每次分析都基于当前缓冲区重新建立索引。"""

    documents: Dict[str, Document] = field(default_factory=dict)
    buffers: Dict[str, Buffer] = field(default_factory=dict)
    configuration_records: List[Dict[str, object]] = field(default_factory=list)
    _analyses: Dict[str, ModuleAnalysis] = field(default_factory=dict, repr=False)
    _program: Optional[Program] = field(default=None, repr=False)

    # 文档管理 -----------------------------------------------------
    def open(self, module: str, text: str, revision: int = 1,
             path: Optional[str] = None) -> Document:
        document = Document(module, text, revision, path, text if path is not None else None)
        self.documents[module] = document
        self.buffers.pop(module, None)
        self._invalidate()
        return document

    def load_bundle(self, text: str, revision: int = 1) -> None:
        """把含多个 module 的一份源码拆成按模块索引的文档。

        每个模块文档的偏移相对于它自己的文本；``origin`` 记录它在原文件中的
        起始偏移，方便把编辑映射回原文件。
        """
        from . import syntax
        chunks = syntax.parse_bundle(text)
        for index, chunk in enumerate(chunks):
            name = chunk.name or f"chunk{index}"
            module_text = text[chunk.start:chunk.end]
            self.documents[name] = Document(name, module_text, revision, None, module_text,
                                            chunk.start, chunk.start + len(module_text),
                                            file_text=text)
            self.buffers.pop(name, None)
        self._invalidate()

    # 版本与缓冲区 -------------------------------------------------
    def set_buffer(self, module: str, text: str, revision: Optional[int] = None,
                   saved: bool = False) -> Buffer:
        """设置未保存缓冲区。

        新模块（尚未打开过文档）也会被登记：编辑器可以打开一个仅存在于
        缓冲区中的文件，引用它的其他模块应当能解析到。
        """
        if module in self.documents:
            current = self.document_revision(module)
        else:
            current = 0
            self.documents[module] = Document(module, "", 0, None, "")
        buffer = Buffer(text, current + 1 if revision is None else revision, saved)
        self.buffers[module] = buffer
        self._invalidate()
        return buffer

    def save_buffer(self, module: str) -> Document:
        buffer = self.buffers.get(module)
        if buffer is None:
            raise LanguageServiceError("no-buffer", f"模块 {module} 没有未保存缓冲区")
        document = self.documents.get(module)
        if document is None:
            document = Document(module, buffer.text, buffer.revision)
            self.documents[module] = document
        document.text = buffer.text
        document.saved_text = buffer.text
        document.revision = buffer.revision
        self.buffers.pop(module, None)
        self._invalidate()
        return document

    def current_text(self, module: str) -> str:
        buffer = self.buffers.get(module)
        if buffer is not None:
            return buffer.text
        document = self.documents.get(module)
        if document is None:
            raise LanguageServiceError("unknown-module", f"找不到文档 {module!r}")
        return document.text

    def file_offset(self, module: str, offset: int) -> Optional[int]:
        """模块内偏移 → 所属原文件偏移（若该模块是从合并文件拆出的）。"""
        document = self.documents.get(module)
        if document is None:
            return None
        return document.origin + offset

    def module_at_file_offset(self, file_offset: int) -> Optional[Tuple[str, int]]:
        """原文件偏移 → (模块, 模块内偏移)。"""
        best: Optional[Tuple[str, int]] = None
        for name, document in self.documents.items():
            if document.origin <= file_offset <= document.origin_end:
                if best is None or document.origin > self.documents[best[0]].origin:
                    best = (name, file_offset - document.origin)
        return best

    def file_span(self, module: str, span: Span) -> Optional[Span]:
        document = self.documents.get(module)
        if document is None:
            return None
        return Span(document.origin + span.start, document.origin + span.end)

    def reconstruct_files(self) -> Dict[str, str]:
        """把模块文档合并回原文件文本（仅限从同一文件拆出的文档）。"""
        by_file: Dict[str, List[Document]] = {}
        for name in self.documents:
            document = self.documents[name]
            key = document.file or "__bundle__"
            by_file.setdefault(key, []).append(document)
        result: Dict[str, str] = {}
        for key, documents in by_file.items():
            ordered = sorted(documents, key=lambda item: item.origin)
            parts: List[str] = []
            cursor = 0
            original = ordered[0].file_text if ordered else ""
            for document in ordered:
                if original and document.origin > cursor:
                    parts.append(original[cursor:document.origin])
                parts.append(self.current_text(document.module))
                cursor = document.origin_end
            if original and cursor < len(original):
                parts.append(original[cursor:])
            result[key] = "".join(parts)
        return result

    def document_revision(self, module: str) -> int:
        buffer = self.buffers.get(module)
        if buffer is not None:
            return buffer.revision
        document = self.documents.get(module)
        if document is None:
            raise LanguageServiceError("unknown-module", f"找不到文档 {module!r}")
        return document.revision

    def is_saved(self, module: str) -> bool:
        buffer = self.buffers.get(module)
        if buffer is not None:
            return buffer.saved
        return True

    # 分析 ---------------------------------------------------------
    def _invalidate(self) -> None:
        self._analyses.clear()
        self._program = None

    def analyses(self) -> Dict[str, ModuleAnalysis]:
        if not self._analyses:
            for name, document in self.documents.items():
                buffer = self.buffers.get(name)
                text = buffer.text if buffer is not None else document.text
                revision = buffer.revision if buffer is not None else document.revision
                saved = buffer.saved if buffer is not None else True
                self._analyses[name] = analyze_module(
                    name, text, revision, saved=saved, path=document.path)
        return self._analyses

    def analysis(self, module: str) -> ModuleAnalysis:
        analyses = self.analyses()
        if module not in analyses:
            raise LanguageServiceError("unknown-module", f"找不到文档 {module!r}")
        return analyses[module]

    def program(self) -> Program:
        if self._program is None:
            self._program = Program(self.analyses())
        return self._program

    def _switches(self) -> List[Optional[str]]:
        configured = sorted({item.get("switch")
                             for item in getattr(self, "configuration_records", [])})
        return configured or [None]

    # 查询 ---------------------------------------------------------
    def public_exports(self) -> Dict[str, Dict[str, object]]:
        program = self.program()
        result: Dict[str, Dict[str, object]] = {}
        for module, analysis in self.analyses().items():
            exports: Dict[str, object] = {}
            for name in analysis.exports:
                if name.startswith("\0"):
                    continue
                all_variants = analysis.export_variants(name)
                entry: Dict[str, object] = {}
                variants = [variant.to_dict() for variant in all_variants]
                entry["variants"] = variants
                entry["duplicate"] = any(variant.duplicate for variant in all_variants)
                entry["kind"] = variants[0]["kind"] if len(variants) == 1 else "variant"
                entry["value"] = None
                errors = []
                for switch in self._switches():
                    try:
                        export, code = program.find_export(module, name, switch)
                        if export is None:
                            raise EvaluationError(code, code)
                        value = program.evaluate(export.public, switch)
                    except Exception as error:  # noqa: BLE001 - 查询接口报告原因
                        errors.append({"switch": switch,
                                       "code": getattr(error, "code", "error"),
                                       "message": str(error)})
                        continue
                    entry["value"] = value.literal
                    entry["valueChain"] = [f"{m}.{n}" for m, n in value.chain]
                    entry["valueSwitch"] = switch
                    break
                if entry["value"] is None and errors:
                    entry["valueError"] = errors[0]
                    entry["valueErrors"] = errors
                definition, code = program.resolve_export(module, name,
                                                          getattr(self, "evaluation_switch", None))
                entry["definition"] = definition.to_dict() if definition else None
                if definition is None:
                    entry["definitionError"] = code
                exports[name] = entry
            result[module] = exports
        return result
