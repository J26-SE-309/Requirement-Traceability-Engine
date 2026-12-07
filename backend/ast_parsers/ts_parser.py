"""Native C-speed Tree-sitter AST Parser for TypeScript (.ts, .tsx) and JavaScript (.js, .jsx)."""

from __future__ import annotations

import logging
from pathlib import Path
import re
from typing import Literal

from tree_sitter import Language, Node, Parser
import tree_sitter_javascript as tsjavascript
import tree_sitter_typescript as tstypescript

from ast_parsers.base import (
    BaseASTParser,
    ParsedSymbol,
    TEST_FILE_PATTERN,
    extract_story_ids_from_comment,
    normalize_lexical_text,
)

logger = logging.getLogger(__name__)

# Load Tree-sitter grammars once at module import time for <2ms in-process parsing
TS_LANGUAGE = Language(tstypescript.language_typescript())
TSX_LANGUAGE = Language(tstypescript.language_tsx())
JS_LANGUAGE = Language(tsjavascript.language())

_TEST_CALL_NAMES = frozenset({"test", "it"})
_TEST_MEMBER_MODIFIERS = frozenset({"only", "skip", "concurrent", "each", "todo"})
_EXPECT_ASSERTION_CHAIN_PROPERTIES = frozenset({
    "toBe", "toEqual", "toStrictEqual", "toThrow", "toThrowError", "toMatch",
    "toContain", "toContainEqual", "toHaveBeenCalled", "toHaveBeenCalledWith",
    "toHaveBeenCalledTimes", "toHaveLength", "toHaveProperty", "toBeTruthy",
    "toBeFalsy", "toBeNull", "toBeUndefined", "toBeDefined", "toBeGreaterThan",
    "toBeLessThan", "toBeCloseTo", "toMatchObject", "toMatchSnapshot",
    "resolves", "rejects", "not", "should",
})


def _node_text(node: Node, source_bytes: bytes) -> str:
    return source_bytes[node.start_byte : node.end_byte].decode("utf-8", errors="replace")


def _clean_jsdoc(raw_comment: str) -> str:
    """Strip /** ... */ markers and leading '*' prefixes from JSDoc comments."""
    body = raw_comment.strip()
    if body.startswith("/**"):
        body = body[3:]
    elif body.startswith("/*"):
        body = body[2:]
    if body.endswith("*/"):
        body = body[:-2]
    lines: list[str] = []
    for line in body.splitlines():
        cleaned = re.sub(r"^\s*\*\s?", "", line).strip()
        if cleaned and not cleaned.startswith("@trace"):
            lines.append(cleaned)
    return "\n".join(lines).strip()


def _collect_leading_comments(anchor_node: Node, source_bytes: bytes) -> tuple[list[str], str | None]:
    """Walk preceding sibling comment nodes to extract Trace tags and JSDoc."""
    comments: list[str] = []
    cur = anchor_node.prev_named_sibling
    while cur is not None and cur.type == "comment":
        comments.append(_node_text(cur, source_bytes))
        cur = cur.prev_named_sibling

    # Reverse so comments appear in top-to-bottom source order
    comments.reverse()

    trace_tags: list[str] = []
    jsdoc: str | None = None
    for c_text in comments:
        trace_tags.extend(extract_story_ids_from_comment(c_text))
        if c_text.lstrip().startswith("/**"):
            cleaned = _clean_jsdoc(c_text)
            if cleaned:
                jsdoc = cleaned

    return trace_tags, jsdoc


def _collect_body_trace_comments(fn_node: Node, source_bytes: bytes) -> list[str]:
    """Extract inline // Trace: directives inside a function body."""
    tags: list[str] = []
    stack: list[Node] = [fn_node]
    while stack:
        node = stack.pop()
        if node.type == "comment":
            tags.extend(extract_story_ids_from_comment(_node_text(node, source_bytes)))
        else:
            stack.extend(reversed(node.children))
    return tags


