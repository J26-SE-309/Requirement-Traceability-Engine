/**
 * Main Extension Entrypoint for Requirement Traceability Engine.
 *
 * Registers:
 *  - Sprint Backlog Sidebar Webview (Left panel)
 *  - Cytoscape Sub-Graph Webview (Right panel)
 *  - Inline CodeLens Provider & Quick-Fix Lightbulb CodeAction Provider
 *  - Pre-commit verification gate & real-time status bar telemetry
 */

import * as fs from "fs";
import * as path from "path";
import * as vscode from "vscode";
import { TraceApiClient } from "./api/client";
import { FunctionTraceStatus } from "./api/types";
import { runPrecommitCheck } from "./commands/precommitCheck";
import { runScaffoldAllStoriesCommand, runScaffoldStoryCommand } from "./commands/scaffoldStory";
import { TraceBacklogPanelProvider } from "./providers/backlogPanel";
import { TraceGraphPanelProvider } from "./providers/graphPanel";
import { TraceCodeActionProvider } from "./providers/traceCodeAction";
import { TraceCodeLensProvider } from "./providers/traceCodeLens";
import { StoryManager } from "./stories/storyManager";
import { resolveWorkspaceRootUri, setExtensionContext } from "./utils/workspaceRoot";

const RTE_HOOK_START_MARKER = "# >>> RTE-PRECOMMIT-GATE >>>";
const RTE_HOOK_END_MARKER = "# <<< RTE-PRECOMMIT-GATE <<<";

let statusBarBackend: vscode.StatusBarItem;
let statusBarTelemetry: vscode.StatusBarItem;
let statusBarPrivacy: vscode.StatusBarItem;
let statusBarGate: vscode.StatusBarItem;

/**
 * Updates the status bar with real measured inference latency, AST symbol count, and host RSS memory.
 */
export function updateTelemetryBar(
  latencyMs: number,
  symbolCount: number,
  memoryMb?: number
): void {
  if (statusBarTelemetry) {
    const rssMb = memoryMb ?? Math.round(process.memoryUsage().rss / (1024 * 1024));
    statusBarTelemetry.text = `$(zap) RTE: ${latencyMs.toFixed(1)}ms | Symbols: ${symbolCount} | RSS: ${rssMb}MB | INT8 SBERT`;
    statusBarTelemetry.tooltip = `Live CPU Inference: ${latencyMs.toFixed(2)}ms | Parsed AST Symbols: ${symbolCount} | Host Memory RSS: ${rssMb}MB`;
  }
}

/**
 * Updates the Pre-Commit Quality Gate status bar indicator based on live check results and hook state.
 */
export function updatePrecommitGateBar(passed: boolean, details?: string): void {
  if (!statusBarGate) {
    return;
  }
  const hookInstalled = isRtePrecommitHookInstalled();
  if (passed) {
    statusBarGate.text = hookInstalled
      ? "$(shield) RTE Gate: Active"
      : "$(pass-filled) Pre-Commit: PASSED";
    statusBarGate.tooltip =
      details ||
      (hookInstalled
        ? "Native Git pre-commit gate is active (.git/hooks/pre-commit). Click to run manual check."
        : "Staged changes passed verification. Click to re-run.");
  } else {
    statusBarGate.text = hookInstalled
      ? "$(error) RTE Gate: Blocked"
      : "$(error) Pre-Commit: BLOCKED";
    statusBarGate.tooltip =
      details || "Commit blocked: staged changes contain ORPHAN or MISSING_TEST functions";
  }
}

function resolveGitHooksDir(workspaceRoot: string): string | null {
  const dotGit = path.join(workspaceRoot, ".git");
  if (!fs.existsSync(dotGit)) {
    return null;
  }
  const stat = fs.statSync(dotGit);
  if (stat.isDirectory()) {
    return path.join(dotGit, "hooks");
  }
  if (stat.isFile()) {
    const raw = fs.readFileSync(dotGit, "utf8");
    const match = /^gitdir:\s*(.+)$/im.exec(raw);
    if (match && match[1]) {
      const gitDir = path.resolve(workspaceRoot, match[1].trim());
      return path.join(gitDir, "hooks");
    }
  }
  return null;
}

