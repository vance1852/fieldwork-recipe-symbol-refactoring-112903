"""对外语言服务：把工作区、改名、兼容交接串成稳定的 Python API。

任何方法都不修改已保存的文档（除非显式调用 ``apply(..., save=True)``），
也绝不在位置对不上时“按旧偏移”继续写。
"""
from __future__ import annotations

import json
from pathlib import Path
from typing import Dict, List, Optional, Sequence, Tuple

from .compat import Compatibility
from .diagnostics import LanguageServiceError, Span
from .edits import EditResult, apply_edits, plan_edits
from .handoff import Handoff
from .language import hover, symbol_at
from .rename import Rename, RenamePreview
from .workspace import Project


class LanguageService:
    def __init__(self, folder: str | Path | None = None) -> None:
        self.project = Project()
        self.records: Dict[str, object] = {}
        if folder is not None:
            self.load(folder)

    # -------------------------------------------------- 资料装载
    def load(self, folder: str | Path) -> None:
        """装载一个同结构资料目录（program.txt + records.json）。

        ``records.documents`` 里的 revision / unsaved 会一并装入：编辑器里的
        未保存缓冲区可能与磁盘版本不同，查询与改名都应针对该缓冲区。
        """
        root = Path(folder)
        program_file = root / "program.txt"
        records_file = root / "records.json"
        if program_file.is_file():
            self.project.load_bundle(program_file.read_text(encoding="utf-8"))
        if records_file.is_file():
            self.records = json.loads(records_file.read_text(encoding="utf-8"))
        self._apply_record_documents()
        self._refresh()

    def _apply_record_documents(self) -> None:
        self._adopt_documents = True
        self._adopted_buffers(force=True)

    def _adopted_buffers(self, force: bool = False) -> None:
        if not getattr(self, "_adopt_documents", False):
            return
        for module, info in (self.records.get("documents") or {}).items():
            if module not in self.project.documents:
                continue
            document = self.project.documents[module]
            record_revision = info.get("revision", document.revision)
            if info.get("revision") is not None:
                document.revision = info["revision"]
            unsaved = info.get("unsaved")
            if unsaved is None:
                continue
            buffer = self.project.buffers.get(module)
            if buffer is not None and not force and buffer.text == unsaved:
                continue
            self.project.set_buffer(module, unsaved,
                                    revision=record_revision, saved=False)

    def load_bundle(self, text: str, records: Optional[Dict[str, object]] = None,
                    adopt_records: bool = False) -> None:
        """装载一份含多个 module 的源码。

        ``adopt_records=True`` 时同时采用 ``records.documents`` 的版本与未保存
        缓冲区；否则源码按原样分析（版本从 1 起）。
        """
        self.project.load_bundle(text)
        if records is not None:
            self.records = records
        self._adopt_documents = adopt_records
        if adopt_records:
            self._apply_record_documents()
        else:
            self._refresh()

    def load_modules(self, modules: Dict[str, str],
                     records: Optional[Dict[str, object]] = None) -> None:
        for name, text in modules.items():
            self.project.open(name, text)
        if records is not None:
            self.records = records
        self._refresh()

    def _refresh(self) -> None:
        # 记录里的 documents 是“编辑器状态”的一部分；未保存缓冲区在每次刷新后
        # 都要重新应用，否则改名/交接会悄悄退回磁盘版本。
        self.project.configuration_records = list(self.records.get("configurations", []))
        self.project._invalidate()
        self._adopted_buffers()
        self._rename = Rename(self.project, self._station_switches())
        self._handoff = Handoff(self.project, self.records) if self.records else None
        self._compat = Compatibility(self.project, self.records) if self.records else None

    def _station_switches(self) -> Dict[str, List[str]]:
        mapping: Dict[str, List[str]] = {}
        for item in self.records.get("configurations", []):
            mapping.setdefault(item.get("switch"), []).append(item.get("station"))
        return mapping

    @property
    def rename_engine(self) -> Rename:
        return self._rename

    @property
    def handoff_engine(self) -> Handoff:
        # 没有 records 时也允许“提供兼容入口”这类纯源码操作；
        # 需要站点凭据的撤下/审计会因 installed 为空而报 no-receipts。
        if self._handoff is None:
            self.records = self.records or {}
            self._handoff = Handoff(self.project, self.records)
        return self._handoff

    @property
    def compat_engine(self) -> Compatibility:
        if self._compat is None:
            self.records = self.records or {}
            self._compat = Compatibility(self.project, self.records)
        return self._compat

    # -------------------------------------------------- 缓冲与版本
    def set_buffer(self, module: str, text: str,
                   revision: Optional[int] = None) -> Dict[str, object]:
        buffer = self.project.set_buffer(module, text, revision)
        self.project._invalidate()
        return {"module": module, "revision": buffer.revision, "saved": buffer.saved}

    def save(self, module: str) -> Dict[str, object]:
        document = self.project.save_buffer(module)
        return {"module": module, "revision": document.revision, "saved": True}

    def document(self, module: str) -> Dict[str, object]:
        info = self.project.documents[module].to_dict()
        info["saved"] = self.project.is_saved(module)
        return info

    def recorded_rename(self) -> Dict[str, object]:
        """按 records.json 的 rename 记录预览改名。

        ``rename.baseRev`` 是**预览所依据的源文档版本**；它不必等于符号所在
        模块的版本（例如另一个模块有更新的未保存缓冲区）。因此这里只要求
        符号所在文档的版本不小于它，且编辑逐条核对原文后才允许提交。
        """
        record = self.records.get("rename") or {}
        module, _, name = str(record.get("symbol", "")).partition(".")
        if not module or not name:
            raise LanguageServiceError("no-recorded-rename", "记录里没有可执行的改名")
        analysis = self.project.analysis(module)
        variants = analysis.export_variants(name)
        if not variants:
            raise LanguageServiceError("unknown-export", f"{module}.{name} 不存在")
        offset = variants[0].name_span.start
        base_rev = record.get("baseRev")
        if base_rev is not None and self.project.document_revision(module) < int(base_rev):
            return {
                "ok": False,
                "symbol": None,
                "newName": record.get("to"),
                "edits": [],
                "problems": [{
                    "code": "stale-base",
                    "message": f"{module} 当前版本 {self.project.document_revision(module)} "
                               f"早于预览依据的版本 {base_rev}",
                    "module": module,
                }],
            }
        return self.preview_rename(module, offset, record.get("to", ""))

    def batch_renames(self, requests: Sequence[Dict[str, object]],
                      apply: bool = False, save: bool = False) -> List[Dict[str, object]]:
        """对另一批规程启动查询 / 预览 / 提交改名。

        每条请求：``{"module": ..., "symbol": "模块.导出名" 或 "offset": N,
        "to": 新名, "baseRev": 可选}``。逐条执行，互不影响；失败会给出确切原因。
        """
        results: List[Dict[str, object]] = []
        for request in requests:
            module = str(request.get("module", ""))
            new_name = str(request.get("to", ""))
            base_rev = request.get("baseRev")
            try:
                offset = request.get("offset")
                if offset is None:
                    symbol = str(request.get("symbol", ""))
                    owner, _, name = symbol.partition(".")
                    variants = self.project.analysis(owner).export_variants(name)
                    if not variants:
                        raise LanguageServiceError("unknown-export",
                                                   f"{owner}.{name} 不存在")
                    module = owner
                    offset = variants[0].name_span.start
                if apply:
                    results.append({"request": request,
                                    "result": self.apply_rename(module, int(offset),
                                                                new_name, base_rev,
                                                                save=save)})
                else:
                    results.append({"request": request,
                                    "result": self.preview_rename(module, int(offset),
                                                                  new_name, base_rev)})
            except LanguageServiceError as error:
                results.append({"request": request,
                                "result": {"ok": False, "error": {
                                    "code": error.code, "message": error.message}}})
        return results

    def revision(self, module: str) -> int:
        return self.project.document_revision(module)

    def diagnostics(self, module: str) -> List[Dict[str, object]]:
        analysis = self.project.analysis(module)
        result = []
        for diagnostic in analysis.diagnostics:
            position = _line_column(analysis.text, diagnostic.span.start)
            result.append({"code": diagnostic.code, "message": diagnostic.message,
                           "severity": diagnostic.severity,
                           "span": diagnostic.span.to_dict(), "position": position})
        return result

    def files(self) -> Dict[str, str]:
        return self.project.reconstruct_files()

    def file_offset(self, module: str, offset: int) -> Dict[str, object]:
        """模块内偏移与所属原文件偏移的换算。"""
        value = self.project.file_offset(module, offset)
        return {"module": module, "offset": offset, "fileOffset": value}

    def module_at_file_offset(self, file_offset: int) -> Dict[str, object]:
        found = self.project.module_at_file_offset(file_offset)
        if found is None:
            raise LanguageServiceError("bad-offset", f"文件偏移 {file_offset} 不在任何模块内")
        return {"module": found[0], "offset": found[1], "fileOffset": file_offset}

    # -------------------------------------------------- 查询
    def exports(self) -> Dict[str, Dict[str, object]]:
        return self.project.public_exports()

    def hover(self, module: str, offset: int) -> Dict[str, object]:
        return hover(self.project, module, offset).to_dict()

    def signature(self, module: str, offset: int) -> Dict[str, object]:
        from .language import signature as compute
        return {"module": module, "offset": offset,
                "signature": compute(self.project, module, offset)}

    def definition(self, module: str, offset: int) -> Dict[str, object]:
        symbol, analysis = symbol_at(self.project, module, offset)
        if symbol.kind == "local":
            return {"module": symbol.module, "name": symbol.name, "kind": "local",
                    "span": {"start": symbol.anchor, "end": symbol.anchor + len(symbol.name)}}
        export = self.project.analysis(symbol.module).exports.get(symbol.name)
        span = export.name_span if export else None
        return {"module": symbol.module, "name": symbol.name, "kind": "export",
                "span": span.to_dict() if span else None}

    # -------------------------------------------------- 改名预览
    def preview_rename(self, module: str, offset: int, new_name: str,
                       base_rev: Optional[int] = None) -> Dict[str, object]:
        preview = self._rename.preview(module, offset, new_name, base_rev=base_rev)
        value = preview.to_dict()
        for edit in value["edits"]:
            span = self.project.file_span(edit["module"],
                                          Span(edit["span"]["start"], edit["span"]["end"]))
            if span is not None:
                edit["fileSpan"] = span.to_dict()
        return value

    def preview_rename_confirm(self, module: str, offset: int, new_name: str,
                               base_rev: Optional[int] = None) -> RenamePreview:
        return self._rename.preview(module, offset, new_name, base_rev=base_rev)

    def apply_rename(self, module: str, offset: int, new_name: str,
                     base_rev: Optional[int] = None, save: bool = False) -> Dict[str, object]:
        preview = self._rename.preview(module, offset, new_name, base_rev=base_rev)
        if not preview.ok:
            return {"ok": False, "preview": preview.to_dict(),
                    "applied": [], "rejected": []}
        result = apply_edits(self.project, preview.edits, save=save)
        if not result.ok:
            return {"ok": False, "preview": preview.to_dict(),
                    "applied": [], "rejected": [item.to_dict() for item in result.rejected],
                    "problems": result.problems,
                    "files": self.files()}
        self.project._invalidate()
        if result.applied:
            self._refresh()
        return {"ok": result.ok, "preview": preview.to_dict(),
                "applied": [item.to_dict() for item in result.applied],
                "rejected": [item.to_dict() for item in result.rejected],
                "problems": result.problems,
                "files": self.files()}

    def plan_rename_result(self, module: str, offset: int, new_name: str,
                           base_rev: Optional[int] = None) -> Tuple[RenamePreview, EditResult]:
        preview = self._rename.preview(module, offset, new_name, base_rev=base_rev)
        return preview, plan_edits(self.project, preview.edits)

    # -------------------------------------------------- 兼容交接
    def provide_alias(self, module: str, old_name: str, new_name: str,
                      baseline_value: Optional[str] = None) -> Dict[str, object]:
        plan = self.handoff_engine.provide_alias(module, old_name, new_name,
                                                 baseline_value=baseline_value)
        return plan.to_dict()

    def apply_alias(self, module: str, old_name: str, new_name: str,
                    save: bool = False) -> Dict[str, object]:
        plan = self.handoff_engine.provide_alias(module, old_name, new_name)
        if not plan.ok:
            return {"ok": False, "plan": plan.to_dict(), "applied": []}
        result = apply_edits(self.project, plan.edits, save=save)
        self.project._invalidate()
        if result.applied:
            self._refresh()  # 导出表变化后，交接引擎需要重新建立索引
        return {"ok": result.ok, "plan": plan.to_dict(),
                "applied": [item.to_dict() for item in result.applied],
                "files": self.files()}

    def compat_report(self, module: str, old_name: str,
                      new_name: str) -> Dict[str, object]:
        report = self.compat_engine.report(module, old_name, new_name)
        report.entry = self.compat_engine.entry_check(module, old_name, new_name)
        report.entry_exists = bool(report.entry.get("newEntry")) or (
            report.entry.get("existingEntry") is not None
            and report.entry["existingEntry"].get("public", {}).get("name") == new_name)
        return report.to_dict()

    def retire(self, module: str, old_name: str, new_name: str,
               receipts: Optional[Sequence[Dict[str, object]]] = None) -> Dict[str, object]:
        return self.handoff_engine.retire(module, old_name, new_name, receipts).to_dict()

    def apply_retirement(self, module: str, old_name: str, new_name: str,
                         receipts: Optional[Sequence[Dict[str, object]]] = None,
                         save: bool = False) -> Dict[str, object]:
        decision = self.handoff_engine.retire(module, old_name, new_name, receipts)
        if not decision.ok:
            return {"ok": False, "decision": decision.to_dict(), "applied": []}
        result = apply_edits(self.project, decision.edits, save=save)
        self.project._invalidate()
        if result.applied:
            self._refresh()
        return {"ok": result.ok, "decision": decision.to_dict(),
                "applied": [item.to_dict() for item in result.applied],
                "files": self.files()}

    def audit(self, baseline: Optional[Dict[str, str]] = None,
              receipts: Optional[Sequence[Dict[str, object]]] = None) -> List[Dict[str, object]]:
        return [item.to_dict() for item in self.handoff_engine.audit(baseline, receipts)]

    def unrenamable_reasons(self, module: str, offset: int,
                            new_name: str) -> Dict[str, object]:
        return self.handoff_engine.retire_unrenamable_reasons(module, offset, new_name)


def _line_column(text: str, offset: int) -> Dict[str, int]:
    from .diagnostics import SourceText
    return SourceText(text).position(offset).to_dict()
