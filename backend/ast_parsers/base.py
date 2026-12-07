"""Shared SymbolNode / ParsedSymbol schema, lexical normalizer, and BaseASTParser."""

from __future__ import annotations

from abc import ABC, abstractmethod
from dataclasses import dataclass, field
from pathlib import Path
import re
from typing import Any, Literal

TRACE_DIRECTIVE_PATTERN = re.compile(
    r"(?:#|//|/\*|\*)\s*(?:@trace|Trace|trace):?\s*([A-Za-z0-9_,\s\-]+)",
    re.IGNORECASE,
)

TEST_FILE_PATTERN = re.compile(
    r"(^|[/\\])(tests?|unit_tests?|integration_tests?|__tests__)[/\\]"
    r"|(^|[/\\])test_[^/\\]*\.py$"
    r"|_test\.py$"
    r"|\.(?:test|spec)\.[jt]sx?$",
    re.IGNORECASE,
)

_TS_JS_KEYWORDS = frozenset({
    "export", "default", "import", "from", "async", "await", "function", "const",
    "let", "var", "return", "if", "else", "for", "while", "switch", "case",
    "break", "continue", "try", "catch", "finally", "throw", "new", "class",
    "extends", "implements", "interface", "type", "enum", "public", "private",
    "protected", "readonly", "static", "abstract", "as", "typeof", "keyof",
    "string", "number", "boolean", "void", "any", "unknown", "never", "null",
    "undefined", "object", "symbol", "bigint", "promise", "record", "partial",
    "readonlyarray", "array", "this", "super", "true", "false",
})

_GENERIC_BUILTINS = frozenset({
    "print", "len", "range", "isinstance", "int", "str", "float", "bool",
    "dict", "list", "set", "tuple", "console", "log", "warn", "error",
    "math", "json", "stringify", "parse", "push", "map", "filter", "reduce",
})


def split_identifier(name: str) -> str:
    """Split snake_case, kebab-case, camelCase, and PascalCase identifiers."""
    s1 = re.sub(r"([A-Z]+)([A-Z][a-z])", r"\1 \2", name)
    s2 = re.sub(r"([a-z\d])([A-Z])", r"\1 \2", s1)
    return re.sub(r"[_\-]+", " ", s2).strip().lower()


def extract_story_ids_from_comment(comment_text: str) -> list[str]:
    """Parse story IDs from a single comment line/block if it matches a trace directive."""
    matches = TRACE_DIRECTIVE_PATTERN.finditer(comment_text)
    story_ids: list[str] = []
    for match in matches:
        raw_payload = match.group(1)
        for part in re.split(r"[,\s]+", raw_payload.strip()):
            cleaned = part.strip().rstrip("*/").strip()
            if cleaned:
                story_ids.append(cleaned)
    return story_ids


def _strip_ts_types_and_keywords(text: str) -> str:
    """Strip TypeScript/JavaScript type annotations and boilerplate keywords."""
    cleaned = re.sub(r"<[^<>]{1,60}>", " ", text)
    cleaned = re.sub(r":\s*[A-Za-z_$][A-Za-z0-9_$.|<>\[\]\s,&?]*", " ", cleaned)
    tokens = re.findall(r"[A-Za-z0-9_]+", cleaned)
    kept: list[str] = []
    for tok in tokens:
        expanded = split_identifier(tok)
        for word in expanded.split():
            if word not in _TS_JS_KEYWORDS and len(word) > 1:
                kept.append(word)
    return " ".join(kept)


def normalize_lexical_text(
    name: str,
    docstring: str | None = None,
    signature: str = "",
    code_snippet: str = "",
    params: list[str] | None = None,
    called_symbols: list[str] | None = None,
    strip_ts_keywords: bool = False,
) -> str:
    """Normalize identifiers and strip language boilerplate for consistent ONNX similarity."""
    natural_name = split_identifier(name)
    parts: list[str] = [f"Function {natural_name}"]

    clean_params = [
        split_identifier(arg)
        for arg in (params or [])
        if arg and arg not in ("self", "cls", "args", "kwargs")
    ]
    if clean_params:
        parts.append(f"Parameters: {', '.join(clean_params)}")

    if docstring:
        clean_doc = " ".join(docstring.split())
        parts.append(f"Description: {clean_doc}")

    domain_calls = [
        split_identifier(c)
        for c in (called_symbols or [])[:6]
        if c and not c.startswith("_") and c.lower() not in _GENERIC_BUILTINS
    ]
    if domain_calls:
        parts.append(f"Invocations: {', '.join(domain_calls)}")

    if signature:
        sig_text = _strip_ts_types_and_keywords(signature) if strip_ts_keywords else signature
        if sig_text:
            parts.append(f"Signature: {sig_text}")

    snippet_lines = [
        line.strip()
        for line in code_snippet.splitlines()
        if line.strip() and not line.strip().startswith(("#", "//", "/*", "*"))
    ]
    summary_code = " ".join(snippet_lines[:5])
    if summary_code:
        impl_text = _strip_ts_types_and_keywords(summary_code) if strip_ts_keywords else summary_code
        if impl_text:
            parts.append(f"Implementation: {impl_text}")

    return " | ".join(parts)


