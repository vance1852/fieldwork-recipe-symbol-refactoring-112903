"""作用域绑定与导出解析。

分析只针对一份确切的源码（某个文档的某个版本）进行，任何偏移都属于那份源码。
未保存的缓冲区也按当前文本分析，因此编辑器在表达式写到一半时仍能得到
与当前缓冲区一致的位置，而不是沿用旧版本的位置。

语言模型要点
------------
* 每个 ``module`` 是一份独立文档；``模块.导出名`` 指向公开定义。
* ``import 模块.导出`` 在本地绑定最后一段名字；``as`` 可另起本地名。
* ``export 名称`` / ``export 名称 as 公开名`` 只改变对外拼写；值的实际定义
  仍可能是另一个模块里的定义，二者在 :class:`ExportInfo` 中分开记录。
* ``when 开关`` 内的绑定只在对应站点配置下生效。
"""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Dict, Iterable, List, Optional, Sequence, Tuple

from . import syntax
from .diagnostics import Diagnostic, Span, make_diagnostic


@dataclass(frozen=True)
class Symbol:
    """可被改名选中的定义。

    kind == "export" 时以 (module, name) 为身份；kind == "local" 时以
    (module, anchor) 为身份。anchor 是该绑定名在当次源码中的起始偏移。
    """
    module: str
    name: str
    kind: str  # export / local
    anchor: int = 0
    native_anchor: Optional[int] = None  # export let：与同名本地绑定同一声明

    @property
    def key(self) -> Tuple[str, str, object]:
        if self.kind == "export":
            return ("export", self.module, self.name)
        return ("local", self.module, self.anchor)

    @property
    def display(self) -> str:
        return f"{self.module}.{self.name}" if self.kind == "export" else self.name

    def with_name(self, name: str) -> "Symbol":
        return Symbol(self.module, name, self.kind, self.anchor, self.native_anchor)

    def to_dict(self) -> Dict[str, object]:
        value = {"module": self.module, "name": self.name, "kind": self.kind}
        if self.kind == "local":
            value["anchor"] = self.anchor
        if self.native_anchor is not None:
            value["nativeAnchor"] = self.native_anchor
        return value


@dataclass
class Binding:
    name: str
    module: str
    span: Span
    kind: str  # let / fn / param / import
    symbol: Symbol
    import_target: Optional[Symbol] = None  # 仅 import 绑定：所导入的公开定义
    exported: bool = False
    declared_in: str = "module"  # module / when / fn
    is_alias: bool = False  # import ... as 别名（与路径末段是不同 token）
    scope_size: Optional[int] = None  # 声明作用域的大小，用于判断是否内层
    conditions: Tuple[str, ...] = ()  # 声明所在的 when 条件链

    def to_dict(self) -> Dict[str, object]:
        return {"name": self.name, "module": self.module, "kind": self.kind,
                "span": self.span.to_dict(), "symbol": self.symbol.to_dict(),
                "importTarget": self.import_target.to_dict() if self.import_target else None}


@dataclass(frozen=True)
class PublicRef:
    """尚未经项目解析的公开引用：模块 + 导出名。"""
    module: str
    name: str

    def to_dict(self) -> Dict[str, str]:
        return {"module": self.module, "name": self.name}


@dataclass
class ExportInfo:
    module: str
    name: str
    public: Symbol
    kind: str  # native / binding / reexport
    name_span: Span
    source_symbol: Optional[Symbol] = None  # binding：本地来源；reexport：无
    source_ref: Optional[PublicRef] = None  # reexport 的路径目标
    native: bool = False
    duplicate: bool = False
    statement_span: Optional[Span] = None
    conditions: Tuple[str, ...] = ()

    def to_dict(self) -> Dict[str, object]:
        value = {
            "public": self.public.to_dict(),
            "kind": self.kind,
            "nameSpan": self.name_span.to_dict(),
            "duplicate": self.duplicate,
        }
        if self.source_symbol is not None:
            value["sourceSymbol"] = self.source_symbol.to_dict()
        if self.source_ref is not None:
            value["sourceRef"] = self.source_ref.to_dict()
        return value


