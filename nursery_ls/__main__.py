"""命令行入口：查询、预览、提交改名，以及兼容入口的提供与撤下。

用法示例::

    python -m nursery_ls query fixtures --module shared --offset 27
    python -m nursery_ls preview fixtures --module shared --offset 27 --to sourceTray
    python -m nursery_ls apply   fixtures --module shared --offset 27 --to sourceTray --save
    python -m nursery_ls compat  fixtures --module shared --from tray --to sourceTray
    python -m nursery_ls alias   fixtures --module contract --old legacyTray --new legacyTrayV2
    python -m nursery_ls retire  fixtures --module contract --old legacyTray --new legacyTrayV2 \
        --receipt east:4:confirmed:legacyTrayV2 --receipt west:4:confirmed:legacyTrayV2
    python -m nursery_ls audit   fixtures --baseline legacyTray=48 --baseline sourceTray=48

输出一律是 JSON（UTF-8，便于脚本继续处理）。
"""
from __future__ import annotations

import argparse
import json
import sys
from typing import Dict, List, Optional

from .service import LanguageService


def _print(value) -> None:
    json.dump(value, sys.stdout, ensure_ascii=False, indent=2)
    sys.stdout.write("\n")


def _guard(action) -> int:
    """把语言服务错误变成结构化 JSON，而不是让脚本吐栈。"""
    from .diagnostics import LanguageServiceError
    try:
        return action()
    except LanguageServiceError as error:
        _print({"ok": False, "error": {"code": error.code, "message": error.message}})
        return 2


def _receipt(text: str) -> Dict[str, object]:
    parts = text.split(":")
    if len(parts) < 3:
        raise argparse.ArgumentTypeError("凭据格式应为 站点:版本:状态[:逗号分隔的名称]")
    station, revision, state = parts[0], int(parts[1]), parts[2]
    names = parts[3].split(",") if len(parts) > 3 and parts[3] else []
    return {"station": station, "revision": revision, "state": state,
            "acceptedAliases": names}


def _baseline_item(item: str) -> tuple:
    if "=" not in item:
        raise argparse.ArgumentTypeError("基线格式应为 名称=值")
    name, value = item.split("=", 1)
    return name, value


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="nursery_ls", description="育苗规程语言服务")
    parser.add_argument("folder", nargs="?", help="资料目录（含 program.txt 与 records.json）")
    sub = parser.add_subparsers(dest="command", required=True)

    query = sub.add_parser("query", help="查询某位置的定义与导出信息")
    query.add_argument("--module")
    query.add_argument("--offset", type=int, help="模块内 Unicode 字符偏移")
    query.add_argument("--file-offset", type=int, help="program.txt 内的偏移，自动定位模块")
    query.add_argument("--line", type=int, help="改用 0 起的行号，与 --column 配合")
    query.add_argument("--column", type=int)
    query.add_argument("--set", action="append", default=[], metavar="模块=文本",
                       help="以未保存缓冲区覆盖模块文本")
    query.add_argument("--exports", action="store_true", help="打印全部公开导出")
    query.add_argument("--signature", action="store_true", help="只打印签名")

    preview = sub.add_parser("preview", help="预览改名（不写入）")
    preview.add_argument("--module")
    preview.add_argument("--offset", type=int)
    preview.add_argument("--file-offset", type=int, help="program.txt 内的偏移，自动定位模块")
    preview.add_argument("--to", required=True)
    preview.add_argument("--base-rev", type=int)
    preview.add_argument("--set", action="append", default=[], metavar="模块=文本")

    apply_parser = sub.add_parser("apply", help="提交改名")
    apply_parser.add_argument("--module")
    apply_parser.add_argument("--offset", type=int)
    apply_parser.add_argument("--file-offset", type=int, help="program.txt 内的偏移，自动定位模块")
    apply_parser.add_argument("--to", required=True)
    apply_parser.add_argument("--base-rev", type=int)
    apply_parser.add_argument("--save", action="store_true", help="同时写回已保存版本")
    apply_parser.add_argument("--set", action="append", default=[], metavar="模块=文本")

    compat = sub.add_parser("compat", help="评估旧名到新名的兼容性")
    compat.add_argument("--module", required=True)
    compat.add_argument("--from", dest="old", required=True)
    compat.add_argument("--to", dest="new", required=True)
    compat.add_argument("--switch")

    alias = sub.add_parser("alias", help="提供兼容入口")
    alias.add_argument("--module", required=True)
    alias.add_argument("--old", required=True)
    alias.add_argument("--new", required=True)
    alias.add_argument("--apply", action="store_true")
    alias.add_argument("--save", action="store_true")

    retire = sub.add_parser("retire", help="撤下旧兼容入口")
    retire.add_argument("--module", required=True)
    retire.add_argument("--old", required=True)
    retire.add_argument("--new", required=True)
    retire.add_argument("--receipt", action="append", default=[], type=_receipt)
    retire.add_argument("--apply", action="store_true")
    retire.add_argument("--save", action="store_true")

    audit = sub.add_parser("audit", help="逐站点核对实际用到的导出名称")
    audit.add_argument("--baseline", action="append", default=[], type=_baseline_item)
    audit.add_argument("--receipt", action="append", default=[], type=_receipt)

    reasons = sub.add_parser("reasons", help="无法改名时的确切原因")
    reasons.add_argument("--module", required=True)
    reasons.add_argument("--offset", type=int)
    reasons.add_argument("--file-offset", type=int, help="program.txt 内的偏移，自动定位模块")
    reasons.add_argument("--to", required=True)
    return parser


