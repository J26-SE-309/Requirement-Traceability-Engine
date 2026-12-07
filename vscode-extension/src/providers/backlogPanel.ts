/**
 * Sprint Backlog Sidebar Panel for Requirement Traceability Engine.
 *
 * Implements vscode.WebviewViewProvider to render:
 *  - Active-File Scope Filter toggle
 *  - Real-time search/filter input across all sprint backlog stories
 *  - High-confidence active requirement card with backend AI-evaluated AC checklist
 *  - Comprehensive list of all sprint backlog stories with per-story scaffolding
 *  - Bidirectional traceability popup modal for any Story or Acceptance Criterion
 */

import * as crypto from "crypto";
import * as path from "path";
import * as vscode from "vscode";
import { TraceApiClient } from "../api/client";
import {
  ACStatusItem,
  CoverageResponse,
  StoryRef,
  StoryTraceACItem,
  StoryTraceLinkedFunction,
  StoryTraceLinkedTest,
  StoryTraceSummary,
  TraceStatus,
} from "../api/types";
import { StoryManager } from "../stories/storyManager";
import { resolveWorkspaceRootUri } from "../utils/workspaceRoot";

interface CachedCoverageEntry {
  coveragePct: number;
  acStatuses: ACStatusItem[];
  linkedFiles: string[];
  hasTests: boolean;
}

export class TraceBacklogPanelProvider implements vscode.WebviewViewProvider {
  public static readonly viewType = "rte.backlogView";

  private _view?: vscode.WebviewView;
  private _scopeFilterEnabled: boolean = true;
  private _debounceTimer?: NodeJS.Timeout;
  private _cachedCoverage: CoverageResponse | null = null;
  private _storyTraceCache: Map<string, StoryTraceSummary> = new Map();
  private _highlightDecoration?: vscode.TextEditorDecorationType;
  private _highlightTimer?: NodeJS.Timeout;

  constructor(private readonly _extensionUri: vscode.Uri) {}

  public async resolveWebviewView(
    webviewView: vscode.WebviewView,
    _context: vscode.WebviewViewResolveContext,
    _token: vscode.CancellationToken
  ): Promise<void> {
    this._view = webviewView;

    webviewView.webview.options = {
      enableScripts: true,
      localResourceRoots: [this._extensionUri],
    };

    webviewView.webview.html = this._getHtmlForWebview(webviewView.webview);

    webviewView.webview.onDidReceiveMessage(async (message) => {
      if (!message || typeof message !== "object") {
        return;
      }

      if (message.type === "TOGGLE_SCOPE_FILTER") {
        this._scopeFilterEnabled = Boolean(message.value);
        this.updateBacklog();
        return;
      }
      if (message.type === "SCAFFOLD_STORY") {
        await vscode.commands.executeCommand("rte.scaffoldStoryFiles", message.storyId);
        return;
      }
      if (message.type === "REFRESH_BACKLOG") {
        await StoryManager.getInstance().reloadStories();
        this.updateBacklog();
        return;
      }

      if (message.command === "requestStoryTracePopup" && typeof message.storyId === "string") {
        const summary = await this.getStoryTraceSummary(message.storyId);
        if (summary) {
          void this._view?.webview.postMessage({
            command: "renderStoryTracePopup",
            payload: {
              summary,
              selectedAcId: typeof message.acId === "string" ? message.acId : null,
            },
          });
        }
        return;
      }

      if (message.command === "jumpToLocation" && typeof message.filePath === "string") {
        const line = typeof message.startLine === "number" ? message.startLine : 1;
        await this.jumpToLocation(message.filePath, line);
        return;
      }

      if (message.command === "scaffoldAllStories") {
        await vscode.commands.executeCommand("rte.scaffoldAllStories");
        return;
      }

      if (message.command === "scaffoldSingleStory" && typeof message.storyId === "string") {
        await vscode.commands.executeCommand("rte.scaffoldStoryFiles", message.storyId);
        this._storyTraceCache.delete(message.storyId);
        this._cachedCoverage = null;
        this.updateBacklog();
        const refreshed = await this.getStoryTraceSummary(message.storyId, true);
        if (refreshed) {
          void this._view?.webview.postMessage({
            command: "renderStoryTracePopup",
            payload: {
              summary: refreshed,
              selectedAcId: null,
            },
          });
        }
      }
    });

    vscode.window.onDidChangeTextEditorSelection(() => this._debounceUpdate());
    vscode.window.onDidChangeActiveTextEditor(() => this._debounceUpdate());

    await StoryManager.getInstance().reloadStories();
    this.updateBacklog();
  }

  /**
   * Focuses the Backlog Sidebar and opens the Story Traceability popup for a story ID
   * (invoked when tapping a Story node inside the Cytoscape Graph panel).
   */
  public async openStoryTracePopup(storyId: string): Promise<void> {
    await vscode.commands.executeCommand("rte.backlogView.focus");
    const summary = await this.getStoryTraceSummary(storyId);
    if (summary && this._view) {
      void this._view.webview.postMessage({
        command: "renderStoryTracePopup",
        payload: {
          summary,
          selectedAcId: null,
        },
      });
    }
  }

  /**
   * Fetch live story-centric traceability summary from the local backend,
   * falling back to cached coverage data if the backend is offline.
   */
  public async getStoryTraceSummary(
    storyId: string,
    forceRefresh: boolean = false
  ): Promise<StoryTraceSummary | null> {
    const stories = StoryManager.getInstance().getStories();
    const targetStory = stories.find((s) => s.story_id === storyId);
    if (!targetStory) {
      return null;
    }

    if (!forceRefresh && this._storyTraceCache.has(storyId) && !this._cachedCoverage) {
      return this._storyTraceCache.get(storyId) || null;
    }

    const projectUri = resolveWorkspaceRootUri();
    const editor = vscode.window.activeTextEditor;
    const hasTraceableDoc =
      editor &&
      (editor.document.languageId === "python" ||
        editor.document.languageId === "typescript" ||
        editor.document.languageId === "javascript");

    try {
      const summary = await TraceApiClient.getInstance().traceStory({
        story_id: storyId,
        story: targetStory,
        stories,
        workspace_path: projectUri.fsPath,
        target_file: hasTraceableDoc ? editor.document.uri.fsPath : null,
        file_content: hasTraceableDoc ? editor.document.getText() : null,
      });
      this._storyTraceCache.set(storyId, summary);
      return summary;
    } catch {
      const fallback = this._buildFallbackSummaryFromCache(targetStory);
      this._storyTraceCache.set(storyId, fallback);
      return fallback;
    }
  }