@dataclass
class Occurrence:
    """一次名称出现及其在该份源码中的绑定。"""
    module: str
    span: Span
    role: str  # definition / reference / import-path / reexport-path / export-name / config-name
    spelling: str
    conditions: Tuple[str, ...] = ()
    defines_local: Optional[Symbol] = None
    defines_export: Optional[Symbol] = None
    uses_local: Optional[Symbol] = None
    uses_export: Optional[PublicRef] = None
    via_import: Optional[PublicRef] = None
    value_local_anchor: Optional[int] = None  # 该引用最终值的本地定义锚点（若有）
    incomplete: bool = False

    def to_dict(self) -> Dict[str, object]:
        value = {
            "module": self.module,
            "span": self.span.to_dict(),
            "role": self.role,
            "spelling": self.spelling,
            "conditions": list(self.conditions),
        }
        for key, item in (("definesLocal", self.defines_local),
                          ("definesExport", self.defines_export),
                          ("usesLocal", self.uses_local)):
            if item is not None:
                value[key] = item.to_dict()
        if self.uses_export is not None:
            value["usesExport"] = self.uses_export.to_dict()
        if self.via_import is not None:
            value["viaImport"] = self.via_import.to_dict()
        if self.incomplete:
            value["incomplete"] = True
        return value


@dataclass
class Scope:
    start: int
    end: int
    depth: int
    bindings: Dict[str, Binding] = field(default_factory=dict)
    conditions: Tuple[str, ...] = ()  # 所在 when 条件链（模块作用域为空）

    def to_dict(self) -> Dict[str, object]:
        return {"span": {"start": self.start, "end": self.end},
                "depth": self.depth,
                "bindings": {name: binding.to_dict() for name, binding in self.bindings.items()}}


@dataclass
class ModuleAnalysis:
    module: str
    text: str
    revision: int
    chunk: syntax.ModuleChunk
    occurrences: List[Occurrence]
    diagnostics: List[Diagnostic]
    scopes: List[Scope]
    bindings: List[Binding]
    exports: Dict[str, ExportInfo]
    complete: bool
    saved: bool
    path: Optional[str] = None

    def scope_at(self, offset: int) -> Optional[Scope]:
        chosen: Optional[Scope] = None
        for scope in self.scopes:
            if scope.start <= offset <= scope.end:
                if chosen is None or (scope.end - scope.start) <= (chosen.end - chosen.start):
                    chosen = scope
        return chosen

    def resolve_local(self, name: str, offset: int) -> Optional[Binding]:
        for scope in sorted(self.scopes, key=lambda item: item.end - item.start):
            if scope.start <= offset <= scope.end and name in scope.bindings:
                return scope.bindings[name]
        return None

    def resolve_name(self, name: str, offset: int,
                     conditions: Tuple[str, ...] = ()) -> Optional[Binding]:
        """偏移处最内层的 ``name`` 绑定。"""
        for scope in sorted(self.scopes, key=lambda item: item.end - item.start):
            if scope.start <= offset <= scope.end and name in scope.bindings:
                return scope.bindings[name]
        return None

    def binding_for_span(self, offset: int) -> Optional[Binding]:
        for binding in self.bindings:
            if binding.span.start <= offset < binding.span.end:
                return binding
        return None

    def occurrences_at(self, offset: int) -> List[Occurrence]:
        return [item for item in self.occurrences
                if item.span.start <= offset < item.span.end]

    def export_at(self, offset: int) -> Optional[ExportInfo]:
        for export in self.exports.values():
            if isinstance(export, ExportInfo) and \
                    export.name_span.start <= offset < export.name_span.end:
                return export
        return None

    def export_variants(self, name: str) -> List[ExportInfo]:
        """同名公开导出的全部变体（不同 when 分支各一个）。"""
        primary = self.exports.get(name)
        variants = self.exports.get("\0variants", {}).get(name, [])
        result = list(variants)
        if isinstance(primary, ExportInfo) and primary not in result:
            result.insert(0, primary)
        return result

    def to_dict(self) -> Dict[str, object]:
        return {
            "module": self.module,
            "revision": self.revision,
            "saved": self.saved,
            "complete": self.complete,
            "diagnostics": [{"code": item.code, "message": item.message,
                             "severity": item.severity, "span": item.span.to_dict()}
                            for item in self.diagnostics],
            "exports": {name: export.to_dict() for name, export in self.exports.items()
                        if not name.startswith("\0")},
            "occurrences": [item.to_dict() for item in self.occurrences],
        }


