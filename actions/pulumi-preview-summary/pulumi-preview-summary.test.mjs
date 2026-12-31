import assert from "node:assert/strict";
import { execFileSync } from "node:child_process";
import { existsSync, mkdtempSync, readFileSync, rmSync, symlinkSync, writeFileSync } from "node:fs";
import { tmpdir } from "node:os";
import { dirname, join } from "node:path";
import { test } from "node:test";
import { fileURLToPath } from "node:url";
import { formatDiffForMarkdown, inspectPulumiPlan, renderPreviewMarkdown, stripAnsi } from "./pulumi-preview-summary.mjs";

const SCRIPT_PATH = join(dirname(fileURLToPath(import.meta.url)), "pulumi-preview-summary.mjs");

const makePlan = (entries, extra = {}) =>
  JSON.stringify({
    ...extra,
    resourcePlans: Object.fromEntries(entries.map((steps, i) => [`urn:pulumi:s::p::t::r${i}`, { steps }])),
  });

const NOOP_PLAN = makePlan([["same"], ["same"]]);
const NOOP_PREVIEW = "Previewing update (live):\n  pulumi:pulumi:Stack: (same)\nResources:\n    2 unchanged\nUpdate plan written to '/tmp/plan.json'";

test("inspectPulumiPlan returns false only on provable no-op and fails closed on every diff or error", () => {
  // Plain, CRLF, CSI-colored, and OSC-8 hyperlink-wrapped no-op previews -> hasChanges: false.
  for (const preview of [
    NOOP_PREVIEW,
    NOOP_PREVIEW.replace(/\n/g, "\r\n"),
    `\u001b[32m${NOOP_PREVIEW}\u001b[0m`,
    `\u001b]8;;https://example.com\u001b\\${NOOP_PREVIEW}\u001b]8;;\u001b\\`,
  ]) {
    const { hasChanges, hasDestructive } = inspectPulumiPlan(NOOP_PLAN, preview);
    assert.deepEqual({ hasChanges, hasDestructive }, { hasChanges: false, hasDestructive: false });
  }

  // ST-terminated OSC-8 hyperlinks must not greedily swallow visible diff text between them.
  assert.equal(stripAnsi("\u001b]8;;https://example.com/a\u001b\\VISIBLE_DIFF\u001b]8;;\u001b\\"), "VISIBLE_DIFF");

  // Every non-"same" step fails closed to hasChanges: true; replace/delete flag hasDestructive.
  const stepCases = [
    [["create"], false], [["update"], false], [["same", "update"], false], [["refresh"], false], [["read"], false],
    [["delete"], true], [["create-replacement", "replace", "delete-replaced"], true],
  ];
  for (const [steps, destructive] of stepCases) {
    const res = inspectPulumiPlan(makePlan([["same"], steps]), NOOP_PREVIEW);
    assert.deepEqual({ hasChanges: res.hasChanges, hasDestructive: res.hasDestructive }, { hasChanges: true, hasDestructive: destructive });
  }

  // Unknown/other step still surfaces summaryDestructive from Resources: block.
  assert.equal(
    inspectPulumiPlan(makePlan([["discard-replaced"]]), "Previewing update:\nResources:\n    +- 1 to replace\n").hasDestructive,
    true,
  );

  // Fail-closed matrix: outputs-only, pending ops, stray ESC, malformed JSON, empty plans/steps, bad Resources:.
  const failClosed = [
    ["outputs-only", NOOP_PLAN, "Previewing:\n    --outputs:--\n  + x: 1\nResources:\n    2 unchanged\n"],
    ["pendingOperations", makePlan([["same"]], { pendingOperations: [{ type: "creating" }] }), NOOP_PREVIEW],
    ["non-array pendingOperations", makePlan([["same"]], { pendingOperations: {} }), NOOP_PREVIEW],
    ["pending warning", NOOP_PLAN, "warning: 1 pending operations from previous deployment.\nResources:\n    2 unchanged\n"],
    ["stray ESC", NOOP_PLAN, `${NOOP_PREVIEW}\n\u001b`],
    ["malformed JSON", "{bad json", NOOP_PREVIEW],
    ["empty resourcePlans", JSON.stringify({ resourcePlans: {} }), NOOP_PREVIEW],
    ["empty steps", makePlan([[]]), NOOP_PREVIEW],
    ["missing Resources", NOOP_PLAN, "Previewing update (live):\n"],
    ["zero unchanged", NOOP_PLAN, "Previewing update (live):\nResources:\n    0 unchanged\n"],
  ];
  for (const [label, plan, preview] of failClosed) {
    assert.equal(inspectPulumiPlan(plan, preview).hasChanges, true, `must fail closed: ${label}`);
  }
});

