"""兼容入口的提供、旧名撤下与站点导出审计。

原则
----
* “能编译”不等于可以删除旧接口名：撤下旧名前必须看到每个接收端站点
  的升级完成凭据（``state == confirmed`` 且已接受新名称）。
* 兼容入口必须真的合格：指向同一个值，且不能由两个不同定义抢占同名入口。
* 每个站点实际用到的导出名称都要逐一核对，并说明无法改名/无法撤下的确切原因。
"""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Dict, List, Optional, Sequence, Tuple

from .analysis import ExportInfo
from .compat import AliasCheck, Compatibility
from .diagnostics import Edit, PlanProblem, Position, Span, SourceText
from .values import EvaluationError, Value, render_value
from .workspace import Project


@dataclass
class AliasPlan:
    ok: bool
    module: Optional[str] = None
    old_name: Optional[str] = None
    new_name: Optional[str] = None
    edits: List[Edit] = field(default_factory=list)
    checks: List[AliasCheck] = field(default_factory=list)
    problems: List[PlanProblem] = field(default_factory=list)
    value: Optional[str] = None
    points_to: Optional[str] = None

    def to_dict(self) -> Dict[str, object]:
        return {
            "ok": self.ok,
            "module": self.module,
            "oldName": self.old_name,
            "newName": self.new_name,
            "edits": [edit.to_dict() for edit in self.edits],
            "checks": [check.to_dict() for check in self.checks],
            "problems": [problem.to_dict() for problem in self.problems],
            "value": self.value,
            "pointsTo": self.points_to,
        }


@dataclass
class RetirementDecision:
    ok: bool
    module: str
    old_name: str
    new_name: str
    can_retire: bool
    edits: List[Edit] = field(default_factory=list)
    acknowledged_stations: List[str] = field(default_factory=list)
    pending: List[Dict[str, object]] = field(default_factory=list)
    problems: List[PlanProblem] = field(default_factory=list)
    affected_configurations: List[Dict[str, object]] = field(default_factory=list)

    def to_dict(self) -> Dict[str, object]:
        return {
            "ok": self.ok,
            "module": self.module,
            "oldName": self.old_name,
            "newName": self.new_name,
            "canRetire": self.can_retire,
            "edits": [edit.to_dict() for edit in self.edits],
            "acknowledgedStations": self.acknowledged_stations,
            "pendingStations": self.pending,
            "problems": [problem.to_dict() for problem in self.problems],
            "affectedConfigurations": self.affected_configurations,
        }


@dataclass
class StationAudit:
    station: str
    switch: Optional[str]
    installed_revision: Optional[int]
    state: Optional[str]
    names: List[Dict[str, object]]
    ok: bool

    def to_dict(self) -> Dict[str, object]:
        return {
            "station": self.station,
            "switch": self.switch,
            "installedRevision": self.installed_revision,
            "state": self.state,
            "names": self.names,
            "ok": self.ok,
        }