function isRtePrecommitHookInstalled(): boolean {
  try {
    const workspaceRoot = resolveWorkspaceRootUri().fsPath;
    const hooksDir = resolveGitHooksDir(workspaceRoot);
    if (!hooksDir) {
      return false;
    }
    const hookPath = path.join(hooksDir, "pre-commit");
    if (!fs.existsSync(hookPath)) {
      return false;
    }
    const content = fs.readFileSync(hookPath, "utf8");
    return content.includes(RTE_HOOK_START_MARKER);
  } catch {
    return false;
  }
}

function syncPrecommitGateStatusBar(): void {
  if (!statusBarGate) {
    return;
  }
  if (isRtePrecommitHookInstalled()) {
    statusBarGate.text = "$(shield) RTE Gate: Active";
    statusBarGate.tooltip =
      "Native Git pre-commit hook installed (.git/hooks/pre-commit). Click to run verification.";
  } else {
    statusBarGate.text = "$(shield) Pre-Commit: Verify";
    statusBarGate.tooltip =
      "Click to run staged Git commit verification check (or install native hook via RTE: Install Native Git Pre-Commit Gate)";
  }
}

function resolveGateScriptPath(
  context: vscode.ExtensionContext,
  workspaceRoot: string
): string | null {
  const candidates = [
    path.join(workspaceRoot, "backend", "precommit_gate.py"),
    path.join(path.dirname(context.extensionUri.fsPath), "backend", "precommit_gate.py"),
    path.join(context.extensionUri.fsPath, "backend", "precommit_gate.py"),
  ];
  for (const cand of candidates) {
    if (fs.existsSync(cand)) {
      return cand;
    }
  }
  return null;
}

function buildPrecommitHookScript(gateScriptPath: string): string {
  const posixGateScript = gateScriptPath.replace(/\\/g, "/");
  return [
    "#!/usr/bin/env sh",
    RTE_HOOK_START_MARKER,
    "# Managed by Requirement Traceability Engine (RTE). Do not edit manually.",
    'TOPLEVEL="$(git rev-parse --show-toplevel 2>/dev/null || pwd)"',
    'REPO_ROOT="$(cd "$TOPLEVEL" && (pwd -W 2>/dev/null || pwd))"',
    `GATE_SCRIPT="${posixGateScript}"`,
    "",
    'if [ ! -f "$GATE_SCRIPT" ]; then',
    '  GATE_SCRIPT="$REPO_ROOT/backend/precommit_gate.py"',
    "fi",
    "",
    'PYTHON_BIN=""',
    'if [ -x "$REPO_ROOT/.venv/Scripts/python.exe" ]; then',
    '  PYTHON_BIN="$REPO_ROOT/.venv/Scripts/python.exe"',
    'elif [ -x "$REPO_ROOT/.venv/bin/python" ]; then',
    '  PYTHON_BIN="$REPO_ROOT/.venv/bin/python"',
    'elif [ -x "$REPO_ROOT/backend/venv/Scripts/python.exe" ]; then',
    '  PYTHON_BIN="$REPO_ROOT/backend/venv/Scripts/python.exe"',
    'elif [ -x "$REPO_ROOT/backend/venv/bin/python" ]; then',
    '  PYTHON_BIN="$REPO_ROOT/backend/venv/bin/python"',
    "elif command -v python3 >/dev/null 2>&1; then",
    '  PYTHON_BIN="python3"',
    "elif command -v python >/dev/null 2>&1; then",
    '  PYTHON_BIN="python"',
    "fi",
    "",
    'if [ -z "$PYTHON_BIN" ]; then',
    '  echo "[RTE Gate] Warning: Python interpreter not found; skipping gate." >&2',
    "  exit 0",
    "fi",
    "",
    'exec "$PYTHON_BIN" "$GATE_SCRIPT" --workspace "$REPO_ROOT"',
    RTE_HOOK_END_MARKER,
    "",
  ].join("\n");
}

