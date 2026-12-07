/**
 * Interactive Cytoscape Traceability Sub-Graph Webview Provider.
 *
 * Renders a live interactive Cytoscape.js graph:
 *   [ Story ] ---> [ Code ] ---> [ Test ]
 * Supporting one-click navigation, Story Trace popup triggering,
 * reusable VS Code Test Runner terminal execution, hover tooltips,
 * auto-refresh on file save, and Dark/Light VS Code theme adaptation.
 */

import * as crypto from "crypto";
import * as path from "path";
import * as vscode from "vscode";
import { TraceApiClient } from "../api/client";
import { GraphResponse } from "../api/types";
import { StoryManager } from "../stories/storyManager";
import { resolveWorkspaceRootUri } from "../utils/workspaceRoot";

const TRACEABLE_LANGUAGES = new Set([
  "python",
  "typescript",
  "javascript",
  "typescriptreact",
  "javascriptreact",
]);

export class TraceGraphPanelProvider implements vscode.WebviewViewProvider {
  public static readonly viewType = "rte.graphView";

  private _view?: vscode.WebviewView;
  private _debounceTimer?: NodeJS.Timeout;
  private _lastSignature?: string;
  private _highlightDecoration?: vscode.TextEditorDecorationType;
  private _highlightTimer?: NodeJS.Timeout;
  private _onRequestStoryTracePopup?: (storyId: string) => void | Promise<void>;

  constructor(
    private readonly _extensionUri: vscode.Uri,
    onRequestStoryTracePopup?: (storyId: string) => void | Promise<void>
  ) {
    this._onRequestStoryTracePopup = onRequestStoryTracePopup;
  }

  public setStoryTracePopupHandler(handler: (storyId: string) => void | Promise<void>): void {
    this._onRequestStoryTracePopup = handler;
  }

