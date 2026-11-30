"""改名：只改绑定到选中定义的引用，并检测改名捕获。

三条规则
--------
1. 本地定义（参数、函数、let、导入别名）：只改同一作用域链里绑定到它的引用。
2. 公开定义（``export let`` / ``export 本地名`` / ``reexport``）：改所有指向该
   公开名的引用（跨模块的 ``模块.名``、导入路径末段、导入解引用）。
3. ``export 本地名 as 公开名``：公开拼写与值的实际定义是两回事；选中哪个就只改
   哪个，绝不连带另一个（改本地来源时，``as 公开名`` 的公开拼写保持不变）。

捕获（capture）指改名后某个引用换了绑定对象：可能是新名字与同作用域的另一个
绑定相撞，也可能是新名字在内层作用域里被遮蔽。发现时给出可复核的规避编辑
（先改开那个冲突的绑定），无法规避时指出受影响的站点配置与位置。
"""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Dict, Iterable, List, Optional, Sequence, Set, Tuple

from . import syntax
from .analysis import Binding, ModuleAnalysis, Occurrence, Symbol
from .diagnostics import Edit, LanguageServiceError, PlanProblem, Position, Span, SourceText
from .workspace import Project


def same_definition(left: Optional[Symbol], right: Optional[Symbol]) -> bool:
    if left is None or right is None:
        return False
    return left.module == right.module and left.anchor == right.anchor and left.kind == right.kind


@dataclass
class ReferenceRow:
    module: str
    span: Span
    role: str
    spelling: str
    conditions: Tuple[str, ...]
    bound_to: Optional[Symbol]
    reason: str

    def to_dict(self) -> Dict[str, object]:
        return {"module": self.module, "span": self.span.to_dict(), "role": self.role,
                "spelling": self.spelling, "conditions": list(self.conditions),
                "boundTo": _symbol_dict(self.bound_to), "reason": self.reason}


@dataclass
class Avoidance:
    """避免捕获的一条可复核编辑。"""
    description: str
    edits: List[Edit] = field(default_factory=list)
    configuration: Optional[str] = None
    position: Optional[Position] = None

    def to_dict(self) -> Dict[str, object]:
        value: Dict[str, object] = {
            "description": self.description,
            "edits": [edit.to_dict() for edit in self.edits],
        }
        if self.configuration is not None:
            value["configuration"] = self.configuration
        if self.position is not None:
            value["position"] = self.position.to_dict()
        return value


@dataclass
class RenamePreview:
    ok: bool
    symbol: Optional[Symbol] = None
    new_name: Optional[str] = None
    edits: List[Edit] = field(default_factory=list)
    references: List[ReferenceRow] = field(default_factory=list)
    captures: List[PlanProblem] = field(default_factory=list)
    avoidances: List[Avoidance] = field(default_factory=list)
    problems: List[PlanProblem] = field(default_factory=list)
    affected_configurations: List[Dict[str, object]] = field(default_factory=list)
    revision: Optional[int] = None
    based_on_buffer: bool = False
    public_spelling: Optional[str] = None
    public_name_changed: bool = False
    value_definition: Optional[Symbol] = None
    value_definition_changed: bool = False

    def to_dict(self) -> Dict[str, object]:
        return {
            "ok": self.ok,
            "symbol": _symbol_dict(self.symbol),
            "newName": self.new_name,
            "revision": self.revision,
            "basedOnBuffer": self.based_on_buffer,
            "publicSpelling": self.public_spelling,
            "publicNameChanged": self.public_name_changed,
            "valueDefinition": _symbol_dict(self.value_definition),
            "valueDefinitionChanged": self.value_definition_changed,
            "edits": [edit.to_dict() for edit in self.edits],
            "references": [row.to_dict() for row in self.references],
            "captures": [item.to_dict() for item in self.captures],
            "avoidances": [item.to_dict() for item in self.avoidances],
            "problems": [problem.to_dict() for problem in self.problems],
            "affectedConfigurations": self.affected_configurations,
        }


def _symbol_dict(symbol: Optional[Symbol]) -> Optional[Dict[str, object]]:
    return symbol.to_dict() if symbol is not None else None