def _extract_params(fn_node: Node, source_bytes: bytes) -> list[str]:
    """Extract parameter identifier names from formal_parameters."""
    params_node = fn_node.child_by_field_name("parameters")
    if params_node is None:
        param_single = fn_node.child_by_field_name("parameter")
        if param_single is not None:
            return [_node_text(param_single, source_bytes)]
        return []

    names: list[str] = []
    for child in params_node.children:
        if child.type in ("required_parameter", "optional_parameter"):
            pat = child.child_by_field_name("pattern")
            if pat is not None and pat.type == "identifier":
                names.append(_node_text(pat, source_bytes))
        elif child.type == "identifier":
            names.append(_node_text(child, source_bytes))
        elif child.type == "rest_pattern":
            for sub in child.children:
                if sub.type == "identifier":
                    names.append(_node_text(sub, source_bytes))
    return names


def _root_expect_call(member_node: Node, source_bytes: bytes) -> bool:
    """Return True if a member_expression chain originates from `expect(...)`."""
    cur: Node | None = member_node
    while cur is not None:
        if cur.type == "member_expression":
            cur = cur.child_by_field_name("object")
        elif cur.type == "call_expression":
            fn = cur.child_by_field_name("function")
            if fn is not None and fn.type == "identifier" and _node_text(fn, source_bytes) == "expect":
                return True
            if fn is not None and fn.type == "member_expression":
                cur = fn.child_by_field_name("object")
            else:
                return False
        else:
            return False
    return False


def _inspect_body_calls_and_assertions(
    fn_node: Node, source_bytes: bytes
) -> tuple[list[str], bool]:
    """Traverse function body for call_expression callees and test assertions."""
    calls: list[str] = []
    has_assertions = False

    stack: list[Node] = [fn_node]
    while stack:
        node = stack.pop()
        if node.type == "call_expression":
            fn_child = node.child_by_field_name("function")
            if fn_child is not None:
                if fn_child.type == "identifier":
                    callee_name = _node_text(fn_child, source_bytes)
                    calls.append(callee_name)
                    if callee_name == "assert":
                        has_assertions = True
                elif fn_child.type == "member_expression":
                    prop = fn_child.child_by_field_name("property")
                    obj = fn_child.child_by_field_name("object")
                    prop_name = _node_text(prop, source_bytes) if prop is not None else ""
                    if prop_name:
                        calls.append(prop_name)
                    obj_name = _node_text(obj, source_bytes) if (obj is not None and obj.type == "identifier") else ""
                    if obj_name == "assert" and prop_name:
                        has_assertions = True
                    elif prop_name in _EXPECT_ASSERTION_CHAIN_PROPERTIES and _root_expect_call(fn_child, source_bytes):
                        has_assertions = True
        elif node.type == "member_expression":
            prop = node.child_by_field_name("property")
            if prop is not None and _node_text(prop, source_bytes) == "should":
                has_assertions = True

        stack.extend(reversed(node.children))

    return list(dict.fromkeys(calls)), has_assertions


def _is_ts_stub(fn_node: Node, source_bytes: bytes) -> bool:
    """Detect empty bodies or unimplemented stubs in TS/JS functions."""
    body = fn_node.child_by_field_name("body")
    if body is None:
        return True
    if body.type != "statement_block":
        return False

    meaningful = [
        c for c in body.named_children
        if c.type != "comment"
    ]
    if not meaningful:
        return True
    if len(meaningful) == 1:
        stmt = meaningful[0]
        if stmt.type == "return_statement" and len(stmt.named_children) == 0:
            return True
        if stmt.type == "throw_statement" and "NotImplemented" in _node_text(stmt, source_bytes):
            return True
    return False


def _find_statement_anchor(node: Node) -> Node:
    """Climb through variable_declarator / lexical_declaration / export_statement to find comment anchor."""
    anchor = node
    while anchor.parent is not None and anchor.parent.type in (
        "variable_declarator",
        "lexical_declaration",
        "variable_declaration",
        "export_statement",
        "expression_statement",
    ):
        anchor = anchor.parent
    return anchor


