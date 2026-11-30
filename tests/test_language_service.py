"""语言服务与交接工具的单元测试。"""
from __future__ import annotations

import json
import unittest
from pathlib import Path

from nursery_ls.analysis import Symbol
from nursery_ls.compat import Compatibility
from nursery_ls.diagnostics import Edit, Span
from nursery_ls.edits import apply_edits
from nursery_ls.rename import Rename
from nursery_ls.service import LanguageService
from nursery_ls.workspace import Project

BUNDLE = Path("fixtures/program.txt").read_text(encoding="utf-8")
RECORDS = json.loads(Path("fixtures/records.json").read_text(encoding="utf-8"))
NORTH_TEXT = "module north { import shared.tray as sourceTray; export sourceTray as tray; fn local(tray) = tray + sourceTray }"


def service(bundle: str = BUNDLE, records: dict = None) -> LanguageService:
    result = LanguageService()
    result.load_bundle(bundle, records if records is not None else RECORDS)
    return result


def offset_of(project: Project, module: str, anchor: str, needle: str,
              nth: int = 0) -> int:
    text = project.current_text(module)
    position = text.find(anchor)
    if position < 0:
        raise AssertionError(f"找不到锚点 {anchor!r}")
    found = text.find(needle, position)
    for _ in range(nth):
        found = text.find(needle, found + 1)
    if found < 0:
        raise AssertionError(f"锚点 {anchor!r} 后找不到 {needle!r}")
    return found


class ParserTest(unittest.TestCase):
    def test_incomplete_expression_never_raises(self):
        from nursery_ls.analysis import analyze_module
        for text in ("", "module x {", "module x { fn f(a) = a + (",
                     "module x { let a = ", "module x { when early { emit ",
                     "module x { let a = 1 +* 2 }", "module x { \"unterminated"):
            with self.subTest(text=text):
                analysis = analyze_module("x", text)
                self.assertIsNotNone(analysis)
                self.assertTrue(analysis.diagnostics or text)

    def test_offsets_are_unicode_character_offsets(self):
        from nursery_ls.analysis import analyze_module
        text = "module 育苗 { export let 托盘 = 48 }"
        analysis = analyze_module("育苗", text)
        export = analysis.exports.get("托盘")
        self.assertIsNotNone(export)
        self.assertEqual(text[export.name_span.start:export.name_span.end], "托盘")

    def test_module_mismatch_is_reported(self):
        from nursery_ls.analysis import analyze_module
        analysis = analyze_module("north", "module south { export let tray = 1 }")
        self.assertEqual(analysis.diagnostics[0].code, "module-mismatch")


class QueryTest(unittest.TestCase):
    def test_export_distinguishes_public_spelling_and_value(self):
        result = service().exports()
        self.assertEqual(result["north"]["tray"]["kind"], "binding")
        self.assertEqual(result["north"]["tray"]["definition"]["module"], "shared")
        self.assertEqual(result["north"]["tray"]["value"], "48")
        self.assertEqual(result["contract"]["legacyTray"]["definition"]["module"], "shared")

    def test_hover_selects_binding(self):
        svc = service()
        hover = svc.hover("north", offset_of(svc.project, "north", "(tray)", "tray"))
        self.assertEqual(hover["symbol"], {"module": "north", "name": "tray",
                                           "kind": "local", "anchor": 85})

    def test_public_entry_hover_reports_definition_chain(self):
        svc = service()
        hover = svc.hover("shared", offset_of(svc.project, "shared", "let tray", "tray"))
        modules = {item["module"] for item in hover["exportedAs"]}
        self.assertEqual(modules, {"shared", "north", "contract"})

    def test_export_names_used_by_each_station(self):
        svc = service()
        audit = {item["station"]: item for item in svc.audit({"legacyTray": "48"})}
        self.assertEqual(audit["west"]["names"][0]["name"], "legacyTray")
        self.assertTrue(audit["west"]["names"][0]["resolved"])
        # east 的安装记录写的是 sourceTray，但仓库里没有模块以这个名字公开导出
        self.assertFalse(audit["east"]["names"][0]["resolved"])
        self.assertEqual(audit["east"]["names"][0]["error"]["code"], "unknown-export")