class Rename:
    def __init__(self, project: Project, station_switches: Optional[Dict[str, List[str]]] = None):
        self.project = project
        self.station_switches = station_switches or {}

    # ---------------------------------------------------------- 目标
    def resolve_target(self, module: str, offset: int) -> Tuple[Symbol, str]:
        """返回 (定义, 'public' | 'local')。"""
        analysis = self.project.analysis(module)
        occurrence = _occurrence_at(analysis, offset)
        export = analysis.export_at(offset)
        if export is not None:
            return export.public, "public"
        if occurrence.defines_local is not None:
            binding = analysis.binding_for_span(occurrence.span.start)
            if binding is not None and binding.kind == "import":
                if binding.is_alias:
                    return binding.symbol, "local"
                if binding.import_target is not None:
                    return self._public_symbol(binding.import_target.module,
                                               binding.import_target.name, "导入目标无法解析")
            return occurrence.defines_local, "local"
        if occurrence.uses_local is not None:
            binding = analysis.binding_for_span(occurrence.span.start)
            if binding is not None and binding.kind == "import":
                if binding.is_alias:
                    return binding.symbol, "local"
            if occurrence.via_import is not None and occurrence.defines_local is None:
                return self._public_symbol(occurrence.via_import.module,
                                           occurrence.via_import.name, "导入目标无法解析")
            return occurrence.uses_local, "local"
        if occurrence.uses_export is not None:
            reference = occurrence.uses_export
            return self._public_symbol(reference.module, reference.name,
                                       f"无法解析导出 {reference.module}.{reference.name}")
        raise LanguageServiceError("no-symbol", "该位置没有可改名的定义")

    def _public_symbol(self, module: str, name: str, message: str) -> Tuple[Symbol, str]:
        analysis = self.project.analyses().get(module)
        if analysis is None:
            raise LanguageServiceError("unknown-module", f"找不到模块 {module!r}")
        variants = analysis.export_variants(name)
        if not variants:
            raise LanguageServiceError("unknown-export", f"{message}：{module}.{name}")
        return Symbol(module, name, "export", anchor=variants[0].name_span.start), "public"

    def target_at(self, module: str, offset: int,
                  kind: Optional[str] = None) -> Tuple[Symbol, str]:
        symbol, mode = self.resolve_target(module, offset)
        if kind is not None and kind != mode:
            raise LanguageServiceError("kind-mismatch",
                                       f"该位置是 {mode} 定义，但请求的是 {kind}")
        return symbol, mode

    # ---------------------------------------------------------- 预览
    def preview(self, module: str, offset: int, new_name: str, *,
                base_rev: Optional[int] = None) -> RenamePreview:
        if not valid_identifier(new_name):
            raise LanguageServiceError("invalid-name", f"{new_name!r} 不是合法名称")
        symbol, _mode = self.resolve_target(module, offset)
        current_rev = self.project.document_revision(symbol.module)
        is_buffer = not self.project.is_saved(symbol.module)
        if base_rev is not None and base_rev != current_rev:
            return RenamePreview(
                ok=False, symbol=symbol, new_name=new_name, revision=current_rev,
                based_on_buffer=is_buffer,
                problems=[PlanProblem(
                    "stale-revision",
                    f"编辑计划依据版本 {base_rev}，当前版本是 {current_rev}；请重新预览",
                    symbol.module)],
            )
        preview = RenamePreview(ok=True, symbol=symbol, new_name=new_name,
                                revision=current_rev, based_on_buffer=is_buffer)
        if symbol.kind == "export":
            self._plan_public(preview, symbol, new_name, offset)
        else:
            self._plan_local(preview, symbol, new_name)
        self._finish(preview)
        return preview

    # ------------------------------------------------------ 本地定义
    def _plan_local(self, preview: RenamePreview, symbol: Symbol, new_name: str) -> None:
        analysis = self.project.analysis(symbol.module)
        definition = _definition_occurrence(analysis, symbol)
        if definition is None:
            preview.problems.append(PlanProblem(
                "stale-definition", "选中的定义在当前缓冲区内已不存在；请重新选择",
                symbol.module))
            preview.ok = False
            return
        old_name = definition.spelling
        chosen = _avoid_local_collision(analysis, definition, new_name)
        preview.new_name = chosen
        preview.public_spelling = old_name
        preview.value_definition = symbol
        self._candidate(preview, symbol.module, definition, "definition", "选中的定义本身")
        affected: Set[str] = set()
        exported_native = _is_exported_native(self.project, analysis, symbol)
        for occurrence in analysis.occurrences:
            if occurrence is definition:
                continue
            if occurrence.uses_local is None \
                    or not same_definition(occurrence.uses_local, symbol):
                continue
            # export 本地名 as 公开名：公开拼写是另一个 token，不能因为
            # 同名来源而跟着变；只有 export let 这类同名入口才算本定义的拼写。
            if occurrence.defines_export is not None:
                if not exported_native:
                    continue
                if occurrence.span != definition.span:
                    continue
            if occurrence.role == "export-name" and not exported_native:
                continue
            self._candidate(preview, occurrence.module, occurrence, "reference",
                            "绑定到选中定义的引用")
            affected.update(occurrence.conditions)
        # 公开入口若与本地定义同名（export let），指回该入口的模块也要改。
        if exported_native:
            self._collect_public_users(preview, symbol.module, old_name,
                                       "公开入口引用到该定义", affected,
                                       skip_span=definition.span)
        preview.affected_configurations = self._configuration_rows(affected)
        self._detect_local_capture(preview, analysis, definition, chosen)

    # ------------------------------------------------------ 公开定义
    def _plan_public(self, preview: RenamePreview, symbol: Symbol, new_name: str,
                     offset: int) -> None:
        module, name = symbol.module, symbol.name
        analysis = self.project.analysis(module)
        variants = analysis.export_variants(name)
        export = variants[0] if variants else None
        if not variants:
            preview.problems.append(PlanProblem(
                "stale-definition", f"{module}.{name} 在当前缓冲区内已不存在", module))
            preview.ok = False
            return
        export = _variant_at(variants, offset) or export
        preview.public_spelling = name
        preview.public_name_changed = True
        switch = export.conditions[0] if export.conditions else None
        definition, code = self.project.program().resolve_export(module, name, switch=switch)
        preview.value_definition = definition
        preview.value_definition_changed = False
        if any(variant.duplicate for variant in variants):
            preview.problems.append(PlanProblem(
                "duplicate-export",
                f"{module} 有多个都叫 {name!r} 的公开定义，无法安全只改一个",
                module, _position(analysis.text, export.name_span.start)))
            preview.ok = False
            return
        affected: Set[str] = set()
        for variant in variants:
            self._add_edit(preview, module, variant.name_span, variant.name,
                           "公开导出的名字")
            affected.update(variant.conditions)
        # 无别名的 import 模块.名：路径末段就是本地名，改名会同时改本地拼写，
        # 因此这里必须连同导入方的本地引用一起核对（捕获检测会检查遮蔽）。
        self._collect_imports(preview, module, name, "无别名导入的本地名随公开名改变",
                              affected)
        # 公开拼写背后若是本模块的公开定义（export let / 同名 export），
        # 引用该本地定义的模块内引用也属于同一拼写。
        if export.kind == "native":
            self._collect_public_users(preview, module, name, "公开名引用", affected,
                                       skip_span=export.name_span)
        elif export.kind == "binding":
            # 本地来源只作为值的定义列出，不改它的拼写。
            source = export.source_symbol
            if source is not None and not same_definition(source, definition):
                preview.value_definition = definition
            self._collect_public_users(preview, module, name, "公开名引用", affected,
                                       skip_span=export.name_span)
        else:  # reexport
            self._collect_public_users(preview, module, name, "公开名引用", affected,
                                       skip_span=export.name_span)
        preview.affected_configurations = self._configuration_rows(affected)
        self._detect_public_capture(preview, analysis, export, name, new_name)

    def _collect_imports(self, preview: RenamePreview, module: str, name: str,
                         reason: str, affected: Set[str]) -> None:
        for analysis in self.project.analyses().values():
            for binding in analysis.bindings:
                if binding.kind != "import" or binding.is_alias \
                        or binding.import_target is None:
                    continue
                if binding.import_target.module != module \
                        or binding.import_target.name != name:
                    continue
                for occurrence in analysis.occurrences:
                    if occurrence.span != binding.span:
                        continue
                    self._candidate(preview, occurrence.module, occurrence,
                                    "import-binding", reason)
                    affected.update(occurrence.conditions)

    def _collect_public_users(self, preview: RenamePreview, module: str, name: str,
                              reason: str, affected: Set[str], *,
                              skip_span: Optional[Span] = None) -> None:
        for analysis in self.project.analyses().values():
            for occurrence in analysis.occurrences:
                reference = occurrence.uses_export
                if reference is None or reference.module != module or reference.name != name:
                    continue
                if analysis.module == module and skip_span is not None \
                        and occurrence.span == skip_span:
                    continue
                # import 别名只改路径段，不改别名本身；这里正好只登记了路径段。
                self._candidate(preview, occurrence.module, occurrence, "public-reference",
                                reason)
                affected.update(occurrence.conditions)

    # ------------------------------------------------------ 候选编辑
    def _candidate(self, preview: RenamePreview, module: str, occurrence: Occurrence,
                   role: str, reason: str) -> None:
        self._add_edit(preview, module, occurrence.span, occurrence.spelling, reason,
                       role=role, conditions=occurrence.conditions,
                       bound=occurrence.uses_local or occurrence.defines_local)

    def _add_edit(self, preview: RenamePreview, module: str, span: Span, old_text: str,
                  reason: str, *, role: str = "reference",
                  conditions: Tuple[str, ...] = (),
                  bound: Optional[Symbol] = None) -> None:
        for existing in preview.references:
            if existing.module == module and existing.span == span:
                return
        text = self.project.current_text(module)
        if span.end > len(text):
            preview.problems.append(PlanProblem(
                "stale-span",
                f"{module} 中的偏移 {span.start} 已超出当前缓冲区；计划基于旧版本",
                module, _position(text, len(text))))
            preview.ok = False
            return
        actual = text[span.start:span.end]
        preview.references.append(ReferenceRow(module, span, role, actual, conditions,
                                               bound, reason))
        preview.edits.append(Edit(module, self.project.document_revision(module), span,
                                  actual, preview.new_name or "", reason))

    # ------------------------------------------------------ 捕获检测
    # 捕获 = 改名后某个名称换了绑定对象。分三种：
    #   A. 目标的新名字与同作用域已有绑定撞名（重复定义）；
    #   B. 目标自己的引用被更内层的同名绑定遮蔽；
    #   C. 目标作用域内原本绑定到别的同名定义的引用，被目标吸走。
    def _detect_local_capture(self, preview: RenamePreview, analysis: ModuleAnalysis,
                              definition: Occurrence, new_name: str) -> None:
        target = definition.defines_local
        scope = analysis.scope_at(definition.span.start)
        if scope is None or target is None:
            return
        reported: Set[Tuple[str, int]] = set()

        def report(clash: Binding, span: Span, conditions: Tuple[str, ...],
                   message: str) -> None:
            key = (analysis.module, clash.span.start)
            if key in reported:
                return
            reported.add(key)
            self._capture(preview, analysis, clash, span, conditions, new_name, message)

        # A. 同作用域撞名（模块作用域的 import 路径不是绑定，但同段路径的
        #    末段与目标新名字相同时也会让读者和编译器混淆，按撞名报告）。
        clash = scope.bindings.get(new_name)
        if clash is not None and not same_definition(clash.symbol, target):
            report(clash, definition.span, definition.conditions,
                   f"同一作用域已有 {new_name!r}，改名会撞名")
        else:
            imported = _import_path_conflict(analysis, new_name, definition.conditions)
            if imported is not None:
                report(imported, definition.span, definition.conditions,
                       f"模块里另一条导入路径也在本地使用 {new_name!r}，改名会撞名")
        # B. 目标引用被内层同名绑定遮蔽
        for row in preview.references:
            if row.module != analysis.module or row.span == definition.span:
                continue
            shadow = _innermost_binding(analysis, row.span.start, new_name)
            # 作用域更宽的同名绑定不会遮蔽：目标改名后仍位于其内层。
            if shadow is not None and not same_definition(shadow.symbol, target) \
                    and _is_nested_in(shadow, scope):
                report(shadow, row.span, row.conditions,
                       f"目标引用会被更内层的 {new_name!r} 绑定遮蔽")
        # C. 改名后的目标绑定会成为更内层或同层的同名绑定，把原本指向别的
        #    同名定义的引用吸走。
        for occurrence in analysis.occurrences:
            if occurrence.spelling != new_name or occurrence.uses_local is None:
                continue
            existing = occurrence.uses_local
            if same_definition(existing, target):
                continue
            simulated = _simulated_binding(analysis, occurrence.span.start, new_name,
                                           target, definition.span.start)
            if simulated is None or not same_definition(simulated.symbol, target):
                continue
            key = (analysis.module, existing.anchor)
            if key in reported:
                continue
            reported.add(key)
            self._capture_d(capturelist=preview, analysis=analysis, existing=existing,
                            occurrence=occurrence, new_name=new_name, target=target,
                            definition=definition)

    def _capture_d(self, capturelist: RenamePreview, analysis: ModuleAnalysis,
                   existing: Symbol, occurrence: Occurrence, new_name: str,
                   target: Symbol, definition: Occurrence) -> None:
        target_binding = _binding_of_symbol(analysis, existing)
        message = (f"改名后 {new_name!r} 会吸走原本绑定到另一个同名定义的引用"
                   f"（{analysis.module} 中已有的 {existing.name!r}）")
        problem = PlanProblem(
            "name-capture", message, analysis.module,
            _position(analysis.text, occurrence.span.start),
            configuration="&".join(occurrence.conditions) or None,
            details={"newName": new_name, "span": occurrence.span.to_dict(),
                     "existingDefinition": existing.to_dict(),
                     "definition": definition.span.to_dict()})
        if any(item.to_dict() == problem.to_dict() for item in capturelist.captures):
            return
        capturelist.captures.append(problem)
        capturelist.ok = False
        self._record_affected(capturelist, occurrence.conditions)
        binding = _binding_of_symbol(analysis, existing)
        if binding is not None:
            avoidance = self._avoidance(analysis, binding, new_name)
            if avoidance is not None:
                self._add_avoidance(capturelist, avoidance)
                return
        # 无法通过本地改名保住原解释：明确指出受影响配置与位置。
        capturelist.problems.append(PlanProblem(
            "capture-unavoidable",
            f"{analysis.module} 中 {existing.name!r} 的定义无法让开 {new_name!r}；"
            f"无法保住原解释",
            analysis.module, _position(analysis.text, occurrence.span.start),
            configuration="&".join(occurrence.conditions) or None,
            details={"newName": new_name, "existingDefinition": existing.to_dict()}))

    def _detect_public_capture(self, preview: RenamePreview, analysis: ModuleAnalysis,
                               export, old_name: str, new_name: str) -> None:
        if new_name == old_name:
            return
        # A. 同一模块已有同名导出：公开入口不唯一
        clash = analysis.exports.get(new_name)
        if clash is not None and clash.name_span != export.name_span:
            preview.captures.append(PlanProblem(
                "name-capture",
                f"{analysis.module} 已有名为 {new_name!r} 的公开导出；改名会产生两个入口",
                analysis.module, _position(analysis.text, clash.name_span.start),
                details={"newName": new_name, "existing": clash.to_dict()}))
            preview.ok = False
            preview.avoidances.append(Avoidance(
                "公开名会与已有导出重名；先把已有导出改名，再重新预览",
                [Edit(analysis.module, self.project.document_revision(analysis.module),
                      clash.name_span, clash.name, f"{new_name}_old", "先腾出公开名")],
                position=_position(analysis.text, clash.name_span.start)))
        # B. 无别名的导入方：本地名随路径末段一起变，可能与已有绑定撞名或被遮蔽
        for other_module, other in self.project.analyses().items():
            for binding in other.bindings:
                if binding.kind != "import" or binding.import_target is None \
                        or binding.is_alias:
                    continue
                if binding.import_target.module != analysis.module \
                        or binding.import_target.name != old_name:
                    continue
                self._check_import_capture(preview, other, binding, new_name)

    def _check_import_capture(self, preview: RenamePreview, analysis: ModuleAnalysis,
                              import_binding: Binding, new_name: str) -> None:
        scope = analysis.scope_at(import_binding.span.start)
        if scope is not None:
            clash = scope.bindings.get(new_name)
            if clash is not None and not same_definition(clash.symbol, import_binding.symbol):
                conditions = clash_conditions(analysis, clash)
                self._public_capture(preview, analysis, clash, import_binding.span, conditions,
                                     new_name,
                                     f"{analysis.module} 已有本地绑定 {new_name!r}，"
                                     f"改名后的导入会与它撞名")
        for occurrence in analysis.occurrences:
            if occurrence.uses_local is None \
                    or not same_definition(occurrence.uses_local, import_binding.symbol):
                continue
            shadow = _innermost_binding(analysis, occurrence.span.start, new_name)
            if shadow is not None and not same_definition(shadow.symbol,
                                                          import_binding.symbol) \
                    and _is_nested_in(shadow, analysis.scope_at(import_binding.span.start)):
                conditions = clash_conditions(analysis, shadow)
                self._public_capture(preview, analysis, shadow, occurrence.span, conditions,
                                     new_name,
                                     f"{analysis.module} 的导入引用会被本地 "
                                     f"{new_name!r} 绑定遮蔽")

    def _public_capture(self, preview: RenamePreview, analysis: ModuleAnalysis,
                        clash: Binding, span: Span, conditions: Tuple[str, ...],
                        new_name: str, message: str) -> None:
        problem = PlanProblem(
            "name-capture", message, analysis.module,
            _position(analysis.text, span.start),
            configuration="&".join(conditions) or None,
            details={"newName": new_name, "span": span.to_dict(),
                     "conflictsWith": clash.to_dict()})
        if any(item.to_dict() == problem.to_dict() for item in preview.captures):
            return
        preview.captures.append(problem)
        preview.ok = False
        self._record_affected(preview, conditions)
        avoidance = self._avoidance(analysis, clash, new_name)
        if avoidance is not None:
            self._add_avoidance(preview, avoidance)
        else:
            self._unavoidable(preview, analysis, clash, span, conditions, new_name)

    def _capture(self, preview: RenamePreview, analysis: ModuleAnalysis, clash: Binding,
                 span: Span, conditions: Tuple[str, ...], new_name: str,
                 message: str) -> None:
        problem = PlanProblem(
            "name-capture", message, analysis.module, _position(analysis.text, span.start),
            configuration="&".join(conditions) or None,
            details={"newName": new_name, "span": span.to_dict(),
                     "conflictsWith": clash.to_dict()})
        if any(item.to_dict() == problem.to_dict() for item in preview.captures):
            return
        preview.captures.append(problem)
        preview.ok = False
        avoidance = self._avoidance(analysis, clash, new_name)
        if avoidance is not None:
            self._add_avoidance(preview, avoidance)
        else:
            self._unavoidable(preview, analysis, clash, span, conditions, new_name)
        self._record_affected(preview, conditions)

    def _unavoidable(self, preview: RenamePreview, analysis: ModuleAnalysis,
                     clash: Binding, span: Span, conditions: Tuple[str, ...],
                     new_name: str) -> None:
        """无法通过改开冲突绑定保住原解释时，明确指出位置与受影响配置。"""
        preview.problems.append(PlanProblem(
            "capture-unavoidable",
            f"{analysis.module} 中的 {clash.name!r} 是公开绑定，改开它会改变公开拼写，"
            f"无法保住原解释",
            analysis.module, _position(analysis.text, span.start),
            configuration="&".join(conditions) or None,
            details={"newName": new_name, "conflictsWith": clash.to_dict(),
                     "public": True}))

    def _add_avoidance(self, preview: RenamePreview, avoidance: Avoidance) -> None:
        key = tuple((edit.module, edit.span.start, edit.new_text) for edit in avoidance.edits)
        if any(tuple((item.module, item.span.start, item.new_text)
                     for item in existing.edits) == key for existing in preview.avoidances):
            return
        preview.avoidances.append(avoidance)

    def _avoidance(self, analysis: ModuleAnalysis, clash: Binding,
                   new_name: str) -> Optional[Avoidance]:
        conditions = clash_conditions(analysis, clash)
        if clash.kind == "import" and not clash.is_alias:
            # 无别名导入无法单独改路径末段（那会指向另一个导出）；给它加别名，
            # 再把本模块的引用改到别名上。
            alternative = _unique_local_name(analysis, clash.span.start, clash.name)
            edits = [Edit(analysis.module, self.project.document_revision(analysis.module),
                          Span(clash.span.end, clash.span.end), "",
                          f" as {alternative}",
                          f"给导入加别名 {alternative!r}，避免与新名字 {new_name!r} 冲突")]
            for span, name in _binding_regions(analysis, clash):
                if span == clash.span:
                    continue
                edits.append(Edit(analysis.module,
                                  self.project.document_revision(analysis.module),
                                  span, name, alternative,
                                  f"把引用改到别名 {alternative!r}"))
            return Avoidance(
                f"先给导入加别名 {alternative!r} 并改开引用，再重新预览 {new_name!r}",
                edits, configuration="&".join(conditions) or None,
                position=_position(analysis.text, clash.span.start))
        if analysis.scope_at(clash.span.start) is None:
            return None
        if _is_public_binding(analysis, clash) and not clash.is_alias:
            # 改开公开绑定会改变公开拼写，不能作为透明规避手段。
            # 但 import ... as 别名本来就是本地拼写，改名是安全的。
            return None
        replacement = _unique_local_name(analysis, clash.span.start, clash.name)
        edits = []
        for span, name in _binding_regions(analysis, clash):
            edits.append(Edit(analysis.module, self.project.document_revision(analysis.module),
                              span, name, replacement,
                              f"把 {name!r} 改开，避免与新名字 {new_name!r} 冲突"))
        if not edits:
            return None
        return Avoidance(
            f"先改开冲突的本地绑定 {clash.name!r}，再重新预览 {new_name!r}",
            edits, configuration="&".join(conditions) or None,
            position=_position(analysis.text, clash.span.start))

    # ------------------------------------------------------ 收尾
    def _finish(self, preview: RenamePreview) -> None:
        if preview.captures or preview.problems:
            preview.ok = False
        # 无论检测阶段是否记录过，都并入每条编辑行上的 when 条件，
        # 保证影响面完整（含只由定义本身引入的配置）。
        affected: Set[str] = set()
        for row in preview.references:
            affected.update(row.conditions)
        rows = {row["switch"]: row for row in preview.affected_configurations}
        for row in self._configuration_rows(affected):
            rows.setdefault(row["switch"], row)
        preview.affected_configurations = sorted(rows.values(),
                                                 key=lambda item: item["switch"])

    def _record_affected(self, preview: RenamePreview, conditions: Iterable[str]) -> None:
        rows = self._configuration_rows(conditions)
        by_switch = {row["switch"]: row for row in preview.affected_configurations}
        for row in rows:
            by_switch.setdefault(row["switch"], row)
        preview.affected_configurations = sorted(by_switch.values(), key=lambda item: item["switch"])

    def _configuration_rows(self, conditions: Iterable[str]) -> List[Dict[str, object]]:
        switches = sorted(set(conditions))
        return [{"switch": switch, "stations": sorted(self.station_switches.get(switch, []))}
                for switch in switches]