class Handoff:
    def __init__(self, project: Project, records: Dict[str, object]) -> None:
        self.project = project
        self.records = records
        self.compat = Compatibility(project, records)
        self.station_switches = self.compat.station_switches()

    # -------------------------------------------------- 提供兼容入口
    def provide_alias(self, module: str, old_name: str, new_name: str, *,
                      baseline_value: Optional[str] = None) -> AliasPlan:
        """在 ``module`` 里加入 ``reexport module.new as old``，让旧拼写继续可用。

        若同模块已经用另一个定义占用 ``old_name``，或者新名称本身不合格，
        不提供兼容入口，并给出确切原因与位置。
        """
        plan = AliasPlan(ok=True, module=module, old_name=old_name, new_name=new_name)
        analysis = self.project.analysis(module)
        program = self.project.program()
        old_export = analysis.exports.get(old_name)
        new_export = analysis.exports.get(new_name)
        target = None
        expected: Optional[Value] = None
        # 新公开名可以来自本模块，也可以是被旧入口转发的其他模块的公开名。
        forward_target, _code = program.resolve_export(module, old_name) \
            if old_export is not None and old_export.kind == "reexport" else (None, None)
        new_target, new_code = program.resolve_export(
            module, new_name, switch=_first_switch(new_export)) \
            if new_export is not None else (None, None)
        if new_export is None and forward_target is not None and old_export.kind == "reexport" \
                and old_export.source_ref is not None \
                and old_export.source_ref.name == new_name:
            # 旧入口正好转发到 模块.new_name：直接改旧入口的路径末段为新名。
            return self._retarget_alias(plan, analysis, module, old_name, new_name,
                                        old_export, forward_target, baseline_value)
        if new_export is not None:
            target, code = program.resolve_export(module, new_name,
                                                  switch=_first_switch(new_export))
            if target is None:
                plan.problems.append(PlanProblem(
                    code, f"新公开名 {module}.{new_name} 无法解析，不能承诺兼容",
                    module, _pos(analysis.text, new_export.name_span.start)))
            else:
                try:
                    expected = program.evaluate(new_export.public,
                                                _first_switch(new_export))
                    plan.value = expected.literal
                    plan.points_to = f"{target.module}.{target.name}"
                except EvaluationError as error:
                    plan.problems.append(PlanProblem(
                        error.code, f"新公开名 {module}.{new_name} 无法求值：{error.message}",
                        module, _pos(analysis.text, new_export.name_span.start)))
        elif old_export is not None and old_name == new_name:
            plan.problems.append(PlanProblem(
                "same-name", "新旧名称相同，无需兼容入口", module))
        else:
            plan.problems.append(PlanProblem(
                "missing-new-public-name",
                f"模块 {module} 没有公开名 {new_name!r}；改名尚未应用？",
                module, _pos(analysis.text, 0)))
        if baseline_value is not None and expected is not None \
                and render_value(expected.value) != baseline_value:
            plan.problems.append(PlanProblem(
                "value-changed",
                f"新公开名的值 {expected.literal!r} 与改名前的 {baseline_value!r} 不同",
                module))
        # 同名入口被另一个定义占用：不能继续承诺兼容
        if old_export is not None:
            current, code = program.resolve_export(module, old_name,
                                                   switch=_first_switch(old_export))
            if old_export.duplicate:
                plan.problems.append(PlanProblem(
                    "duplicate-public-entry",
                    f"{module} 中 {old_name!r} 有多个公开定义，不能继续承诺兼容",
                    module, _pos(analysis.text, old_export.name_span.start)))
            elif current is not None and target is not None \
                    and (current.module, current.anchor) != (target.module, target.anchor):
                plan.problems.append(PlanProblem(
                    "occupied-name",
                    f"{module}.{old_name} 已被另一个定义占用，不能继续承诺兼容",
                    module, _pos(analysis.text, old_export.name_span.start),
                    details={"existingDefinition": current.to_dict(),
                             "wantedDefinition": target.to_dict()}))
            elif current is not None and target is not None:
                # 已有合格兼容入口，重复提供是幂等成功，不再插入语句。
                existing = AliasCheck(module, old_name, old_export.kind, True,
                                      f"{target.module}.{target.name}",
                                      render_value(expected.value) if expected else None,
                                      acceptable=True)
                plan.checks.append(existing)
                plan.value = existing.value
                plan.points_to = existing.points_to
                return plan
            else:
                plan.problems.append(PlanProblem(
                    "alias-already-exists",
                    f"{module} 已有公开名 {old_name!r}；请先撤下或改名再重建兼容入口",
                    module, _pos(analysis.text, old_export.name_span.start)))
        if plan.problems:
            plan.ok = False
            return plan
        text = self.project.current_text(module)
        insert_at = _insertion_point(analysis)
        indent = _closing_brace_indent(text, insert_at)
        statement = f"reexport {module}.{new_name} as {old_name}"
        if text[:insert_at].endswith("\n"):
            # '}' 独占一行：插入点在该行行首，沿用 '}' 的缩进。
            new_text = f"{indent}{statement}\n"
        else:
            # 单行模块：先换行，再写语句，结尾续在原有 '}' 之前。
            new_text = f"\n{indent}{statement}"
        plan.edits.append(Edit(module, self.project.document_revision(module),
                               Span(insert_at, insert_at), "", new_text,
                               "为仍使用旧拼写的站点保留合格兼容入口"))
        return plan

    def _retarget_alias(self, plan: AliasPlan, analysis, module: str, old_name: str,
                        new_name: str, old_export, forward_target,
                        baseline_value: Optional[str]) -> AliasPlan:
        """把旧入口的转发目标接到新公开名上。

        优先接到本模块的 new_name；本模块没有该公开名时，接到旧入口原本
        转发到的同一模块的 new_name。
        """
        text = self.project.current_text(module)
        program = self.project.program()
        try:
            value = program.evaluate(old_export.public)
        except EvaluationError as error:
            plan.problems.append(PlanProblem(error.code, error.message, module))
            plan.ok = False
            return plan
        if baseline_value is not None and render_value(value.value) != baseline_value:
            plan.problems.append(PlanProblem(
                "value-changed",
                f"旧入口的值 {value.literal!r} 与基线 {baseline_value!r} 不同", module))
            plan.ok = False
            return plan
        if old_export.duplicate:
            plan.problems.append(PlanProblem(
                "duplicate-public-entry",
                f"{module} 中 {old_name!r} 有多个公开定义，不能继续承诺兼容",
                module, _pos(analysis.text, old_export.name_span.start)))
            plan.ok = False
            return plan
        source_module = module
        if new_name not in analysis.exports:
            source_module = old_export.source_ref.module if old_export.source_ref else module
            if new_name not in self.project.analysis(source_module).exports:
                plan.problems.append(PlanProblem(
                    "missing-new-public-name",
                    f"{source_module} 没有公开名 {new_name!r}；无法把兼容入口改指向它",
                    module, _pos(analysis.text, old_export.name_span.start)))
                plan.ok = False
                return plan
        target, _ = program.resolve_export(source_module, new_name)
        plan.points_to = f"{target.module}.{target.name}" if target else None
        plan.value = value.literal
        path_span, path_text = _reexport_path(analysis, old_export)
        replacement = f"{source_module}.{new_name}"
        plan.edits.append(Edit(module, self.project.document_revision(module),
                               path_span, path_text, replacement,
                               f"把兼容入口 {old_name!r} 的转发目标改指向 "
                               f"{source_module}.{new_name!r}"))
        plan.checks.append(AliasCheck(module, old_name, "reexport", True, plan.points_to,
                                      value.literal, acceptable=True))
        return plan

    # -------------------------------------------------- 撤下旧名
    def retire(self, module: str, old_name: str, new_name: str,
               receipts: Optional[Sequence[Dict[str, object]]] = None) -> RetirementDecision:
        receipts = list(receipts or [])
        decision = RetirementDecision(True, module, old_name, new_name, False)
        analysis = self.project.analysis(module)
        program = self.project.program()
        alias_export = analysis.exports.get(old_name)
        new_export = analysis.exports.get(new_name)
        # 1) 旧名必须只是兼容入口，且指向新定义
        if alias_export is None:
            decision.problems.append(PlanProblem(
                "missing-old-entry", f"{module} 没有旧公开名 {old_name!r}", module))
            decision.ok = False
            return decision
        new_target, code = (program.resolve_export(module, new_name,
                                                   switch=_first_switch(new_export))
                            if new_export else (None, "missing"))
        old_target, old_code = program.resolve_export(
            module, old_name, switch=_first_switch(alias_export))
        # 旧入口也可能直接转发到 其他模块.new_name（本模块没有 new_name 入口）
        forwarded_new = None
        if alias_export.kind == "reexport" and alias_export.source_ref is not None \
                and alias_export.source_ref.name == new_name:
            forwarded_new, forward_code = program.resolve_export(
                alias_export.source_ref.module, new_name)
            if new_target is None and forwarded_new is not None:
                new_target, code = forwarded_new, forward_code
        if new_target is None:
            decision.problems.append(PlanProblem(
                "missing-new-public-name",
                f"{module}.{new_name} 不存在或无法解析（{code}）", module,
                _pos(analysis.text, 0)))
            decision.ok = False
            return decision
        if old_target is None or (old_target.module, old_target.anchor) != \
                (new_target.module, new_target.anchor):
            decision.problems.append(PlanProblem(
                "not-an-alias",
                f"{module}.{old_name} 不是指向 {new_name} 的兼容入口，撤下会改变语义",
                module, _pos(analysis.text, alias_export.name_span.start)))
            decision.ok = False
            return decision
        if alias_export.kind != "reexport":
            decision.problems.append(PlanProblem(
                "not-qualified-alias",
                f"{module}.{old_name} 是同模块定义而非限定兼容入口；撤下前需要单独处理",
                module, _pos(analysis.text, alias_export.name_span.start)))
            decision.ok = False
            return decision
        # 2) 每个接收端站点的升级凭据。
        #    同一站点可能有多条安装记录，只有“最新已部署版本”的确认才算数：
        #    较旧的确认凭据不能替代当前版本。
        applied_receipts = _merge_receipts(self.compat.installed, receipts)
        by_station: Dict[str, List[Dict[str, object]]] = {}
        for item in applied_receipts:
            by_station.setdefault(item.get("station"), []).append(item)
        latest = {station: max(items, key=lambda item: item.get("revision", 0))
                  for station, items in by_station.items()}
        acknowledged = sorted({station for station in by_station
                               if _station_confirmed(by_station[station], new_name)})
        pending = [{"station": station,
                    "revision": item.get("revision"),
                    "state": item.get("state"),
                    "acceptedAliases": item.get("acceptedAliases", []),
                    "reason": _pending_reason(item, new_name)}
                   for station, item in sorted(latest.items())
                   if not _station_confirmed(by_station[station], new_name)]
        all_stations = sorted(by_station)
        decision.acknowledged_stations = acknowledged
        decision.pending = pending
        if not all_stations:
            decision.problems.append(PlanProblem(
                "no-receipts", "没有任何站点的安装凭据，不能撤下旧名", module))
        elif set(all_stations) - set(acknowledged):
            missing = sorted(set(all_stations) - set(acknowledged))
            for item in pending:
                if item["station"] in missing:
                    decision.problems.append(PlanProblem(
                        "unacknowledged-station",
                        f"站点 {item['station']} 尚未确认接受 {new_name!r}：{item['reason']}",
                        module,
                        configuration=self.compat.station_switch(item["station"]),
                        details={"station": item["station"],
                                 "revision": item["revision"],
                                 "state": item["state"],
                                 "acceptedAliases": item["acceptedAliases"]}))
            decision.can_retire = False
        else:
            decision.can_retire = True
        # 3) 撤下后每个站点用到的名称仍要能解析且值不变
        before = None
        try:
            before = program.evaluate(alias_export.public)
        except EvaluationError as error:
            decision.problems.append(PlanProblem(
                error.code, f"兼容入口无法求值：{error.message}", module,
                _pos(analysis.text, alias_export.name_span.start)))
        after_alias = None
        if new_export is not None:
            try:
                after_alias = program.evaluate(new_export.public)
            except EvaluationError as error:
                decision.problems.append(PlanProblem(
                    error.code, f"新公开名无法求值：{error.message}", module,
                    _pos(analysis.text, new_export.name_span.start)))
        elif forwarded_new is not None:
            # 旧入口本身就转发到 其他模块.new_name：撤下它会直接丢掉旧拼写，
            # 只在其他站点已全面接受新拼写且本兼容入口确属冗余时才允许。
            decision.problems.append(PlanProblem(
                "alias-is-forwarder",
                f"{module}.{old_name} 直接转发到 {alias_export.source_ref.module}."
                f"{new_name}，撤下即删除旧拼写入口",
                module, _pos(analysis.text, alias_export.name_span.start)))
        if before is not None and after_alias is not None \
                and before.value != after_alias.value:
            decision.problems.append(PlanProblem(
                "value-mismatch",
                f"旧名与新名的值不同（{before.literal!r} ≠ {after_alias.literal!r}），"
                f"撤下会改变站点行为", module))
            decision.can_retire = False
        # 4) 每个站点的最新记录若仍只接受旧名，必须先拿到新名凭据
        for station, item in sorted(latest.items()):
            if _station_confirmed(by_station[station], new_name):
                continue
            aliases = item.get("acceptedAliases", [])
            if old_name in aliases and new_name not in aliases:
                decision.problems.append(PlanProblem(
                    "old-name-still-accepted",
                    f"站点 {station} 的最新安装记录仍只接受旧名 {old_name!r}",
                    module, configuration=self.compat.station_switch(station),
                    details={"station": station, "installedRevision": item.get("revision"),
                             "state": item.get("state"), "acceptedAliases": aliases}))
                decision.can_retire = False
        decision.affected_configurations = [
            {"switch": self.compat.station_switch(station), "stations": [station]}
            for station in pending]
        if not decision.can_retire:
            decision.ok = False
            return decision
        # 生成删除兼容入口的编辑
        span = _statement_span(analysis, alias_export)
        decision.edits.append(Edit(
            module, self.project.document_revision(module), span,
            self.project.current_text(module)[span.start:span.end], "",
            "所有接收端已确认新名称，撤下旧兼容入口"))
        return decision

    # -------------------------------------------------- 站点导出审计
    def audit(self, baseline: Optional[Dict[str, str]] = None,
              receipts: Optional[Sequence[Dict[str, object]]] = None) -> List[StationAudit]:
        applied = _merge_receipts(self.compat.installed, receipts or [])
        baseline = baseline or {}
        results: List[StationAudit] = []
        for item in applied:
            station = item.get("station", "?")
            names = []
            ok = True
            for alias in item.get("acceptedAliases", []):
                entry = _resolve_station_name(self.project, alias)
                entry["installedRevision"] = item.get("revision")
                if not entry.get("resolved"):
                    ok = False
                expected = baseline.get(alias)
                if expected is not None and entry.get("value") is not None \
                        and entry["value"] != expected:
                    entry["valueMismatch"] = {"expected": expected,
                                              "actual": entry["value"]}
                    ok = False
                names.append(entry)
            results.append(StationAudit(
                station=station,
                switch=self.compat.station_switch(station),
                installed_revision=item.get("revision"),
                state=item.get("state"),
                names=names, ok=ok))
        return results

    def retire_unrenamable_reasons(self, module: str, offset: int,
                                   new_name: str) -> Dict[str, object]:
        """无法改名时给出确切原因：来源是预览中带位置的 problems。"""
        from .rename import Rename
        from .diagnostics import LanguageServiceError
        try:
            preview = Rename(self.project, self.station_switches).preview(
                module, offset, new_name)
        except LanguageServiceError as error:
            return {"ok": False,
                    "reasons": [{"code": error.code, "message": error.message,
                                 "module": module, "position": None,
                                 "configuration": None}]}
        reasons = []
        for problem in preview.problems + preview.captures:
            reasons.append({
                "code": problem.code,
                "message": problem.message,
                "module": problem.module,
                "position": problem.position.to_dict() if problem.position else None,
                "configuration": problem.configuration,
            })
        seen = set()
        for avoidance in preview.avoidances:
            edits = [edit.to_dict() for edit in avoidance.edits]
            key = (avoidance.description, tuple((edit["module"], edit["span"]["start"],
                                                 edit["newText"]) for edit in edits))
            if key in seen:
                continue
            seen.add(key)
            reasons.append({
                "code": "avoidable-with-edits",
                "message": avoidance.description,
                "module": module,
                "position": avoidance.position.to_dict() if avoidance.position else None,
                "configuration": avoidance.configuration,
                "edits": edits,
            })
        return {"ok": preview.ok, "reasons": reasons,
                "affectedConfigurations": preview.affected_configurations}


