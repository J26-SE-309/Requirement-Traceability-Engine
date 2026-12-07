"""Language-agnostic AST parsers and registry for Requirement Traceability Engine."""

from ast_parsers.base import (
    BaseASTParser,
    ParsedFunction,
    ParsedSymbol,
    TEST_FILE_PATTERN,
    TRACE_DIRECTIVE_PATTERN,
    extract_story_ids_from_comment,
    normalize_lexical_text,
    split_identifier,
)
from ast_parsers.python_parser import PythonASTParser
from ast_parsers.registry import get_parser_for_file, parse_file, parse_source
from ast_parsers.ts_parser import TypeScriptASTParser

__all__ = [
    "BaseASTParser",
    "ParsedSymbol",
    "ParsedFunction",
    "PythonASTParser",
    "TypeScriptASTParser",
    "TEST_FILE_PATTERN",
    "TRACE_DIRECTIVE_PATTERN",
    "extract_story_ids_from_comment",
    "normalize_lexical_text",
    "split_identifier",
    "get_parser_for_file",
    "parse_file",
    "parse_source",
]