export function activate(context: vscode.ExtensionContext): void {
  console.log("Activating Requirement Traceability Engine (RTE) extension...");

  // Capture ExtensionContext to dynamically resolve extension root and .rte storage
  setExtensionContext(context);

  // =========================================================================
  // 1. Status Bar Telemetry
  // =========================================================================

  // Footer Item 1: Engine Telemetry (Live Latency, Symbols, RSS Memory)
  statusBarTelemetry = vscode.window.createStatusBarItem(vscode.StatusBarAlignment.Left, 100);
  const initialRssMb = Math.round(process.memoryUsage().rss / (1024 * 1024));
  statusBarTelemetry.text = `$(zap) RTE: Ready | RSS: ${initialRssMb}MB | INT8 SBERT`;
  statusBarTelemetry.tooltip = "Local CPU Inference (all-MiniLM-L6-v2 INT8 ONNX)";
  statusBarTelemetry.show();
  context.subscriptions.push(statusBarTelemetry);

  // Footer Item 2: Zero-Cloud Privacy Guarantee
  statusBarPrivacy = vscode.window.createStatusBarItem(vscode.StatusBarAlignment.Left, 99);
  statusBarPrivacy.text = "$(shield) Privacy: 0 Network Calls";
  statusBarPrivacy.tooltip = "100% on-device INT8 ONNX runtime (127.0.0.1 loopback only). Zero code transmitted off-machine.";
  statusBarPrivacy.show();
  context.subscriptions.push(statusBarPrivacy);

  // Footer Item 3: Backend Runtime Connection Indicator
  statusBarBackend = vscode.window.createStatusBarItem(vscode.StatusBarAlignment.Right, 101);
  statusBarBackend.command = "rte.refreshTrace";
  statusBarBackend.text = "$(sync~spin) RTE: Connecting...";
  statusBarBackend.tooltip = "Requirement Traceability Engine: Initializing local ONNX runtime link";
  statusBarBackend.show();
  context.subscriptions.push(statusBarBackend);

  // Footer Item 4: Pre-Commit Quality Gate Status
  statusBarGate = vscode.window.createStatusBarItem(vscode.StatusBarAlignment.Right, 100);
  statusBarGate.command = "rte.precommitCheck";
  syncPrecommitGateStatusBar();
  statusBarGate.show();
  context.subscriptions.push(statusBarGate);

  // Asynchronously verify local backend health and maintain self-healing heartbeat
  void checkBackendStatus();
  const healthInterval = setInterval(() => {
    void checkBackendStatus();
  }, 5000);
  context.subscriptions.push({ dispose: () => clearInterval(healthInterval) });

  // =========================================================================
  // 2. Language Providers (Python & TypeScript)
  // =========================================================================

  const selector: vscode.DocumentSelector = [
    { language: "python" },
    { language: "typescript" },
  ];

  // Inline CodeLens Provider
  const codeLensProvider = new TraceCodeLensProvider();
  const codeLensDisposable = vscode.languages.registerCodeLensProvider(selector, codeLensProvider);
  context.subscriptions.push(codeLensDisposable);

  // Quick-Fix Lightbulb CodeAction Provider (Ctrl + .)
  const codeActionProvider = new TraceCodeActionProvider(codeLensProvider);
  const codeActionDisposable = vscode.languages.registerCodeActionsProvider(
    selector,
    codeActionProvider,
    {
      providedCodeActionKinds: TraceCodeActionProvider.providedCodeActionKinds,
    }
  );
  context.subscriptions.push(codeActionDisposable);

  // =========================================================================
  // 3. Webview View Providers (Left Backlog & Right Graph)
  // =========================================================================

  // Left Sidebar: Sprint Backlog Panel
  const backlogProvider = new TraceBacklogPanelProvider(context.extensionUri);
  const backlogDisposable = vscode.window.registerWebviewViewProvider(
    TraceBacklogPanelProvider.viewType,
    backlogProvider
  );
  context.subscriptions.push(backlogDisposable);

  // Right Sidebar: Active Traceability Sub-Graph Panel
  const graphProvider = new TraceGraphPanelProvider(context.extensionUri, async (storyId) => {
    await backlogProvider.openStoryTracePopup(storyId);
  });
  const graphDisposable = vscode.window.registerWebviewViewProvider(
    TraceGraphPanelProvider.viewType,
    graphProvider
  );
  context.subscriptions.push(graphDisposable);

  // =========================================================================
  // 4. Dynamic Workspace & Editor Change Listeners
  // =========================================================================

  // Automatically reload project root and stories when workspace folders or storiesPath setting change
  context.subscriptions.push(
    vscode.workspace.onDidChangeWorkspaceFolders(async () => {
      await StoryManager.getInstance().reloadStories();
      codeLensProvider.refresh();
      backlogProvider.updateBacklog();
      graphProvider.updateViewport();
    })
  );

  context.subscriptions.push(
    vscode.workspace.onDidChangeConfiguration(async (e) => {
      if (e.affectsConfiguration("rte.storiesPath")) {
        await StoryManager.getInstance().reloadStories();
        backlogProvider.updateBacklog();
        graphProvider.updateViewport();
        codeLensProvider.refresh();
      }
    })
  );

  // =========================================================================
  // 5. Commands Registration
  // =========================================================================

  // Command: rte.refreshTrace
  const refreshCmd = vscode.commands.registerCommand("rte.refreshTrace", async () => {
    await StoryManager.getInstance().reloadStories();
    codeLensProvider.refresh();
    graphProvider.updateViewport();
    backlogProvider.updateBacklog();
    await checkBackendStatus();
    vscode.window.showInformationMessage("Requirement Traceability analysis refreshed.");
  });
  context.subscriptions.push(refreshCmd);

  // Command: rte.showTraceGraph
  const showGraphCmd = vscode.commands.registerCommand("rte.showTraceGraph", async () => {
    await vscode.commands.executeCommand("rte.graphView.focus");
    graphProvider.updateViewport();
  });
  context.subscriptions.push(showGraphCmd);

  // Command: rte.precommitCheck
  const precommitCmd = vscode.commands.registerCommand("rte.precommitCheck", async () => {
    const passed = await runPrecommitCheck();
    updatePrecommitGateBar(passed);
  });
  context.subscriptions.push(precommitCmd);

  // Command: rte.installPrecommitHook
  const installHookCmd = vscode.commands.registerCommand("rte.installPrecommitHook", async () => {
    const workspaceRoot = resolveWorkspaceRootUri().fsPath;
    const hooksDir = resolveGitHooksDir(workspaceRoot);
    if (!hooksDir) {
      vscode.window.showWarningMessage(
        "No .git directory found in the active workspace. Initialize Git first."
      );
      return;
    }

    const gateScriptPath = resolveGateScriptPath(context, workspaceRoot);
    if (!gateScriptPath) {
      vscode.window.showErrorMessage(
        "Could not locate backend/precommit_gate.py to install the Git pre-commit hook."
      );
      return;
    }

    fs.mkdirSync(hooksDir, { recursive: true });
    const hookPath = path.join(hooksDir, "pre-commit");
    const backupPath = path.join(hooksDir, "pre-commit.rte-backup");

    let backedUpExisting = false;
    if (fs.existsSync(hookPath)) {
      const existing = fs.readFileSync(hookPath, "utf8");
      if (!existing.includes(RTE_HOOK_START_MARKER)) {
        fs.copyFileSync(hookPath, backupPath);
        backedUpExisting = true;
      }
    }

    const scriptContent = buildPrecommitHookScript(gateScriptPath);
    fs.writeFileSync(hookPath, scriptContent, { encoding: "utf8", mode: 0o755 });
    try {
      fs.chmodSync(hookPath, 0o755);
    } catch {
      // chmod may be a no-op on some Windows filesystems
    }

    syncPrecommitGateStatusBar();
    const backupNote = backedUpExisting
      ? " Existing hook backed up to .git/hooks/pre-commit.rte-backup."
      : "";
    vscode.window.showInformationMessage(
      `RTE Native Git Pre-Commit Gate installed at .git/hooks/pre-commit.${backupNote}`
    );
  });
  context.subscriptions.push(installHookCmd);

  // Command: rte.uninstallPrecommitHook
  const uninstallHookCmd = vscode.commands.registerCommand(
    "rte.uninstallPrecommitHook",
    async () => {
      const workspaceRoot = resolveWorkspaceRootUri().fsPath;
      const hooksDir = resolveGitHooksDir(workspaceRoot);
      if (!hooksDir) {
        vscode.window.showWarningMessage("No .git directory found in the active workspace.");
        return;
      }

      const hookPath = path.join(hooksDir, "pre-commit");
      const backupPath = path.join(hooksDir, "pre-commit.rte-backup");

      if (!fs.existsSync(hookPath)) {
        syncPrecommitGateStatusBar();
        vscode.window.showInformationMessage("No pre-commit hook is currently installed.");
        return;
      }

      const existing = fs.readFileSync(hookPath, "utf8");
      if (!existing.includes(RTE_HOOK_START_MARKER)) {
        vscode.window.showWarningMessage(
          "Current .git/hooks/pre-commit is not managed by RTE; leaving it untouched."
        );
        return;
      }

      fs.unlinkSync(hookPath);
      let restoredBackup = false;
      if (fs.existsSync(backupPath)) {
        fs.renameSync(backupPath, hookPath);
        try {
          fs.chmodSync(hookPath, 0o755);
        } catch {
          // ignore on Windows
        }
        restoredBackup = true;
      }

      syncPrecommitGateStatusBar();
      vscode.window.showInformationMessage(
        restoredBackup
          ? "RTE Pre-Commit Gate removed and previous hook restored from pre-commit.rte-backup."
          : "RTE Native Git Pre-Commit Gate uninstalled."
      );
    }
  );
  context.subscriptions.push(uninstallHookCmd);

  // Command: rte.scaffoldStoryFiles (and alias rte.scaffoldStory)
  const scaffoldCmd = vscode.commands.registerCommand(
    "rte.scaffoldStoryFiles",
    async (targetStoryId?: string) => {
      await runScaffoldStoryCommand(targetStoryId);
      codeLensProvider.refresh();
      backlogProvider.updateBacklog();
      graphProvider.updateViewport();
    }
  );
  context.subscriptions.push(scaffoldCmd);

  // Command: rte.scaffoldAllStories (Idempotent bulk scaffolding for UNIMPLEMENTED stories)
  const scaffoldAllCmd = vscode.commands.registerCommand("rte.scaffoldAllStories", async () => {
    await runScaffoldAllStoriesCommand();
    codeLensProvider.refresh();
    backlogProvider.updateBacklog();
    graphProvider.updateViewport();
  });
  context.subscriptions.push(scaffoldAllCmd);

  // Command: rte.showStoryDetails (Invoked on clicking CodeLens badges)
  const showDetailsCmd = vscode.commands.registerCommand(
    "rte.showStoryDetails",
    async (fn: FunctionTraceStatus) => {
      if (!fn) {
        return;
      }

      // Automatically move cursor to target function and update the Graph Panel
      const activeEditor = vscode.window.activeTextEditor;
      if (activeEditor) {
        const line = Math.max(0, fn.start_line - 1);
        activeEditor.selection = new vscode.Selection(line, 0, line, 0);
        activeEditor.revealRange(new vscode.Range(line, 0, line, 0));
        void vscode.commands.executeCommand("rte.graphView.focus");
        graphProvider.updateViewport(activeEditor, fn.start_line);
      }

      const items: vscode.QuickPickItem[] = [];

      items.push({
        label: `$(symbol-function) Function: ${fn.qualified_name || fn.name}`,
        description: `Status: ${fn.status} | Lines: ${fn.start_line}-${fn.end_line}`,
        detail: fn.rationale,
      });

      if (fn.matched_story_id) {
        items.push({
          label: `$(bookmark) User Story: ${fn.matched_story_id}`,
          description: `Similarity: ${Math.round(fn.similarity * 100)}% (${fn.source})`,
          detail: fn.user_story || "No story description available",
        });

        if (fn.acceptance_criteria && fn.acceptance_criteria.length > 0) {
          items.push({
            label: "$(checklist) Acceptance Criteria",
            kind: vscode.QuickPickItemKind.Separator,
          });

          for (const ac of fn.acceptance_criteria) {
            items.push({
              label: `$(check) ${ac}`,
            });
          }
        }
      }

      items.push({
        label: "$(beaker) Test Assertion Status",
        kind: vscode.QuickPickItemKind.Separator,
      });

      items.push({
        label: fn.has_test_assertion
          ? `$(pass-filled) Unit Test: Passed (${fn.linked_test_symbol || "asserted"})`
          : "$(error) Unit Test: Missing Test Assertion",
        detail: fn.has_test_assertion
          ? "Linked test fixture contains verifiable assertions"
          : "Add a unit test with assert statements to satisfy verification gate",
      });

      await vscode.window.showQuickPick(items, {
        title: `RTE Traceability: ${fn.name} -> ${fn.matched_story_id || "Unlinked"}`,
        placeHolder: "Requirement Traceability Specification",
      });
    }
  );
  context.subscriptions.push(showDetailsCmd);

  // Command: rte.showStoryTraceQuickPick (Keyboard-first story traceability inspector)
  const storyQuickPickCmd = vscode.commands.registerCommand(
    "rte.showStoryTraceQuickPick",
    async (storyIdArg?: string) => {
      const stories = StoryManager.getInstance().getStories();
      if (stories.length === 0) {
        vscode.window.showWarningMessage("No user stories found in sprint backlog.");
        return;
      }

      let targetStoryId = storyIdArg;
      if (!targetStoryId) {
        const pickedStory = await vscode.window.showQuickPick(
          stories.map((st) => ({
            label: `$(book) ${st.story_id}`,
            description: `${(st.acceptance_criteria || []).length} ACs`,
            detail: st.user_story,
            storyId: st.story_id,
          })),
          {
            title: "RTE: Inspect Story Traceability",
            placeHolder: "Select a User Story to inspect linked code, tests, and ACs",
          }
        );
        if (!pickedStory) {
          return;
        }
        targetStoryId = pickedStory.storyId;
      }

      const summary = await backlogProvider.getStoryTraceSummary(targetStoryId, true);
      if (!summary) {
        vscode.window.showWarningMessage(`Unable to resolve traceability for ${targetStoryId}.`);
        return;
      }

      interface TraceQuickPickAction extends vscode.QuickPickItem {
        filePath?: string;
        startLine?: number;
        scaffoldStoryId?: string;
      }

      const qpItems: TraceQuickPickAction[] = [
        {
          label: `$(bookmark) ${summary.story_id} [${summary.status}]`,
          detail: summary.title,
        },
      ];

      if (summary.linked_functions.length === 0) {
        qpItems.push({
          label: "$(warning) UNIMPLEMENTED — No linked functions found",
          kind: vscode.QuickPickItemKind.Separator,
        });
        qpItems.push({
          label: "$(sparkle) Scaffold Starter Code",
          description: `Generate src/ and tests/ for ${summary.story_id}`,
          scaffoldStoryId: summary.story_id,
        });
      } else {
        qpItems.push({
          label: `Linked Functions (${summary.linked_functions.length})`,
          kind: vscode.QuickPickItemKind.Separator,
        });
        for (const fn of summary.linked_functions) {
          qpItems.push({
            label: `$(symbol-function) ${fn.name}()`,
            description: `${fn.file_path}:${fn.start_line} | score ${fn.score.toFixed(2)}`,
            detail: `Status: ${fn.status} — Select to jump to code`,
            filePath: fn.file_path,
            startLine: fn.start_line,
          });
        }
      }

      if (summary.linked_tests.length > 0) {
        qpItems.push({
          label: `Linked Test Fixtures (${summary.linked_tests.length})`,
          kind: vscode.QuickPickItemKind.Separator,
        });
        for (const t of summary.linked_tests) {
          const assertText = t.has_assertions ? "Assertions OK" : "Missing Assertions";
          qpItems.push({
            label: `$(beaker) ${t.name}()`,
            description: `${t.file_path}:${t.start_line} | ${assertText}`,
            detail: `Status: ${t.status} — Select to jump to test`,
            filePath: t.file_path,
            startLine: t.start_line,
          });
        }
      }

      if (summary.ac_coverage.length > 0) {
        qpItems.push({
          label: `Acceptance Criteria (${summary.ac_coverage.length})`,
          kind: vscode.QuickPickItemKind.Separator,
        });
        for (const ac of summary.ac_coverage) {
          const icon = ac.status === "VERIFIED" ? "$(pass-filled)" : "$(circle-outline)";
          qpItems.push({
            label: `${icon} ${ac.ac_id}: ${ac.text}`,
            description: ac.status,
            detail:
              ac.matched_symbols.length > 0
                ? `Matched symbols: ${ac.matched_symbols.join(", ")}`
                : "No matched symbols yet",
          });
        }
      }

      const chosen = await vscode.window.showQuickPick(qpItems, {
        title: `RTE Traceability: ${summary.story_id} (${summary.status})`,
        placeHolder: "Select a function or test to jump to editor location",
      });

      if (!chosen) {
        return;
      }

      if (chosen.scaffoldStoryId) {
        await vscode.commands.executeCommand("rte.scaffoldStoryFiles", chosen.scaffoldStoryId);
      } else if (chosen.filePath) {
        await backlogProvider.jumpToLocation(chosen.filePath, chosen.startLine || 1);
      }
    }
  );
  context.subscriptions.push(storyQuickPickCmd);
}

/**
 * Validates connectivity to the local FastAPI backend.
 */
async function checkBackendStatus(): Promise<void> {
  try {
    const health = await TraceApiClient.getInstance().checkHealth();
    if (health) {
      statusBarBackend.text = "$(link) RTE: Active (INT8 ONNX)";
      statusBarBackend.tooltip = `Connected to local backend (Service: ${health.service}). Latency budget: <= 350ms.`;
    } else {
      statusBarBackend.text = "$(alert) RTE: Offline";
      statusBarBackend.tooltip = "Local backend is unreachable. Start FastAPI backend with uvicorn.";
    }
  } catch {
    statusBarBackend.text = "$(alert) RTE: Offline";
    statusBarBackend.tooltip = "Local backend is unreachable. Start FastAPI backend with uvicorn.";
  }
}

export function deactivate(): void {
  if (statusBarBackend) {
    statusBarBackend.dispose();
  }
  if (statusBarTelemetry) {
    statusBarTelemetry.dispose();
  }
  if (statusBarPrivacy) {
    statusBarPrivacy.dispose();
  }
  if (statusBarGate) {
    statusBarGate.dispose();
  }
}