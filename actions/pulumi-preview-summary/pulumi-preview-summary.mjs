import { appendFileSync, existsSync, readFileSync, realpathSync, rmSync, writeFileSync } from "node:fs";
import { resolve } from "node:path";
import { fileURLToPath } from "node:url";
import { parseArgs } from "node:util";

const ANSI_ESCAPE_RE = /\u001b(?:\[[0-9;?]*[ -/]*[@-~]|\][^\u0007\u001b]*(?:\u0007|\u001b\\))/g;
const SUMMARY_MAX_BYTES = 900_000;
const COMMENT_MAX_BYTES = 55_000;
const EMPTY_PREVIEW_FALLBACK = "(no preview output captured; see step logs)";

export function stripAnsi(text) {
  return typeof text === "string" ? text.replace(ANSI_ESCAPE_RE, "") : "";
}

function extractResourcesSummaryLines(cleanPreview) {
  const lines = cleanPreview.split(/\r?\n/);
  const resourcesIdx = lines.findLastIndex((line) => /^\s*Resources:\s*$/.test(line));
  if (resourcesIdx === -1) return null;
  const summaryLines = [];
  for (let i = resourcesIdx + 1; i < lines.length; i += 1) {
    const trimmed = lines[i].trim();
    if (trimmed === "") {
      if (summaryLines.length > 0) break;
      continue;
    }
    if (/^(?:Duration:|Update plan written to\b)/i.test(trimmed)) break;
    summaryLines.push(trimmed);
  }
  return summaryLines;
}

/**
 * Fail-closed Pulumi preview analyzer.
 * Returns `hasChanges: false` ONLY when `plan.json` parses cleanly with zero pending operations,
 * >= 1 `resourcePlans` entries all strictly `["same"]`, and the ANSI-stripped preview text has
 * no stray ESC, no pending-operations warning, no `--outputs:--` section, and a `Resources:`
 * block reporting strictly `N unchanged` (`N >= 1`).
 */
export function inspectPulumiPlan(planJsonText, rawPreviewText) {
  const cleanPreview = stripAnsi(rawPreviewText);
  const summaryLines = extractResourcesSummaryLines(cleanPreview);
  const summaryDestructive = (summaryLines ?? []).some((l) => /\b[1-9]\d*\s+to\s+(?:replace|delete)\b/i.test(l));

  if (typeof planJsonText !== "string" || typeof rawPreviewText !== "string") {
    return { hasChanges: true, hasDestructive: summaryDestructive, counts: null, cleanPreview };
  }

  let plan;
  try {
    plan = JSON.parse(planJsonText);
  } catch {
    return { hasChanges: true, hasDestructive: summaryDestructive, counts: null, cleanPreview };
  }

  const resourcePlans = plan?.resourcePlans;
  if (!resourcePlans || typeof resourcePlans !== "object" || Array.isArray(resourcePlans)) {
    return { hasChanges: true, hasDestructive: summaryDestructive, counts: null, cleanPreview };
  }

  const entries = Object.values(resourcePlans);
  if (entries.length === 0) {
    return { hasChanges: true, hasDestructive: summaryDestructive, counts: null, cleanPreview };
  }

  const counts = { create: 0, update: 0, replace: 0, delete: 0, other: 0, unchanged: 0 };
  let planHasChanges =
    plan?.pendingOperations != null &&
    (!Array.isArray(plan.pendingOperations) || plan.pendingOperations.length > 0);

  for (const entry of entries) {
    if (!entry || !Array.isArray(entry.steps) || entry.steps.length === 0) {
      return {
        hasChanges: true,
        hasDestructive: counts.replace > 0 || counts.delete > 0 || summaryDestructive,
        counts: null,
        cleanPreview,
      };
    }
    const steps = entry.steps;
    if (steps.every((s) => s === "same")) {
      counts.unchanged += 1;
    } else if (steps.some((s) => s === "replace" || s === "create-replacement" || s === "delete-replaced")) {
      counts.replace += 1;
      planHasChanges = true;
    } else if (steps.includes("delete")) {
      counts.delete += 1;
      planHasChanges = true;
    } else if (steps.includes("create")) {
      counts.create += 1;
      planHasChanges = true;
    } else if (steps.includes("update")) {
      counts.update += 1;
      planHasChanges = true;
    } else {
      counts.other += 1;
      planHasChanges = true;
    }
  }

  const hasDestructive = counts.replace > 0 || counts.delete > 0 || summaryDestructive;
  if (planHasChanges) {
    return { hasChanges: true, hasDestructive, counts, cleanPreview };
  }

  if (
    cleanPreview.includes("\u001b") ||
    /pending operations? from previous deployment/i.test(cleanPreview) ||
    /^\s*--outputs:--\s*$/m.test(cleanPreview) ||
    !summaryLines
  ) {
    return { hasChanges: true, hasDestructive, counts, cleanPreview };
  }

  const isNoopSummary = summaryLines.length === 1 && /^[1-9]\d*\s+unchanged$/.test(summaryLines[0]);
  return { hasChanges: !isNoopSummary, hasDestructive, counts, cleanPreview };
}