# ---------------------------------------------------------- 辅助


def _variant_at(variants: Sequence, offset: int):
    for variant in variants:
        if variant.name_span.start <= offset < variant.name_span.end:
            return variant
    return None


def _occurrence_at(analysis: ModuleAnalysis, offset: int) -> Occurrence:
    if offset < 0 or offset > len(analysis.text):
        raise LanguageServiceError("bad-offset",
                                   f"偏移 {offset} 超出模块 {analysis.module} 的范围")
    for occurrence in analysis.occurrences:
        if occurrence.span.start <= offset < occurrence.span.end:
            return occurrence
    raise LanguageServiceError("no-symbol", f"{analysis.module} 的偏移 {offset} 处没有名称")


def _definition_occurrence(analysis: ModuleAnalysis, symbol: Symbol) -> Optional[Occurrence]:
    for occurrence in analysis.occurrences:
        if occurrence.defines_local is not None \
                and same_definition(occurrence.defines_local, symbol):
            return occurrence
    return None


def _binding_regions(analysis: ModuleAnalysis, binding: Binding) -> List[Tuple[Span, str]]:
    """某个本地绑定需要一起改写的区间与当前拼写：定义处 + 绑定到它的引用。

    ``export 本地名 as 公开名`` 的公开名是另一个 token（公开拼写），改本地名
    时不能碰它；只有 export let 这种定义与公开名同一处的才包含。
    """
    result: List[Tuple[Span, str]] = [(binding.span, binding.name)]
    for occurrence in analysis.occurrences:
        if occurrence.uses_local is None \
                or not same_definition(occurrence.uses_local, binding.symbol):
            continue
        if occurrence.defines_export is not None and occurrence.span != binding.span:
            continue
        if occurrence.span in [span for span, _ in result]:
            continue
        result.append((occurrence.span, occurrence.spelling))
    return result