  /**
   * Safely resolve a workspace path, open the file in the editor, center the target line,
   * and apply a brief 1.5s highlight decoration.
   */
  public async jumpToLocation(filePath: string, startLine: number = 1): Promise<void> {
    try {
      const trimmed = (filePath || "").trim();
      if (!trimmed) {
        vscode.window.showWarningMessage("No target file path available for this trace link.");
        return;
      }

      const projectUri = resolveWorkspaceRootUri();
      let targetUri: vscode.Uri;

      if (path.isAbsolute(trimmed)) {
        targetUri = vscode.Uri.file(path.normalize(trimmed));
      } else {
        const normalizedRel = trimmed.replace(/\\/g, "/").replace(/^\/+/, "");
        const resolvedFs = path.resolve(projectUri.fsPath, normalizedRel);
        const relCheck = path.relative(path.resolve(projectUri.fsPath), resolvedFs);
        if (relCheck.startsWith("..") || path.isAbsolute(relCheck)) {
          vscode.window.showWarningMessage(`Refused to open path outside workspace: ${trimmed}`);
          return;
        }
        targetUri = vscode.Uri.file(resolvedFs);
      }

      try {
        await vscode.workspace.fs.stat(targetUri);
      } catch {
        vscode.window.showWarningMessage(`Target file not found in workspace: ${trimmed}`);
        return;
      }

      const doc = await vscode.workspace.openTextDocument(targetUri);
      const editor = await vscode.window.showTextDocument(doc, {
        preview: false,
        viewColumn: vscode.ViewColumn.One,
      });

      const lineIndex = Math.min(
        Math.max(0, (Number(startLine) || 1) - 1),
        Math.max(0, doc.lineCount - 1)
      );
      const range = new vscode.Range(lineIndex, 0, lineIndex, 0);
      editor.selection = new vscode.Selection(range.start, range.start);
      editor.revealRange(range, vscode.TextEditorRevealType.InCenter);

      this._applyTemporaryHighlight(editor, range);
    } catch (err: unknown) {
      const msg = err instanceof Error ? err.message : String(err);
      vscode.window.showErrorMessage(`Failed to jump to location: ${msg}`);
    }
  }

  private _applyTemporaryHighlight(editor: vscode.TextEditor, range: vscode.Range): void {
    if (this._highlightTimer) {
      clearTimeout(this._highlightTimer);
      this._highlightTimer = undefined;
    }
    if (this._highlightDecoration) {
      this._highlightDecoration.dispose();
      this._highlightDecoration = undefined;
    }

    const decoration = vscode.window.createTextEditorDecorationType({
      backgroundColor: new vscode.ThemeColor("editor.findMatchHighlightBackground"),
      isWholeLine: true,
    });
    this._highlightDecoration = decoration;
    editor.setDecorations(decoration, [range]);

    this._highlightTimer = setTimeout(() => {
      decoration.dispose();
      if (this._highlightDecoration === decoration) {
        this._highlightDecoration = undefined;
      }
      this._highlightTimer = undefined;
    }, 1500);
  }

  private _buildFallbackSummaryFromCache(story: StoryRef): StoryTraceSummary {
    const item = this._cachedCoverage?.items?.find((it) => it.story_id === story.story_id);
    const projectRoot = resolveWorkspaceRootUri().fsPath;
    const toRel = (rawPath: string): string => {
      if (!rawPath) {
        return "unknown.py";
      }
      if (path.isAbsolute(rawPath)) {
        const rel = path.relative(projectRoot, rawPath);
        if (!rel.startsWith("..") && !path.isAbsolute(rel)) {
          return rel.replace(/\\/g, "/");
        }
      }
      return rawPath.replace(/\\/g, "/");
    };

    const linkedFunctions: StoryTraceLinkedFunction[] = [];
    const linkedTests: StoryTraceLinkedTest[] = [];
    const hasTests = Boolean(item?.has_linked_tests);

    for (const art of item?.linked_artifacts || []) {
      const relPath = toRel(art.path);
      if (art.kind === "code") {
        linkedFunctions.push({
          name: art.symbol || path.basename(relPath, path.extname(relPath)),
          file_path: relPath,
          start_line: 1,
          score: Math.max(0, Math.min(1, art.similarity ?? 0)),
          status: hasTests ? "VERIFIED" : "MISSING_TEST",
        });
      } else {
        linkedTests.push({
          name: art.symbol || path.basename(relPath, path.extname(relPath)),
          file_path: relPath,
          start_line: 1,
          has_assertions: hasTests,
          status: hasTests ? "VERIFIED" : "MISSING_TEST",
        });
      }
    }

    let status: TraceStatus = "UNIMPLEMENTED";
    if (linkedFunctions.length > 0 && hasTests) {
      status = "VERIFIED";
    } else if (linkedFunctions.length > 0) {
      status = "MISSING_TEST";
    }

    const criteria = story.acceptance_criteria || [];
    const acCoverage: StoryTraceACItem[] = criteria.map((rawAc, idx) => {
      const match = /^((?:AC)-\d+)\s*:\s*(.*)$/i.exec(rawAc);
      const acId = match ? match[1].toUpperCase() : `AC-${idx + 1}`;
      const acText = match ? match[2].trim() : rawAc;
      const acMatch = (item?.ac_statuses || []).find(
        (st) => st.criterion.toLowerCase().includes(acText.toLowerCase()) || acText.toLowerCase().includes(st.criterion.toLowerCase())
      );
      const satisfied = Boolean(acMatch?.satisfied);
      const acStatus: TraceStatus = satisfied
        ? hasTests
          ? "VERIFIED"
          : "MISSING_TEST"
        : "UNIMPLEMENTED";

      return {
        ac_id: acId,
        text: acText,
        status: acStatus,
        matched_symbols: satisfied && acMatch?.evidence_symbol ? [acMatch.evidence_symbol] : [],
      };
    });

    return {
      story_id: story.story_id,
      title: story.user_story,
      status,
      ac_coverage: acCoverage,
      linked_functions: linkedFunctions,
      linked_tests: linkedTests,
    };
  }

  public updateBacklog(): void {
    if (!this._view) {
      return;
    }

    const stories = StoryManager.getInstance().getStories();
    const editor = vscode.window.activeTextEditor;
    const projectUri = resolveWorkspaceRootUri();
    const client = TraceApiClient.getInstance();

    if (!editor || (editor.document.languageId !== "python" && editor.document.languageId !== "typescript")) {
      void client
        .getCoverage({
          workspace_path: projectUri.fsPath,
          stories: stories,
        })
        .then((coverageRes) => {
          this._cachedCoverage = coverageRes;
          const coverageMap = this._buildCoverageMap(coverageRes);
          this._view?.webview.postMessage({
            type: "UPDATE_BACKLOG",
            activeStoryId: stories[0]?.story_id || "STORY-101",
            stories: stories,
            scopeFilterEnabled: this._scopeFilterEnabled,
            fileContent: "",
            activeAcStatuses: [],
            coverageMap: coverageMap,
          });
        })
        .catch(() => {
          this._view?.webview.postMessage({
            type: "UPDATE_BACKLOG",
            activeStoryId: stories[0]?.story_id || "STORY-101",
            stories: stories,
            scopeFilterEnabled: this._scopeFilterEnabled,
            fileContent: "",
            activeAcStatuses: [],
            coverageMap: {},
          });
        });
      return;
    }

    const cursorLine = editor.selection.active.line + 1;
    void this._fetchAndRenderStories(editor.document, cursorLine);
  }

  private _debounceUpdate(): void {
    if (this._debounceTimer) {
      clearTimeout(this._debounceTimer);
    }
    this._debounceTimer = setTimeout(() => {
      this.updateBacklog();
    }, 150);
  }

  private _buildCoverageMap(coverageRes: CoverageResponse | null): Record<string, CachedCoverageEntry> {
    const map: Record<string, CachedCoverageEntry> = {};
    if (coverageRes && Array.isArray(coverageRes.items)) {
      for (const it of coverageRes.items) {
        const files: string[] = [];
        if (Array.isArray(it.linked_artifacts)) {
          for (const a of it.linked_artifacts) {
            if (a.path) {
              const parts = a.path.replace(/\\/g, "/").split("/");
              files.push(parts.slice(-2).join("/"));
            }
          }
        }
        map[it.story_id] = {
          coveragePct: it.coverage_pct ?? 0,
          acStatuses: it.ac_statuses || [],
          linkedFiles: Array.from(new Set(files)),
          hasTests: Boolean(it.has_linked_tests),
        };
      }
    }
    return map;
  }