class _ModuleAnalyzer:
    def __init__(self, module_name: str, text: str, revision: int, complete: bool,
                 saved: bool, path: Optional[str]) -> None:
        self.module = module_name
        self.text = text
        self.revision = revision
        self.complete = complete
        self.saved = saved
        self.path = path
        self.occurrences: List[Occurrence] = []
        self.diagnostics: List[Diagnostic] = []
        self.scopes: List[Scope] = []
        self.bindings: List[Binding] = []
        self.exports: Dict[str, ExportInfo] = {}
        self.module_scope: Optional[Scope] = None

    # 诊断 ---------------------------------------------------------
    def diag(self, code: str, message: str, span: Span) -> None:
        self.diagnostics.append(make_diagnostic(code, message, span.start, span.end))

    # 入口 ---------------------------------------------------------
    def analyze(self, chunk: syntax.ModuleChunk) -> ModuleAnalysis:
        self.chunk = chunk
        if chunk.name is not None and chunk.name != self.module:
            self.diag("module-mismatch",
                      f"文档登记为 {self.module!r}，但源码声明为 {chunk.name!r}",
                      chunk.name_span or Span(chunk.start, chunk.end))
        for item in chunk.diagnostics:
            self.diagnostics.append(item)
        start = chunk.start
        end = chunk.end
        scope = Scope(start, end, 0)
        self.module_scope = scope
        self.scopes.append(scope)
        self._collect_module_bindings(chunk.body)
        self._collect_exports(chunk.body)
        for statement in chunk.body:
            self._visit_statement(statement, (), scope)
        if not chunk.header:
            self.diag("fragment-document",
                      "文档没有 module 包装，只能作为正在输入的片段分析",
                      Span(chunk.start, chunk.end))
        return ModuleAnalysis(
            self.module, self.text, self.revision, chunk, self.occurrences,
            self.diagnostics, self.scopes, self.bindings, self.exports,
            chunk.complete, self.saved, self.path)

    # 模块级绑定 ---------------------------------------------------
    def _add_binding(self, scope: Scope, binding: Binding) -> None:
        existing = scope.bindings.get(binding.name)
        if existing is not None:
            self.diag("duplicate-binding",
                      f"同一作用域内重复定义 {binding.name!r}", binding.span)
            return
        binding.scope_size = scope.end - scope.start
        scope.bindings[binding.name] = binding
        self.bindings.append(binding)

    def _collect_module_bindings(self, body: Sequence[syntax.Node]) -> None:
        assert self.module_scope is not None
        for statement in body:
            if isinstance(statement, syntax.Let):
                self._declare(statement.name, statement.name_span or Span(statement.start,
                                                                         statement.start), "let")
            elif isinstance(statement, syntax.When):
                # when 块里的 let 是配置相关的块级绑定，由 _visit_when 登记；
                # 它不会被当作无条件模块级绑定。
                continue
            elif isinstance(statement, syntax.Function):
                self._declare(statement.name,
                              statement.name_span or Span(statement.start, statement.start), "fn")
            elif isinstance(statement, syntax.Import):
                self._declare_import(statement)
            elif isinstance(statement, syntax.ExportLet) and statement.declaration is not None:
                declaration = statement.declaration
                self._declare(declaration.name,
                              declaration.name_span or Span(declaration.start, declaration.start),
                              "let", export_name=declaration.name)
            elif isinstance(statement, syntax.ExportBinding):
                if statement.alias is not None:
                    # export 本地名 as 公开名：公开名不是新的本地绑定
                    continue
                # export 已有本地名：不新增绑定；来源必须已存在
            # reexport 只产生公开名，不产生本地绑定

    def _declare(self, name: str, span: Span, kind: str, export_name: Optional[str] = None) -> Binding:
        assert self.module_scope is not None
        local = Symbol(self.module, name, "local", anchor=span.start)
        target = None
        binding = Binding(name, self.module, span, kind, local, target,
                          exported=export_name is not None)
        self._add_binding(self.module_scope, binding)
        if export_name is not None:
            self.occurrences.append(Occurrence(
                self.module, span, "definition", name,
                defines_local=local,
                defines_export=Symbol(self.module, export_name, "export", anchor=span.start,
                                      native_anchor=span.start)))
        else:
            self.occurrences.append(Occurrence(
                self.module, span, "definition", name, defines_local=local))
        return binding

    def _declare_import(self, statement: syntax.Import) -> None:
        assert self.module_scope is not None
        if not statement.path_spans:
            return
        last_span = statement.path_spans[-1]
        local_name = statement.alias or statement.path[-1]
        span = statement.alias_span if statement.alias is not None else last_span
        target = PublicRef(statement.path[0], statement.path[-1]) if len(statement.path) >= 2 else None
        local = Symbol(self.module, local_name, "local", anchor=span.start)
        binding = Binding(local_name, self.module, span, "import", local, target,
                          is_alias=statement.alias is not None)
        self._add_binding(self.module_scope, binding)
        if statement.alias is not None:
            # 别名本身是本地定义；导入路径末段另外由 _emit_path 记为公开引用。
            self.occurrences.append(Occurrence(
                self.module, span, "definition", local_name, defines_local=local,
                via_import=target))

    # 公开导出 -----------------------------------------------------
    def _collect_exports(self, body: Sequence[syntax.Node]) -> None:
        for statement in body:
            self._collect_export_statement(statement, ())

    def _collect_export_statement(self, statement: syntax.Node,
                                  conditions: Tuple[str, ...]) -> None:
        if isinstance(statement, syntax.When):
            # when 块里的 export 只在对应站点配置下生效；仍登记为公开导出，
            # 但记录条件，供值求值与改名影响面使用。
            key = conditions + ((statement.condition or "<error>"),)
            for child in statement.body:
                self._collect_export_statement(child, key)
            return
        export = None
        if isinstance(statement, syntax.ExportLet) and statement.declaration is not None:
            declaration = statement.declaration
            span = declaration.name_span or Span(declaration.start, declaration.start)
            public = Symbol(self.module, declaration.name, "export", anchor=span.start,
                            native_anchor=span.start)
            local = Symbol(self.module, declaration.name, "local", anchor=span.start)
            export = ExportInfo(self.module, declaration.name, public, "native", span,
                                source_symbol=local, native=True,
                                statement_span=Span(statement.start, statement.end))
            # 定义 occurrence 已在 _collect_module_bindings 中登记（本地名与公开名同一处）。
        elif isinstance(statement, syntax.ExportBinding):
            source = statement.source
            source_span = statement.source_span or Span(statement.start, statement.start)
            public_name = statement.alias or source
            name_span = statement.alias_span if statement.alias is not None else source_span
            public = Symbol(self.module, public_name, "export", anchor=name_span.start)
            binding = self.resolve_name(source, source_span.start, ())
            local = binding.symbol if binding is not None else \
                Symbol(self.module, source, "local", anchor=source_span.start)
            export = ExportInfo(self.module, public_name, public, "binding", name_span,
                                source_symbol=local,
                                statement_span=Span(statement.start, statement.end))
            self.occurrences.append(Occurrence(
                self.module, name_span, "export-name", public_name,
                defines_export=public, uses_local=local,
                via_import=binding.import_target if binding is not None else None))
        elif isinstance(statement, syntax.Reexport):
            span = statement.alias_span or Span(statement.start, statement.start)
            public = Symbol(self.module, statement.alias, "export", anchor=span.start)
            target = PublicRef(statement.path[0], statement.path[-1]) \
                if len(statement.path) >= 2 else None
            export = ExportInfo(self.module, statement.alias, public, "reexport", span,
                                source_ref=target,
                                statement_span=Span(statement.start, statement.end))
            self.occurrences.append(Occurrence(
                self.module, span, "export-name", statement.alias, defines_export=public,
                via_import=target))
        if export is None:
            return
        export.conditions = conditions
        existing = self.exports.get(export.name)
        if existing is not None:
            # 不同 when 分支下的同名导出互斥，不算重复；同一条件链下才不唯一。
            if existing.conditions == conditions:
                export.duplicate = True
                existing.duplicate = True
                self.diag("duplicate-export",
                          f"同一模块导出两个 {export.name!r}；公开入口不唯一",
                          export.name_span)
            else:
                self.exports.setdefault("\0variants", {}).setdefault(
                    export.name, [existing]).append(export)
                return
        else:
            self.exports[export.name] = export



    # 路径引用 -----------------------------------------------------
    def _emit_path(self, path: List[str], spans: List[Span], role: str,
                   conditions: Tuple[str, ...]) -> None:
        if not path or not spans:
            return
        if path[0] == self.module:
            # 自引用 模块.名：按本模块的公开名处理，不当作跨模块引用。
            self.occurrences.append(Occurrence(
                self.module, spans[-1], role, path[-1], conditions,
                uses_export=PublicRef(self.module, path[-1]),
                via_import=PublicRef(self.module, path[-1])))
            return
        if len(path) >= 2:
            target = PublicRef(path[0], path[-1])
            self.occurrences.append(Occurrence(
                self.module, spans[-1], role, path[-1], conditions, uses_export=target))
        else:
            binding = self.resolve_name(path[0], spans[0].start, conditions)
            if binding is not None:
                self.occurrences.append(Occurrence(
                    self.module, spans[0], role, path[0], conditions,
                    uses_local=binding.symbol, via_import=binding.import_target))
            else:
                self.diag("unresolved-name", f"无法解析 {path[0]!r}", spans[0])

    # 语句与表达式 -------------------------------------------------
    def resolve_name(self, name: str, offset: int,
                     conditions: Tuple[str, ...]) -> Optional[Binding]:
        for scope in sorted(self.scopes, key=lambda item: item.end - item.start):
            if scope.start <= offset <= scope.end and name in scope.bindings:
                return scope.bindings[name]
        return None

    def _visit_statement(self, statement: syntax.Node, conditions: Tuple[str, ...],
                         scope: Scope) -> None:
        if isinstance(statement, syntax.Let):
            self._visit_expression(statement.expression, conditions, scope)
        elif isinstance(statement, syntax.Function):
            self._visit_function(statement, conditions)
        elif isinstance(statement, syntax.Import):
            self._emit_path(statement.path, statement.path_spans, "import-path", conditions)
        elif isinstance(statement, syntax.Reexport):
            self._emit_path(statement.path, statement.path_spans, "reexport-path", conditions)
        elif isinstance(statement, syntax.ExportLet):
            if statement.declaration is not None:
                self._visit_statement(statement.declaration, conditions, scope)
        elif isinstance(statement, syntax.ExportBinding):
            source_span = statement.source_span or Span(statement.start, statement.start)
            binding = self.resolve_name(statement.source, source_span.start, conditions)
            if binding is None:
                self.diag("unresolved-name",
                          f"导出的名称 {statement.source!r} 没有对应绑定", source_span)
            else:
                self.occurrences.append(Occurrence(
                    self.module, source_span, "reference", statement.source, conditions,
                    uses_local=binding.symbol, via_import=binding.import_target))
        elif isinstance(statement, syntax.When):
            self._visit_when(statement, conditions)
        elif isinstance(statement, syntax.Emit):
            self._visit_expression(statement.expression, conditions, scope)
        elif isinstance(statement, syntax.Unary):
            self._visit_expression(statement, conditions, scope)

    def _visit_when(self, statement: syntax.When, conditions: Tuple[str, ...]) -> None:
        key = conditions + ((statement.condition or "<error>"),)
        self.occurrences.append(Occurrence(
            self.module, statement.condition_span or Span(statement.start, statement.start),
            "config-name", statement.condition, conditions))
        scope = Scope(statement.start, statement.end, len(self.scopes) + 1)
        self.scopes.append(scope)
        for child in statement.body:
            if isinstance(child, syntax.Let):
                # let 在块内顺序可见：先访问初始化，再登记。
                self._visit_expression(child.expression, key, scope)
                self._declare_in_when(scope, child.name,
                                      child.name_span or Span(child.start, child.start), key)
            elif isinstance(child, syntax.ExportLet) and child.declaration is not None:
                declaration = child.declaration
                self._visit_expression(declaration.expression, key, scope)
                self._declare_in_when(scope, declaration.name,
                                      declaration.name_span
                                      or Span(declaration.start, declaration.start), key,
                                      export_name=declaration.name)
            else:
                self._visit_statement(child, key, scope)

    def _declare_in_when(self, scope: Scope, name: str, span: Span,
                         conditions: Tuple[str, ...],
                         export_name: Optional[str] = None) -> None:
        local = Symbol(self.module, name, "local", anchor=span.start)
        binding = Binding(name, self.module, span, "let", local, declared_in="when")
        binding.conditions = conditions
        self._add_binding(scope, binding)
        export_symbol = None
        if export_name is not None:
            export_symbol = Symbol(self.module, export_name, "export", anchor=span.start,
                                   native_anchor=span.start)
        self.occurrences.append(Occurrence(
            self.module, span, "definition", name, conditions,
            defines_local=local, defines_export=export_symbol))

    def _visit_function(self, function: syntax.Function, conditions: Tuple[str, ...]) -> None:
        scope = Scope(function.start, function.end, len(self.scopes) + 1)
        self.scopes.append(scope)
        for name, span in zip(function.parameters, function.parameter_spans):
            local = Symbol(self.module, name, "local", anchor=span.start)
            binding = Binding(name, self.module, span, "param", local, declared_in="fn")
            self._add_binding(scope, binding)
            self.occurrences.append(Occurrence(
                self.module, span, "definition", name, conditions, defines_local=local))
        self._visit_expression(function.body, conditions, scope)

    def _visit_expression(self, expression: Optional[syntax.Node], conditions: Tuple[str, ...],
                          scope: Scope) -> None:
        if expression is None:
            return
        if isinstance(expression, syntax.Qualified):
            self._emit_path(expression.parts, expression.spans, "reference", conditions)
            return
        if isinstance(expression, syntax.Name):
            binding = self.resolve_name(expression.name, expression.start, conditions)
            if binding is None:
                self.diag("unresolved-name", f"无法解析 {expression.name!r}",
                          Span(expression.start, expression.end))
                self.occurrences.append(Occurrence(
                    self.module, Span(expression.start, expression.end), "reference",
                    expression.name, conditions))
                return
            self.occurrences.append(Occurrence(
                self.module, Span(expression.start, expression.end), "reference",
                expression.name, conditions, uses_local=binding.symbol,
                via_import=binding.import_target,
                value_local_anchor=None if binding.import_target else binding.symbol.anchor))
            return
        if isinstance(expression, syntax.Placeholder):
            self.occurrences.append(Occurrence(
                self.module, Span(expression.start, expression.end), "placeholder", "",
                conditions, incomplete=True))
            return
        if isinstance(expression, syntax.Group):
            self._visit_expression(expression.expression, conditions, scope)
        elif isinstance(expression, syntax.Unary):
            self._visit_expression(expression.operand, conditions, scope)
        elif isinstance(expression, syntax.Binary):
            self._visit_expression(expression.left, conditions, scope)
            self._visit_expression(expression.right, conditions, scope)
        elif isinstance(expression, syntax.Call):
            self._visit_expression(expression.target, conditions, scope)
            for argument in expression.arguments:
                self._visit_expression(argument, conditions, scope)
        elif isinstance(expression, syntax.Let):
            self._visit_expression(expression.expression, conditions, scope)
        elif isinstance(expression, syntax.Emit):
            self._visit_expression(expression.expression, conditions, scope)
        elif isinstance(expression, syntax.When):
            self._visit_when(expression, conditions)
        elif isinstance(expression, syntax.Function):
            self._visit_function(expression, conditions)


