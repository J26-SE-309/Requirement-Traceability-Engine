"""Unit and integration tests for Tree-sitter TypeScript/JS AST Parser & Registry."""

from __future__ import annotations

from pathlib import Path
import time

from fastapi.testclient import TestClient

from app.main import create_app
from ast_parsers.registry import get_parser_for_file, parse_file, parse_source
from ast_parsers.ts_parser import TypeScriptASTParser


def test_ts_parser_extracts_symbols_directives_jsdoc_calls_and_normalization():
    ts_code = (
        "// Trace: STORY-102\n"
        "/** Calculate sales tax for customer jurisdiction. */\n"
        "export const calcTax = async (amount: number, stateCode: string): Promise<number> => {\n"
        "  const rate = taxClient.lookupRate(stateCode);\n"
        "  return roundCurrency(amount * rate);\n"
        "};\n"
        "\n"
        "class InvoiceService {\n"
        "  /* Trace: STORY-103 */\n"
        "  /** Issue invoice receipt. */\n"
        "  issueReceipt(invoiceId: string): boolean {\n"
        "    return ledger.recordReceipt(invoiceId);\n"
        "  }\n"
        "}\n"
        "\n"
        "function formatCurrency(val: number): string {\n"
        "  return val.toFixed(2);\n"
        "}\n"
    )

    symbols = parse_source(ts_code, file_path="src/billingService.ts")
    assert len(symbols) == 3

    s0 = symbols[0]
    assert s0.name == "calcTax"
    assert s0.language == "typescript"
    assert s0.start_line == 3
    assert s0.end_line == 6
    assert s0.trace_tags == ["STORY-102"]
    assert "Calculate sales tax" in (s0.docstring or "")
    assert "lookupRate" in s0.called_symbols
    assert "roundCurrency" in s0.called_symbols
    assert s0.is_test is False
    # Lexical normalization splits camelCase and strips TS keywords/types
    assert "calc tax" in s0.normalized_text
    assert "promise" not in s0.normalized_text.split()
    node = s0.to_symbol_node()
    assert set(node.keys()) == {
        "name",
        "file_path",
        "language",
        "start_line",
        "end_line",
        "trace_tags",
        "docstring",
        "normalized_text",
        "called_symbols",
        "has_assertions",
        "is_test",
    }

    s1 = symbols[1]
    assert s1.name == "issueReceipt"
    assert s1.qualified_name == "InvoiceService.issueReceipt"
    assert s1.trace_tags == ["STORY-103"]
    assert "recordReceipt" in s1.called_symbols

    s2 = symbols[2]
    assert s2.name == "formatCurrency"
    assert s2.trace_tags == []


def test_ts_parser_jest_assertion_gate_and_non_asserted_tests():
    jest_code = (
        "// Trace: STORY-102\n"
        "it('calculates jurisdiction tax accurately', () => {\n"
        "  expect(calcTax(100, 'CA')).toBe(8.25);\n"
        "});\n"
        "\n"
        "test('rejects invalid input', async () => {\n"
        "  await expect(calcTax(-1, 'CA')).rejects.toThrow();\n"
        "});\n"
        "\n"
        "test('empty test block', () => {});\n"
        "\n"
        "it('console log only test', () => {\n"
        "  console.log(calcTax(50, 'NY'));\n"
        "});\n"
    )

    symbols = parse_source(jest_code, file_path="tests/billingService.test.ts")
    assert len(symbols) == 4
    assert all(s.is_test for s in symbols)

    assert symbols[0].has_assertions is True
    assert "calcTax" in symbols[0].called_symbols
    assert symbols[0].trace_tags == ["STORY-102"]

    assert symbols[1].has_assertions is True
    assert symbols[2].has_assertions is False
    assert symbols[3].has_assertions is False