  private async _fetchAndRenderStories(document: vscode.TextDocument, cursorLine: number): Promise<void> {
    if (!this._view) {
      return;
    }

    const fileContent = document.getText();
    const stories = StoryManager.getInstance().getStories();
    const projectUri = resolveWorkspaceRootUri();

    try {
      const client = TraceApiClient.getInstance();
      const [graphResponse, coverageResponse] = await Promise.all([
        client.traceGraph({
          file_path: document.uri.fsPath,
          cursor_line: cursorLine,
          file_content: fileContent,
          stories: stories,
        }),
        client
          .getCoverage({
            workspace_path: projectUri.fsPath,
            stories: stories,
          })
          .catch(() => null),
      ]);

      this._cachedCoverage = coverageResponse;
      const activeStoryId = graphResponse.story_id || (stories[0] ? stories[0].story_id : "STORY-101");
      const coverageMap = this._buildCoverageMap(coverageResponse);

      this._view.webview.postMessage({
        type: "UPDATE_BACKLOG",
        activeStoryId: activeStoryId,
        stories: stories,
        scopeFilterEnabled: this._scopeFilterEnabled,
        fileContent: fileContent,
        activeAcStatuses: (graphResponse.ac_statuses as ACStatusItem[]) || [],
        coverageMap: coverageMap,
      });
    } catch {
      const fallbackStoryId = stories[0] ? stories[0].story_id : "STORY-101";
      this._view.webview.postMessage({
        type: "UPDATE_BACKLOG",
        activeStoryId: fallbackStoryId,
        stories: stories,
        scopeFilterEnabled: this._scopeFilterEnabled,
        fileContent: fileContent,
        activeAcStatuses: [],
        coverageMap: {},
      });
    }
  }