def _build_ts_signature(name: str, params: list[str], fn_node: Node, source_bytes: bytes) -> str:
    header = _node_text(fn_node, source_bytes).splitlines()[0].strip()
    if "{" in header:
        header = header.split("{", 1)[0].strip()
    if "=>" in header:
        header = header.split("=>", 1)[0].strip()
    if header and name in header:
        return header
    return f"function {name}({', '.join(params)})"


def _match_jest_test_call(call_node: Node, source_bytes: bytes) -> tuple[str, Node] | None:
    """Match Jest/Vitest `test(...)` or `it(...)` callback blocks."""
    fn_child = call_node.child_by_field_name("function")
    if fn_child is None:
        return None

    callee_ok = False
    if fn_child.type == "identifier":
        callee_ok = _node_text(fn_child, source_bytes) in _TEST_CALL_NAMES
    elif fn_child.type == "member_expression":
        obj = fn_child.child_by_field_name("object")
        prop = fn_child.child_by_field_name("property")
        if (
            obj is not None
            and obj.type == "identifier"
            and _node_text(obj, source_bytes) in _TEST_CALL_NAMES
            and prop is not None
            and _node_text(prop, source_bytes) in _TEST_MEMBER_MODIFIERS
        ):
            callee_ok = True

    if not callee_ok:
        return None

    args_node = call_node.child_by_field_name("arguments")
    if args_node is None:
        return None

    test_label = "test_case"
    callback_node: Node | None = None
    for arg in args_node.named_children:
        if arg.type in ("string", "template_string") and test_label == "test_case":
            raw = _node_text(arg, source_bytes).strip()
            if len(raw) >= 2 and raw[0] in ("'", '"', "`") and raw[-1] == raw[0]:
                raw = raw[1:-1]
            if raw.strip():
                test_label = raw.strip()
        elif arg.type in ("arrow_function", "function_expression", "function"):
            callback_node = arg

    if callback_node is None:
        return None
    return test_label, callback_node


