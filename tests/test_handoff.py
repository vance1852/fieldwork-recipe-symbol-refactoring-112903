"""版本与交接场景的补充测试：未保存缓冲区、站点配置、兼容入口生命周期。"""
from __future__ import annotations

import json
import unittest
from pathlib import Path

from nursery_ls.diagnostics import Edit, Span
from nursery_ls.edits import apply_edits, apply_edits_by_span
from nursery_ls.service import LanguageService
from nursery_ls.workspace import Project

BUNDLE = Path("fixtures/program.txt").read_text(encoding="utf-8")
RECORDS = json.loads(Path("fixtures/records.json").read_text(encoding="utf-8"))


def service(bundle: str = BUNDLE, records: dict = None,
            adopt_records: bool = False) -> LanguageService:
    result = LanguageService()
    result.load_bundle(bundle, records if records is not None else RECORDS,
                       adopt_records=adopt_records)
    return result


class RecordedDocumentsTest(unittest.TestCase):
    def test_unsaved_buffer_comes_from_records(self):
        svc = LanguageService("fixtures")
        self.assertEqual(svc.revision("north"), 3)
        self.assertFalse(svc.document("north")["saved"])
        self.assertEqual(svc.project.current_text("north"), "fn local(tray) = tray + (")
        codes = {item["code"] for item in svc.diagnostics("north")}
        self.assertIn("incomplete", codes)
        self.assertIn("fragment-document", codes)

    def test_without_adoption_documents_match_source(self):
        svc = service()
        self.assertEqual(svc.revision("north"), 1)
        self.assertTrue(svc.document("north")["saved"])
        self.assertIn("tray", svc.exports()["north"])

    def test_recorded_rename_uses_buffer_offsets(self):
        svc = LanguageService("fixtures")
        preview = svc.recorded_rename()
        self.assertTrue(preview["ok"])
        modules = {edit["module"] for edit in preview["edits"]}
        # north 的公开拼接 tray 是另一条入口，north 的缓冲区不完整，
        # 因此计划只覆盖真正指回 shared.tray 的位置。
        self.assertEqual(modules, {"shared", "south"})

    def test_rename_cannot_touch_stale_document_offsets(self):
        svc = LanguageService("fixtures")
        south_offset = svc.project.current_text("south").find("shared.tray") + 7
        preview = svc.preview_rename("south", south_offset, "trayV2")
        self.assertTrue(preview["ok"])
        north_edits = [edit for edit in preview["edits"] if edit["module"] == "north"]
        self.assertEqual(north_edits, [])


class ConfigurationTest(unittest.TestCase):
    BUNDLE = (
        "module shared { export let tray = 48 }\n"
        "module westside { import shared.tray; when late { let tray = 32; emit tray } "
        "when early { emit shared.tray } }"
    )
    RECORDS = {"configurations": [{"station": "east", "switch": "early"},
                                 {"station": "west", "switch": "late"}],
               "installed": [], "rename": {}}

    def test_local_rename_names_its_switch(self):
        svc = service(self.BUNDLE, self.RECORDS)
        offset = svc.project.current_text("westside").find("let tray") + 4
        preview = svc.preview_rename("westside", offset, "plate")
        self.assertEqual(preview["affectedConfigurations"],
                         [{"switch": "late", "stations": ["west"]}])

    def test_public_rename_names_affected_switches(self):
        svc = service(self.BUNDLE, self.RECORDS)
        preview = svc.preview_rename(
            "shared", svc.project.current_text("shared").find("tray"), "trayIn")
        # 只有 early 分支真正引用 shared.tray；late 分支的本地 tray 不受影响。
        switches = {row["switch"] for row in preview["affectedConfigurations"]}
        self.assertEqual(switches, {"early"})

    def test_conditional_exports_are_variants_not_duplicates(self):
        svc = service(
            "module shared { export let tray = 48 }\n"
            "module w { import shared.tray; when early { export let count = tray * 2 } "
            "when late { export let count = tray + 2 } }",
            self.RECORDS)
        exports = svc.exports()["w"]["count"]
        self.assertEqual(exports["kind"], "variant")
        self.assertEqual(len(exports["variants"]), 2)
        self.assertEqual(exports["value"], "96")

    def test_conditional_export_rename_updates_every_branch(self):
        svc = service(
            "module shared { export let tray = 48 }\n"
            "module w { import shared.tray; when early { export let count = tray * 2 } "
            "when late { export let count = tray + 2 } }",
            self.RECORDS)
        offset = svc.project.current_text("w").find("count")
        preview = svc.preview_rename("w", offset, "total")
        self.assertTrue(preview["ok"])
        spans = [edit["span"]["start"] for edit in preview["edits"]]
        self.assertEqual(len(spans), 2)
        switches = {row["switch"] for row in preview["affectedConfigurations"]}
        self.assertEqual(switches, {"early", "late"})


