"""公开入口的兼容交接。

旧脚本仍用旧拼写调用时，同一个导出必须留一个“合格”的兼容入口：
它必须真的指向同一个值，且不能被同一模块里另一个定义抢占，也不能依赖
目标站点尚未接受的名称。

判定依据全部来自记录，而不是“规程能编译”：
* ``installed``：每个站点已部署的版本与已实际接受的名称；
* ``acceptedAliases``：接收端确认接受过的拼写（升级完成凭据）；
* ``configurations``：站点生效的配置开关。
"""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Dict, List, Optional

from .analysis import Symbol
from .values import EvaluationError, Value
from .workspace import Project


@dataclass
class AliasCheck:
    module: str
    public: str
    kind: str  # native / binding / reexport
    qualified: bool  # 是否是“模块.导出”这样的限定入口
    points_to: Optional[str]  # 最终值的定义显示名
    value: Optional[str]
    value_error: Optional[Dict[str, str]] = None
    acceptable: bool = True
    reason: Optional[str] = None
    problems: List[Dict[str, object]] = field(default_factory=list)

    def to_dict(self) -> Dict[str, object]:
        value: Dict[str, object] = {
            "module": self.module,
            "public": self.public,
            "kind": self.kind,
            "qualified": self.qualified,
            "pointsTo": self.points_to,
            "value": self.value,
            "acceptable": self.acceptable,
        }
        if self.value_error is not None:
            value["valueError"] = self.value_error
        if self.reason is not None:
            value["reason"] = self.reason
        if self.problems:
            value["problems"] = self.problems
        return value


@dataclass
class CompatReport:
    old_name: str
    new_name: str
    accepted_by_all: bool
    acknowledged_stations: List[str]
    pending_stations: List[Dict[str, object]]
    accepted_names: List[str]
    aliases: List[AliasCheck]
    can_retire: bool
    problems: List[Dict[str, object]]
    value_before: Optional[str] = None
    value_after: Optional[str] = None
    entry_exists: bool = True
    entry: Optional[Dict[str, object]] = None

    def to_dict(self) -> Dict[str, object]:
        return {
            "oldName": self.old_name,
            "newName": self.new_name,
            "acceptedByAll": self.accepted_by_all,
            "acknowledgedStations": self.acknowledged_stations,
            "pendingStations": self.pending_stations,
            "acceptedNames": self.accepted_names,
            "aliases": [alias.to_dict() for alias in self.aliases],
            "canRetireOldName": self.can_retire,
            "problems": self.problems,
            "valueBefore": self.value_before,
            "valueAfter": self.value_after,
            "entryExists": self.entry_exists,
            "entry": self.entry,
        }