@dataclass
class ParsedSymbol:
    """Canonical AST symbol matching SymbolNode schema and Python AST contracts."""

    name: str
    line_start: int = 1
    line_end: int = 1
    docstring: str | None = None
    code_snippet: str = ""
    kind: Literal["code", "test"] = "code"
    explicit_traces: list[str] = field(default_factory=list)
    signature: str = ""
    qualified_name: str = ""
    semantic_text: str = ""
    has_assertions: bool = False
    file_path: str = ""
    called_symbols: list[str] = field(default_factory=list)
    is_stub: bool = False
    language: Literal["python", "typescript", "javascript"] = "python"

    def __init__(
        self,
        name: str,
        line_start: int | None = None,
        line_end: int | None = None,
        docstring: str | None = None,
        code_snippet: str = "",
        kind: Literal["code", "test"] | None = None,
        explicit_traces: list[str] | None = None,
        signature: str = "",
        qualified_name: str = "",
        semantic_text: str = "",
        has_assertions: bool = False,
        file_path: str = "",
        called_symbols: list[str] | None = None,
        start_line: int | None = None,
        end_line: int | None = None,
        is_stub: bool = False,
        language: Literal["python", "typescript", "javascript"] = "python",
        trace_tags: list[str] | None = None,
        normalized_text: str = "",
        is_test: bool | None = None,
    ) -> None:
        self.name = name
        self.line_start = line_start if line_start is not None else (start_line if start_line is not None else 1)
        self.line_end = line_end if line_end is not None else (end_line if end_line is not None else self.line_start)
        self.docstring = docstring
        self.code_snippet = code_snippet
        if kind is not None:
            self.kind = kind
        elif is_test is not None:
            self.kind = "test" if is_test else "code"
        else:
            self.kind = "code"
        resolved_traces = explicit_traces if explicit_traces is not None else (trace_tags if trace_tags is not None else [])
        self.explicit_traces = list(resolved_traces)
        self.signature = signature
        self.qualified_name = qualified_name or name
        self.semantic_text = semantic_text or normalized_text
        self.has_assertions = has_assertions
        self.file_path = file_path
        self.called_symbols = called_symbols if called_symbols is not None else []
        self.is_stub = is_stub
        self.language = language

    @property
    def start_line(self) -> int:
        return self.line_start

    @start_line.setter
    def start_line(self, val: int) -> None:
        self.line_start = val

    @property
    def end_line(self) -> int:
        return self.line_end

    @end_line.setter
    def end_line(self, val: int) -> None:
        self.line_end = val

    @property
    def trace_tags(self) -> list[str]:
        return self.explicit_traces

    @trace_tags.setter
    def trace_tags(self, val: list[str]) -> None:
        self.explicit_traces = val

    @property
    def normalized_text(self) -> str:
        return self.semantic_text

    @normalized_text.setter
    def normalized_text(self, val: str) -> None:
        self.semantic_text = val

    @property
    def is_test(self) -> bool:
        return self.kind == "test"

    @is_test.setter
    def is_test(self, val: bool) -> None:
        self.kind = "test" if val else "code"

    def contains_line(self, line_number: int) -> bool:
        return self.line_start <= line_number <= self.line_end

    def to_symbol_node(self) -> dict[str, Any]:
        """Serialize to the canonical SymbolNode dictionary schema."""
        return {
            "name": self.name,
            "file_path": self.file_path,
            "language": self.language,
            "start_line": self.line_start,
            "end_line": self.line_end,
            "trace_tags": list(self.explicit_traces),
            "docstring": self.docstring or "",
            "normalized_text": self.semantic_text,
            "called_symbols": list(self.called_symbols),
            "has_assertions": self.has_assertions,
            "is_test": self.is_test,
        }


ParsedFunction = ParsedSymbol


class BaseASTParser(ABC):
    """Abstract interface for language-specific in-process AST symbol extractors."""

    @abstractmethod
    def parse(self, source_code: str, file_path: str = "") -> list[ParsedSymbol]:
        """Parse raw source code string into canonical ParsedSymbol nodes."""

    def parse_file(self, file_path: Path | str) -> list[ParsedSymbol]:
        """Read a source file from disk and parse its AST symbols safely."""
        path = Path(file_path)
        if not path.exists() or not path.is_file():
            return []
        try:
            source_code = path.read_text(encoding="utf-8", errors="replace")
        except Exception:
            return []
        return self.parse(source_code, file_path=str(path))