test("formatDiffForMarkdown lifts +/-/++/-- cleanly; renderPreviewMarkdown fences backticks and truncates UTF-8 safely", () => {
  const sample = [
    "  pulumi:pulumi:Stack: (same)",
    "    --outputs:--",
    "    + aws:iam/role:Role: (create)",
    "    - aws:s3/bucketPolicy:BucketPolicy: (delete)",
    "    ++ aws:ec2/launchTemplate:LaunchTemplate: (create-replacement)",
    "    -- aws:ec2/launchTemplate:LaunchTemplate: (delete-replaced)",
    "    +- aws:ec2/launchTemplate:LaunchTemplate: (replace)",
    "    ~ aws:iam/rolePolicy:RolePolicy: (update)",
    "      ~ Condition: {",
    "        ~ description  : \"old\" => \"new\"",
    "        ~ note: \"a => b\" => \"c \\\" => \\\" d\"",
    "        ~ \"aws:SourceArn\": \"arn:a\\\\\" => \"arn:b\"",
    "        ~ items: [] => [\"x => y\"]",
    "        ~ secret: [secret] => [secret]",
    "        ~ unclosed: \"starts =>",
    "        ~ ambiguous: a => b => c",
    "        ~ doubleArrow: a => => b",
    "        ~ blankNew: \"old\" =>   ",
    "    ~ 1 to update",
  ].join("\n");

  assert.equal(
    formatDiffForMarkdown(sample),
    [
      "  pulumi:pulumi:Stack: (same)",
      "    --outputs:--",
      "+     aws:iam/role:Role: (create)",
      "-     aws:s3/bucketPolicy:BucketPolicy: (delete)",
      "+    + aws:ec2/launchTemplate:LaunchTemplate: (create-replacement)",
      "-    - aws:ec2/launchTemplate:LaunchTemplate: (delete-replaced)",
      "    +- aws:ec2/launchTemplate:LaunchTemplate: (replace)",
      "    ~ aws:iam/rolePolicy:RolePolicy: (update)",
      "      ~ Condition: {",
      "-         description  : \"old\"",
      "+         description  : \"new\"",
      "-         note: \"a => b\"",
      "+         note: \"c \\\" => \\\" d\"",
      "-         \"aws:SourceArn\": \"arn:a\\\\\"",
      "+         \"aws:SourceArn\": \"arn:b\"",
      "-         items: []",
      "+         items: [\"x => y\"]",
      "-         secret: [secret]",
      "+         secret: [secret]",
      "        ~ unclosed: \"starts =>",
      "        ~ ambiguous: a => b => c",
      "        ~ doubleArrow: a => => b",
      "        ~ blankNew: \"old\" =>   ",
      "    ~ 1 to update",
    ].join("\n"),
  );

  assert.match(
    renderPreviewMarkdown({ heading: "### Fence", body: "````\ninner\n````\n", lang: "diff", maxBytes: 1000 }),
    /^`````diff\n/m,
  );

  // Truncating inside 3-byte UTF-8 em-dash must never split a codepoint (no U+FFFD).
  const trunc = renderPreviewMarkdown({ heading: "### Trunc", body: "—".repeat(20), lang: "diff", maxBytes: 10 });
  assert.equal(trunc.includes("\uFFFD"), false);
  assert.match(trunc, /truncated to 10 bytes \(full preview: 60 bytes/);
});

test("CLI handles no-op skip vs always-write-summary, destructive warnings, PR comments, and failure cleanup", () => {
  const dir = mkdtempSync(join(tmpdir(), "pulumi-preview-action-"));
  try {
    const planFile = join(dir, "plan.json");
    const previewFile = join(dir, "preview.txt");
    const summaryFile = join(dir, "summary.md");
    const commentFile = join(dir, "comment.md");
    const symlinkScript = join(dir, "linked.mjs");
    symlinkSync(SCRIPT_PATH, symlinkScript);

    const runCli = ({ script = SCRIPT_PATH, ...flags } = {}) => {
      const defaults = {
        plan: planFile, preview: previewFile, rc: "0",
        "stack-name": "identity", "stack-dir": "apps/aws/identity", "pulumi-stack": "live",
        "commit-sha": "abcdef1234567890", "event-name": "push",
        "run-url": "https://github.com/example-org/iac/actions/runs/42",
        "apply-job": "", "always-write-summary": "false",
        "summary-out": summaryFile, "comment-out": commentFile,
        ...flags,
      };
      const args = [script, ...Object.entries(defaults).map(([k, v]) => `--${k}=${v}`)];
      const out = execFileSync(process.execPath, args, { encoding: "utf8" });
      return Object.fromEntries(out.trim().split("\n").map((l) => l.split("=")));
    };

    // 1. No-op (via symlink), default always-write-summary=false: skips summary, deletes stale comment.
    writeFileSync(planFile, NOOP_PLAN);
    writeFileSync(previewFile, `\u001b[36m${NOOP_PREVIEW}\u001b[0m`);
    writeFileSync(commentFile, "stale");
    assert.deepEqual(runCli({ script: symlinkScript }), { has_changes: "false", has_destructive: "false" });
    assert.equal(existsSync(summaryFile), false);
    assert.equal(existsSync(commentFile), false);

    // 2. No-op with always-write-summary=true + apply-job (infra mode): writes summary, omits comment.
    assert.deepEqual(
      runCli({ "stack-name": "", "stack-dir": "apps/aws/eks", "pulumi-stack": "nonprod", "apply-job": "apply-nonprod", "always-write-summary": "true" }),
      { has_changes: "false", has_destructive: "false" },
    );
    const noopSummary = readFileSync(summaryFile, "utf8");
    assert.match(noopSummary, /`apps\/aws\/eks` \(`nonprod`\)/);
    assert.match(noopSummary, /`apply-nonprod` skipped/);
    assert.equal(existsSync(commentFile), false);
    rmSync(summaryFile, { force: true });

    // 3. Non-destructive update: omits [!WARNING], keeps Approval link strictly in PR comment.
    writeFileSync(planFile, makePlan([["same"], ["update"]]));
    writeFileSync(previewFile, "Previewing:\n    + added\nResources:\n    ~ 1 to update\n");
    assert.deepEqual(runCli({ "apply-job": "apply-identity" }), { has_changes: "true", has_destructive: "false" });
    const updateSummary = readFileSync(summaryFile, "utf8");
    assert.doesNotMatch(updateSummary, /\[!WARNING\]|Approval link/);
    assert.match(updateSummary, /`apply-identity` queued/);
    assert.match(readFileSync(commentFile, "utf8"), /Approval link/);
    rmSync(summaryFile, { force: true });

    // 4. Destructive replace+delete: strips ANSI, emits [!WARNING], lifts col-1 '-', marker + link in comment.
    writeFileSync(planFile, makePlan([["same"], ["create-replacement", "replace", "delete-replaced"], ["delete"]]));
    writeFileSync(previewFile, "\u001b[33mPreviewing:\u001b[0m\n    - aws:s3/bucketPolicy:BucketPolicy: (delete)\nResources:\n    +- 1 to replace\n    - 1 to delete\n");
    assert.deepEqual(runCli({ "event-name": "workflow_dispatch" }), { has_changes: "true", has_destructive: "true" });
    const destSummary = readFileSync(summaryFile, "utf8");
    const destComment = readFileSync(commentFile, "utf8");
    assert.doesNotMatch(destSummary, /\u001b|Approval link/);
    assert.match(destSummary, /\[!WARNING\]/);
    assert.match(destSummary, /^-     aws:s3\/bucketPolicy:BucketPolicy: \(delete\)$/m);
    assert.match(destComment, /^<!-- iac-preview:identity -->\n[\s\S]*\[!WARNING\][\s\S]*Approval link/);

    // 5. Preview failure (rc != 0 and empty rc, missing plan): has_changes=false, FAILED card, removes stale comment.
    for (const badRc of ["255", ""]) {
      rmSync(summaryFile, { force: true });
      rmSync(planFile, { force: true });
      writeFileSync(commentFile, "stale");
      writeFileSync(previewFile, "\u001b[31merror: auth failed\u001b[0m\n");
      assert.deepEqual(runCli({ rc: badRc }), { has_changes: "false", has_destructive: "false" });
      assert.match(readFileSync(summaryFile, "utf8"), /FAILED/);
      assert.equal(existsSync(commentFile), false);
    }
  } finally {
    rmSync(dir, { recursive: true, force: true });
  }
});