def _merge_receipts(installed: Sequence[Dict[str, object]],
                    receipts: Sequence[Dict[str, object]]) -> List[Dict[str, object]]:
    """新的升级凭据覆盖同一站点同版本的旧记录。"""
    merged: List[Dict[str, object]] = [dict(item) for item in installed]
    for receipt in receipts:
        station = receipt.get("station")
        revision = receipt.get("revision")
        replaced = False
        for index, item in enumerate(merged):
            if item.get("station") == station and item.get("revision") == revision:
                merged[index] = {**item, **dict(receipt)}
                replaced = True
                break
        if not replaced:
            merged.append(dict(receipt))
    return merged


def _station_confirmed(items: Sequence[Dict[str, object]], new_name: str) -> bool:
    """站点最新已部署版本是否确认接受新名称。

    只有 revision 最高的那些记录算数；较旧版本的确认不能代表当前部署。
    """
    if not items:
        return False
    newest = max(item.get("revision", 0) for item in items)
    return any(item.get("revision", 0) == newest
               and item.get("state") == "confirmed"
               and new_name in item.get("acceptedAliases", []) for item in items)


def _pending_reason(item: Dict[str, object], new_name: str) -> str:
    if item.get("state") != "confirmed":
        return f"状态是 {item.get('state')!r}，尚未确认升级完成"
    return f"已安装记录里没有接受新名称 {new_name!r}"


