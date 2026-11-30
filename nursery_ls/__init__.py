"""育苗规程语言服务与版本交接工具。

主要入口::

    from nursery_ls import LanguageService
    service = LanguageService("fixtures")
    service.hover("shared", 27)
    service.preview_rename("shared", 27, "sourceTray")
    service.apply_rename("shared", 27, "sourceTray", save=True)
    service.provide_alias("contract", "legacyTray", "sourceTray")
    service.retire("contract", "legacyTray", "sourceTray", receipts=[...])
    service.audit({"legacyTray": "48"})
"""
from .analysis import ModuleAnalysis, Symbol, analyze_module
from .compat import Compatibility
from .diagnostics import Edit, LanguageServiceError, Span
from .edits import apply_edits, apply_edits_by_span, plan_edits
from .handoff import Handoff
from .rename import Rename
from .service import LanguageService
from .workspace import Project

__all__ = [
    "LanguageService",
    "Project",
    "Rename",
    "Handoff",
    "Compatibility",
    "ModuleAnalysis",
    "Symbol",
    "analyze_module",
    "Edit",
    "Span",
    "LanguageServiceError",
    "apply_edits",
    "apply_edits_by_span",
    "plan_edits",
]
