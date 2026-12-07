/**
 * TypeScript contracts mirroring backend/app/schemas.py.
 */

export interface StoryRef {
  story_id: string;
  user_story: string;
  acceptance_criteria?: string[];
}

export interface CoverageRequest {
  project_id?: string | null;
  stories: StoryRef[];
  workspace_path?: string | null;
  target_file?: string | null;
  file_content?: string | null;
  delta_only?: boolean;
}

export interface LinkedArtifact {
  path: string;
  symbol?: string | null;
  kind: "code" | "test";
  source: "tag" | "semantic";
  similarity: number;
  rationale: string;
}

export interface StoryCoverage {
  story_id: string;
  coverage_pct: number;
  linked_artifacts: LinkedArtifact[];
  unlinked_artifact_count: number;
  has_linked_tests: boolean;
  trace_gaps: string[];
  ac_statuses?: ACStatusItem[];
  model_version: string;
  analysed_at: string;
}

export interface CoverageResponse {
  items: StoryCoverage[];
}

export type TraceStatus = "VERIFIED" | "MISSING_TEST" | "CANDIDATE" | "ORPHAN" | "UNIMPLEMENTED";

export type FunctionTraceStatusKind = "VERIFIED" | "MISSING_TEST" | "CANDIDATE" | "ORPHAN";

export interface SymbolNode {
  name: string;
  file_path: string;
  language: "python" | "typescript" | "javascript";
  start_line: number;
  end_line: number;
  trace_tags: string[];
  docstring: string;
  normalized_text: string;
  called_symbols: string[];
  has_assertions: boolean;
  is_test: boolean;
}

export interface StoryTraceACItem {
  ac_id: string;
  text: string;
  status: TraceStatus;
  matched_symbols: string[];
}

export interface StoryTraceLinkedFunction {
  name: string;
  file_path: string;
  start_line: number;
  score: number;
  status: TraceStatus;
}

export interface StoryTraceLinkedTest {
  name: string;
  file_path: string;
  start_line: number;
  has_assertions: boolean;
  status: TraceStatus;
}

export interface StoryTraceSummary {
  story_id: string;
  title: string;
  status: TraceStatus;
  ac_coverage: StoryTraceACItem[];
  linked_functions: StoryTraceLinkedFunction[];
  linked_tests: StoryTraceLinkedTest[];
}

export interface StoryTraceRequest {
  story_id: string;
  story?: StoryRef | null;
  stories?: StoryRef[];
  workspace_path?: string | null;
  target_file?: string | null;
  file_content?: string | null;
}

export interface FunctionTraceStatus {
  name: string;
  qualified_name: string;
  start_line: number;
  end_line: number;
  kind: "code" | "test";
  status: FunctionTraceStatusKind;
  matched_story_id?: string | null;
  user_story?: string | null;
  acceptance_criteria?: string[];
  similarity: number;
  source: "tag" | "semantic" | "none";
  has_test_assertion: boolean;
  linked_test_symbol?: string | null;
  called_symbols?: string[];
  rationale: string;
  is_stub?: boolean;
}

export interface FileTraceRequest {
  file_path: string;
  file_content?: string | null;
  stories?: StoryRef[];
  delta_only?: boolean;
}

export interface FileTraceResponse {
  file_path: string;
  functions: FunctionTraceStatus[];
  model_version: string;
  latency_ms: number;
  analysed_at: string;
}

export interface GraphRequest {
  file_path: string;
  cursor_line: number;
  file_content?: string | null;
  stories?: StoryRef[];
}

export interface CytoscapeElementData {
  id: string;
  name?: string;
  label?: string;
  type?: "story" | "function" | "test";
  nodeType?: "story" | "code" | "test";
  storyId?: string;
  filePath?: string;
  startLine?: number;
  testName?: string;
  status?: string;
  kind?: string;
  source?: string;
  target?: string;
  similarity?: number;
  has_assertion?: boolean;
  file_path?: string;
  line_start?: number;
  symbol_name?: string;
}

export interface CytoscapeElement {
  data: CytoscapeElementData;
}

export interface CytoscapeGraph {
  elements: CytoscapeElement[];
}

export interface ACStatusItem {
  criterion: string;
  satisfied: boolean;
  similarity: number;
  evidence_symbol?: string | null;
}

export interface GraphResponse {
  graph: CytoscapeGraph;
  active_function?: string | null;
  story_id?: string | null;
  user_story?: string | null;
  ac_statuses?: ACStatusItem[];
  rationale?: string | null;
  latency_ms?: number;
  analysed_at: string;
}

export interface ScaffoldNamingRequest {
  story_id: string;
  user_story: string;
  acceptance_criteria?: string[];
}

export interface ScaffoldNamingResponse {
  story_id: string;
  module_name: string;
  implementation_file: string;
  test_file: string;
  confidence: number;
  top_candidates: string[];
}

export interface GeneratedFunctionSpec {
  name: string;
  criterion: string;
  signature: string;
  description: string;
}

export interface ScaffoldGenerateRequest {
  story_id: string;
  user_story: string;
  acceptance_criteria?: string[];
}

export interface ScaffoldGenerateResponse {
  story_id: string;
  module_name: string;
  implementation_file: string;
  test_file: string;
  implementation_code: string;
  test_code: string;
  functions: GeneratedFunctionSpec[];
  confidence: number;
}