def _unique_local_name(analysis: ModuleAnalysis, offset: int, name: str) -> str:
    taken = set()
    for scope in analysis.scopes:
        if scope.start <= offset <= scope.end:
            taken.update(scope.bindings)
    candidate = f"{name}_local"
    index = 2
    while candidate in taken:
        candidate = f"{name}_local{index}"
        index += 1
    return candidate


def _is_public_binding(analysis: ModuleAnalysis, binding: Binding) -> bool:
    if binding.exported:
        return True
    for export in analysis.exports.values():
        if export.kind in ("native", "binding") and export.source_symbol is not None \
                and same_definition(export.source_symbol, binding.symbol):
            return True
        if export.kind == "native" and export.public.name == binding.name \
                and export.name_span.start == binding.span.start:
            return True
    return False


def _import_path_conflict(analysis: ModuleAnalysis, new_name: str,
                          conditions: Tuple[str, ...]) -> Optional[Binding]:
    """模块里已有 import 模块.new_name（无别名）：本地名相同，会与新名字撞车。"""
    for binding in analysis.bindings:
        if binding.kind != "import" or binding.import_target is None or binding.is_alias:
            continue
        if binding.import_target.name != new_name:
            continue
        binding_conditions = clash_conditions(analysis, binding)
        if binding_conditions == tuple(conditions):
            return binding
    return None