  private _getHtmlForWebview(_webview: vscode.Webview): string {
    const nonce = crypto.randomBytes(16).toString("base64");

    return `<!DOCTYPE html>
<html lang="en">
<head>
  <meta charset="UTF-8">
  <meta name="viewport" content="width=device-width, initial-scale=1.0">
  <meta http-equiv="Content-Security-Policy" content="default-src 'none'; style-src 'nonce-${nonce}'; script-src 'nonce-${nonce}';">
  <title>Sprint Backlog</title>
  <style nonce="${nonce}">
    :root {
      --bg: var(--vscode-sideBar-background, #0d1117);
      --card-bg: var(--vscode-editor-background, #161b22);
      --card-active-bg: var(--vscode-list-inactiveSelectionBackground, #171e2e);
      --modal-bg: var(--vscode-editorWidget-background, var(--vscode-editor-background, #161b22));
      --border: var(--vscode-widget-border, var(--vscode-panel-border, #30363d));
      --border-active: var(--vscode-focusBorder, #1f6feb);
      --text-main: var(--vscode-foreground, #f0f6fc);
      --text-muted: var(--vscode-descriptionForeground, #8b949e);
      --input-bg: var(--vscode-input-background, #090d13);
      --input-fg: var(--vscode-input-foreground, var(--text-main));
      --input-border: var(--vscode-input-border, var(--border));
      --btn-bg: var(--vscode-button-background, #1f6feb);
      --btn-fg: var(--vscode-button-foreground, #ffffff);
      --btn-hover: var(--vscode-button-hoverBackground, #388bfd);
      --btn-sec-bg: var(--vscode-button-secondaryBackground, rgba(139, 148, 158, 0.16));
      --btn-sec-fg: var(--vscode-button-secondaryForeground, var(--text-main));
      --btn-sec-hover: var(--vscode-button-secondaryHoverBackground, rgba(139, 148, 158, 0.28));
      --badge-bg: var(--vscode-badge-background, rgba(31, 111, 235, 0.2));
      --badge-fg: var(--vscode-badge-foreground, #58a6ff);
      --hover-bg: var(--vscode-list-hoverBackground, rgba(88, 166, 255, 0.1));
      --blue: var(--vscode-textLink-foreground, #58a6ff);
      --green: #3fb950;
      --amber: #e3b341;
      --red: #f85149;
      --font-code: var(--vscode-editor-font-family, ui-monospace, SFMono-Regular, "SF Mono", Menlo, Consolas, monospace);
    }

    * { box-sizing: border-box; }

    body, html {
      margin: 0;
      padding: 0;
      width: 100%;
      height: 100%;
      background-color: var(--bg);
      color: var(--text-main);
      font-family: var(--vscode-font-family, -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, Helvetica, Arial, sans-serif);
      overflow-x: hidden;
      overflow-y: auto;
    }

    #container {
      padding: 10px;
      display: flex;
      flex-direction: column;
      gap: 10px;
      min-height: 100%;
    }

    .header-bar {
      display: flex;
      justify-content: space-between;
      align-items: center;
      flex-wrap: wrap;
      gap: 6px;
    }
    .header-title-wrap {
      display: flex;
      align-items: center;
      gap: 6px;
      flex-wrap: wrap;
    }
    .header-title {
      font-size: 11px;
      font-weight: 700;
      letter-spacing: 0.08em;
      color: var(--text-muted);
      text-transform: uppercase;
    }
    .count-badge {
      font-size: 10px;
      font-weight: 600;
      background: var(--badge-bg);
      color: var(--badge-fg);
      padding: 1px 6px;
      border-radius: 10px;
    }

    .search-row {
      display: flex;
      width: 100%;
    }
    .search-input {
      width: 100%;
      background: var(--input-bg);
      border: 1px solid var(--input-border);
      border-radius: 4px;
      padding: 6px 8px;
      color: var(--input-fg);
      font-size: 12px;
      outline: none;
      transition: border-color 0.15s ease;
    }
    .search-input:focus {
      border-color: var(--border-active);
    }
    .search-input::placeholder {
      color: var(--text-muted);
    }

    .filter-row {
      display: flex;
      justify-content: space-between;
      align-items: center;
      gap: 8px;
      padding-bottom: 8px;
      border-bottom: 1px solid var(--border);
    }
    .filter-label {
      font-size: 12px;
      color: var(--text-main);
      font-weight: 500;
    }

    .switch {
      position: relative;
      display: inline-block;
      width: 32px;
      height: 18px;
      flex-shrink: 0;
    }
    .switch input {
      opacity: 0;
      width: 0;
      height: 0;
    }
    .slider {
      position: absolute;
      cursor: pointer;
      top: 0; left: 0; right: 0; bottom: 0;
      background-color: var(--btn-sec-bg);
      transition: .2s;
      border-radius: 18px;
      border: 1px solid var(--border);
    }
    .slider:before {
      position: absolute;
      content: "";
      height: 12px;
      width: 12px;
      left: 2px;
      bottom: 2px;
      background-color: var(--text-muted);
      transition: .2s;
      border-radius: 50%;
    }
    input:checked + .slider {
      background-color: var(--btn-bg);
      border-color: var(--border-active);
    }
    input:checked + .slider:before {
      transform: translateX(14px);
      background-color: var(--btn-fg);
    }

    .section-label {
      font-size: 10px;
      font-weight: 700;
      letter-spacing: 0.06em;
      color: var(--text-muted);
      text-transform: uppercase;
      margin-top: 4px;
      margin-bottom: 6px;
      display: flex;
      align-items: center;
      justify-content: space-between;
    }
    .section-label-spaced {
      margin-top: 12px;
    }

    .empty-backlog {
      color: var(--text-muted);
      font-size: 12px;
      text-align: center;
      padding: 20px 8px;
    }

    .story-card {
      background: var(--card-bg);
      border: 1px solid var(--border);
      border-radius: 6px;
      padding: 10px;
      margin-bottom: 10px;
      transition: border-color 0.15s ease, box-shadow 0.15s ease;
    }
    .story-card.active-card {
      background: var(--card-active-bg);
      border: 1.5px solid var(--border-active);
    }

    .card-top {
      display: flex;
      flex-wrap: wrap;
      justify-content: space-between;
      align-items: center;
      gap: 6px;
      margin-bottom: 6px;
    }
    .id-cluster {
      display: flex;
      align-items: center;
      flex-wrap: wrap;
      gap: 5px;
      min-width: 0;
    }
    .card-top-right {
      display: flex;
      align-items: center;
      flex-wrap: wrap;
      gap: 5px;
    }
    .story-id {
      font-size: 12px;
      font-weight: 700;
      color: var(--blue);
      font-family: var(--font-code);
    }
    .active-badge {
      font-size: 9px;
      font-weight: 700;
      color: var(--badge-fg);
      background: var(--badge-bg);
      border: 1px solid var(--border-active);
      padding: 1px 5px;
      border-radius: 4px;
      letter-spacing: 0.04em;
    }

    .trace-details-btn {
      background: var(--btn-bg);
      color: var(--btn-fg);
      border: 1px solid transparent;
      border-radius: 4px;
      padding: 2px 7px;
      font-size: 10px;
      font-weight: 600;
      cursor: pointer;
      font-family: inherit;
      line-height: 1.4;
      white-space: nowrap;
      transition: background 0.15s ease;
    }
    .trace-details-btn:hover {
      background: var(--btn-hover);
    }
    .trace-details-btn:focus-visible {
      outline: 1px solid var(--border-active);
      outline-offset: 1px;
    }

    .status-badge {
      font-size: 10px;
      font-weight: 700;
      padding: 2px 7px;
      border-radius: 12px;
      display: inline-flex;
      align-items: center;
      gap: 4px;
      letter-spacing: 0.03em;
      font-family: var(--font-code);
      white-space: nowrap;
    }
    .status-badge.status-verified {
      background: rgba(46, 160, 67, 0.18);
      border: 1px solid rgba(63, 185, 80, 0.5);
      color: var(--green);
    }
    .status-badge.status-missing-test {
      background: rgba(210, 153, 34, 0.18);
      border: 1px solid rgba(210, 153, 34, 0.5);
      color: var(--amber);
    }
    .status-badge.status-candidate {
      background: var(--badge-bg);
      border: 1px solid var(--border-active);
      color: var(--badge-fg);
    }
    .status-badge.status-unlinked {
      background: var(--btn-sec-bg);
      border: 1px solid var(--border);
      color: var(--text-muted);
    }

    .status-filter-bar {
      display: flex;
      flex-wrap: wrap;
      gap: 5px;
      margin-bottom: 4px;
    }
    .status-filter-btn {
      background: var(--card-bg);
      border: 1px solid var(--border);
      color: var(--text-muted);
      border-radius: 6px;
      padding: 4px 7px;
      font-size: 11px;
      font-weight: 600;
      cursor: pointer;
      display: inline-flex;
      align-items: center;
      gap: 4px;
      transition: all 0.15s ease;
      white-space: nowrap;
    }
    .status-filter-btn:hover {
      border-color: var(--border-active);
      color: var(--text-main);
      background: var(--hover-bg);
    }
    .status-filter-btn.active {
      background: var(--badge-bg);
      border-color: var(--border-active);
      color: var(--badge-fg);
    }
    .status-dot {
      width: 7px;
      height: 7px;
      border-radius: 50%;
      display: inline-block;
    }
    .dot-verified { background: var(--green); }
    .dot-missing { background: var(--amber); }
    .dot-unlinked { background: var(--text-muted); }
    .filter-count {
      font-size: 10px;
      padding: 0 5px;
      border-radius: 10px;
      background: var(--btn-sec-bg);
      font-family: var(--font-code);
    }

    .linked-files {
      font-size: 10px;
      color: var(--green);
      font-family: var(--font-code);
      margin-bottom: 6px;
      overflow-wrap: anywhere;
    }

    .story-title {
      font-size: 12px;
      font-weight: 500;
      color: var(--text-main);
      margin-bottom: 8px;
      line-height: 1.4;
      overflow-wrap: break-word;
    }

    .ac-toggle-header {
      font-size: 10px;
      font-weight: 600;
      color: var(--text-muted);
      text-transform: uppercase;
      letter-spacing: 0.05em;
      margin-bottom: 4px;
      display: flex;
      justify-content: space-between;
      align-items: center;
    }
    .ac-list {
      display: flex;
      flex-direction: column;
      gap: 3px;
    }
    .ac-item {
      display: flex;
      align-items: flex-start;
      gap: 6px;
      font-size: 11px;
      color: var(--text-muted);
      line-height: 1.35;
      font-family: var(--font-code);
      padding: 4px 5px;
      margin: 0 -5px;
      border-radius: 4px;
      cursor: pointer;
      transition: background-color 0.12s ease, color 0.12s ease;
    }
    .ac-item:hover {
      background-color: var(--hover-bg);
      color: var(--text-main);
    }
    .ac-item:focus-visible {
      outline: 1px solid var(--border-active);
      background-color: var(--hover-bg);
    }
    .ac-checkbox {
      margin-top: 2px;
      width: 13px;
      height: 13px;
      border-radius: 3px;
      border: 1.5px solid var(--border);
      display: flex;
      align-items: center;
      justify-content: center;
      font-size: 9px;
      flex-shrink: 0;
    }
    .ac-checkbox.checked {
      border-color: var(--green);
      color: var(--green);
      background: rgba(46, 160, 67, 0.12);
    }
    .ac-checkbox.unchecked {
      border-color: var(--text-muted);
      color: transparent;
      background: transparent;
    }
    .ac-text {
      min-width: 0;
      overflow-wrap: break-word;
    }
    .ac-text.active {
      color: var(--text-main);
    }

    .card-actions {
      margin-top: 8px;
      padding-top: 8px;
      border-top: 1px solid var(--border);
      display: flex;
      flex-wrap: wrap;
      justify-content: flex-end;
      gap: 6px;
    }
    .scaffold-btn {
      background: var(--btn-sec-bg);
      color: var(--btn-sec-fg);
      border: 1px solid var(--border);
      border-radius: 4px;
      padding: 4px 9px;
      font-size: 11px;
      font-weight: 600;
      cursor: pointer;
      display: inline-flex;
      align-items: center;
      gap: 4px;
      font-family: inherit;
      transition: background 0.15s ease;
    }
    .scaffold-btn:hover {
      background: var(--btn-sec-hover);
    }

    /* Dismissible Traceability Modal / Popover */
    .modal-backdrop {
      position: fixed;
      inset: 0;
      background: rgba(0, 0, 0, 0.58);
      z-index: 1000;
      display: flex;
      align-items: center;
      justify-content: center;
      padding: 8px;
    }
    .modal-backdrop.hidden {
      display: none;
    }
    .trace-modal {
      width: 100%;
      max-width: 440px;
      max-height: 90vh;
      overflow-y: auto;
      background: var(--modal-bg);
      border: 1px solid var(--border);
      border-radius: 8px;
      padding: 12px;
      box-shadow: 0 10px 28px rgba(0, 0, 0, 0.45);
      display: flex;
      flex-direction: column;
      gap: 10px;
    }
    .modal-header {
      display: flex;
      flex-wrap: wrap;
      justify-content: space-between;
      align-items: center;
      gap: 6px;
      padding-bottom: 8px;
      border-bottom: 1px solid var(--border);
    }
    .modal-header-left {
      display: flex;
      flex-wrap: wrap;
      align-items: center;
      gap: 6px;
      min-width: 0;
    }
    .modal-close-btn {
      background: transparent;
      border: 1px solid var(--border);
      color: var(--text-muted);
      border-radius: 4px;
      width: 24px;
      height: 24px;
      font-size: 14px;
      line-height: 1;
      cursor: pointer;
      display: inline-flex;
      align-items: center;
      justify-content: center;
      flex-shrink: 0;
    }
    .modal-close-btn:hover {
      background: var(--hover-bg);
      color: var(--text-main);
    }
    .modal-story-title {
      font-size: 12px;
      line-height: 1.45;
      color: var(--text-main);
      margin: 0;
      overflow-wrap: break-word;
    }
    .modal-section {
      display: flex;
      flex-direction: column;
      gap: 6px;
    }
    .modal-section-title {
      font-size: 10px;
      font-weight: 700;
      letter-spacing: 0.06em;
      text-transform: uppercase;
      color: var(--text-muted);
    }
    .trace-item-row {
      background: var(--card-bg);
      border: 1px solid var(--border);
      border-radius: 5px;
      padding: 7px 8px;
      display: flex;
      flex-wrap: wrap;
      justify-content: space-between;
      align-items: center;
      gap: 6px;
    }
    .trace-item-row.ac-focused {
      border-color: var(--border-active);
      background: var(--card-active-bg);
    }
    .trace-item-info {
      display: flex;
      flex-direction: column;
      gap: 2px;
      min-width: 0;
      flex: 1 1 140px;
    }
    .trace-item-name {
      font-size: 11px;
      font-weight: 700;
      font-family: var(--font-code);
      color: var(--text-main);
      overflow-wrap: anywhere;
    }
    .trace-item-meta {
      font-size: 10px;
      color: var(--text-muted);
      font-family: var(--font-code);
      display: flex;
      flex-wrap: wrap;
      align-items: center;
      gap: 6px;
      overflow-wrap: anywhere;
    }
    .score-pill {
      background: var(--badge-bg);
      color: var(--badge-fg);
      padding: 1px 5px;
      border-radius: 4px;
      font-weight: 600;
    }
    .assertion-badge {
      font-size: 10px;
      font-weight: 600;
      padding: 1px 6px;
      border-radius: 4px;
      white-space: nowrap;
    }
    .assertion-ok {
      background: rgba(46, 160, 67, 0.18);
      color: var(--green);
      border: 1px solid rgba(63, 185, 80, 0.45);
    }
    .assertion-missing {
      background: rgba(248, 81, 73, 0.16);
      color: var(--red);
      border: 1px solid rgba(248, 81, 73, 0.45);
    }
    .jump-btn {
      background: var(--btn-sec-bg);
      color: var(--btn-sec-fg);
      border: 1px solid var(--border);
      border-radius: 4px;
      padding: 4px 8px;
      font-size: 11px;
      font-weight: 600;
      cursor: pointer;
      white-space: nowrap;
      font-family: inherit;
    }
    .jump-btn:hover {
      background: var(--btn-sec-hover);
      border-color: var(--border-active);
    }
    .empty-impl-notice {
      background: var(--card-bg);
      border: 1px dashed var(--border);
      border-radius: 6px;
      padding: 10px;
      display: flex;
      flex-direction: column;
      gap: 8px;
      font-size: 11px;
      color: var(--text-muted);
      line-height: 1.4;
    }
    .scaffold-primary-btn {
      background: var(--btn-bg);
      color: var(--btn-fg);
      border: 1px solid transparent;
      border-radius: 4px;
      padding: 6px 10px;
      font-size: 11px;
      font-weight: 600;
      cursor: pointer;
      font-family: inherit;
      align-self: flex-start;
    }
    .scaffold-primary-btn:hover {
      background: var(--btn-hover);
    }
    .scaffold-primary-btn:disabled {
      opacity: 0.65;
      cursor: wait;
    }
    .scaffold-all-btn {
      background: var(--btn-bg);
      color: var(--btn-fg);
      border: 1px solid transparent;
      border-radius: 4px;
      padding: 3px 8px;
      font-size: 10px;
      font-weight: 600;
      cursor: pointer;
      font-family: inherit;
      white-space: nowrap;
      transition: background 0.15s ease, opacity 0.15s ease;
    }
    .scaffold-all-btn:hover:not(:disabled) {
      background: var(--btn-hover);
    }
    .scaffold-all-btn:disabled {
      opacity: 0.45;
      cursor: not-allowed;
    }
    .muted-note {
      font-size: 11px;
      color: var(--text-muted);
    }

    .footer-bar {
      margin-top: auto;
      padding-top: 10px;
      font-size: 11px;
      color: var(--text-muted);
      border-top: 1px solid var(--border);
      text-align: center;
    }
  </style>
</head>
<body>
  <div id="container">
    <div class="header-bar">
      <div class="header-title-wrap">
        <span class="header-title">SPRINT BACKLOG</span>
        <span class="count-badge" id="sprint-count-badge">0 Stories</span>
      </div>
      <button type="button" id="scaffold-all-btn" class="scaffold-all-btn" data-action="scaffold-all-unimplemented" disabled title="No unimplemented stories remaining">
        ⚡ Scaffold All Unimplemented
      </button>
    </div>

    <div class="search-row">
      <input type="text" id="search-input" class="search-input" placeholder="Filter backlog stories...">
    </div>

    <div class="filter-row">
      <span class="filter-label">Active-File Scope Filter</span>
      <label class="switch">
        <input type="checkbox" id="scope-toggle" checked>
        <span class="slider"></span>
      </label>
    </div>

    <div class="status-filter-bar">
      <button type="button" class="status-filter-btn active" data-action="filter-status" data-status="ALL">
        All <span class="filter-count" id="count-all">0</span>
      </button>
      <button type="button" class="status-filter-btn" data-action="filter-status" data-status="VERIFIED">
        <span class="status-dot dot-verified"></span> Verified <span class="filter-count" id="count-verified">0</span>
      </button>
      <button type="button" class="status-filter-btn" data-action="filter-status" data-status="MISSING_TEST">
        <span class="status-dot dot-missing"></span> Missing Test <span class="filter-count" id="count-missing">0</span>
      </button>
      <button type="button" class="status-filter-btn" data-action="filter-status" data-status="UNLINKED">
        <span class="status-dot dot-unlinked"></span> Unlinked <span class="filter-count" id="count-unlinked">0</span>
      </button>
    </div>

    <div id="stories-wrapper">
      <div id="active-section-container"></div>
      <div id="all-stories-container"></div>
    </div>

    <div class="footer-bar">
      <span id="footer-text">Sprint backlog synchronized with RTE INT8 engine</span>
    </div>
  </div>

  <!-- Dismissible Traceability Popup Modal -->
  <div id="trace-modal-backdrop" class="modal-backdrop hidden" role="dialog" aria-modal="true" aria-labelledby="modal-story-id">
    <div class="trace-modal" id="trace-modal-card">
      <div class="modal-header">
        <div class="modal-header-left">
          <span class="story-id" id="modal-story-id"></span>
          <span class="status-badge" id="modal-status-badge"></span>
        </div>
        <button type="button" class="modal-close-btn" data-action="close-popup" aria-label="Close traceability details">×</button>
      </div>
      <p class="modal-story-title" id="modal-story-title"></p>
      <div id="modal-body"></div>
    </div>
  </div>

  <script nonce="${nonce}">
    const vscode = acquireVsCodeApi();

    let currentStories = [];
    let currentActiveStoryId = null;
    let currentScopeFilter = true;
    let currentStatusFilter = 'ALL';
    let currentFileContent = '';
    let currentActiveAcStatuses = [];
    let currentCoverageMap = {};
    let currentSearchTerm = '';

    const scopeToggle = document.getElementById('scope-toggle');
    const searchInput = document.getElementById('search-input');
    const modalBackdrop = document.getElementById('trace-modal-backdrop');
    const modalStoryId = document.getElementById('modal-story-id');
    const modalStatusBadge = document.getElementById('modal-status-badge');
    const modalStoryTitle = document.getElementById('modal-story-title');
    const modalBody = document.getElementById('modal-body');

    function escapeHtml(value) {
      return String(value ?? '')
        .replace(/&/g, '&amp;')
        .replace(/</g, '&lt;')
        .replace(/>/g, '&gt;')
        .replace(/"/g, '&quot;')
        .replace(/'/g, '&#39;');
    }

    function statusClassName(status) {
      switch (status) {
        case 'VERIFIED':
          return 'status-verified';
        case 'MISSING_TEST':
          return 'status-missing-test';
        case 'CANDIDATE':
          return 'status-candidate';
        default:
          return 'status-unlinked';
      }
    }

    function statusLabel(status) {
      switch (status) {
        case 'VERIFIED':
          return '✓ VERIFIED';
        case 'MISSING_TEST':
          return '⚠️ MISSING_TEST';
        case 'CANDIDATE':
          return '🔍 CANDIDATE';
        case 'ORPHAN':
          return '○ ORPHAN';
        default:
          return '○ UNIMPLEMENTED';
      }
    }

    function openPopupModal(summary, selectedAcId) {
      if (!summary) return;
      modalStoryId.textContent = summary.story_id || '';
      modalStatusBadge.className = 'status-badge ' + statusClassName(summary.status);
      modalStatusBadge.textContent = statusLabel(summary.status);
      modalStoryTitle.textContent = summary.title || '';

      modalBody.innerHTML = '';

      // 1. Acceptance Criteria Coverage
      const acList = summary.ac_coverage || [];
      if (acList.length > 0) {
        const acSection = document.createElement('div');
        acSection.className = 'modal-section';

        const acHeader = document.createElement('div');
        acHeader.className = 'modal-section-title';
        acHeader.textContent = 'Acceptance Criteria (' + acList.length + ')';
        acSection.appendChild(acHeader);

        acList.forEach(ac => {
          const row = document.createElement('div');
          const isFocused = selectedAcId && ac.ac_id && ac.ac_id.toUpperCase() === selectedAcId.toUpperCase();
          row.className = 'trace-item-row' + (isFocused ? ' ac-focused' : '');

          const info = document.createElement('div');
          info.className = 'trace-item-info';

          const titleEl = document.createElement('div');
          titleEl.className = 'trace-item-name';
          titleEl.textContent = (ac.ac_id || 'AC') + ': ' + (ac.text || '');
          info.appendChild(titleEl);

          const meta = document.createElement('div');
          meta.className = 'trace-item-meta';
          const symbols = (ac.matched_symbols || []).join(', ');
          meta.textContent = symbols ? 'Matched: ' + symbols : 'No matched symbols yet';
          info.appendChild(meta);

          const acBadge = document.createElement('span');
          acBadge.className = 'status-badge ' + statusClassName(ac.status);
          acBadge.textContent = ac.status || 'UNIMPLEMENTED';

          row.appendChild(info);
          row.appendChild(acBadge);
          acSection.appendChild(row);
        });

        modalBody.appendChild(acSection);
      }

      // 2. Linked Implementation Functions
      const fnSection = document.createElement('div');
      fnSection.className = 'modal-section';
      const fnHeader = document.createElement('div');
      fnHeader.className = 'modal-section-title';
      const linkedFns = summary.linked_functions || [];
      fnHeader.textContent = 'Linked Implementation Functions (' + linkedFns.length + ')';
      fnSection.appendChild(fnHeader);

      if (linkedFns.length === 0) {
        const emptyBox = document.createElement('div');
        emptyBox.className = 'empty-impl-notice';

        const noticeText = document.createElement('div');
        noticeText.textContent = 'UNIMPLEMENTED: No linked implementation functions were found for this user story.';
        emptyBox.appendChild(noticeText);

        const scaffoldBtn = document.createElement('button');
        scaffoldBtn.type = 'button';
        scaffoldBtn.className = 'scaffold-primary-btn';
        scaffoldBtn.dataset.action = 'scaffold-single-story';
        scaffoldBtn.dataset.storyId = summary.story_id;
        scaffoldBtn.textContent = '⚡ Scaffold Starter Code';
        emptyBox.appendChild(scaffoldBtn);

        fnSection.appendChild(emptyBox);
      } else {
        linkedFns.forEach(fn => {
          const row = document.createElement('div');
          row.className = 'trace-item-row';

          const info = document.createElement('div');
          info.className = 'trace-item-info';

          const nameEl = document.createElement('div');
          nameEl.className = 'trace-item-name';
          nameEl.textContent = fn.name + '()';
          info.appendChild(nameEl);

          const meta = document.createElement('div');
          meta.className = 'trace-item-meta';

          const locSpan = document.createElement('span');
          locSpan.textContent = (fn.file_path || '') + ':L' + (fn.start_line || 1);
          meta.appendChild(locSpan);

          const scoreSpan = document.createElement('span');
          scoreSpan.className = 'score-pill';
          scoreSpan.textContent = 'score ' + Number(fn.score || 0).toFixed(2);
          meta.appendChild(scoreSpan);

          info.appendChild(meta);

          const jumpBtn = document.createElement('button');
          jumpBtn.type = 'button';
          jumpBtn.className = 'jump-btn';
          jumpBtn.dataset.action = 'jump-to-location';
          jumpBtn.dataset.filePath = fn.file_path || '';
          jumpBtn.dataset.startLine = String(fn.start_line || 1);
          jumpBtn.textContent = 'Jump to Code';

          row.appendChild(info);
          row.appendChild(jumpBtn);
          fnSection.appendChild(row);
        });
      }
      modalBody.appendChild(fnSection);

      // 3. Linked Test Fixtures
      const testSection = document.createElement('div');
      testSection.className = 'modal-section';
      const testHeader = document.createElement('div');
      testHeader.className = 'modal-section-title';
      const linkedTests = summary.linked_tests || [];
      testHeader.textContent = 'Linked Test Fixtures (' + linkedTests.length + ')';
      testSection.appendChild(testHeader);

      if (linkedTests.length === 0) {
        const noTestNote = document.createElement('div');
        noTestNote.className = 'muted-note';
        noTestNote.textContent = 'No linked unit test fixtures found.';
        testSection.appendChild(noTestNote);
      } else {
        linkedTests.forEach(t => {
          const row = document.createElement('div');
          row.className = 'trace-item-row';

          const info = document.createElement('div');
          info.className = 'trace-item-info';

          const nameEl = document.createElement('div');
          nameEl.className = 'trace-item-name';
          nameEl.textContent = t.name + '()';
          info.appendChild(nameEl);

          const meta = document.createElement('div');
          meta.className = 'trace-item-meta';

          const locSpan = document.createElement('span');
          locSpan.textContent = (t.file_path || '') + ':L' + (t.start_line || 1);
          meta.appendChild(locSpan);

          const assertBadge = document.createElement('span');
          assertBadge.className = 'assertion-badge ' + (t.has_assertions ? 'assertion-ok' : 'assertion-missing');
          assertBadge.textContent = t.has_assertions ? 'Assertions OK' : 'Missing Assertions';
          meta.appendChild(assertBadge);

          info.appendChild(meta);

          const jumpBtn = document.createElement('button');
          jumpBtn.type = 'button';
          jumpBtn.className = 'jump-btn';
          jumpBtn.dataset.action = 'jump-to-location';
          jumpBtn.dataset.filePath = t.file_path || '';
          jumpBtn.dataset.startLine = String(t.start_line || 1);
          jumpBtn.textContent = 'Jump to Test';

          row.appendChild(info);
          row.appendChild(jumpBtn);
          testSection.appendChild(row);
        });
      }
      modalBody.appendChild(testSection);

      modalBackdrop.classList.remove('hidden');
    }

    function closePopupModal() {
      modalBackdrop.classList.add('hidden');
    }

    function handleActionTarget(target) {
      const action = target.dataset.action;
      if (!action) return;

      if (action === 'filter-status') {
        document.querySelectorAll('.status-filter-btn').forEach(b => b.classList.remove('active'));
        target.classList.add('active');
        currentStatusFilter = target.dataset.status || 'ALL';
        renderAll();
        return;
      }

      if (action === 'open-trace') {
        const storyId = target.dataset.storyId;
        const acId = target.dataset.acId || undefined;
        if (storyId) {
          vscode.postMessage({
            command: 'requestStoryTracePopup',
            storyId: storyId,
            acId: acId
          });
        }
        return;
      }

      if (action === 'close-popup') {
        closePopupModal();
        return;
      }

      if (action === 'jump-to-location') {
        const filePath = target.dataset.filePath;
        const startLine = Number(target.dataset.startLine || '1');
        if (filePath) {
          vscode.postMessage({
            command: 'jumpToLocation',
            filePath: filePath,
            startLine: startLine
          });
        }
        return;
      }

      if (action === 'scaffold-single-story') {
        const storyId = target.dataset.storyId;
        if (storyId) {
          target.disabled = true;
          target.textContent = 'Scaffolding...';
          vscode.postMessage({
            command: 'scaffoldSingleStory',
            storyId: storyId
          });
        }
        return;
      }

      if (action === 'scaffold-story') {
        const storyId = target.dataset.storyId;
        if (storyId) {
          vscode.postMessage({
            type: 'SCAFFOLD_STORY',
            storyId: storyId
          });
        }
        return;
      }

      if (action === 'scaffold-all-unimplemented') {
        if (!target.disabled) {
          vscode.postMessage({
            command: 'scaffoldAllStories'
          });
        }
      }
    }

    // Delegated click listener for all interactive controls (strict CSP compliance)
    document.addEventListener('click', (e) => {
      if (e.target === modalBackdrop) {
        closePopupModal();
        return;
      }
      const actionEl = e.target && e.target.closest ? e.target.closest('[data-action]') : null;
      if (actionEl) {
        handleActionTarget(actionEl);
      }
    });

    document.addEventListener('keydown', (e) => {
      if (e.key === 'Escape' && !modalBackdrop.classList.contains('hidden')) {
        closePopupModal();
        return;
      }
      if ((e.key === 'Enter' || e.key === ' ') && e.target && e.target.matches && e.target.matches('.ac-item[data-action]')) {
        e.preventDefault();
        handleActionTarget(e.target);
      }
    });

    scopeToggle.addEventListener('change', (e) => {
      currentScopeFilter = e.target.checked;
      vscode.postMessage({
        type: 'TOGGLE_SCOPE_FILTER',
        value: currentScopeFilter
      });
      renderAll();
    });

    searchInput.addEventListener('input', (e) => {
      currentSearchTerm = (e.target.value || '').trim().toLowerCase();
      renderAll();
    });

    window.addEventListener('message', (event) => {
      const msg = event.data;
      if (!msg || typeof msg !== 'object') return;

      if (msg.type === 'UPDATE_BACKLOG') {
        currentStories = msg.stories || [];
        currentActiveStoryId = msg.activeStoryId;
        currentScopeFilter = msg.scopeFilterEnabled ?? true;
        currentFileContent = msg.fileContent || '';
        currentActiveAcStatuses = msg.activeAcStatuses || [];
        currentCoverageMap = msg.coverageMap || {};

        scopeToggle.checked = currentScopeFilter;
        document.getElementById('sprint-count-badge').textContent = currentStories.length + ' Stories';

        renderAll();
      } else if (msg.command === 'renderStoryTracePopup' && msg.payload) {
        openPopupModal(msg.payload.summary, msg.payload.selectedAcId);
      }
    });

    function isAcSatisfiedFallback(acText, fileContent) {
      if (!fileContent) return false;
      const lowerContent = fileContent.toLowerCase();
      const cleanAc = acText.replace(/^AC-\\d+:\\s*/i, '').trim().toLowerCase();

      if (lowerContent.includes(cleanAc)) return true;

      const keywords = cleanAc
        .split(/[^a-zA-Z0-9]+/)
        .filter(w => w.length > 3 && !['with', 'that', 'from', 'user', 'this', 'into'].includes(w));
      if (keywords.length === 0) return false;

      const matchedWords = keywords.filter(w => lowerContent.includes(w));
      return (matchedWords.length / keywords.length) >= 0.5;
    }

    function createStoryCard(story, isActive) {
      const criteria = story.acceptance_criteria || [];
      const cov = currentCoverageMap[story.story_id];
      let satisfiedCount = 0;

      const acItemsHtml = criteria.map((ac, idx) => {
        let isChecked = false;
        const cleanAc = ac.replace(/^AC-\\d+:\\s*/i, '').trim().toLowerCase();
        const acId = 'AC-' + (idx + 1);

        if (isActive && currentActiveAcStatuses && currentActiveAcStatuses.length > 0) {
          const match = currentActiveAcStatuses.find(st => {
            if (!st || !st.criterion) return false;
            const itemCrit = st.criterion.replace(/^AC-\\d+:\\s*/i, '').trim().toLowerCase();
            return itemCrit === cleanAc || itemCrit.includes(cleanAc) || cleanAc.includes(itemCrit);
          });
          if (match) {
            isChecked = Boolean(match.satisfied);
          }
        }

        if (!isChecked && cov && cov.acStatuses && cov.acStatuses.length > 0) {
          const covMatch = cov.acStatuses.find(st => {
            if (!st || !st.criterion) return false;
            const itemCrit = st.criterion.replace(/^AC-\\d+:\\s*/i, '').trim().toLowerCase();
            return itemCrit === cleanAc || itemCrit.includes(cleanAc) || cleanAc.includes(itemCrit);
          });
          if (covMatch) {
            isChecked = Boolean(covMatch.satisfied);
          }
        }

        if (!isChecked && isActive) {
          isChecked = isAcSatisfiedFallback(ac, currentFileContent);
        }

        if (isChecked) satisfiedCount++;

        return \`
          <div class="ac-item" role="button" tabindex="0" data-action="open-trace" data-story-id="\${escapeHtml(story.story_id)}" data-ac-id="\${escapeHtml(acId)}" title="Inspect traceability for \${escapeHtml(acId)}">
            <span class="ac-checkbox \${isChecked ? 'checked' : 'unchecked'}">\${isChecked ? '✓' : ''}</span>
            <span class="ac-text \${isChecked ? 'active' : ''}">\${escapeHtml(acId)}: \${escapeHtml(ac)}</span>
          </div>
        \`;
      }).join('');

      const hasLinkedFiles = Boolean(cov && cov.linkedFiles && cov.linkedFiles.length > 0);
      const hasCoverage = Boolean(cov && cov.coveragePct > 0);
      const isImplemented = hasLinkedFiles || hasCoverage || (satisfiedCount > 0) || isActive;
      const hasTests = Boolean(cov && cov.hasTests);
      const matchPct = criteria.length > 0 ? Math.round((satisfiedCount / criteria.length) * 100) : (cov ? Math.round((cov.coveragePct || 0) * 100) : 0);

      let badgeHtml = '';
      if (isImplemented && hasTests) {
        const pctLabel = (cov && cov.coveragePct >= 1.0) ? '100%' : \`\${matchPct}%\`;
        badgeHtml = \`<span class="status-badge status-verified">✓ VERIFIED (\${escapeHtml(pctLabel)})</span>\`;
      } else if (isImplemented && !hasTests) {
        badgeHtml = '<span class="status-badge status-missing-test">⚠️ MISSING TEST</span>';
      } else {
        badgeHtml = '<span class="status-badge status-unlinked">○ UNLINKED</span>';
      }

      let linkedHtml = '';
      if (cov && cov.linkedFiles && cov.linkedFiles.length > 0) {
        linkedHtml = \`<div class="linked-files">📁 \${escapeHtml(cov.linkedFiles.join(', '))}</div>\`;
      }

      const card = document.createElement('div');
      card.className = \`story-card \${isActive ? 'active-card' : ''}\`;
      card.id = \`card-\${story.story_id}\`;
      card.innerHTML = \`
        <div class="card-top">
          <div class="id-cluster">
            <span class="story-id">\${escapeHtml(story.story_id)}</span>
            \${isActive ? '<span class="active-badge">● ACTIVE</span>' : ''}
          </div>
          <div class="card-top-right">
            \${badgeHtml}
            <button type="button" class="trace-details-btn" data-action="open-trace" data-story-id="\${escapeHtml(story.story_id)}" title="Open bidirectional traceability details">Trace Details</button>
          </div>
        </div>
        \${linkedHtml}
        <div class="story-title">\${escapeHtml(story.user_story)}</div>
        <div class="ac-toggle-header">
          <span>ACCEPTANCE CRITERIA (\${satisfiedCount}/\${criteria.length})</span>
        </div>
        <div class="ac-list">
          \${acItemsHtml}
        </div>
        <div class="card-actions">
          <button type="button" class="scaffold-btn" data-action="scaffold-story" data-story-id="\${escapeHtml(story.story_id)}" title="Generate clean Python functions and test suites">
            ⚡ Scaffold Code &amp; Tests
          </button>
        </div>
      \`;

      return card;
    }

    function renderAll() {
      const activeContainer = document.getElementById('active-section-container');
      const allContainer = document.getElementById('all-stories-container');
      activeContainer.innerHTML = '';
      allContainer.innerHTML = '';

      if (!currentStories || currentStories.length === 0) {
        const emptyEl = document.createElement('div');
        emptyEl.className = 'empty-backlog';
        emptyEl.textContent = 'No stories found in sprint backlog.';
        allContainer.appendChild(emptyEl);
        return;
      }

      let countVerified = 0;
      let countMissing = 0;
      let countUnlinked = 0;

      currentStories.forEach(s => {
        const cov = currentCoverageMap[s.story_id];
        const hasLinkedFiles = Boolean(cov && cov.linkedFiles && cov.linkedFiles.length > 0);
        const hasCoverage = Boolean(cov && cov.coveragePct > 0);
        const isImpl = hasLinkedFiles || hasCoverage || (s.story_id === currentActiveStoryId);
        const hasT = Boolean(cov && cov.hasTests);
        if (isImpl && hasT) {
          countVerified++;
        } else if (isImpl && !hasT) {
          countMissing++;
        } else {
          countUnlinked++;
        }
      });

      const countAllEl = document.getElementById('count-all');
      if (countAllEl) countAllEl.textContent = String(currentStories.length);
      const countVerEl = document.getElementById('count-verified');
      if (countVerEl) countVerEl.textContent = String(countVerified);
      const countMisEl = document.getElementById('count-missing');
      if (countMisEl) countMisEl.textContent = String(countMissing);
      const countUnlEl = document.getElementById('count-unlinked');
      if (countUnlEl) countUnlEl.textContent = String(countUnlinked);

      const scaffoldAllBtn = document.getElementById('scaffold-all-btn');
      if (scaffoldAllBtn) {
        scaffoldAllBtn.disabled = countUnlinked === 0;
        scaffoldAllBtn.textContent = countUnlinked > 0
          ? '⚡ Scaffold All Unimplemented (' + countUnlinked + ')'
          : '⚡ Scaffold All Unimplemented';
        scaffoldAllBtn.title = countUnlinked > 0
          ? 'Idempotently scaffold ' + countUnlinked + ' unimplemented sprint stories'
          : 'All sprint stories already have linked code';
      }

      let filtered = currentStories;
      if (currentSearchTerm) {
        filtered = filtered.filter(s => {
          const matchId = s.story_id.toLowerCase().includes(currentSearchTerm);
          const matchStory = s.user_story.toLowerCase().includes(currentSearchTerm);
          const matchAcs = (s.acceptance_criteria || []).some(a => a.toLowerCase().includes(currentSearchTerm));
          return matchId || matchStory || matchAcs;
        });
      }

      if (currentStatusFilter !== 'ALL') {
        filtered = filtered.filter(s => {
          const cov = currentCoverageMap[s.story_id];
          const hasLinkedFiles = Boolean(cov && cov.linkedFiles && cov.linkedFiles.length > 0);
          const hasCoverage = Boolean(cov && cov.coveragePct > 0);
          const isImpl = hasLinkedFiles || hasCoverage || (s.story_id === currentActiveStoryId);
          const hasT = Boolean(cov && cov.hasTests);
          const st = (isImpl && hasT) ? 'VERIFIED' : ((isImpl && !hasT) ? 'MISSING_TEST' : 'UNLINKED');
          return st === currentStatusFilter;
        });
      }

      const activeStory = currentStories.find(s => s.story_id === currentActiveStoryId) || currentStories[0];

      if (currentScopeFilter && activeStory && (!currentSearchTerm || filtered.includes(activeStory)) && (currentStatusFilter === 'ALL' || filtered.includes(activeStory))) {
        const activeLabel = document.createElement('div');
        activeLabel.className = 'section-label';
        const activeSpan = document.createElement('span');
        activeSpan.textContent = 'ACTIVE REQUIREMENT';
        activeLabel.appendChild(activeSpan);
        activeContainer.appendChild(activeLabel);
        activeContainer.appendChild(createStoryCard(activeStory, true));

        const otherStories = filtered.filter(s => s.story_id !== activeStory.story_id);
        if (otherStories.length > 0) {
          const otherLabel = document.createElement('div');
          otherLabel.className = 'section-label section-label-spaced';
          const otherSpan = document.createElement('span');
          otherSpan.textContent = 'ALL SPRINT STORIES (' + otherStories.length + ')';
          otherLabel.appendChild(otherSpan);
          allContainer.appendChild(otherLabel);

          otherStories.forEach(s => {
            allContainer.appendChild(createStoryCard(s, false));
          });
        }
      } else {
        const listLabel = document.createElement('div');
        listLabel.className = 'section-label';
        const listSpan = document.createElement('span');
        listSpan.textContent = 'ALL SPRINT STORIES (' + filtered.length + ')';
        listLabel.appendChild(listSpan);
        allContainer.appendChild(listLabel);

        filtered.forEach(s => {
          const isActive = s.story_id === currentActiveStoryId;
          allContainer.appendChild(createStoryCard(s, isActive));
        });
      }

      document.getElementById('footer-text').textContent = 'Displaying ' + filtered.length + ' of ' + currentStories.length + ' backlog stories';
    }
  </script>
</body>
</html>`;
  }
}