function splitTildeUpdate(line) {
  const tilde = /^([ \t]+)~([ \t]+)(\S.*)$/.exec(line);
  if (!tilde) return null;
  const [, indent, ws, rest] = tilde;

  let inString = false;
  let colonIdx = -1;
  let depth = 0;
  let arrowIdx = -1;

  for (let i = 0; i < rest.length; i += 1) {
    const ch = rest[i];
    if (inString) {
      if (ch === "\\") i += 1;
      else if (ch === '"') inString = false;
      continue;
    }
    if (ch === '"') {
      inString = true;
    } else if (colonIdx === -1) {
      if (ch === ":" && rest[i + 1] === " ") {
        colonIdx = i;
        i += 1;
      }
    } else if (ch === "[" || ch === "{") {
      depth += 1;
    } else if (ch === "]" || ch === "}") {
      depth -= 1;
      if (depth < 0) return null;
    } else if (depth === 0 && rest.startsWith(" => ", i)) {
      if (arrowIdx !== -1) return null;
      arrowIdx = i;
      i += 2;
    }
  }

  if (inString || depth !== 0 || colonIdx <= 0 || arrowIdx <= colonIdx + 2) return null;
  const oldVal = rest.slice(colonIdx + 2, arrowIdx);
  const newVal = rest.slice(arrowIdx + 4);
  if (!oldVal.trim() || !newVal.trim()) return null;

  const keyPrefix = rest.slice(0, colonIdx + 2);
  return [`-${indent}${ws}${keyPrefix}${oldVal}`, `+${indent}${ws}${keyPrefix}${newVal}`];
}

/**
 * Lifts indented Pulumi `+`/`-`/`++`/`--` markers to column 1 and splits single-line
 * `~ <key>: <old> => <new>` updates into paired `-`/`+` lines so GitHub's `diff` fence
 * highlights additions green and removals red without disturbing `+-`, structural `~`
 * headers, or `--outputs:--`.
 */
export function formatDiffForMarkdown(cleanPreview) {
  return cleanPreview
    .split(/\r?\n/)
    .flatMap((line) => {
      const single = /^([ \t]+)([+-])(\s.*)$/.exec(line);
      if (single) return [`${single[2]}${single[1]}${single[3]}`];
      const pair = /^([ \t]+)(\+\+|--)(\s.*)$/.exec(line);
      if (pair) return [`${pair[2][0]}${pair[1]}${pair[2][1]}${pair[3]}`];
      const updated = splitTildeUpdate(line);
      if (updated) return updated;
      return [line];
    })
    .join("\n");
}

function truncateUtf8(text, maxBytes) {
  const buf = Buffer.from(text, "utf8");
  if (buf.length <= maxBytes) return { text, truncated: false, totalBytes: buf.length };
  let end = maxBytes;
  while (end > 0 && (buf[end] & 0xc0) === 0x80) end -= 1;
  return { text: buf.subarray(0, end).toString("utf8"), truncated: true, totalBytes: buf.length };
}