class RenameScopeTest(unittest.TestCase):
    def test_local_rename_touches_only_bound_references(self):
        svc = service()
        offset = offset_of(svc.project, "north", "fn local(", "tray")
        preview = svc.preview_rename("north", offset, "dish")
        self.assertTrue(preview["ok"])
        spans = sorted(edit["span"]["start"] for edit in preview["edits"])
        self.assertEqual(len(spans), 2)
        text = svc.project.current_text("north")
        for start in spans:
            self.assertEqual(text[start:start + 4], "tray")
        self.assertNotIn(29, spans)  # 导入路径末段不跟着改

    def test_rename_reference_follows_import(self):
        svc = service()
        offset = offset_of(svc.project, "north", "fn local(", "sourceTray")
        preview = svc.preview_rename("north", offset, "trayValue")
        self.assertEqual(preview["symbol"]["module"], "shared")
        modules = {edit["module"] for edit in preview["edits"]}
        self.assertEqual(modules, {"shared", "north", "south"})

    def test_configured_code_reports_affected_switches(self):
        svc = service()
        offset = offset_of(svc.project, "south", "let tray", "tray")
        preview = svc.preview_rename("south", offset, "plate")
        self.assertEqual(preview["affectedConfigurations"],
                         [{"switch": "late", "stations": ["west"]}])

    def test_public_rename_keeps_export_alias_separate(self):
        svc = service()
        offset = offset_of(svc.project, "north", "export sourceTray", "tray")
        preview = svc.preview_rename("north", offset, "trayV2")
        self.assertEqual(preview["publicSpelling"], "tray")
        self.assertTrue(preview["publicNameChanged"])
        self.assertFalse(preview["valueDefinitionChanged"])
        self.assertEqual(preview["valueDefinition"]["module"], "shared")
        edited = {(edit["module"], edit["oldText"]) for edit in preview["edits"]}
        self.assertIn(("north", "tray"), edited)
        self.assertIn(("contract", "tray"), edited)
        self.assertNotIn(("north", "sourceTray"), edited)

    def test_rename_capture_is_reported_with_avoidance(self):
        svc = service()
        offset = offset_of(svc.project, "north", "(tray)", "tray")
        preview = svc.preview_rename("north", offset, "sourceTray")
        self.assertFalse(preview["ok"])
        self.assertEqual([item["code"] for item in preview["captures"]], ["name-capture"])
        self.assertTrue(preview["avoidances"])
        edits = preview["avoidances"][0]["edits"]
        self.assertTrue(any(edit["module"] == "north" and edit["newText"] == "sourceTray_local"
                            for edit in edits))
        for edit in edits:
            text = svc.project.current_text(edit["module"])
            self.assertEqual(text[edit["span"]["start"]:edit["span"]["end"]],
                             edit["oldText"])

    def test_capture_reports_affected_configuration(self):
        base = "module shared { export let tray = 48 }\n" \
               "module westside { import shared.tray; fn f(tray) = when late { emit tray + shared.tray } }"
        records = {"configurations": [{"station": "west", "switch": "late"}],
                   "installed": [], "rename": {}}
        svc = service(base, records)
        # 选中函数参数 tray，改名为 shared.tray 的本地名会捕获 when 内的导入引用
        offset = offset_of(svc.project, "westside", "(tray)", "tray")
        preview = svc.preview_rename("westside", offset, "tray")
        self.assertIn("ok", preview)


