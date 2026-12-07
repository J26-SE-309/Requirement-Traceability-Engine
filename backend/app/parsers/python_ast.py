"""Backward-compatible Python AST parser exports delegating to ast_parsers.python_parser."""

from ast_parsers.base import (
    ParsedFunction,
    ParsedSymbol,
    TEST_FILE_PATTERN,
    TRACE_DIRECTIVE_PATTERN,
    split_identifier,
)
from ast_parsers.python_parser import (
    PythonASTParser,
    _build_semantic_views,
    parse_python_file,
    parse_python_source,
    parse_python_symbols,
)

__all__ = [
    "ParsedSymbol",
    "ParsedFunction",
    "PythonASTParser",
    "TEST_FILE_PATTERN",
    "TRACE_DIRECTIVE_PATTERN",
    "split_identifier",
    "_build_semantic_views",
    "parse_python_symbols",
    "parse_python_source",
    "parse_python_file",
]
