"""Language-agnostic AST Parser Registry routing files to Python or TypeScript/JS parsers."""

from __future__ import annotations

from pathlib import Path

from ast_parsers.base import BaseASTParser, ParsedSymbol
from ast_parsers.python_parser import PythonASTParser
from ast_parsers.ts_parser import TypeScriptASTParser

_PYTHON_PARSER = PythonASTParser()
_TS_PARSER = TypeScriptASTParser()

_EXTENSION_REGISTRY: dict[str, BaseASTParser] = {
    ".py": _PYTHON_PARSER,
    ".ts": _TS_PARSER,
    ".tsx": _TS_PARSER,
    ".js": _TS_PARSER,
    ".jsx": _TS_PARSER,
    ".mjs": _TS_PARSER,
    ".cjs": _TS_PARSER,
}

SUPPORTED_EXTENSIONS = frozenset(_EXTENSION_REGISTRY.keys())


def get_parser_for_file(file_path: Path | str) -> BaseASTParser | None:
    """Return the registered AST parser instance for a file extension, or None."""
    suffix = Path(file_path).suffix.lower()
    return _EXTENSION_REGISTRY.get(suffix)


def is_supported_file(file_path: Path | str) -> bool:
    """Return True if the file extension has a registered AST parser."""
    return Path(file_path).suffix.lower() in _EXTENSION_REGISTRY


def parse_file(file_path: Path | str) -> list[ParsedSymbol]:
    """Parse a source file on disk using the language-appropriate AST parser."""
    parser = get_parser_for_file(file_path)
    if parser is None:
        return []
    return parser.parse_file(file_path)


def parse_source(source_code: str, file_path: Path | str = "") -> list[ParsedSymbol]:
    """Parse in-memory source text using the language-appropriate AST parser."""
    parser = get_parser_for_file(file_path) if file_path else _PYTHON_PARSER
    if parser is None:
        return []
    return parser.parse(source_code, file_path=str(file_path) if file_path else "")