class Compatibility:
    def __init__(self, project: Project, records: Dict[str, object]) -> None:
        self.project = project
        self.records = records
        self.configurations = records.get("configurations", [])
        self.installed = records.get("installed", [])
        self.rename_record = records.get("rename", {})

    # 站点 ---------------------------------------------------------
    def station_switch(self, station: str) -> Optional[str]:
        for item in self.configurations:
            if item.get("station") == station:
                return item.get("switch")
        return None

    def station_switches(self) -> Dict[str, List[str]]:
        mapping: Dict[str, List[str]] = {}
        for item in self.configurations:
            mapping.setdefault(item.get("switch"), []).append(item.get("station"))
        return mapping

    def installed_for(self, station: str) -> List[Dict[str, object]]:
        return [item for item in self.installed if item.get("station") == station]

    def acknowledged_stations(self, alias: str) -> List[str]:
        """已由最新安装记录确认接受该拼写的站点。

        较旧版本的确认不算数：站点可能已重新部署，当前版本未必接受该名称。
        """
        by_station: Dict[str, List[Dict[str, object]]] = {}
        for item in self.installed:
            by_station.setdefault(item.get("station"), []).append(item)
        result = []
        for station, items in by_station.items():
            newest = max(item.get("revision", 0) for item in items)
            if any(item.get("revision", 0) == newest
                   and item.get("state") == "confirmed"
                   and alias in item.get("acceptedAliases", []) for item in items):
                result.append(station)
        return sorted(result)

    def pending_stations(self) -> List[Dict[str, object]]:
        result = []
        by_station: Dict[str, List[Dict[str, object]]] = {}
        for item in self.installed:
            by_station.setdefault(item.get("station"), []).append(item)
        newest_items = [max(items, key=lambda item: item.get("revision", 0))
                        for items in by_station.values()]
        for item in newest_items:
            if item.get("state") == "confirmed":
                continue
            result.append({
                "station": item.get("station"),
                "revision": item.get("revision"),
                "state": item.get("state"),
                "acceptedAliases": item.get("acceptedAliases", []),
                "reason": "站点尚未确认升级到含新名称的版本",
            })
        return result

    # 入口检查 -----------------------------------------------------
    def check_aliases(self, module: str, name: str, expected_value: Optional[Value],
                      switch: Optional[str] = None) -> List[AliasCheck]:
        analysis = self.project.analysis(module)
        program = self.project.program()
        checks: List[AliasCheck] = []
        for alias, export in sorted(analysis.exports.items()):
            definition, code = program.resolve_export(module, alias)
            check = AliasCheck(
                module=module, public=alias, kind=export.kind,
                qualified=True,
                points_to=f"{definition.module}.{definition.name}" if definition else None,
                value=None)
            if export.duplicate:
                check.acceptable = False
                check.reason = "duplicate-export"
                check.problems.append({
                    "code": "duplicate-public-entry",
                    "message": f"{module} 中 {alias!r} 有多个公开定义，无法承诺兼容",
                    "module": module,
                    "span": export.name_span.to_dict(),
                })
            if definition is None:
                check.acceptable = False
                check.reason = check.reason or code
            else:
                try:
                    value = program.evaluate(export.public, switch or "early")
                    check.value = value.literal
                    if expected_value is not None and value.value != expected_value.value:
                        check.acceptable = False
                        check.reason = "value-mismatch"
                        check.problems.append({
                            "code": "value-mismatch",
                            "message": f"入口 {module}.{alias} 的值 {value.literal!r} "
                                       f"与目标值 {expected_value.literal!r} 不同",
                            "module": module,
                        })
                except EvaluationError as error:
                    check.value_error = {"code": error.code, "message": error.message}
                    if error.code in ("duplicate-export", "inactive-configuration"):
                        check.acceptable = False
                        check.reason = error.code
            checks.append(check)
        return checks

    def alias_entry(self, module: str, old_name: str, new_name: str,
                    target_symbol: Optional[Symbol], value_before: Optional[Value]) -> AliasCheck:
        """新公开名入口是否还能让旧拼写拿到同一个值。"""
        analysis = self.project.analysis(module)
        export = analysis.exports.get(new_name)
        if export is None:
            return AliasCheck(module, new_name, "missing", True, None, None,
                              acceptable=False, reason="missing-new-public-name",
                              problems=[{"code": "missing-new-public-name",
                                         "message": f"模块 {module} 没有公开名 {new_name!r}"}])
        check = AliasCheck(module, new_name, export.kind, True,
                           f"{target_symbol.module}.{target_symbol.name}" if target_symbol else None,
                           None)
        if export.duplicate:
            check.acceptable = False
            check.reason = "duplicate-export"
            check.problems.append({"code": "duplicate-public-entry",
                                   "message": f"{module}.{new_name} 有多个公开定义，"
                                              f"不能继续承诺兼容",
                                   "module": module,
                                   "span": export.name_span.to_dict()})
        try:
            value = self.project.program().evaluate(export.public)
            check.value = value.literal
            if value_before is not None and value.value != value_before.value:
                check.acceptable = False
                check.reason = "value-mismatch"
        except EvaluationError as error:
            check.value_error = {"code": error.code, "message": error.message}
            check.acceptable = False
            check.reason = error.code
        return check

    # 报告 ---------------------------------------------------------
    def report(self, module: str, old_name: str, new_name: str,
               switch: Optional[str] = None, *,
               value_before: Optional[Value] = None,
               target: Optional[Symbol] = None) -> CompatReport:
        program = self.project.program()
        analysis = self.project.analysis(module)
        old_export = analysis.exports.get(old_name)
        problems: List[Dict[str, object]] = []
        value_after: Optional[Value] = None
        if old_export is not None and value_before is None:
            try:
                value_before = program.evaluate(old_export.public)
            except EvaluationError as error:
                problems.append({"code": error.code, "message": error.message,
                                 "module": module})
        if old_export is not None and target is None:
            target, _code = program.resolve_export(module, old_name)
        aliases = self.check_aliases(module, new_name, value_before, switch)
        new_export = analysis.exports.get(new_name)
        entry_exists = new_export is not None
        if new_export is not None:
            try:
                value_after = program.evaluate(new_export.public)
            except EvaluationError as error:
                problems.append({"code": error.code, "message": error.message,
                                 "module": module})
        elif old_export is not None:
            # 改名尚未应用：按“改名会保留同一个值”给出预判。
            value_after = value_before
        else:
            problems.append({"code": "missing-new-public-name",
                             "message": f"{module} 既没有旧名 {old_name!r} "
                                        f"也没有新名 {new_name!r}"})
        # 两个不同定义抢占同名入口：不能继续承诺兼容
        entry = self.entry_check(module, old_name, new_name)
        for item in entry["problems"]:
            if item["code"] not in {existing.get("code") for existing in problems}:
                problems.append(item)
        accepted_names = sorted({alias for item in self.installed
                                 for alias in item.get("acceptedAliases", [])})
        acknowledged = self.acknowledged_stations(new_name)
        pending = self.pending_stations()
        all_stations = sorted({item.get("station") for item in self.installed})
        accepted_by_all = bool(all_stations) and set(all_stations) <= set(acknowledged)
        new_ok = (new_export is not None or old_export is not None) \
            and (new_export is None or not new_export.duplicate) \
            and value_after is not None
        if value_before is not None and value_after is not None \
                and value_before.value != value_after.value:
            new_ok = False
            problems.append({"code": "value-changed",
                             "message": f"新公开名 {module}.{new_name} 的值与旧名不同"})
        can_retire = accepted_by_all and new_ok and not pending and not problems
        if not accepted_by_all:
            problems.append({
                "code": "unacknowledged-stations",
                "message": "仍有站点未确认接受新名称，旧名不能撤下",
                "stations": pending,
            })
        if target is not None and new_export is not None:
            new_target, _ = program.resolve_export(module, new_name)
            if new_target is not None and (new_target.module != target.module
                                           or new_target.anchor != target.anchor):
                problems.append({
                    "code": "different-definition",
                    "message": f"{module}.{new_name} 指向与旧名不同的定义",
                    "oldDefinition": target.to_dict(),
                    "newDefinition": new_target.to_dict(),
                })
                new_ok = False
                can_retire = False
        report = CompatReport(
            old_name=old_name, new_name=new_name, accepted_by_all=accepted_by_all,
            acknowledged_stations=acknowledged, pending_stations=pending,
            accepted_names=accepted_names, aliases=aliases, can_retire=can_retire,
            problems=problems,
            value_before=value_before.literal if value_before else None,
            value_after=value_after.literal if value_after else None)
        report.entry_exists = entry_exists  # type: ignore[attr-defined]
        return report

    def entry_check(self, module: str, old_name: str, new_name: str) -> Dict[str, object]:
        """兼容入口本身是否合格：同一模块里是否有另一个定义抢占新入口名。"""
        analysis = self.project.analysis(module)
        problems: List[Dict[str, object]] = []
        old_export = analysis.exports.get(old_name)
        new_export = analysis.exports.get(new_name)
        with_same_name = [export for export in analysis.exports.values()
                          if export.name == new_name]
        # 同一模块里两个不同名字的入口若最终指向不同定义，旧拼写无法靠
        # 单独一个新名保住原解释。
        old_target = None
        new_target = None
        if new_export is not None and new_export.duplicate:
            problems.append({"code": "duplicate-public-entry",
                             "message": f"{module}.{new_name} 有多个公开定义，"
                                        f"不能继续承诺兼容",
                             "module": module,
                             "span": new_export.name_span.to_dict()})
        if old_export is not None and old_export.source_ref is not None:
            old_target, _ = self.project.program().resolve_export(
                old_export.source_ref.module, old_export.source_ref.name)
        elif old_export is not None:
            old_target, _ = self.project.program().resolve_export(module, old_name)
        if new_export is not None and new_export.source_ref is not None:
            new_target, _ = self.project.program().resolve_export(
                new_export.source_ref.module, new_export.source_ref.name)
        elif new_export is not None:
            new_target, _ = self.project.program().resolve_export(module, new_name)
        if old_target is not None and new_target is not None \
                and (old_target.module, old_target.anchor) != (new_target.module,
                                                               new_target.anchor):
            problems.append({"code": "different-definition",
                             "message": f"{module}.{old_name} 与 {module}.{new_name} "
                                        f"指向不同定义，无法用同名入口兼容",
                             "module": module,
                             "oldDefinition": old_target.to_dict(),
                             "newDefinition": new_target.to_dict()})
        by_kind = {export.kind for export in with_same_name}
        return {
            "ok": not problems,
            "existingEntry": old_export.to_dict() if old_export is not None else None,
            "newEntry": new_export.to_dict() if new_export is not None else None,
            "names": len(with_same_name),
            "problems": problems,
        }


__all__ = ["Compatibility", "CompatReport", "AliasCheck"]