def _binding_of_symbol(analysis: ModuleAnalysis, symbol: Symbol) -> Optional[Binding]:
    for binding in analysis.bindings:
        if same_definition(binding.symbol, symbol):
            return binding
    return None


def _simulated_binding(analysis: ModuleAnalysis, offset: int, new_name: str,
                       target: Symbol, definition_start: int) -> Optional[Binding]:
    """改名生效后，偏移处的 new_name 会解析到哪个绑定。

    目标的声明作用域覆盖 offset 时，目标自身就是基线绑定；只有严格内层的
    同名绑定才可能遮蔽它。否则按普通最内层作用域解析。
    """
    target_scope = analysis.scope_at(definition_start)
    target_covers = target_scope is not None \
        and target_scope.start <= offset <= target_scope.end
    chosen: Optional[Binding] = None
    chosen_size: Optional[int] = None
    for scope in analysis.scopes:
        if not (scope.start <= offset <= scope.end):
            continue
        size = scope.end - scope.start
        binding = scope.bindings.get(new_name)
        if binding is not None and not same_definition(binding.symbol, target):
            if chosen is None or size < chosen_size:
                chosen, chosen_size = binding, size
        if target_covers and scope is target_scope:
            if chosen is None or size <= chosen_size:
                chosen, chosen_size = _target_pseudo_binding(analysis, target), size
    return chosen