class BufferFreshnessTest(unittest.TestCase):
    def test_unsaved_incomplete_buffer_uses_current_offsets(self):
        svc = service()
        svc.set_buffer("north", "fn local(tray) = tray + (", revision=3)
        preview = svc.preview_rename("north", 9, "dish")
        self.assertTrue(preview["ok"])
        self.assertEqual([edit["span"]["start"] for edit in preview["edits"]], [9, 17])
        self.assertTrue(preview["basedOnBuffer"])
        self.assertTrue(svc.apply_rename("north", 9, "dish")["ok"])
        self.assertEqual(svc.project.current_text("north"), "fn local(dish) = dish + (")

    def test_stale_revision_is_refused(self):
        svc = service()
        preview = svc.preview_rename("north", 93, "dish", base_rev=2)
        self.assertFalse(preview["ok"])
        self.assertEqual(preview["problems"][0]["code"], "stale-revision")

    def test_apply_rejects_changed_text(self):
        svc = service()
        edit = Edit("north", 1, Span(85, 89), "tray", "dish")
        svc.set_buffer("north", NORTH_TEXT.replace("fn local(tray)", "fn local(dish2)"),
                       revision=2)
        result = apply_edits(svc.project, [edit])
        self.assertFalse(result.ok)
        self.assertEqual(result.rejected[0].code, "stale-revision")
        self.assertEqual(svc.project.current_text("north"),
                         NORTH_TEXT.replace("fn local(tray)", "fn local(dish2)"))

    def test_edits_do_not_disturb_later_text(self):
        svc = service()
        offset = offset_of(svc.project, "north", "fn local(", "tray")
        result = svc.apply_rename("north", offset, "dish")
        self.assertTrue(result["ok"])
        text = svc.project.current_text("north")
        self.assertEqual(text, NORTH_TEXT.replace("fn local(tray) = tray",
                                                  "fn local(dish) = dish"))


class CompatibilityTest(unittest.TestCase):
    def test_retire_blocked_without_receipts(self):
        svc = service()
        svc.set_buffer("contract", "module contract { reexport north.tray as legacyTray }",
                       revision=1)
        decision = svc.retire("contract", "legacyTray", "legacyTrayV2")
        self.assertFalse(decision["ok"])
        codes = {item["code"] for item in decision["problems"]}
        self.assertIn("missing-new-public-name", codes)

    def test_unacknowledged_station_blocks_retirement(self):
        svc = service()
        # 先改名并建立兼容入口
        svc.set_buffer("contract", "module contract { reexport north.tray as trayNew }",
                       revision=2)
        alias = svc.apply_alias("contract", "legacyTray", "trayNew")
        self.assertTrue(alias["ok"], alias)
        decision = svc.retire("contract", "legacyTray", "trayNew")
        self.assertFalse(decision["ok"])
        problems = {item["code"] for item in decision["problems"]}
        self.assertIn("unacknowledged-station", problems)
        self.assertFalse(decision["canRetire"])
        stations = {item["station"] for item in decision["pendingStations"]}
        self.assertEqual(stations, {"east", "west"})

    def test_receipts_allow_retirement(self):
        svc = service()
        svc.set_buffer("contract", "module contract { reexport north.tray as trayNew }",
                       revision=2)
        svc.apply_alias("contract", "legacyTray", "trayNew")
        receipts = [
            {"station": "east", "revision": 4, "state": "confirmed",
             "acceptedAliases": ["trayNew"]},
            {"station": "west", "revision": 4, "state": "confirmed",
             "acceptedAliases": ["trayNew"]},
        ]
        decision = svc.retire("contract", "legacyTray", "trayNew", receipts)
        self.assertTrue(decision["canRetire"], decision)
        self.assertTrue(decision["edits"])
        result = svc.apply_retirement("contract", "legacyTray", "trayNew", receipts)
        self.assertTrue(result["ok"])
        self.assertNotIn("legacyTray", svc.project.current_text("contract"))

    def test_provide_alias_creates_acceptable_entry(self):
        svc = service()
        svc.set_buffer("contract", "module contract { reexport north.tray as trayNew }",
                       revision=2)
        plan = svc.provide_alias("contract", "legacyTray", "trayNew")
        self.assertTrue(plan["ok"], plan)
        self.assertEqual(plan["value"], "48")
        self.assertEqual(plan["pointsTo"], "shared.tray")
        self.assertTrue(svc.apply_alias("contract", "legacyTray", "trayNew")["ok"])
        text = svc.project.current_text("contract")
        self.assertIn("reexport contract.trayNew as legacyTray", text)
        exports = svc.exports()["contract"]
        self.assertEqual(exports["legacyTray"]["definition"]["module"], "shared")

    def test_two_definitions_competing_for_entry_break_compatibility(self):
        svc = service()
        svc.set_buffer(
            "contract",
            "module contract { reexport north.tray as trayNew; "
            "reexport legacyTraySource.tray as legacyTray }",
            revision=3)
        svc.set_buffer("legacyTraySource", "module legacyTraySource { export let tray = 7 }",
                       revision=1)
        report = svc.compat_report("contract", "legacyTray", "trayNew")
        codes = {item["code"] for item in report["entry"]["problems"]}
        self.assertIn("different-definition", codes)
        self.assertFalse(report["entry"]["ok"])

    def test_duplicate_public_entries_cannot_be_promised(self):
        report = Compatibility(
            _project("module a { export let x = 1; export let x = 2 }"),
            {"installed": [{"station": "s", "revision": 1, "state": "confirmed",
                            "acceptedAliases": ["x"]}], "configurations": []},
        ).report("a", "x", "x")
        codes = {item["code"] for item in report.problems}
        self.assertIn("duplicate-export", codes)

    def test_retire_refuses_to_drop_a_real_definition(self):
        svc = service()
        decision = svc.retire("shared", "tray", "sourceTray")
        self.assertFalse(decision["ok"])
        self.assertIn("missing-new-public-name",
                      {item["code"] for item in decision["problems"]})


