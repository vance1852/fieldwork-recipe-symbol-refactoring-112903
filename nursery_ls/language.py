"""按位置查询定义、引用与导出信息。"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Dict, List, Optional, Tuple

from .analysis import ExportInfo, ModuleAnalysis, Occurrence, Symbol
from .diagnostics import LanguageServiceError
from .workspace import Project


@dataclass
class Hover:
    kind: str
    symbol: Optional[Symbol]
    spelling: str
    module: str
    span: dict
    signature: Optional[str] = None
    value: Optional[str] = None
    value_error: Optional[Dict[str, str]] = None
    exported_as: Optional[List[Dict[str, str]]] = None
    conditions: Tuple[str, ...] = ()
    definition: Optional[Symbol] = None

    def to_dict(self) -> Dict[str, object]:
        value: Dict[str, object] = {
            "kind": self.kind,
            "module": self.module,
            "span": self.span,
            "spelling": self.spelling,
            "conditions": list(self.conditions),
            "symbol": self.symbol.to_dict() if self.symbol else None,
            "definition": self.definition.to_dict() if self.definition else None,
        }
        if self.signature is not None:
            value["signature"] = self.signature
        if self.value is not None:
            value["value"] = self.value
        if self.value_error is not None:
            value["valueError"] = self.value_error
        if self.exported_as is not None:
            value["exportedAs"] = self.exported_as
        return value


def _check_offset(analysis: ModuleAnalysis, offset: int) -> None:
    if offset < 0 or offset > len(analysis.text):
        raise LanguageServiceError("bad-offset", f"偏移 {offset} 超出模块 {analysis.module} 的范围")


def find_symbol(project: Project, module: str, offset: int) -> Tuple[ModuleAnalysis, Occurrence]:
    analysis = project.analysis(module)
    _check_offset(analysis, offset)
    for occurrence in analysis.occurrences:
        if occurrence.span.start <= offset < occurrence.span.end:
            return analysis, occurrence
    raise LanguageServiceError(
        "no-symbol", f"{module} 的偏移 {offset} 处没有名称")


def symbol_at(project: Project, module: str, offset: int) -> Tuple[Symbol, ModuleAnalysis]:
    """选中位置对应的定义。

    * 公开导出名处 → 该公开导出（公开拼写）；
    * 其它定义处（本地绑定、参数）→ 该本地定义；
    * 引用处 → 它绑定到的定义（导入解引用到最终值的定义）；
    * 导入路径 ``模块.导出`` 的末段 → 该公开定义。

    注意：本地定义与它对外导出的公开名是不同身份；选中本地拼写时返回本地定义，
    这样改名不会擅自改动公开拼写。
    """
    analysis, occurrence = find_symbol(project, module, offset)
    export = analysis.export_at(offset)
    if export is not None:
        return export.public, analysis
    if occurrence.defines_local is not None:
        return occurrence.defines_local, analysis
    if occurrence.uses_local is not None:
        if occurrence.via_import is not None and analysis.binding_for_span(
                occurrence.span.start) is not None \
                and analysis.binding_for_span(occurrence.span.start).kind == "import" \
                and not analysis.binding_for_span(occurrence.span.start).is_alias:
            target, code = project.program().resolve_export(occurrence.via_import.module,
                                                            occurrence.via_import.name)
            if target is None:
                raise LanguageServiceError(code, f"无法解析导入 {occurrence.spelling!r}")
            return target, analysis
        return occurrence.uses_local, analysis
    if occurrence.uses_export is not None:
        target, code = project.program().resolve_export(occurrence.uses_export.module,
                                                        occurrence.uses_export.name)
        if target is None:
            raise LanguageServiceError(code, f"无法解析导出 {occurrence.spelling!r}")
        return target, analysis
    raise LanguageServiceError("no-symbol", "该位置没有可解析的定义")


def exports_named(project: Project, native: Symbol) -> List[Dict[str, object]]:
    """所有公开入口中最终指向 ``native`` 定义的条目（含重复/变体）。"""
    result: List[Dict[str, object]] = []
    for module, analysis in sorted(project.analyses().items()):
        for name in sorted(analysis.exports):
            if name.startswith("\0"):
                continue
            for variant in analysis.export_variants(name):
                switch = variant.conditions[0] if variant.conditions else None
                definition, code = project.program().resolve_export(module, name,
                                                                    switch=switch)
                if definition is None:
                    continue
                if _same_definition(definition, native) or definition.key == native.key:
                    result.append({"module": module, "name": name, "kind": variant.kind,
                                   "conditions": list(variant.conditions)})
    return result


def _same_definition(left: Symbol, right: Symbol) -> bool:
    return left.module == right.module and left.anchor == right.anchor


def hover(project: Project, module: str, offset: int) -> Hover:
    analysis, occurrence = find_symbol(project, module, offset)
    try:
        symbol, _ = symbol_at(project, module, offset)
    except LanguageServiceError:
        symbol = None
    value = None
    value_error = None
    if symbol is not None and symbol.kind == "export":
        try:
            value = project.program().evaluate(symbol).literal
        except Exception as error:  # noqa: BLE001 - 悬停要报告原因
            value_error = {"code": getattr(error, "code", "error"), "message": str(error)}
    export_here = analysis.export_at(offset)
    return Hover(
        kind="definition" if (occurrence.defines_local or occurrence.defines_export
                              or export_here is not None) else "reference",
        symbol=symbol,
        spelling=occurrence.spelling,
        module=module,
        span={"start": occurrence.span.start, "end": occurrence.span.end},
        value=value,
        value_error=value_error,
        exported_as=(exports_named(project, symbol) if symbol and symbol.kind == "export"
                     and export_here is not None else None),
        conditions=occurrence.conditions,
        definition=symbol,
        signature=signature(project, module, offset),
    )


def signature(project: Project, module: str, offset: int) -> Optional[str]:
    analysis, occurrence = find_symbol(project, module, offset)
    symbol = symbol_at(project, module, offset)[0]
    if symbol.kind == "export":
        export = analysis.exports.get(symbol.name)
        if export is not None:
            return _export_signature(project, module, export)
    binding = analysis.binding_for_span(occurrence.span.start)
    if binding is not None and binding.kind == "fn":
        return f"fn {binding.name}(...) = …"
    return None


def _export_signature(project: Project, module: str, export: ExportInfo) -> str:
    if export.kind == "reexport" and export.source_ref is not None:
        return f"{export.name} ⇢ {export.source_ref.module}.{export.source_ref.name}"
    if export.kind == "binding" and export.source_symbol is not None:
        return f"{export.name} ⇢ {export.source_symbol.module}.{export.source_symbol.name}"
    return f"export {export.name}"