def _target_pseudo_binding(analysis: ModuleAnalysis, target: Symbol) -> Binding:
    binding = _binding_of_symbol(analysis, target)
    if binding is not None:
        return binding
    return Binding(target.name, target.module, Span(target.anchor, target.anchor), "let", target)


def _is_nested_in(binding: Binding, scope) -> bool:
    """绑定的声明作用域是否是给定作用域的真子作用域。"""
    if scope is None:
        return False
    size = _declaring_scope_size(binding)
    return size is not None and size < (scope.end - scope.start)


def _declaring_scope_size(binding: Binding) -> Optional[int]:
    return binding.scope_size


def _innermost_binding(analysis: ModuleAnalysis, offset: int, name: str) -> Optional[Binding]:
    chosen: Optional[Binding] = None
    chosen_size = None
    for scope in analysis.scopes:
        if scope.start <= offset <= scope.end and name in scope.bindings:
            size = scope.end - scope.start
            if chosen_size is None or size < chosen_size:
                chosen, chosen_size = scope.bindings[name], size
    return chosen


def clash_conditions(analysis: ModuleAnalysis, binding: Binding) -> Tuple[str, ...]:
    if binding.conditions:
        return binding.conditions
    for occurrence in analysis.occurrences:
        if occurrence.defines_local is not None and same_definition(occurrence.defines_local,
                                                                   binding.symbol):
            return occurrence.conditions
    return ()


def _is_exported_native(project: Project, analysis: ModuleAnalysis, symbol: Symbol) -> bool:
    for export in analysis.exports.values():
        if export.kind == "native" and export.public.name == symbol.name:
            return True
    return False


def _avoid_local_collision(analysis: ModuleAnalysis, definition: Occurrence,
                           desired: str) -> str:
    scope = analysis.scope_at(definition.span.start)
    if scope is None:
        return desired
    existing = scope.bindings.get(desired)
    if existing is None or same_definition(existing.symbol, definition.defines_local):
        return desired
    # 与用户已用的名字冲突时不要静默改名：保留期望名，由捕获检测报告，
    # 除非调用方显式允许自动避让。这里原样返回并依靠 capture 提示。
    return desired


def valid_identifier(name: str) -> bool:
    return bool(name) and (name[0].isalpha() or name[0] == "_") \
        and all(character.isalnum() or character == "_" for character in name) \
        and name not in syntax.KEYWORDS


def _position(text: str, offset: int) -> Position:
    return SourceText(text).position(offset)


__all__ = ["Rename", "RenamePreview", "ReferenceRow", "Avoidance",
           "valid_identifier", "same_definition"]
