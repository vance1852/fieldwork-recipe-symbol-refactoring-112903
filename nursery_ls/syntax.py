"""无第三方依赖的词法与语法分析；容错解析从不抛出 SyntaxError。

语法概览（每个模块是一个独立文档）::

    module 名字 {
        let 名字 = 表达式 ;
        fn 名字(参数, ...) = 表达式 ;
        import 模块.导出 ;
        import 模块.导出 as 本地名 ;
        export let 名字 = 表达式 ;
        export 本地名 ;
        export 本地名 as 公开名 ;
        reexport 模块.导出 as 公开名 ;
        emit 表达式 ;
        when 配置开关 { 语句... }
    }

解析器从不为输入抛出异常：遇到未完成或无法理解的片段时记录诊断并继续，
因此始终能为当前缓冲区生成位置准确的语法树（即使文件正在输入）。
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import List, Optional

from .diagnostics import Diagnostic, Span, make_diagnostic

KEYWORDS = {"module", "export", "import", "as", "let", "fn", "reexport", "when", "emit", "true", "false"}
_TWO_CHAR = ("==", "!=", "<=", ">=", "&&", "||")
_ONE_CHAR = set("()[]{}.,;=+-*/<>:!")


@dataclass(frozen=True)
class Token:
    kind: str  # NAME / NUMBER / STRING / KEYWORD / PUNCT / EOF
    text: str
    start: int
    end: int

    @property
    def span(self) -> Span:
        return Span(self.start, self.end)


def lex(text: str) -> List[Token]:
    tokens: List[Token] = []
    index = 0
    length = len(text)
    while index < length:
        character = text[index]
        if character.isspace():
            index += 1
            continue
        if character == "/" and text.startswith("//", index):
            while index < length and text[index] not in "\r\n":
                index += 1
            continue
        if character.isalpha() or character == "_":
            start = index
            while index < length and (text[index].isalnum() or text[index] == "_"):
                index += 1
            word = text[start:index]
            tokens.append(Token("KEYWORD" if word in KEYWORDS else "NAME", word, start, index))
            continue
        if character.isdigit():
            start = index
            while index < length and (text[index].isdigit() or text[index] == "."):
                index += 1
            tokens.append(Token("NUMBER", text[start:index], start, index))
            continue
        if character == '"':
            start = index
            index += 1
            while index < length and text[index] != '"':
                index += 2 if text[index] == "\\" else 1
            index = min(index + 1, length)
            tokens.append(Token("STRING", text[start:index], start, index))
            continue
        pair = text[index:index + 2]
        if pair in _TWO_CHAR:
            tokens.append(Token("PUNCT", pair, index, index + 2))
            index += 2
            continue
        if character in _ONE_CHAR:
            tokens.append(Token("PUNCT", character, index, index + 1))
            index += 1
            continue
        tokens.append(Token("PUNCT", character, index, index + 1))
        index += 1
    tokens.append(Token("EOF", "", length, length))
    return tokens


# ---------------------------------------------------------------- AST

@dataclass
class Node:
    start: int
    end: int


@dataclass
class Number(Node):
    value: str = ""


@dataclass
class Text(Node):
    value: str = ""


@dataclass
class Placeholder(Node):
    reason: str = "incomplete"


@dataclass
class Name(Node):
    name: str = ""


@dataclass
class Qualified(Node):
    parts: List[str] = None  # type: ignore[assignment]
    spans: List[Span] = None  # type: ignore[assignment]


@dataclass
class Unary(Node):
    operator: str = ""
    operand: Optional[Node] = None


@dataclass
class Binary(Node):
    left: Optional[Node] = None
    operator: str = ""
    right: Optional[Node] = None


@dataclass
class Call(Node):
    target: Optional[Node] = None
    arguments: List[Node] = None  # type: ignore[assignment]


@dataclass
class Group(Node):
    expression: Optional[Node] = None


@dataclass
class Function(Node):
    name: str = ""
    name_span: Optional[Span] = None
    parameters: List[str] = None  # type: ignore[assignment]
    parameter_spans: List[Span] = None  # type: ignore[assignment]
    body: Optional[Node] = None


@dataclass
class Let(Node):
    name: str = ""
    name_span: Optional[Span] = None
    expression: Optional[Node] = None


@dataclass
class Emit(Node):
    expression: Optional[Node] = None


@dataclass
class Import(Node):
    path: List[str] = None  # type: ignore[assignment]
    path_spans: List[Span] = None  # type: ignore[assignment]
    alias: Optional[str] = None
    alias_span: Optional[Span] = None


@dataclass
class Reexport(Node):
    path: List[str] = None  # type: ignore[assignment]
    path_spans: List[Span] = None  # type: ignore[assignment]
    alias: str = ""
    alias_span: Optional[Span] = None


@dataclass
class ExportLet(Node):
    declaration: Optional[Let] = None


@dataclass
class ExportBinding(Node):
    source: str = ""
    source_span: Optional[Span] = None
    alias: Optional[str] = None
    alias_span: Optional[Span] = None


@dataclass
class When(Node):
    condition: str = ""
    condition_span: Optional[Span] = None
    body: List[Node] = None  # type: ignore[assignment]


@dataclass
class ModuleChunk:
    name: Optional[str]
    name_span: Optional[Span]
    body: List[Node]
    start: int
    end: int
    diagnostics: List[Diagnostic]
    complete: bool
    header: bool  # 是否带 module 包装


class _Parser:
    def __init__(self, tokens: List[Token], text_length: int) -> None:
        self.tokens = tokens
        self.text_length = text_length
        self.index = 0
        self.diagnostics: List[Diagnostic] = []
        self.complete = True

    # 基础操作 -----------------------------------------------------
    @property
    def current(self) -> Token:
        return self.tokens[self.index]

    def peek(self, ahead: int = 1) -> Token:
        return self.tokens[min(self.index + ahead, len(self.tokens) - 1)]

    def advance(self) -> Token:
        token = self.current
        if token.kind != "EOF":
            self.index += 1
        return token

    def at(self, kind: str, text: Optional[str] = None) -> bool:
        token = self.current
        return token.kind == kind and (text is None or token.text == text)

    def at_keyword(self, word: str) -> bool:
        return self.at("KEYWORD", word)

    def match(self, kind: str, text: Optional[str] = None) -> Optional[Token]:
        if self.at(kind, text):
            return self.advance()
        return None

    def match_keyword(self, word: str) -> Optional[Token]:
        return self.match("KEYWORD", word)

    def error(self, message: str, span: Span, code: str = "syntax", incomplete: bool = False) -> None:
        if code == "incomplete" or code.startswith("unterminated"):
            self.complete = False
        self.diagnostics.append(make_diagnostic(code, message, span.start, span.end))

    def expect(self, kind: str, text: Optional[str], description: str,
               code: str = "syntax") -> Optional[Token]:
        if self.at(kind, text):
            return self.advance()
        token = self.current
        self.error(f"这里需要{description}，但遇到 {self._describe(token)}", token.span, code)
        return None

    @staticmethod
    def _describe(token: Token) -> str:
        return "文件结尾" if token.kind == "EOF" else repr(token.text)

    # 顶层 ---------------------------------------------------------
    def parse_bundle(self) -> List[ModuleChunk]:
        chunks: List[ModuleChunk] = []
        while not self.at("EOF"):
            if self.at("PUNCT", ";"):
                self.advance()
                continue
            if self.at_keyword("module"):
                chunks.append(self.parse_module())
                continue
            chunks.append(self.parse_fragment())
        if not chunks:
            chunks.append(ModuleChunk(None, None, [], 0, 0, self.diagnostics, False, False))
        return chunks

    def parse_module(self) -> ModuleChunk:
        start = self.current.start
        diagnostics_start = len(self.diagnostics)
        self.advance()  # module
        name_token = self.expect("NAME", None, "模块名")
        name = name_token.text if name_token else None
        name_span = name_token.span if name_token else Span(start, self.current.start)
        self.expect("PUNCT", "{", "{")
        body: List[Node] = []
        while not self.at("EOF") and not self.at("PUNCT", "}"):
            before = self.index
            statement = self._parse_statement()
            if statement is not None:
                body.append(statement)
            if self.index == before:
                self.advance()  # 保证推进
        close = self.match("PUNCT", "}")
        if close is None:
            self.error("文件在模块结束前中断；模块或表达式可能尚未写完",
                       Span(self.current.start, self.current.end), "unterminated-module")
        end = close.end if close else self.current.end
        return ModuleChunk(name, name_span, body, start, end,
                           self.diagnostics[diagnostics_start:], self.complete, True)

    def parse_fragment(self) -> ModuleChunk:
        """没有 module 包装的片段：只用于正在输入的缓冲区诊断。"""
        start = self.current.start
        diagnostics_start = len(self.diagnostics)
        body: List[Node] = []
        self.complete = False
        while not self.at("EOF") and not self.at_keyword("module"):
            before = self.index
            statement = self._parse_statement()
            if statement is not None:
                body.append(statement)
            if self.index == before:
                self.advance()
        return ModuleChunk(None, None, body, start, self.current.end,
                           self.diagnostics[diagnostics_start:], False, False)

    # 语句 ---------------------------------------------------------
    def _parse_statement(self) -> Optional[Node]:
        if self.at("PUNCT", ";"):
            self.advance()
            return None
        if self.at_keyword("export"):
            return self._parse_export()
        if self.at_keyword("import"):
            return self._parse_import()
        if self.at_keyword("reexport"):
            return self._parse_reexport()
        if self.at_keyword("when"):
            return self._parse_when()
        if self.at_keyword("let"):
            return self._parse_let()
        if self.at_keyword("fn"):
            return self._parse_function()
        if self.at_keyword("emit"):
            return self._parse_emit()
        if self.at_keyword("module"):
            token = self.advance()
            self.error("嵌套 module 不受支持；每个模块应放在独立文档中", token.span)
            return None
        start = self.current.start
        expression = self._parse_expression()
        if expression is None:
            return None
        end = expression.end
        self.match("PUNCT", ";")
        return Emit(start, end, expression)

    def _parse_export(self) -> Optional[Node]:
        start = self.advance().start
        if self.at_keyword("let"):
            declaration = self._parse_let()
            return ExportLet(start, declaration.end, declaration)
        if self.at_keyword("fn"):
            function = self._parse_function()
            self.error("暂不支持导出局部函数；请先用 let 绑定再 export 该名称",
                       Span(function.start, function.end), "unsupported-export")
            return function
        if self.at_keyword("reexport"):
            self.error("请直接写 reexport，不要再加 export", Span(start, self.current.end))
            return self._parse_reexport()
        source = self.expect("NAME", None, "要导出的名称")
        if source is None:
            return None
        alias = None
        alias_span = None
        if self.match_keyword("as"):
            alias_token = self.expect("NAME", None, "对外公开名")
            if alias_token is not None:
                alias = alias_token.text
                alias_span = alias_token.span
        self.match("PUNCT", ";")
        return ExportBinding(start, self.current.start, source.text, source.span, alias, alias_span)

    def _parse_import(self) -> Optional[Node]:
        start = self.advance().start
        parts = self._parse_qualified()
        if parts is None:
            return None
        alias = None
        alias_span = None
        if self.match_keyword("as"):
            alias_token = self.expect("NAME", None, "导入别名")
            if alias_token is not None:
                alias = alias_token.text
                alias_span = alias_token.span
        end = self.current.start
        self.match("PUNCT", ";")
        return Import(start, end, parts.parts, parts.spans, alias, alias_span)

    def _parse_reexport(self) -> Optional[Node]:
        start = self.advance().start
        parts = self._parse_qualified()
        if parts is None:
            return None
        self.expect("KEYWORD", "as", "as")
        alias_token = self.expect("NAME", None, "对外公开名")
        if alias_token is None:
            return None
        end = alias_token.end
        self.match("PUNCT", ";")
        return Reexport(start, end, parts.parts, parts.spans, alias_token.text, alias_token.span)

    def _parse_when(self) -> Optional[Node]:
        start = self.advance().start
        condition_token = self.expect("NAME", None, "配置开关")
        condition = condition_token.text if condition_token else "<error>"
        condition_span = condition_token.span if condition_token else Span(start, start)
        self.expect("PUNCT", "{", "{")
        body: List[Node] = []
        while not self.at("EOF") and not self.at("PUNCT", "}"):
            before = self.index
            statement = self._parse_statement()
            if statement is not None:
                body.append(statement)
            if self.index == before:
                self.advance()
        close = self.match("PUNCT", "}")
        if close is None:
            self.error("when 块缺少结尾的 '}'；表达式可能尚未写完",
                       Span(self.current.start, self.current.end), "unterminated-when")
        end = close.end if close else self.current.end
        return When(start, end, condition, condition_span, body)

    def _parse_let(self) -> Let:
        start = self.advance().start
        name_token = self.expect("NAME", None, "绑定名")
        name = name_token.text if name_token else "<error>"
        name_span = name_token.span if name_token else Span(start, start)
        self.expect("PUNCT", "=", "=")
        expression = self._parse_expression()
        self.match("PUNCT", ";")
        end = expression.end if expression else self.current.start
        return Let(start, end, name, name_span, expression)

    def _parse_function(self) -> Function:
        start = self.advance().start
        name_token = self.expect("NAME", None, "函数名")
        self.expect("PUNCT", "(", "(")
        parameters: List[str] = []
        parameter_spans: List[Span] = []
        while not self.at("EOF") and not self.at("PUNCT", ")"):
            parameter = self.expect("NAME", None, "参数名")
            if parameter is None:
                if self.at("PUNCT", ","):
                    self.advance()
                    continue
                break
            parameters.append(parameter.text)
            parameter_spans.append(parameter.span)
            if not self.match("PUNCT", ","):
                break
        self.expect("PUNCT", ")", ")")
        self.expect("PUNCT", "=", "=")
        body = self._parse_expression()
        self.match("PUNCT", ";")
        end = body.end if body else self.current.start
        return Function(start, end, name_token.text if name_token else "<fn>",
                        name_token.span if name_token else Span(start, start),
                        parameters, parameter_spans, body)

    def _parse_emit(self) -> Emit:
        start = self.advance().start
        expression = self._parse_expression()
        self.match("PUNCT", ";")
        end = expression.end if expression else self.current.start
        return Emit(start, end, expression)

    def _parse_qualified(self) -> Optional[Qualified]:
        first = self.expect("NAME", None, "名称")
        if first is None:
            return None
        parts = [first.text]
        spans = [first.span]
        while self.at("PUNCT", ".") and self.peek().kind == "NAME":
            self.advance()
            token = self.advance()
            parts.append(token.text)
            spans.append(token.span)
        return Qualified(first.start, spans[-1].end, parts, spans)

    # 表达式（Pratt） ---------------------------------------------
    _PRECEDENCE = {"||": 1, "&&": 2, "==": 3, "!=": 3, "<": 4, ">": 4, "<=": 4, ">=": 4,
                   "+": 5, "-": 5, "*": 6, "/": 6}

    def _parse_expression(self, minimum: int = 0) -> Optional[Node]:
        left = self._parse_unary()
        if left is None:
            return None
        while True:
            token = self.current
            operator = token.text
            if operator not in self._PRECEDENCE or token.kind not in ("PUNCT", "KEYWORD"):
                break
            power = self._PRECEDENCE[operator]
            if power < minimum:
                break
            self.advance()
            right = self._parse_expression(power + 1)
            if right is None:
                right = Placeholder(token.end, token.end, "missing-operand")
                self.error(f"运算符 {operator!r} 右侧缺少表达式",
                           Span(token.end, token.end), "incomplete")
            left = Binary(left.start, right.end, left, operator, right)
        return left

    def _parse_unary(self) -> Optional[Node]:
        if self.at("PUNCT", "-") or self.at("PUNCT", "!"):
            token = self.advance()
            operand = self._parse_unary()
            end = operand.end if operand else token.end
            return Unary(token.start, end, token.text, operand)
        return self._parse_postfix()

    def _parse_postfix(self) -> Optional[Node]:
        expression = self._parse_primary()
        if expression is None:
            return None
        while self.at("PUNCT", "("):
            self.advance()
            arguments: List[Node] = []
            while not self.at("EOF") and not self.at("PUNCT", ")"):
                argument = self._parse_expression()
                if argument is None:
                    break
                arguments.append(argument)
                if not self.match("PUNCT", ","):
                    break
            close = self.match("PUNCT", ")")
            if close is None:
                self.error("调用缺少 ')'；表达式可能尚未写完",
                           Span(self.current.start, self.current.end), "incomplete")
            end = close.end if close else self.current.end
            expression = Call(expression.start, end, expression, arguments)
        return expression

    def _parse_primary(self) -> Optional[Node]:
        token = self.current
        if token.kind == "NUMBER":
            self.advance()
            return Number(token.start, token.end, token.text)
        if token.kind == "STRING":
            self.advance()
            return Text(token.start, token.end, token.text)
        if token.kind == "NAME":
            qualified = self._parse_qualified()
            return qualified
        if token.kind == "KEYWORD" and token.text in ("true", "false"):
            self.advance()
            return Name(token.start, token.end, token.text)
        if token.kind == "KEYWORD" and token.text in ("let", "fn", "emit", "when", "import",
                                                      "export", "reexport", "module", "as"):
            self.error(f"关键字 {token.text!r} 不能出现在表达式这里", token.span)
            self.advance()
            return Placeholder(token.start, token.end, "incomplete")
        if token.kind == "PUNCT" and token.text == "(":
            self.advance()
            expression = self._parse_expression()
            close = self.match("PUNCT", ")")
            if close is None:
                self.error("括号尚未闭合；表达式可能正在输入",
                           Span(token.end, self.current.end), "incomplete")
            inner = expression if expression is not None else Placeholder(token.end, token.end, "incomplete")
            end = close.end if close else max(inner.end, token.end)
            return Group(token.start, end, inner)
        if token.kind == "EOF":
            self.error("表达式在这里中断", Span(token.start, token.end), "incomplete")
            return Placeholder(token.start, token.end, "incomplete")
        self.error(f"无法理解的符号 {self._describe(token)}", token.span)
        self.advance()
        return Placeholder(token.start, token.end, "incomplete")


def parse_bundle(text: str) -> List[ModuleChunk]:
    return _Parser(lex(text), len(text)).parse_bundle()


def parse_document(text: str) -> ModuleChunk:
    return parse_bundle(text)[0]