def test_ts_service_and_jest_file_verified_missing_test_and_orphan(tmp_path: Path):
    src_dir = tmp_path / "src"
    tests_dir = tmp_path / "tests"
    src_dir.mkdir()
    tests_dir.mkdir()

    service_file = src_dir / "billingService.ts"
    test_file = tests_dir / "billingService.test.ts"

    service_code = (
        "// Trace: STORY-102\n"
        "/** Compute state sales tax for checkout order. */\n"
        "export const calculateSalesTax = (amount: number): number => {\n"
        "  return Number((amount * 0.08).toFixed(2));\n"
        "};\n"
        "\n"
        "export function renderRandomWidgetBadge(): string {\n"
        "  return 'badge';\n"
        "}\n"
    )
    jest_code = (
        "// Trace: STORY-102\n"
        "it('verifies sales tax calculation', () => {\n"
        "  expect(calculateSalesTax(100)).toBe(8);\n"
        "});\n"
        "\n"
        "// Trace: STORY-102\n"
        "test('unasserted tax smoke check', () => {\n"
        "  console.log(calculateSalesTax(50));\n"
        "});\n"
    )

    service_file.write_text(service_code, encoding="utf-8")
    test_file.write_text(jest_code, encoding="utf-8")

    # Verify registry routing
    assert isinstance(get_parser_for_file(service_file), TypeScriptASTParser)
    assert len(parse_file(service_file)) == 2

    stories = [
        {
            "story_id": "STORY-102",
            "user_story": "Compute state sales tax accurately based on customer jurisdiction.",
            "acceptance_criteria": ["Calculate sales tax", "Round to two decimal places"],
        }
    ]

    client = TestClient(create_app())

    # 1. Service file: calculateSalesTax -> VERIFIED, renderRandomWidgetBadge -> ORPHAN
    res_svc = client.post(
        "/api/v1/trace/file",
        json={"file_path": str(service_file), "file_content": service_code, "stories": stories},
    )
    assert res_svc.status_code == 200
    svc_funcs = {f["name"]: f for f in res_svc.json()["functions"]}
    assert svc_funcs["calculateSalesTax"]["status"] == "VERIFIED"
    assert svc_funcs["renderRandomWidgetBadge"]["status"] == "ORPHAN"

    # 2. Jest test file: test without expect() -> MISSING_TEST, test with expect() -> VERIFIED
    res_test = client.post(
        "/api/v1/trace/file",
        json={"file_path": str(test_file), "file_content": jest_code, "stories": stories},
    )
    assert res_test.status_code == 200
    test_funcs = {f["name"]: f for f in res_test.json()["functions"]}
    assert test_funcs["verifies sales tax calculation"]["status"] == "VERIFIED"
    assert test_funcs["unasserted tax smoke check"]["status"] == "MISSING_TEST"

    # 3. Cytoscape 3-node graph works seamlessly on TypeScript
    res_graph = client.post(
        "/api/v1/trace/graph",
        json={"file_path": str(service_file), "cursor_line": 4, "file_content": service_code, "stories": stories},
    )
    assert res_graph.status_code == 200
    graph_data = res_graph.json()
    assert graph_data["story_id"] == "STORY-102"
    assert graph_data["active_function"] == "calculateSalesTax"


def test_ts_parser_latency_under_5ms():
    sample = (
        "// Trace: STORY-101\n"
        "export const verifyJwt = async (token: string): Promise<boolean> => {\n"
        "  return token.length > 10;\n"
        "};\n"
    ) * 10
    parser = TypeScriptASTParser()
    # Warm single parse, then measure
    parser.parse(sample, file_path="src/perf.ts")
    t0 = time.perf_counter()
    symbols = parser.parse(sample, file_path="src/perf.ts")
    elapsed_ms = (time.perf_counter() - t0) * 1000
    assert len(symbols) == 10
    assert elapsed_ms < 5.0, f"Tree-sitter parse took {elapsed_ms:.2f}ms (> 5ms budget)"