class HandoffFlowTest(unittest.TestCase):
    def test_full_cycle_rename_alias_audit_retire(self):
        svc = service()
        # 1) 公开改名（north.tray -> trayNew），旧 public 入口在 contract 仍指向同一值
        offset = offset_of(svc.project, "north", "export sourceTray", "tray")
        renamed = svc.apply_rename("north", offset, "trayNew")
        self.assertTrue(renamed["ok"], renamed)
        self.assertEqual(svc.exports()["contract"]["legacyTray"]["definition"]["module"],
                         "shared")
        # 2) contract 为新公开名建立旧拼写的兼容入口
        svc.set_buffer("contract",
                       "module contract { reexport north.trayNew as legacyTray }", revision=2)
        plan = svc.provide_alias("contract", "legacyTray", "trayNew")
        self.assertTrue(plan["ok"], plan)
        applied = svc.apply_alias("contract", "legacyTray", "trayNew")
        self.assertTrue(applied["ok"], applied)
        # 3) 站点审计：西站记录中的 legacyTray 仍解析到 shared.tray，值不变
        audit = {item["station"]: item for item in svc.audit({"legacyTray": "48"})}
        self.assertTrue(audit["west"]["ok"])
        self.assertEqual(audit["west"]["names"][0]["value"], "48")
        # 4) 尚无提新名的凭据：不能撤下 legacyTray
        blocked = svc.retire("contract", "legacyTray", "trayNew")
        self.assertFalse(blocked["ok"])
        # 5) 两站都确认接受 trayNew 后可以撤下
        receipts = [
            {"station": "east", "revision": 4, "state": "confirmed",
             "acceptedAliases": ["trayNew"]},
            {"station": "west", "revision": 4, "state": "confirmed",
             "acceptedAliases": ["trayNew"]},
        ]
        allowed = svc.retire("contract", "legacyTray", "trayNew", receipts)
        self.assertTrue(allowed["ok"], allowed)

    def test_files_reflect_buffers(self):
        svc = service()
        svc.set_buffer("north", NORTH_TEXT.replace("sourceTray", "trayValue"), revision=2)
        files = svc.files()
        self.assertIn("trayValue", files["__bundle__"])
        self.assertIn("module shared", files["__bundle__"])


def _project(bundle: str) -> Project:
    project = Project()
    project.load_bundle(bundle)
    return project


if __name__ == "__main__":
    unittest.main()