def analyze_module(module_name: str, text: str, revision: int = 0, *,
                   saved: bool = True, path: Optional[str] = None) -> ModuleAnalysis:
    """分析单份模块源码。永不为语法错误抛异常。"""
    chunk = syntax.parse_document(text)
    analyzer = _ModuleAnalyzer(module_name, text, revision, chunk.complete, saved, path)
    return analyzer.analyze(chunk)


def condition_active(conditions: Iterable[str], switch: str) -> bool:
    """单开关配置下，条件链是否全部满足。"""
    return all(condition == switch for condition in conditions)


def _binding_by_symbol(analysis: "ModuleAnalysis", symbol: "Symbol",
                       fallback_name: Optional[str] = None) -> Optional[Binding]:
    """按锚点找本地绑定。

    合并源码里登记的锚点是“原文件偏移”，直接拿来和单模块文本比会错位；
    因此同时在找不到时按名字回退，避免位置与文本不一致时静默丢失绑定。
    """
    for binding in analysis.bindings:
        if binding.symbol.anchor == symbol.anchor and binding.symbol.module == symbol.module:
            return binding
    if fallback_name is not None:
        for binding in analysis.bindings:
            if binding.name == fallback_name and binding.declared_in == "module":
                return binding
    if symbol.module == analysis.module:
        for binding in analysis.bindings:
            if binding.name == symbol.name and binding.declared_in == "module":
                return binding
    return None