class CaptureTest(unittest.TestCase):
    def test_import_reference_capture_reports_configuration(self):
        svc = service(
            "module shared { export let tray = 48 }\n"
            "module beta { import shared.tray; when late { let sourceTray = 9; "
            "emit tray + sourceTray } when early { emit tray } }",
            {"configurations": [{"station": "west", "switch": "late"}],
             "installed": [], "rename": {}})
        preview = svc.preview_rename("shared", 27 if False else
                                     svc.project.current_text("shared").find("tray"),
                                     "sourceTray")
        self.assertFalse(preview["ok"])
        capture = preview["captures"][0]
        self.assertEqual(capture["configuration"], "late")
        self.assertEqual(preview["affectedConfigurations"],
                         [{"switch": "late", "stations": ["west"]}])

    def test_unavoidable_capture_points_at_public_binding(self):
        svc = service(
            "module shared { export let tray = 48 }\n"
            "module beta { import shared.tray; export let sourceTray = 9; "
            "when late { emit tray } }",
            {"configurations": [{"station": "west", "switch": "late"}],
             "installed": [], "rename": {}})
        preview = svc.preview_rename("shared", svc.project.current_text("shared").find("tray"),
                                     "sourceTray")
        self.assertFalse(preview["ok"])
        codes = {item["code"] for item in preview["problems"]}
        self.assertIn("capture-unavoidable", codes)
        problem = [item for item in preview["problems"]
                   if item["code"] == "capture-unavoidable"][0]
        self.assertEqual(problem["module"], "beta")
        self.assertIn("position", problem)


class EditApplicationTest(unittest.TestCase):
    def test_insert_edit_does_not_validate_as_identifier(self):
        project = Project()
        project.open("m", "module m { export let tray = 48 }", revision=1)
        result = apply_edits(project, [Edit("m", 1, Span(33, 33), "", "\nlet extra = 1\n",
                                            "提供兼容入口")])
        self.assertTrue(result.ok, result.rejected)
        self.assertIn("let extra = 1", project.current_text("m"))

    def test_by_span_is_idempotent(self):
        project = Project()
        project.open("m", "module m { export let tray = 48 }", revision=1)
        offset = project.current_text("m").find("tray")
        edits = [Edit("m", 1, Span(offset, offset + 4), "tray", "trayCount")]
        first = apply_edits_by_span(project, edits)
        self.assertTrue(first.ok)
        second = apply_edits_by_span(project, edits)
        self.assertTrue(second.ok)
        self.assertEqual(project.current_text("m").count("trayCount"), 1)

    def test_changed_prefix_blocks_later_valid_spans(self):
        project = Project()
        text = "module m { let aa = 1; let bb = 2 }"
        project.open("m", text, revision=1)
        inserted = text.replace("let aa", "let aaaa")
        project.set_buffer("m", inserted, revision=2)
        good_span = inserted.find("bb")
        # 用编辑计划时的旧版本构造（baseRev=1），提交时缓冲区已是新版。
        stale = apply_edits(project, [
            Edit("m", 1, Span(good_span, good_span + 2), "bb", "cccc")])
        self.assertFalse(stale.ok)
        self.assertEqual(stale.rejected[0].code, "stale-revision")
        # 即便 baseRev 对得上，区间文字不符也必须拒绝，绝不按旧偏移硬改。
        after = project.current_text("m")
        wrong = apply_edits(project, [
            Edit("m", 2, Span(good_span, good_span + 2), "bb", "dddd"),
            Edit("m", 2, Span(after.find("let aa") + 4, after.find("let aa") + 6), "zz", "yy"),
        ])
        self.assertFalse(wrong.ok)
        self.assertEqual(wrong.rejected[0].code, "stale-text")

    def test_file_offsets_round_trip(self):
        svc = LanguageService("fixtures")
        file_offset = svc.project.documents["north"].origin + 4
        found = svc.module_at_file_offset(file_offset)
        self.assertEqual(found["module"], "north")
        self.assertEqual(svc.file_offset("north", 4)["fileOffset"], file_offset)


class BatchTest(unittest.TestCase):
    def test_batch_preview_and_apply_are_isolated(self):
        svc = service()
        results = svc.batch_renames([
            {"module": "south", "offset": svc.project.current_text("south").find("let tray") + 4,
             "to": "plate"},
            {"module": "north", "symbol": "north.tray", "to": "trayV2"},
            {"module": "missing", "offset": 0, "to": "x"},
        ])
        self.assertTrue(results[0]["result"]["ok"])
        self.assertFalse(results[2]["result"]["ok"])
        self.assertEqual(results[2]["result"]["error"]["code"], "unknown-module")


if __name__ == "__main__":
    unittest.main()