  public resolveWebviewView(
    webviewView: vscode.WebviewView,
    _context: vscode.WebviewViewResolveContext,
    _token: vscode.CancellationToken
  ): void {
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

      if (message.command === "requestStoryTracePopup" && typeof message.storyId === "string") {
        if (message.storyId !== "UNLINKED" && this._onRequestStoryTracePopup) {
          await this._onRequestStoryTracePopup(message.storyId);
        } else {
          vscode.window.showInformationMessage("No user story is linked to this symbol yet.");
        }
        return;
      }

      if (message.command === "runSelectedTest") {
        await this._runTestInTerminal(message.filePath, message.testName);
        return;
      }

      if (message.type === "NAVIGATE_TO_CODE" || message.command === "jumpToLocation") {
        const line = typeof message.startLine === "number" ? message.startLine : message.line;
        await this._navigateToCode(message.filePath, line, message.symbolName || message.testName);
        return;
      }

      if (message.type === "NO_TEST_FILE_WARNING") {
        vscode.window.showWarningMessage(
          `No unit test fixture exists for ${message.functionName || "this function"}(). Create a test fixture to establish traceability.`
        );
      }
    });

    vscode.window.onDidChangeTextEditorSelection((e) => {
      this._onCursorChanged(e.textEditor);
    });

    vscode.window.onDidChangeActiveTextEditor((editor) => {
      if (editor) {
        this._onCursorChanged(editor);
      }
    });

    // Auto-refresh graph immediately when a traceable file is saved
    vscode.workspace.onDidSaveTextDocument((doc) => {
      if (!TRACEABLE_LANGUAGES.has(doc.languageId)) {
        return;
      }
      const active = vscode.window.activeTextEditor;
      if (active && active.document.uri.toString() === doc.uri.toString()) {
        this._onCursorChanged(active, true);
      } else if (this._view && this._view.visible) {
        void this._fetchAndRenderGraph(doc, 1);
      }
    });

    // Re-sync Cytoscape styles when the user switches Dark/Light VS Code color themes
    vscode.window.onDidChangeActiveColorTheme(() => {
      void this._view?.webview.postMessage({ type: "THEME_CHANGED" });
    });

    if (vscode.window.activeTextEditor) {
      this._onCursorChanged(vscode.window.activeTextEditor);
    }
  }

  private async _runTestInTerminal(filePath?: string, testName?: string): Promise<void> {
    const cleanFile = (filePath || "").trim();
    const cleanTest = (testName || "").trim();

    if (!cleanFile || !cleanTest) {
      vscode.window.showWarningMessage("Select a linked test node with a valid test file and name first.");
      return;
    }

    const projectUri = resolveWorkspaceRootUri();
    let relPath = cleanFile;
    if (path.isAbsolute(cleanFile)) {
      const rel = path.relative(projectUri.fsPath, cleanFile);
      if (!rel.startsWith("..") && !path.isAbsolute(rel)) {
        relPath = rel.replace(/\\/g, "/");
      }
    } else {
      relPath = cleanFile.replace(/\\/g, "/");
    }

    let terminal = vscode.window.terminals.find((t) => t.name === "RTE Test Runner");
    if (!terminal) {
      terminal = vscode.window.createTerminal({
        name: "RTE Test Runner",
        cwd: projectUri,
      });
    }
    terminal.show(true);

    const ext = path.extname(relPath).toLowerCase();
    const safeTest = cleanTest.replace(/"/g, '\\"');
    const safeFile = relPath.replace(/"/g, '\\"');

    if (ext === ".ts" || ext === ".tsx" || ext === ".js" || ext === ".jsx") {
      terminal.sendText(`npx jest "${safeFile}" -t "${safeTest}"`, true);
    } else {
      const pytestNode = safeTest.replace(/\./g, "::");
      terminal.sendText(`pytest "${safeFile}::${pytestNode}"`, true);
    }
  }

  /**
   * Navigates to a specific file and line, focusing and briefly highlighting the target symbol.
   */
  private async _navigateToCode(
    filePath?: string,
    line: number = 1,
    symbolName?: string
  ): Promise<void> {
    try {
      if (!filePath && !symbolName) {
        vscode.window.showWarningMessage("No target file or code symbol linked to navigate to.");
        return;
      }

      if (symbolName === "unit_test" || symbolName === "test_node") {
        symbolName = undefined;
      }

      const projectUri = resolveWorkspaceRootUri();
      let targetUri: vscode.Uri | undefined;

      if (filePath && filePath.trim().length > 0) {
        targetUri = path.isAbsolute(filePath)
          ? vscode.Uri.file(filePath)
          : vscode.Uri.joinPath(projectUri, filePath);

        try {
          await vscode.workspace.fs.stat(targetUri);
        } catch {
          targetUri = undefined;
        }
      }

      if (!targetUri) {
        const activeEditor = vscode.window.activeTextEditor;
        if (activeEditor) {
          const activePath = activeEditor.document.uri.fsPath;
          const activeDir = path.dirname(activePath);
          const activeBase = path.basename(activePath, ".py");

          if (symbolName && (symbolName.startsWith("test_") || symbolName.endsWith("_test"))) {
            const raw = activeBase.replace(/^test_/, "");
            const candidates = [
              vscode.Uri.file(path.join(activeDir, "..", "tests", `test_${raw}.py`)),
              vscode.Uri.file(path.join(activeDir, "tests", `test_${raw}.py`)),
              vscode.Uri.file(path.join(activeDir, `test_${raw}.py`)),
              vscode.Uri.joinPath(projectUri, "tests", `test_${raw}.py`),
              vscode.Uri.joinPath(projectUri, `test_${raw}.py`),
            ];
            for (const cand of candidates) {
              try {
                await vscode.workspace.fs.stat(cand);
                targetUri = cand;
                break;
              } catch {
                // continue
              }
            }
          }
        }
      }

      if (!targetUri) {
        vscode.window.showWarningMessage(
          `No unit test file found for ${symbolName || (filePath ? path.basename(filePath) : "this function")}.`
        );
        return;
      }

      const doc = await vscode.workspace.openTextDocument(targetUri);
      const editor = await vscode.window.showTextDocument(doc, {
        preview: false,
        viewColumn: vscode.ViewColumn.One,
      });

      let targetLineIndex = Math.max(0, (line || 1) - 1);
      if (symbolName) {
        const lines = doc.getText().split(/\r?\n/);
        const defRegex = new RegExp(`^\\s*(?:async\\s+)?def\\s+${symbolName}\\b`);
        for (let i = 0; i < lines.length; i++) {
          if (defRegex.test(lines[i])) {
            targetLineIndex = i;
            break;
          }
        }
      }

      targetLineIndex = Math.min(targetLineIndex, Math.max(0, doc.lineCount - 1));
      const range = new vscode.Range(targetLineIndex, 0, targetLineIndex, 0);
      editor.selection = new vscode.Selection(range.start, range.start);
      editor.revealRange(range, vscode.TextEditorRevealType.InCenter);
      this._applyTemporaryHighlight(editor, range);

      const displayFileName = path.basename(targetUri.fsPath);
      vscode.window.setStatusBarMessage(
        `$(arrow-right) Navigated to ${displayFileName}:${targetLineIndex + 1} (${symbolName || "function"})`,
        3000
      );
    } catch (err: unknown) {
      const msg = err instanceof Error ? err.message : String(err);
      vscode.window.showErrorMessage(`Failed to navigate to file: ${msg}`);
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

  public updateViewport(targetEditor?: vscode.TextEditor, targetLine?: number): void {
    const editor = targetEditor || vscode.window.activeTextEditor;
    if (editor) {
      if (targetLine !== undefined) {
        void this._fetchAndRenderGraph(editor.document, targetLine);
      } else {
        this._onCursorChanged(editor, true);
      }
    }
  }

  private _onCursorChanged(editor: vscode.TextEditor, force: boolean = false): void {
    if (!this._view || !this._view.visible) {
      return;
    }

    const doc = editor.document;
    if (!TRACEABLE_LANGUAGES.has(doc.languageId)) {
      return;
    }

    const cursorLine = editor.selection.active.line + 1;
    const signature = `${doc.uri.toString()}#L${cursorLine}@v${doc.version}`;

    if (!force && this._lastSignature === signature) {
      return;
    }
    this._lastSignature = signature;

    if (this._debounceTimer) {
      clearTimeout(this._debounceTimer);
    }

    this._debounceTimer = setTimeout(async () => {
      await this._fetchAndRenderGraph(doc, cursorLine);
    }, 120);
  }

  public async _fetchAndRenderGraph(document: vscode.TextDocument, cursorLine: number): Promise<void> {
    if (!this._view) {
      return;
    }

    try {
      const client = TraceApiClient.getInstance();
      const stories = StoryManager.getInstance().getStories();

      const response: GraphResponse = await client.traceGraph({
        file_path: document.uri.fsPath,
        cursor_line: cursorLine,
        file_content: document.getText(),
        stories: stories,
      });

      const fileName = document.uri.fsPath.split(/[\\/]/).pop() || "document";

      this._view.webview.postMessage({
        type: "UPDATE_GRAPH",
        data: response,
        fileName: fileName,
      });
    } catch (err: unknown) {
      const msg = err instanceof Error ? err.message : String(err);
      this._view.webview.postMessage({
        type: "GRAPH_ERROR",
        message: msg || "Failed to load trace graph",
      });
    }
  }

  private _getHtmlForWebview(webview: vscode.Webview): string {
    const nonce = crypto.randomBytes(16).toString("base64");
    const cytoscapeUri = webview.asWebviewUri(
      vscode.Uri.joinPath(this._extensionUri, "media", "cytoscape.min.js")
    );

    return `<!DOCTYPE html>
<html lang="en">
<head>
  <meta charset="UTF-8">
  <meta name="viewport" content="width=device-width, initial-scale=1.0">
  <meta http-equiv="Content-Security-Policy" content="default-src 'none'; style-src 'nonce-${nonce}'; script-src 'nonce-${nonce}' ${webview.cspSource};">
  <title>Active Traceability Sub-Graph</title>
  <style nonce="${nonce}">
    :root {
      --bg: var(--vscode-sideBar-background, #0d1117);
      --card-bg: var(--vscode-editor-background, #161b22);
      --widget-bg: var(--vscode-editorWidget-background, var(--card-bg));
      --border-default: var(--vscode-widget-border, var(--vscode-panel-border, #30363d));
      --text-main: var(--vscode-foreground, #f0f6fc);
      --text-muted: var(--vscode-descriptionForeground, #8b949e);
      --btn-bg: var(--vscode-button-background, #1f6feb);
      --btn-fg: var(--vscode-button-foreground, #ffffff);
      --btn-hover: var(--vscode-button-hoverBackground, #388bfd);
      --badge-bg: var(--vscode-badge-background, rgba(31, 111, 235, 0.2));
      --badge-fg: var(--vscode-badge-foreground, #58a6ff);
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
      padding: 12px;
      display: flex;
      flex-direction: column;
      gap: 10px;
      min-height: 100%;
    }

    .header-bar {
      display: flex;
      flex-wrap: wrap;
      justify-content: space-between;
      align-items: center;
      gap: 6px;
      padding-bottom: 8px;
      border-bottom: 1px solid var(--border-default);
    }

    .header-title {
      font-size: 11px;
      font-weight: 700;
      letter-spacing: 0.08em;
      color: var(--text-muted);
      text-transform: uppercase;
    }

    .toolbar-actions {
      display: flex;
      flex-wrap: wrap;
      align-items: center;
      gap: 6px;
    }

    .run-test-btn {
      background: var(--btn-bg);
      color: var(--btn-fg);
      border: 1px solid transparent;
      border-radius: 4px;
      padding: 4px 8px;
      font-size: 11px;
      font-weight: 600;
      cursor: pointer;
      font-family: inherit;
      white-space: nowrap;
    }
    .run-test-btn:hover:not(:disabled) {
      background: var(--btn-hover);
    }
    .run-test-btn:disabled {
      opacity: 0.45;
      cursor: not-allowed;
    }

    .status-badge {
      font-size: 10px;
      font-weight: 700;
      padding: 2px 7px;
      border-radius: 12px;
      display: inline-flex;
      align-items: center;
      gap: 4px;
      letter-spacing: 0.04em;
      font-family: var(--font-code);
      white-space: nowrap;
      border: 1px solid transparent;
    }
    .status-badge.status-verified {
      background: rgba(46, 160, 67, 0.18);
      border-color: rgba(63, 185, 80, 0.5);
      color: #2ea043;
    }
    .status-badge.status-missing-test {
      background: rgba(210, 153, 34, 0.18);
      border-color: rgba(210, 153, 34, 0.5);
      color: #d29922;
    }
    .status-badge.status-candidate {
      background: var(--badge-bg);
      border-color: rgba(56, 139, 253, 0.5);
      color: var(--badge-fg);
    }
    .status-badge.status-unlinked {
      background: rgba(139, 148, 158, 0.14);
      border-color: var(--border-default);
      color: var(--text-muted);
    }

    #empty-state {
      display: none;
      padding: 24px 12px;
      text-align: center;
      font-size: 12px;
      color: var(--text-muted);
      border: 1px dashed var(--border-default);
      border-radius: 6px;
    }
    #empty-state.visible {
      display: block;
    }

    #graph-content.hidden {
      display: none;
    }

    .cy-wrapper {
      position: relative;
      width: 100%;
      height: 290px;
      background: var(--card-bg);
      border: 1px solid var(--border-default);
      border-radius: 6px;
      overflow: hidden;
    }

    #cy {
      width: 100%;
      height: 100%;
    }
    #cy.hovering-node {
      cursor: pointer;
    }

    .node-tooltip {
      position: absolute;
      z-index: 20;
      pointer-events: none;
      background: var(--widget-bg);
      color: var(--text-main);
      border: 1px solid var(--border-default);
      border-radius: 5px;
      padding: 5px 8px;
      font-size: 10px;
      line-height: 1.35;
      box-shadow: 0 4px 12px rgba(0, 0, 0, 0.3);
      max-width: 210px;
      display: none;
    }
    .node-tooltip.visible {
      display: block;
    }
    .tooltip-status {
      font-weight: 700;
      font-family: var(--font-code);
    }
    .tooltip-hint {
      color: var(--text-muted);
    }

    .rationale-container {
      padding: 10px 12px;
      background: var(--card-bg);
      border: 1px solid var(--border-default);
      border-left: 3px solid var(--btn-bg);
      border-radius: 4px;
      font-size: 11px;
      line-height: 1.5;
      color: var(--text-muted);
      overflow-wrap: break-word;
    }
    .rationale-title {
      color: var(--text-main);
      font-weight: 600;
    }
  </style>
</head>
<body>
  <div id="container">
    <div class="header-bar">
      <span class="header-title">Active Traceability Sub-Graph</span>
      <div class="toolbar-actions">
        <span id="graph-status-badge" class="status-badge status-unlinked">○ UNLINKED</span>
        <button type="button" id="run-selected-test-btn" class="run-test-btn" disabled>▶ Run Selected Test</button>
      </div>
    </div>

    <div id="empty-state">
      Move editor cursor inside a function to inspect active traceability.
    </div>

    <div id="graph-content">
      <div class="cy-wrapper">
        <div id="cy"></div>
        <div id="node-tooltip" class="node-tooltip">
          <div id="tooltip-status" class="tooltip-status"></div>
          <div id="tooltip-hint" class="tooltip-hint">Click to open / inspect</div>
        </div>
      </div>

      <div class="rationale-container">
        ℹ <strong class="rationale-title">Link Rationale:</strong>
        <span id="rationale-text">Move cursor inside a function to inspect link rationale.</span>
      </div>
    </div>
  </div>

  <script nonce="${nonce}" src="${cytoscapeUri}"></script>
  <script nonce="${nonce}">
    const vscode = acquireVsCodeApi();

    const cyEl = document.getElementById('cy');
    const tooltipEl = document.getElementById('node-tooltip');
    const tooltipStatusEl = document.getElementById('tooltip-status');
    const tooltipHintEl = document.getElementById('tooltip-hint');
    const runTestBtn = document.getElementById('run-selected-test-btn');
    const emptyStateEl = document.getElementById('empty-state');
    const graphContentEl = document.getElementById('graph-content');
    const statusBadgeEl = document.getElementById('graph-status-badge');
    const rationaleEl = document.getElementById('rationale-text');

    let cy = null;
    let selectedTestNode = null;
    let lastGraphArgs = null;

    function readThemePalette() {
      const cs = getComputedStyle(document.documentElement);
      const isLight =
        document.body.classList.contains('vscode-light') ||
        document.body.classList.contains('vscode-high-contrast-light');

      const textMain = cs.getPropertyValue('--vscode-foreground').trim() || (isLight ? '#1f2328' : '#f0f6fc');
      const textMuted = cs.getPropertyValue('--vscode-descriptionForeground').trim() || (isLight ? '#59636e' : '#8b949e');
      const nodeBg = cs.getPropertyValue('--vscode-editor-background').trim() || (isLight ? '#ffffff' : '#161b22');
      const edgeMuted = cs.getPropertyValue('--vscode-panel-border').trim() || (isLight ? '#d0d7de' : '#30363d');

      return {
        isLight,
        textMain,
        textMuted,
        nodeBg,
        edgeMuted,
        green: isLight ? '#1a7f37' : '#3fb950',
        greenBg: isLight ? '#dafbe1' : '#13281d',
        amber: isLight ? '#9a6700' : '#e3b341',
        amberBg: isLight ? '#fff8c5' : '#2b2210',
        red: isLight ? '#cf222e' : '#f85149',
        redBg: isLight ? '#ffebe9' : '#2d1517',
        blue: isLight ? '#0969da' : '#58a6ff',
        blueBg: isLight ? '#ddf4ff' : '#132238',
      };
    }

    function buildCytoscapeStyle() {
      const p = readThemePalette();
      return [
        {
          selector: 'node',
          style: {
            'shape': 'round-rectangle',
            'width': 'label',
            'height': 'label',
            'padding': '10px',
            'background-color': p.nodeBg,
            'border-width': 2,
            'border-color': p.edgeMuted,
            'color': p.textMain,
            'label': 'data(label)',
            'text-wrap': 'wrap',
            'text-max-width': '185px',
            'text-valign': 'center',
            'text-halign': 'center',
            'font-size': '11px',
            'font-family': 'ui-monospace, SFMono-Regular, Menlo, Consolas, monospace',
          },
        },
        {
          selector: 'node[nodeType="story"]',
          style: {
            'background-color': p.blueBg,
            'border-color': p.blue,
          },
        },
        {
          selector: 'node[status="VERIFIED"], node[status="passed"]',
          style: {
            'background-color': p.greenBg,
            'border-color': p.green,
          },
        },
        {
          selector: 'node[status="MISSING_TEST"], node[status="missing"]',
          style: {
            'background-color': p.amberBg,
            'border-color': p.amber,
          },
        },
        {
          selector: 'node[status="ORPHAN"], node[status="orphan"]',
          style: {
            'background-color': p.redBg,
            'border-color': p.red,
          },
        },
        {
          selector: 'node[status="CANDIDATE"]',
          style: {
            'background-color': p.blueBg,
            'border-color': p.blue,
          },
        },
        {
          selector: 'node:selected',
          style: {
            'border-width': 3,
            'border-style': 'solid',
          },
        },
        {
          selector: 'edge',
          style: {
            'width': 2,
            'line-color': p.green,
            'target-arrow-color': p.green,
            'target-arrow-shape': 'triangle',
            'curve-style': 'bezier',
            'label': 'data(label)',
            'font-size': '10px',
            'color': p.textMuted,
            'text-background-color': p.nodeBg,
            'text-background-opacity': 0.85,
            'text-background-padding': '2px',
          },
        },
        {
          selector: 'edge[status="missing"], edge[status="MISSING_TEST"], edge[status="ORPHAN"]',
          style: {
            'line-color': p.amber,
            'target-arrow-color': p.amber,
            'line-style': 'dashed',
          },
        },
      ];
    }

    function updateRunTestButton(testData) {
      if (testData && testData.filePath && testData.testName) {
        selectedTestNode = testData;
        runTestBtn.disabled = false;
        runTestBtn.textContent = '▶ Run: ' + testData.testName;
      } else {
        selectedTestNode = null;
        runTestBtn.disabled = true;
        runTestBtn.textContent = '▶ Run Selected Test';
      }
    }

    runTestBtn.addEventListener('click', () => {
      if (selectedTestNode && selectedTestNode.filePath && selectedTestNode.testName) {
        vscode.postMessage({
          command: 'runSelectedTest',
          filePath: selectedTestNode.filePath,
          testName: selectedTestNode.testName,
        });
      }
    });

    function normalizeNodeData(raw, fallbackStoryId) {
      const d = Object.assign({}, raw);
      const rawType = d.nodeType || d.type || 'code';
      d.nodeType = rawType === 'function' ? 'code' : rawType;
      d.storyId = d.storyId || fallbackStoryId || 'UNLINKED';
      d.filePath = d.filePath || d.file_path || '';
      d.startLine = Number(d.startLine || d.line_start || 1);
      d.testName = d.testName || (d.nodeType === 'test' ? (d.symbol_name || d.name || '') : '');
      d.status = d.status || 'ORPHAN';
      return d;
    }

    function initOrUpdateCytoscape(elements) {
      if (typeof cytoscape !== 'function') {
        return;
      }

      if (cy) {
        cy.destroy();
      }

      cy = cytoscape({
        container: cyEl,
        elements: elements,
        style: buildCytoscapeStyle(),
        layout: {
          name: 'breadthfirst',
          directed: true,
          padding: 14,
          spacingFactor: 1.15,
          animate: false,
        },
        userZoomingEnabled: false,
        userPanningEnabled: true,
        boxSelectionEnabled: false,
      });

      cy.on('mouseover', 'node', (evt) => {
        cyEl.classList.add('hovering-node');
        const d = evt.target.data();
        tooltipStatusEl.textContent = (d.nodeType || '').toUpperCase() + ' • ' + (d.status || 'UNKNOWN');
        tooltipHintEl.textContent =
          d.nodeType === 'story'
            ? 'Click to open Story Trace popup'
            : d.nodeType === 'test'
              ? 'Click to open test & select runner'
              : 'Click to open / inspect';

        const pos = evt.renderedPosition || { x: 12, y: 12 };
        tooltipEl.style.left = Math.max(8, Math.min(pos.x + 10, cyEl.clientWidth - 190)) + 'px';
        tooltipEl.style.top = Math.max(8, Math.min(pos.y - 10, cyEl.clientHeight - 54)) + 'px';
        tooltipEl.classList.add('visible');
      });

      cy.on('mouseout', 'node', () => {
        cyEl.classList.remove('hovering-node');
        tooltipEl.classList.remove('visible');
      });

      cy.on('tap', 'node', (evt) => {
        const d = evt.target.data();
        if (d.nodeType === 'story') {
          vscode.postMessage({
            command: 'requestStoryTracePopup',
            storyId: d.storyId || 'UNLINKED',
          });
          return;
        }

        if (d.nodeType === 'code') {
          vscode.postMessage({
            type: 'NAVIGATE_TO_CODE',
            filePath: d.filePath || '',
            startLine: d.startLine || 1,
            symbolName: d.symbol_name || d.name || '',
          });
          return;
        }

        if (d.nodeType === 'test') {
          if (d.filePath && d.testName) {
            updateRunTestButton(d);
            vscode.postMessage({
              type: 'NAVIGATE_TO_CODE',
              filePath: d.filePath,
              startLine: d.startLine || 1,
              symbolName: d.testName,
            });
          } else {
            vscode.postMessage({
              type: 'NO_TEST_FILE_WARNING',
              functionName: d.name || 'function',
            });
          }
        }
      });

      cy.fit(undefined, 14);
    }

    function renderSubGraph(data, fileName) {
      lastGraphArgs = { data, fileName };

      if (!data || !data.active_function) {
        emptyStateEl.classList.add('visible');
        graphContentEl.classList.add('hidden');
        statusBadgeEl.className = 'status-badge status-unlinked';
        statusBadgeEl.textContent = '○ UNLINKED';
        updateRunTestButton(null);
        return;
      }

      emptyStateEl.classList.remove('visible');
      graphContentEl.classList.remove('hidden');

      const storyId = data.story_id || 'UNLINKED';
      const rawElements = (data.graph && data.graph.elements) ? data.graph.elements : [];
      const normalizedElements = rawElements.map(el => {
        if (el && el.data && !el.data.source) {
          return { data: normalizeNodeData(el.data, storyId) };
        }
        return el;
      });

      const codeNode = normalizedElements.find(el => el.data && el.data.nodeType === 'code');
      const testNode = normalizedElements.find(el => el.data && el.data.nodeType === 'test');
      const funcStatus = (codeNode && codeNode.data && codeNode.data.status) || 'ORPHAN';
      const hasAssertion = testNode && testNode.data && (testNode.data.status === 'passed' || testNode.data.status === 'VERIFIED');

      if (storyId !== 'UNLINKED' && (funcStatus === 'VERIFIED' || hasAssertion)) {
        statusBadgeEl.className = 'status-badge status-verified';
        statusBadgeEl.textContent = '✓ VERIFIED';
      } else if (storyId !== 'UNLINKED' && (funcStatus === 'MISSING_TEST' || !hasAssertion)) {
        statusBadgeEl.className = 'status-badge status-missing-test';
        statusBadgeEl.textContent = '⚠️ MISSING_TEST';
      } else if (funcStatus === 'CANDIDATE') {
        statusBadgeEl.className = 'status-badge status-candidate';
        statusBadgeEl.textContent = '🔍 CANDIDATE';
      } else {
        statusBadgeEl.className = 'status-badge status-unlinked';
        statusBadgeEl.textContent = '○ ORPHAN';
      }

      updateRunTestButton(testNode ? testNode.data : null);
      initOrUpdateCytoscape(normalizedElements);

      if (data.rationale) {
        rationaleEl.textContent = data.rationale;
      } else {
        rationaleEl.textContent = 'Inspecting ' + (fileName || '') + ' > ' + data.active_function + '()';
      }
    }

    window.addEventListener('message', (event) => {
      const message = event.data;
      if (!message || typeof message !== 'object') return;
      if (message.type === 'UPDATE_GRAPH') {
        renderSubGraph(message.data, message.fileName);
      } else if (message.type === 'GRAPH_ERROR') {
        rationaleEl.textContent = 'Telemetry error: ' + message.message;
      } else if (message.type === 'THEME_CHANGED' && cy) {
        cy.style(buildCytoscapeStyle());
      }
    });
  </script>
</body>
</html>`;
  }
}