def _resolve_station_name(project: Project, alias: str) -> Dict[str, object]:
    """把站点记录里的名称解析到导出的实际定义。"""
    program = project.program()
    entry: Dict[str, object] = {"name": alias, "resolved": False}
    if "." in alias:
        module, name = alias.split(".", 1)
        if module not in project.analyses():
            entry["error"] = {"code": "unknown-module", "message": f"找不到模块 {module!r}"}
            return entry
        definition, code = program.resolve_export(module, name)
        if definition is None:
            entry["error"] = {"code": code, "message": f"无法解析 {alias}"}
            return entry
        export = project.analysis(module).exports.get(name)
        try:
            value = program.evaluate(export.public) if export else None
        except EvaluationError as error:
            value = None
            entry["valueError"] = {"code": error.code, "message": error.message}
        entry.update({"resolved": True, "module": module, "public": name,
                      "definition": definition.to_dict(),
                      "value": value.literal if value else None})
        return entry
    matches = []
    for module, analysis in project.analyses().items():
        if alias in analysis.exports:
            definition, code = program.resolve_export(module, alias)
            if definition is not None:
                try:
                    value = program.evaluate(analysis.exports[alias].public)
                    literal = value.literal
                except EvaluationError:
                    literal = None
                matches.append({"module": module, "definition": definition.to_dict(),
                                "value": literal})
    if not matches:
        entry["error"] = {"code": "unknown-export", "message": f"没有模块导出 {alias!r}"}
        return entry
    if len(matches) > 1:
        entry["error"] = {"code": "ambiguous-name",
                          "message": f"多个模块都导出 {alias!r}，站点记录需要写成 模块.{alias}",
                          "matches": matches}
        return entry
    entry.update({"resolved": True, **matches[0]})
    return entry


