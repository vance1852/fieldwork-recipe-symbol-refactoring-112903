"""常量求值、跨模块解析与按站点配置的解释。

公开拼写与值的实际定义在这里分开：``publicValue`` 给出站点实际收到的值，
``via`` / ``definition`` 给出提供这个值的定义链。
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Dict, List, Optional, Sequence, Set, Tuple

from . import syntax
from .analysis import ExportInfo, ModuleAnalysis, Symbol, condition_active


class EvaluationError(Exception):
    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code
        self.message = message


@dataclass
class Value:
    value: object
    chain: Tuple[Tuple[str, str], ...] = ()

    @property
    def literal(self) -> str:
        return render_value(self.value)


def render_value(value: object) -> str:
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, str):
        return value
    return str(value)


def _number(text: str) -> object:
    number = float(text)
    return int(number) if number.is_integer() else number


class Program:
    """一组模块文档及其解析后的公开导出表。"""

    def __init__(self, analyses: Dict[str, ModuleAnalysis]) -> None:
        self.modules = analyses
        self._export_cache: Dict[Tuple[str, str], Optional[Tuple[ExportInfo, str]]] = {}
        self._value_cache: Dict[Tuple[str, str, str], Value] = {}
        self._export_resolution: Dict[str, str] = {}

    # 公开导出 -----------------------------------------------------
    def find_export(self, module: str, name: str,
                    switch: Optional[str] = None) -> Tuple[Optional[ExportInfo], Optional[str]]:
        """返回 (导出, 错误代码)。

        * 同一条 when 条件链里重复导出 → duplicate-export（入口不唯一）；
        * 不同 when 分支各有一个同名导出 → 按 ``switch`` 选择，给定配置下
          必须恰好一个生效；缺省时无法判断。
        """
        key = None
        variants = self._variants(module, name)
        if variants is None:
            return None, "unknown-module"
        if not variants:
            return None, "unknown-export"
        if len(variants) == 1:
            export = variants[0]
            return (None, "duplicate-export") if export.duplicate else (export, "ok")
        if any(export.duplicate for export in variants):
            return None, "duplicate-export"
        if len({variant.conditions for variant in variants}) != len(variants):
            return None, "duplicate-export"
        if switch is None:
            return None, "inactive-configuration"
        active = [export for export in variants
                  if condition_active(export.conditions, switch)]
        if len(active) != 1:
            return None, "inactive-configuration" if not active else "duplicate-export"
        return active[0], "ok"

    def _variants(self, module: str, name: str) -> Optional[List[ExportInfo]]:
        analysis = self.modules.get(module)
        if analysis is None:
            return None
        variants = getattr(analysis, "export_variants", None)
        if variants is not None:
            return variants(name)
        export = analysis.exports.get(name)
        return [export] if export is not None else []

    def resolve_export(self, module: str, name: str,
                       seen: Optional[Set[Tuple[str, str]]] = None,
                       switch: Optional[str] = None) -> Tuple[Optional[Symbol], str]:
        """沿 reexport 链找到值的实际定义。返回 (定义符号, 错误代码)。"""
        export, code = self.find_export(module, name, switch)
        if export is None:
            return None, code
        visited = seen or set()
        if (module, name) in visited:
            return None, "import-cycle"
        visited = visited | {(module, name)}
        if export.kind == "reexport":
            target = export.source_ref
            if target is None:
                return None, "unresolved-reexport"
            return self.resolve_export(target.module, target.name, visited, switch)
        if export.kind == "binding":
            source = export.source_symbol
            if source is None:
                return None, "unresolved-export"
            analysis = self.modules[export.module]
            binding = _binding_by_symbol(analysis, source)
            if binding is None:
                return None, "unresolved-export"
            if binding.import_target is not None:
                return self.resolve_export(binding.import_target.module,
                                           binding.import_target.name, visited, switch)
            return binding.symbol, "ok"
        # native
        return export.public, "ok"

    # 常量求值 -----------------------------------------------------
    def evaluate(self, symbol: Symbol, switch: Optional[str] = "early") -> Value:
        visited: Set[Tuple[str, str]] = set()
        return self._evaluate_symbol(symbol, switch, visited)

    def _evaluate_symbol(self, symbol: Symbol, switch: Optional[str],
                         visited: Set[Tuple[str, str]]) -> Value:
        if symbol.kind == "export":
            key = (symbol.module, symbol.name, switch or "")
            if key in self._value_cache:
                return self._value_cache[key]
            export, code = self.find_export(symbol.module, symbol.name, switch)
            if export is not None and export.conditions:
                from .analysis import condition_active as active
                if not active(export.conditions, switch or ""):
                    raise EvaluationError(
                        "inactive-configuration",
                        f"{symbol.display} 仅在配置 {','.join(export.conditions)} 下生效")
            if export is None:
                raise EvaluationError(code, _code_message(code, symbol.module, symbol.name))
            if (symbol.module, symbol.name) in visited:
                raise EvaluationError("import-cycle",
                                      f"常量定义形成循环：{symbol.module}.{symbol.name}")
            visited = visited | {(symbol.module, symbol.name)}
            if export.kind == "reexport":
                target = export.source_ref
                if target is None:
                    raise EvaluationError("unresolved-reexport",
                                          f"{symbol.display} 的转发目标无法解析")
                target_export, code = self.find_export(target.module, target.name, switch)
                if target_export is None:
                    raise EvaluationError(code, _code_message(code, target.module, target.name))
                # 转发保留原始定义的身份
                if target_export.kind == "native":
                    value = self._evaluate_symbol(target_export.public, switch, visited)
                else:
                    value = self._evaluate_symbol(
                        self._export_symbol_of(target_export), switch, visited)
                result = Value(value.value, value.chain + ((symbol.module, symbol.name),))
                self._value_cache[key] = result
                return result
            if export.kind == "binding":
                source = export.source_symbol
                analysis = self.modules[export.module]
                binding = _binding_by_symbol(analysis, source) if source else None
                if binding is None:
                    raise EvaluationError("unresolved-export",
                                          f"{symbol.display} 的来源绑定不存在")
                if binding.import_target is not None:
                    target_export, code = self.find_export(binding.import_target.module,
                                                           binding.import_target.name, switch)
                    if target_export is None:
                        raise EvaluationError(
                            code, _code_message(code, binding.import_target.module,
                                                binding.import_target.name))
                    value = self._evaluate_symbol(self._export_symbol_of(target_export),
                                                  switch, visited)
                else:
                    value = self._evaluate_local(export.module, binding.symbol, switch, visited)
                result = Value(value.value, value.chain + ((symbol.module, symbol.name),))
                self._value_cache[key] = result
                return result
            value = self._evaluate_local(export.module, export.public, switch, visited,
                                         export=export)
            result = Value(value.value, value.chain + ((symbol.module, symbol.name),))
            self._value_cache[key] = result
            return result
        return self._evaluate_local(symbol.module, symbol, switch, visited)

    @staticmethod
    def _export_symbol_of(export: ExportInfo) -> Symbol:
        return export.public

    def _evaluate_local(self, module: str, symbol: Symbol, switch: Optional[str],
                        visited: Set[Tuple[str, str]],
                        export: Optional[ExportInfo] = None) -> Value:
        analysis = self.modules[module]
        if export is not None and export.kind == "native":
            anchor = export.name_span.start
        else:
            anchor = symbol.anchor
        statement = _let_at(analysis, anchor)
        if statement is None:
            raise EvaluationError("non-constant", f"{symbol.display} 不是常量 let 绑定")
        if not _conditions_active(analysis, statement.name_span.start
                                  if statement.name_span is not None else statement.start, switch):
            raise EvaluationError(
                "inactive-configuration",
                f"{symbol.display} 定义所在的 when 块在配置 {switch!r} 下不生效")
        return self._evaluate_expression(analysis, statement.expression, switch, visited,
                                         module=module)

    def _evaluate_expression(self, analysis: ModuleAnalysis, expression: Optional[syntax.Node],
                             switch: Optional[str], visited: Set[Tuple[str, str]],
                             module: str) -> Value:
        if expression is None:
            raise EvaluationError("incomplete", "表达式缺失，可能尚未写完")
        if isinstance(expression, syntax.Number):
            return Value(_number(expression.value))
        if isinstance(expression, syntax.Text):
            raw = expression.value
            if len(raw) >= 2 and raw.startswith('"') and raw.endswith('"'):
                raw = raw[1:-1]
            return Value(raw)
        if isinstance(expression, syntax.Qualified):
            reference = _public_ref(expression.parts)
            if reference is None:
                # 单段限定名：先按本地绑定解析，再求值。
                if not expression.parts:
                    raise EvaluationError("non-constant", "空名称")
                name = expression.parts[0]
                binding = analysis.resolve_name(name, expression.start)
                if binding is None:
                    raise EvaluationError("unresolved-name", f"无法解析 {name!r}")
                if binding.import_target is not None:
                    export, code = self.find_export(binding.import_target.module,
                                                    binding.import_target.name, switch)
                    if export is None:
                        raise EvaluationError(
                            code, _code_message(code, binding.import_target.module,
                                                binding.import_target.name))
                    value = self._evaluate_symbol(self._export_symbol_of(export), switch,
                                                  visited)
                    return Value(value.value,
                                 value.chain + ((binding.import_target.module,
                                                 binding.import_target.name),))
                if binding.kind in ("param", "fn"):
                    raise EvaluationError("non-constant", f"{name!r} 是参数，不是常量")
                return self._evaluate_local(module, binding.symbol, switch, visited)
            export, code = self.find_export(reference.module, reference.name, switch)
            if export is None:
                raise EvaluationError(code, _code_message(code, reference.module, reference.name))
            source = self._export_symbol_of(export)
            value = self._evaluate_symbol(source, switch, visited)
            return Value(value.value, value.chain + ((reference.module, reference.name),))
        if isinstance(expression, syntax.Name):
            if expression.name in ("true", "false"):
                return Value(expression.name == "true")
            binding = analysis.resolve_name(expression.name, expression.start, ())
            if binding is None:
                raise EvaluationError("unresolved-name", f"无法解析 {expression.name!r}")
            if binding.import_target is not None:
                export, code = self.find_export(binding.import_target.module,
                                                binding.import_target.name, switch)
                if export is None:
                    raise EvaluationError(
                        code, _code_message(code, binding.import_target.module,
                                            binding.import_target.name))
                value = self._evaluate_symbol(self._export_symbol_of(export), switch, visited)
                return Value(value.value,
                             value.chain + ((binding.import_target.module,
                                             binding.import_target.name),))
            if binding.kind in ("param", "fn"):
                raise EvaluationError("non-constant", f"{expression.name!r} 是参数，不是常量")
            return self._evaluate_local(module, binding.symbol, switch, visited)
        if isinstance(expression, syntax.Group):
            return self._evaluate_expression(analysis, expression.expression, switch, visited,
                                             module)
        if isinstance(expression, syntax.Unary):
            inner = self._evaluate_expression(analysis, expression.operand, switch, visited,
                                              module)
            number = _as_number(inner.value)
            if expression.operator == "-":
                return Value(-number, inner.chain)
            return Value(not _truthy(inner.value), inner.chain)
        if isinstance(expression, syntax.Binary):
            left = self._evaluate_expression(analysis, expression.left, switch, visited, module)
            right = self._evaluate_expression(analysis, expression.right, switch, visited, module)
            return Value(_binary(expression.operator, left.value, right.value),
                         left.chain + right.chain)
        if isinstance(expression, syntax.Call):
            raise EvaluationError("non-constant", "函数调用不是常量表达式")
        if isinstance(expression, syntax.Placeholder):
            raise EvaluationError("incomplete", "表达式未完成，无法求值")
        raise EvaluationError("non-constant", "不是常量表达式")


def _as_number(value: object) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise EvaluationError("non-constant", "这里需要数字常量")
    return value


def _truthy(value: object) -> bool:
    if isinstance(value, str):
        return bool(value)
    return bool(value)


def _binary(operator: str, left: object, right: object) -> object:
    if operator == "+" and isinstance(left, str) and isinstance(right, str):
        return left + right
    if operator == "+" and isinstance(left, str) != isinstance(right, str):
        raise EvaluationError("non-constant", "不能把文本与数字相加")
    if operator in ("==", "!="):
        result = left == right
        return result if operator == "==" else not result
    if operator in ("<", ">", "<=", ">=") and isinstance(left, str) and isinstance(right, str):
        return {"<": left < right, ">": left > right,
                "<=": left <= right, ">=": left >= right}[operator]
    a = _as_number(left)
    b = _as_number(right)
    if operator == "+":
        return _normalize(a + b)
    if operator == "-":
        return _normalize(a - b)
    if operator == "*":
        return _normalize(a * b)
    if operator == "/":
        if b == 0:
            raise EvaluationError("division-by-zero", "常量除数为零")
        return _normalize(a / b)
    if operator == "<":
        return a < b
    if operator == ">":
        return a > b
    if operator == "<=":
        return a <= b
    if operator == ">=":
        return a >= b
    raise EvaluationError("non-constant", f"不支持的运算符 {operator!r}")


def _normalize(number: float) -> object:
    if isinstance(number, float) and number.is_integer():
        return int(number)
    return number


def _public_ref(parts: Sequence[str]):
    if len(parts) >= 2:
        from .analysis import PublicRef
        return PublicRef(parts[0], parts[-1])
    return None


def _let_at(analysis: ModuleAnalysis, anchor: int) -> Optional[syntax.Let]:
    for statement in _walk_module(_nodes(analysis)):
        if isinstance(statement, syntax.Let) and statement.name_span is not None \
                and statement.name_span.start == anchor:
            return statement
        if isinstance(statement, syntax.ExportLet) and statement.declaration is not None \
                and statement.declaration.name_span is not None \
                and statement.declaration.name_span.start == anchor:
            return statement.declaration
    return None


def _nodes(analysis: ModuleAnalysis) -> List[syntax.Node]:
    nodes: List[syntax.Node] = []

    def visit(node: Optional[syntax.Node]) -> None:
        if node is None:
            return
        nodes.append(node)
        for name in ("body", "expression", "operand", "left", "right", "target",
                     "declaration"):
            child = getattr(node, name, None)
            if isinstance(child, list):
                for item in child:
                    visit(item)
            elif isinstance(child, syntax.Node):
                visit(child)
        arguments = getattr(node, "arguments", None)
        if isinstance(arguments, list):
            for item in arguments:
                visit(item)

    for statement in analysis.chunk.body:
        visit(statement)
    return nodes


def _walk_module(nodes: List[syntax.Node]) -> List[syntax.Node]:
    return nodes


def _conditions_active(analysis: ModuleAnalysis, offset: int, switch: Optional[str]) -> bool:
    from .analysis import condition_active as check
    for occurrence in analysis.occurrences:
        if occurrence.role == "definition" and occurrence.span.start == offset:
            return check(occurrence.conditions, switch or "")
    # 顶层定义没有 when 条件标签，直接生效
    return True


def _binding_by_symbol(analysis: ModuleAnalysis, symbol: Symbol):
    from .analysis import _binding_by_symbol as resolve
    return resolve(analysis, symbol, fallback_name=symbol.name)


def _code_message(code: str, module: str, name: str) -> str:
    return {
        "unknown-module": f"找不到模块 {module!r}",
        "unknown-export": f"模块 {module!r} 没有导出 {name!r}",
        "duplicate-export": f"模块 {module!r} 对 {name!r} 有多个公开定义",
        "import-cycle": f"导出链在 {module}.{name} 处形成循环",
    }.get(code, f"无法解析 {module}.{name}")


def configuration_conditions(analysis: ModuleAnalysis, offset: int) -> Tuple[str, ...]:
    """偏移处生效的 when 条件链。"""
    for occurrence in analysis.occurrences:
        if occurrence.span.start <= offset < occurrence.span.end and occurrence.conditions:
            return occurrence.conditions
    return ()


__all__ = ["Program", "Value", "EvaluationError", "render_value", "configuration_conditions",
           "condition_active"]