function pickFence(content) {
  let maxRun = 3;
  for (const m of content.matchAll(/`+/g)) {
    if (m[0].length > maxRun) maxRun = m[0].length;
  }
  return "`".repeat(maxRun + 1);
}

function formatCounts(counts) {
  if (!counts) return "";
  const parts = [];
  if (counts.create > 0) parts.push(`+${counts.create}`);
  if (counts.update > 0) parts.push(`~${counts.update}`);
  if (counts.replace > 0) parts.push(`+-${counts.replace}`);
  if (counts.delete > 0) parts.push(`-${counts.delete}`);
  if (counts.other > 0) parts.push(`?${counts.other}`);
  return parts.length > 0 ? ` (${parts.join(" ")})` : "";
}

function formatDestructiveWarning(counts, hasDestructive) {
  if (!hasDestructive) return "";
  const parts = [];
  if (counts && counts.replace > 0) parts.push(`**${counts.replace} to replace**`);
  if (counts && counts.delete > 0) parts.push(`**${counts.delete} to delete**`);
  const detail = parts.length > 0 ? parts.join(", ") : "replace or delete operations detected";
  return `> [!WARNING]\n> Destructive changes planned: ${detail}. Review carefully before approving apply.`;
}

export function resolveCommentMarkerId({ stackName, stackDir, pulumiStack }) {
  if (stackName) return stackName;
  if (stackDir && pulumiStack) return `${stackDir}:${pulumiStack}`;
  return "";
}

export function formatCommentMarker(markerId) {
  return `<!-- iac-preview:${markerId} -->`;
}

function formatLabel({ stackName, stackDir, pulumiStack, commitSha }) {
  const base = stackName
    ? `\`${stackName}\` (\`${stackDir}\` / \`${pulumiStack}\`)`
    : `\`${stackDir}\` (\`${pulumiStack}\`)`;
  const shortSha = (commitSha ?? "").slice(0, 7);
  return shortSha ? `${base} @ \`${shortSha}\`` : base;
}

export function renderPreviewMarkdown({ marker, heading, warning, status, body, lang, maxBytes, footer }) {
  const { text, truncated, totalBytes } = truncateUtf8(body, maxBytes);
  const fence = pickFence(text);
  const lines = [];
  if (marker) lines.push(marker);
  lines.push(heading, "");
  if (warning) lines.push(warning, "");
  if (status) lines.push(status, "");
  lines.push(`${fence}${lang}`, text.replace(/\n$/, ""), fence);
  if (truncated) {
    lines.push(
      "",
      `_Output truncated to ${maxBytes.toLocaleString("en-US")} bytes (full preview: ${totalBytes.toLocaleString("en-US")} bytes in step logs)._`,
    );
  }
  if (footer) lines.push("", footer);
  return `${lines.join("\n")}\n`;
}

function readOptionalFile(filePath) {
  if (!filePath || !existsSync(filePath)) return "";
  try {
    return readFileSync(filePath, "utf8");
  } catch {
    return "";
  }
}

export function runPreviewSummary(opts) {
  const rawRc = String(opts.rc ?? "");
  const rc = /^\d+$/.test(rawRc) ? Number(rawRc) : 1;
  const label = formatLabel(opts);
  const rawPreview = readOptionalFile(opts.previewPath);

  if (rc !== 0) {
    if (opts.commentOut) rmSync(opts.commentOut, { force: true });
    if (opts.summaryOut) {
      const clean = stripAnsi(rawPreview).trim() || EMPTY_PREVIEW_FALLBACK;
      const displayRc = rawRc || "unknown";
      const md = renderPreviewMarkdown({
        heading: `### Pulumi Preview FAILED — ${label}`,
        status: `> **Preview failed** (exit status \`${displayRc}\`). Do not approve until resolved; inspect diagnostics in step logs.`,
        body: clean,
        lang: "text",
        maxBytes: opts.summaryMaxBytes ?? SUMMARY_MAX_BYTES,
      });
      appendFileSync(opts.summaryOut, md, "utf8");
    }
    return { hasChanges: false, hasDestructive: false };
  }

  const planText = readOptionalFile(opts.planPath);
  const result = inspectPulumiPlan(planText, rawPreview);
  if (!result.hasChanges) {
    if (opts.commentOut) rmSync(opts.commentOut, { force: true });
    if (opts.summaryOut && opts.alwaysWriteSummary) {
      const status = opts.applyJob
        ? `> No changes detected — \`${opts.applyJob}\` skipped.`
        : "> No changes detected.";
      const body = result.cleanPreview.trim() ? result.cleanPreview : EMPTY_PREVIEW_FALLBACK;
      const md = renderPreviewMarkdown({
        heading: `### Pulumi Preview — ${label}`,
        status,
        body,
        lang: "diff",
        maxBytes: opts.summaryMaxBytes ?? SUMMARY_MAX_BYTES,
      });
      appendFileSync(opts.summaryOut, md, "utf8");
    }
    return { hasChanges: false, hasDestructive: false };
  }

  const countsTag = formatCounts(result.counts);
  const applyTarget = opts.applyJob ? `\`${opts.applyJob}\`` : "apply";
  const status =
    opts.eventName === "push"
      ? `> Changes detected${countsTag} — ${applyTarget} queued for operator approval.`
      : `> Changes detected${countsTag} (read-only dispatch preview).`;
  const warning = formatDestructiveWarning(result.counts, result.hasDestructive);
  const formattedDiff = formatDiffForMarkdown(result.cleanPreview);
  const formatted = formattedDiff.trim() ? formattedDiff : EMPTY_PREVIEW_FALLBACK;

  if (opts.summaryOut) {
    const summaryMd = renderPreviewMarkdown({
      heading: `### Pulumi Preview — ${label}`,
      warning,
      status,
      body: formatted,
      lang: "diff",
      maxBytes: opts.summaryMaxBytes ?? SUMMARY_MAX_BYTES,
    });
    appendFileSync(opts.summaryOut, summaryMd, "utf8");
  }

  if (opts.commentOut) {
    const markerId = resolveCommentMarkerId(opts);
    const commentMd = renderPreviewMarkdown({
      marker: formatCommentMarker(markerId),
      heading: `### IaC Preview — ${label}`,
      warning,
      status,
      body: formatted,
      lang: "diff",
      maxBytes: opts.commentMaxBytes ?? COMMENT_MAX_BYTES,
      footer: opts.runUrl ? `- **Approval link:** [Review & approve in GitHub Actions](${opts.runUrl})` : "",
    });
    writeFileSync(opts.commentOut, commentMd, "utf8");
  }

  return { hasChanges: true, hasDestructive: result.hasDestructive };
}

export function isDirectCliInvocation(metaUrl = import.meta.url) {
  if (!process.argv[1]) return false;
  try {
    return realpathSync(fileURLToPath(metaUrl)) === realpathSync(resolve(process.argv[1]));
  } catch {
    return fileURLToPath(metaUrl) === resolve(process.argv[1]);
  }
}

if (isDirectCliInvocation()) {
  const { values } = parseArgs({
    options: {
      plan: { type: "string", default: "" },
      preview: { type: "string", default: "" },
      rc: { type: "string", default: "0" },
      "stack-name": { type: "string", default: "" },
      "stack-dir": { type: "string", default: "" },
      "pulumi-stack": { type: "string", default: "" },
      "commit-sha": { type: "string", default: "" },
      "event-name": { type: "string", default: "" },
      "run-url": { type: "string", default: "" },
      "apply-job": { type: "string", default: "" },
      "always-write-summary": { type: "string", default: "false" },
      "summary-out": { type: "string", default: "" },
      "comment-out": { type: "string", default: "" },
    },
    strict: true,
  });

  const { hasChanges, hasDestructive } = runPreviewSummary({
    planPath: values.plan,
    previewPath: values.preview,
    rc: values.rc,
    stackName: values["stack-name"],
    stackDir: values["stack-dir"],
    pulumiStack: values["pulumi-stack"],
    commitSha: values["commit-sha"],
    eventName: values["event-name"],
    runUrl: values["run-url"],
    applyJob: values["apply-job"],
    alwaysWriteSummary: values["always-write-summary"] === "true",
    summaryOut: values["summary-out"],
    commentOut: values["comment-out"],
  });
  process.stdout.write(`has_changes=${hasChanges}\nhas_destructive=${hasDestructive}\n`);
}