def _first_switch(export: Optional[ExportInfo]) -> Optional[str]:
    if export is None or not export.conditions:
        return None
    return export.conditions[0]


def _closing_brace_indent(text: str, insert_at: int) -> str:
    """插入语句时采用的缩进：沿用模块内已有语句的缩进。"""
    module_start = text.rfind("module", 0, insert_at)
    indent = ""
    for line in text[module_start:insert_at].splitlines():
        stripped = line.strip()
        if not stripped or stripped.startswith("module") or stripped == "{":
            continue
        current = line[:len(line) - len(line.lstrip(" \t"))]
        if current:
            indent = current
    if indent:
        return indent
    return "    "


def _reexport_path(analysis, export: ExportInfo) -> Tuple[Span, str]:
    """reexport 语句里路径末段的区间与文字。"""
    if export.statement_span is not None:
        start = export.statement_span.start
        end = export.name_span.start
        segment = analysis.text[start:end]
        marker = " as "
        position = segment.rfind(marker)
        if position >= 0:
            target = segment[:position].rstrip()
            for word in ("reexport ", "import "):
                if target.startswith(word):
                    target = target[len(word):]
                    break
            begin = start + segment.find(target) if target else start
            return Span(begin, begin + len(target)), target
    return export.name_span, export.name


def _insertion_point(analysis) -> int:
    """在模块结尾 '}' 前插入，且避开与 '}' 同行的行尾空白。

    行内单行模块 ``module m { ... }``：插入点落在 '}' 前，新增语句通过
    换行独立成行；多行模块且 '}' 独占一行时，插入到该行行首之前。
    """
    text = analysis.text
    close = text.rfind("}", 0, analysis.chunk.end)
    if close < 0:
        return len(text)
    while close > 0 and text[close - 1] in " \t":
        close -= 1
    line_start = text.rfind("\n", 0, close) + 1
    if not text[line_start:close].strip():
        return line_start
    return close


def _statement_span(analysis, export: ExportInfo) -> Span:
    if export.statement_span is not None:
        span = export.statement_span
    else:
        span = export.name_span
    text = analysis.text
    start = span.start
    line_start = text.rfind("\n", 0, start) + 1
    end = span.end
    while end < len(text) and text[end] in " \t":
        end += 1
    if text[line_start:start].strip() == "" and end < len(text) and text[end] == "\n":
        # 独占一行：连同行首缩进与行尾换行一起删。
        return Span(line_start, end + 1)
    return Span(span.start, end)


def _pos(text: str, offset: int) -> Position:
    return SourceText(text).position(offset)


__all__ = ["Handoff", "AliasPlan", "RetirementDecision", "StationAudit"]