class TypeScriptASTParser(BaseASTParser):
    """Tree-sitter powered AST parser for TypeScript (.ts, .tsx) and JavaScript (.js, .jsx)."""

    def _select_language(self, file_path: str) -> tuple[Language, Literal["typescript", "javascript"]]:
        suffix = Path(file_path).suffix.lower() if file_path else ".ts"
        if suffix == ".tsx":
            return TSX_LANGUAGE, "typescript"
        if suffix == ".jsx":
            return TSX_LANGUAGE, "javascript"
        if suffix in (".js", ".mjs", ".cjs"):
            return JS_LANGUAGE, "javascript"
        return TS_LANGUAGE, "typescript"

    def parse(self, source_code: str, file_path: str = "") -> list[ParsedSymbol]:
        file_str = str(file_path) if file_path else ""
        lang, lang_name = self._select_language(file_str)
        parser = Parser(lang)
        source_bytes = source_code.encode("utf-8", errors="replace")
        tree = parser.parse(source_bytes)

        is_test_file = bool(TEST_FILE_PATTERN.search(file_str)) if file_str else False
        symbols: list[ParsedSymbol] = []
        seen_keys: set[tuple[str, int, int]] = set()

        def add_symbol(
            name: str,
            qualified_name: str,
            fn_node: Node,
            anchor_node: Node,
            force_test: bool = False,
        ) -> None:
            start_line = anchor_node.start_point.row + 1
            end_line = fn_node.end_point.row + 1
            key = (qualified_name, start_line, end_line)
            if key in seen_keys:
                return
            seen_keys.add(key)

            leading_tags, jsdoc = _collect_leading_comments(anchor_node, source_bytes)
            body_tags = _collect_body_trace_comments(fn_node, source_bytes)
            trace_tags = list(dict.fromkeys(leading_tags + body_tags))

            params = _extract_params(fn_node, source_bytes)
            called_symbols, has_assertions = _inspect_body_calls_and_assertions(fn_node, source_bytes)
            snippet = _node_text(anchor_node if anchor_node is not fn_node else fn_node, source_bytes)
            sig = _build_ts_signature(name, params, fn_node, source_bytes)

            is_test_sym = force_test or is_test_file or name.startswith("test_") or name.endswith("_test")
            kind: Literal["code", "test"] = "test" if is_test_sym else "code"
            normalized = normalize_lexical_text(
                name=name,
                docstring=jsdoc,
                signature=sig,
                code_snippet=snippet,
                params=params,
                called_symbols=called_symbols,
                strip_ts_keywords=True,
            )

            symbols.append(
                ParsedSymbol(
                    name=name,
                    line_start=start_line,
                    line_end=end_line,
                    docstring=jsdoc,
                    code_snippet=snippet,
                    kind=kind,
                    explicit_traces=trace_tags,
                    signature=sig,
                    qualified_name=qualified_name,
                    semantic_text=normalized,
                    has_assertions=has_assertions,
                    file_path=file_str,
                    called_symbols=called_symbols,
                    is_stub=_is_ts_stub(fn_node, source_bytes),
                    language=lang_name,
                )
            )

        def walk(node: Node, class_stack: list[str]) -> None:
            if node.type == "class_declaration":
                name_node = node.child_by_field_name("name")
                cls_name = _node_text(name_node, source_bytes) if name_node is not None else ""
                next_stack = class_stack + ([cls_name] if cls_name else [])
                for child in node.children:
                    walk(child, next_stack)
                return

            if node.type == "function_declaration":
                name_node = node.child_by_field_name("name")
                fn_name = _node_text(name_node, source_bytes) if name_node is not None else "anonymous"
                anchor = _find_statement_anchor(node)
                qual = f"{'.'.join(class_stack)}.{fn_name}" if class_stack else fn_name
                add_symbol(fn_name, qual, node, anchor)
                return

            if node.type == "method_definition":
                name_node = node.child_by_field_name("name")
                fn_name = _node_text(name_node, source_bytes) if name_node is not None else "method"
                qual = f"{'.'.join(class_stack)}.{fn_name}" if class_stack else fn_name
                add_symbol(fn_name, qual, node, node)
                return

            if node.type == "variable_declarator":
                name_node = node.child_by_field_name("name")
                value_node = node.child_by_field_name("value")
                if (
                    name_node is not None
                    and name_node.type == "identifier"
                    and value_node is not None
                    and value_node.type in ("arrow_function", "function_expression", "function")
                ):
                    fn_name = _node_text(name_node, source_bytes)
                    anchor = _find_statement_anchor(node)
                    qual = f"{'.'.join(class_stack)}.{fn_name}" if class_stack else fn_name
                    add_symbol(fn_name, qual, value_node, anchor)
                    return

            if node.type == "call_expression":
                matched_test = _match_jest_test_call(node, source_bytes)
                if matched_test is not None:
                    test_label, cb_node = matched_test
                    anchor = _find_statement_anchor(node)
                    add_symbol(test_label, test_label, cb_node, anchor, force_test=True)
                    return

            for child in node.children:
                walk(child, class_stack)

        walk(tree.root_node, [])
        symbols.sort(key=lambda s: s.line_start)
        return symbols


_DEFAULT_TS_PARSER = TypeScriptASTParser()


def parse_ts_symbols(file_path: Path | str = "", source_code: str | None = None) -> list[ParsedSymbol]:
    """Parse TypeScript/JavaScript source or file into canonical AST symbols."""
    if source_code is None:
        return _DEFAULT_TS_PARSER.parse_file(file_path)
    return _DEFAULT_TS_PARSER.parse(source_code, file_path=str(file_path) if file_path else "")