def _apply_sets(service: LanguageService, items: List[str]) -> None:
    for item in items:
        if "=" not in item:
            raise SystemExit("--set 格式应为 模块=文本")
        module, text = item.split("=", 1)
        service.project.set_buffer(module, text)


def main(argv: Optional[List[str]] = None) -> int:
    parser = build_parser()
    arguments = parser.parse_args(argv)
    service = LanguageService(arguments.folder) if arguments.folder else LanguageService()
    if getattr(arguments, "set", None):
        _apply_sets(service, arguments.set)
        service._refresh()

    def require_module() -> str:
        if arguments.module is None:
            raise SystemExit("需要 --module（或用 --file-offset 自动定位模块）")
        return arguments.module

    def resolve_offset() -> int:
        if getattr(arguments, "file_offset", None) is not None:
            found = service.module_at_file_offset(arguments.file_offset)
            arguments.module = found["module"]
            return found["offset"]
        if arguments.offset is not None:
            return arguments.offset
        if getattr(arguments, "line", None) is not None and arguments.column is not None:
            from .diagnostics import SourceText
            return SourceText(service.project.current_text(require_module())).offset(
                arguments.line, arguments.column)
        raise SystemExit("需要 --offset、--file-offset，或 --line 与 --column")

    if arguments.command == "query":
        if arguments.exports:
            _print(service.exports())
            return 0
        def run_query() -> int:
            offset = resolve_offset()
            if arguments.signature:
                _print(service.signature(require_module(), offset))
            else:
                _print(service.hover(require_module(), offset))
            return 0
        return _guard(run_query)
    if arguments.command == "preview":
        def run_preview() -> int:
            offset = resolve_offset()
            result = service.preview_rename(require_module(), offset, arguments.to,
                                            arguments.base_rev)
            _print(result)
            return 0 if result["ok"] else 1
        return _guard(run_preview)
    if arguments.command == "apply":
        def run_apply() -> int:
            offset = resolve_offset()
            result = service.apply_rename(require_module(), offset, arguments.to,
                                          arguments.base_rev, save=arguments.save)
            _print(result)
            return 0 if result["ok"] else 1
        return _guard(run_apply)
    if arguments.command == "compat":
        _print(service.compat_report(arguments.module, arguments.old, arguments.new))
        return 0
    if arguments.command == "alias":
        if arguments.apply:
            result = service.apply_alias(arguments.module, arguments.old, arguments.new,
                                         save=arguments.save)
        else:
            result = service.provide_alias(arguments.module, arguments.old, arguments.new)
        _print(result)
        return 0 if result.get("ok") else 1
    if arguments.command == "retire":
        if arguments.apply:
            result = service.apply_retirement(arguments.module, arguments.old, arguments.new,
                                              arguments.receipt, save=arguments.save)
        else:
            result = service.retire(arguments.module, arguments.old, arguments.new,
                                    arguments.receipt)
        _print(result)
        return 0 if result.get("ok") else 1
    if arguments.command == "audit":
        baseline = dict(arguments.baseline)
        _print(service.audit(baseline, arguments.receipt))
        return 0
    if arguments.command == "reasons":
        def run_reasons() -> int:
            offset = resolve_offset()
            _print(service.unrenamable_reasons(require_module(), offset, arguments.to))
            return 0
        return _guard(run_reasons)
    parser.error("未知命令")
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
