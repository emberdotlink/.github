import assert from "node:assert/strict";
import { execFileSync } from "node:child_process";
import { mkdtempSync, rmSync, symlinkSync, writeFileSync } from "node:fs";
import { tmpdir } from "node:os";
import { dirname, join } from "node:path";
import { test } from "node:test";
import { fileURLToPath } from "node:url";
import { postPrComment } from "./post-pr-comment.mjs";
import { runPreviewSummary } from "./pulumi-preview-summary.mjs";

const SCRIPT_PATH = join(dirname(fileURLToPath(import.meta.url)), "post-pr-comment.mjs");
const SHA = "47fa16b5db7529987bc28fdfb54c6320ae48605c";
const SECRET_TOKEN = "ghs_superSecretTokenValueNeverLog12345";

const jsonRes = (data, { status = 200, link = null } = {}) => ({
  ok: status >= 200 && status < 300, status,
  headers: { get: (n) => (n.toLowerCase() === "link" ? link : null) },
  json: async () => data,
});

function withTempDir(fn) {
  const dir = mkdtempSync(join(tmpdir(), "post-pr-comment-"));
  const file = join(dir, "comment.md");
  writeFileSync(file, "<!-- iac-preview:identity -->\n### IaC Preview\n", "utf8");
  const callPost = (overrides = {}) => {
    const logs = [], warnings = [];
    return postPrComment({
      repo: "emberdotlink/infra", eventName: "push", commitSha: SHA,
      stackName: "identity", stackDir: "apps/aws/identity", pulumiStack: "live",
      commentFile: file, token: `${SECRET_TOKEN}\n`, apiBaseUrl: "https://api.github.test",
      log: (m) => logs.push(m), warn: (m) => warnings.push(m), ...overrides,
    }).then((res) => ({ res, logs, warnings }));
  };
  return Promise.resolve().then(() => fn({ dir, file, callPost })).finally(() => rmSync(dir, { recursive: true, force: true }));
}

test("push selects latest merged PR, paginates /repositories/<id>, enforces line-1 bot marker, trims token, and PATCHes last match", () =>
  withTempDir(async ({ callPost }) => {
    const calls = [];
    const routes = {
      [`GET https://api.github.test/repos/emberdotlink/infra/commits/${SHA}/pulls?per_page=100`]: jsonRes(
        [{ number: 99, merged_at: null }, { number: 12, merged_at: "2026-11-01T00:00:00Z" }],
        { link: '<https://api.github.test/repositories/555/commits/page2>; rel="next"' },
      ),
      "GET https://api.github.test/repositories/555/commits/page2": jsonRes([{ number: 42, merged_at: "2026-12-01T12:00:00Z" }]),
      "GET https://api.github.test/repos/emberdotlink/infra/issues/42/comments?per_page=100": jsonRes([
        { id: 100, user: { login: "alice" }, body: "<!-- iac-preview:identity -->\nspoof" },
        { id: 101, user: { login: "github-actions[bot]" }, body: "<!-- iac-preview:identity-extra -->\nsibling" },
        { id: 102, user: { login: "github-actions[bot]" }, body: "quoted diff:\n<!-- iac-preview:identity -->\nend" },
        { id: 103, user: { login: "github-actions[bot]" }, body: "<!-- iac-preview:identity -->\r\nold" },
      ], { link: '<https://api.github.test/repositories/555/issues/42/comments?per_page=100&page=2>; rel="next"' }),
      "GET https://api.github.test/repositories/555/issues/42/comments?per_page=100&page=2": jsonRes([
        { id: 204, user: { login: "github-actions[bot]" }, body: "<!-- iac-preview:identity -->\nlatest" },
      ]),
      "PATCH https://api.github.test/repos/emberdotlink/infra/issues/comments/204": jsonRes({ id: 204 }),
    };
    const { res, warnings } = await callPost({
      fetchImpl: async (url, init) => {
        calls.push({ url, method: init.method, headers: init.headers, body: init.body, redirect: init.redirect });
        const hit = routes[`${init.method} ${url}`];
        if (!hit) throw new Error(`unexpected ${init.method} ${url}`);
        return hit;
      },
    });
    assert.deepEqual(res, { action: "updated", prNumber: 42, commentId: 204 });
    assert.deepEqual(warnings, []);
    const patch = calls.at(-1);
    assert.equal(patch.redirect, "error");
    assert.equal(patch.headers.Authorization, `Bearer ${SECRET_TOKEN}`);
    assert.deepEqual(JSON.parse(patch.body), { body: "<!-- iac-preview:identity -->\n### IaC Preview\n" });
  }));

test("first-time POST uses stackDir:pulumiStack fallback marker from runPreviewSummary, and unmerged push skips", () =>
  withTempDir(async ({ dir, callPost }) => {
    const planFile = join(dir, "plan.json"), previewFile = join(dir, "preview.txt"), commentFile = join(dir, "rendered.md");
    writeFileSync(planFile, JSON.stringify({ resourcePlans: { r1: { steps: ["update"] } } }));
    writeFileSync(previewFile, "Previewing:\n    ~ aws:eks/cluster:Cluster: (update)\nResources:\n    ~ 1 to update\n");
    runPreviewSummary({
      planPath: planFile, previewPath: previewFile, rc: "0", stackName: "", stackDir: "apps/aws/eks",
      pulumiStack: "nonprod", commitSha: SHA, eventName: "push", runUrl: "https://github.com/emberdotlink/infra/actions/runs/9",
      applyJob: "apply-nonprod", alwaysWriteSummary: false, summaryOut: "", commentOut: commentFile,
    });

    const calls = [];
    const { res } = await callPost({
      stackName: "", stackDir: "apps/aws/eks", pulumiStack: "nonprod", commentFile,
      fetchImpl: async (url, init) => {
        calls.push({ url, method: init.method, body: init.body });
        if (url.includes("/commits/")) return jsonRes([{ number: 7, merged_at: "2026-12-02T00:00:00Z" }]);
        if (init.method === "GET") return jsonRes([{ id: 50, user: { login: "alice" }, body: "<!-- iac-preview:apps/aws/eks:nonprod -->" }]);
        return jsonRes({ id: 301 }, { status: 201 });
      },
    });
    assert.deepEqual(res, { action: "created", prNumber: 7, commentId: 301 });
    assert.equal(calls.at(-1).url, "https://api.github.test/repos/emberdotlink/infra/issues/7/comments");
    assert.match(JSON.parse(calls.at(-1).body).body, /^<!-- iac-preview:apps\/aws\/eks:nonprod -->\n/);

    const skipCalls = [];
    const skip = await callPost({
      commentFile,
      fetchImpl: async (url) => { skipCalls.push(url); return jsonRes([{ number: 88, merged_at: null }]); },
    });
    assert.deepEqual(skip.res, { action: "skipped", reason: "no_merged_pr" });
    assert.equal(skipCalls.length, 1);
  }));

test("skips with zero HTTP calls on non-push events, missing/empty comment file, missing token, and CLI smoke run", () =>
  withTempDir(async ({ dir, file, callPost }) => {
    const emptyFile = join(dir, "empty.md");
    writeFileSync(emptyFile, "");
    const failFetch = async () => { throw new Error("fetch must not be called"); };

    for (const [overrides, expected] of [
      [{ eventName: "workflow_dispatch", commitSha: "ignored-on-non-push" }, { action: "skipped", reason: "unsupported_event" }],
      [{ eventName: "pull_request" }, { action: "skipped", reason: "unsupported_event" }],
      [{ commentFile: join(dir, "missing.md") }, { action: "skipped", reason: "missing_comment_file" }],
      [{ commentFile: emptyFile }, { action: "skipped", reason: "missing_comment_file" }],
      [{ token: "   " }, { action: "skipped", reason: "missing_token" }],
    ]) {
      assert.deepEqual((await callPost({ fetchImpl: failFetch, ...overrides })).res, expected);
    }

    const cliOut = execFileSync(process.execPath, [
      SCRIPT_PATH, "--event-name=workflow_dispatch", `--commit-sha=${SHA}`, "--stack-name=identity", `--comment-file=${file}`,
    ], { encoding: "utf8", env: { ...process.env, GITHUB_REPOSITORY: "emberdotlink/infra", GH_TOKEN: SECRET_TOKEN } });
    assert.match(cliOut, /Skipping PR comment for event 'workflow_dispatch'/);
  }));

test("API errors, cross-origin/path-prefix Link attacks, and malformed inputs emit sanitized warnings with zero token leak or duplicate POST", () =>
  withTempDir(async ({ dir, file, callPost }) => {
    for (const badLink of [
      '<https://evil.example/steal?page=2>; rel="next"',
      '<https://api.github.test/api/v3evil/issues/42/comments?page=2>; rel="next"',
    ]) {
      const seen = [];
      const { res, warnings } = await callPost({
        apiBaseUrl: "https://api.github.test/api/v3",
        fetchImpl: async (url, init) => {
          seen.push({ url, method: init.method });
          return url.includes("/commits/") ? jsonRes([{ number: 19, merged_at: "2026-12-01T00:00:00Z" }]) : jsonRes([], { link: badLink });
        },
      });
      assert.deepEqual(res, { action: "warning", reason: "comment_list_failed", prNumber: 19 });
      assert.equal(seen.some((c) => c.url.includes("evil") || c.method === "POST"), false);
      assert.match(warnings.join("\n"), /refused cross-origin pagination URL/);
      assert.equal(warnings.join("\n").includes(SECRET_TOKEN), false);
    }

    const err403 = await callPost({ fetchImpl: async () => jsonRes({ message: `secret:${SECRET_TOKEN}` }, { status: 403 }) });
    assert.deepEqual(err403.res, { action: "warning", reason: "pr_lookup_failed" });
    assert.match(err403.warnings.join("\n"), /HTTP 403/);
    assert.equal(err403.warnings.join("\n").includes(SECRET_TOKEN), false);

    const err502 = await callPost({
      fetchImpl: async (url, init) =>
        url.includes("/commits/") ? jsonRes([{ number: 19, merged_at: "2026-12-01T00:00:00Z" }]) :
        init.method === "GET" ? jsonRes([{ id: 77, user: { login: "github-actions[bot]" }, body: "<!-- iac-preview:identity -->\nx" }]) :
        jsonRes({ message: SECRET_TOKEN }, { status: 502 }),
    });
    assert.deepEqual(err502.res, { action: "warning", reason: "update_failed", prNumber: 19, commentId: 77 });
    assert.match(err502.warnings.join("\n"), /HTTP 502/);
    assert.equal(err502.warnings.join("\n").includes(SECRET_TOKEN), false);

    const linkFile = join(dir, "link.md"), bigFile = join(dir, "big.md");
    symlinkSync(file, linkFile);
    writeFileSync(bigFile, "x".repeat(65_537));
    const failFetch = async () => { throw new Error("fetch must not be called"); };
    for (const overrides of [
      { repo: "owner/.." }, { commitSha: "not-a-sha" }, { stackName: "identity --> <script>" },
      { commentFile: linkFile }, { commentFile: dir }, { commentFile: bigFile }, { apiBaseUrl: "http://api.github.com" },
    ]) {
      const { res, warnings } = await callPost({ fetchImpl: failFetch, ...overrides });
      assert.deepEqual(res, { action: "warning", reason: "invalid_input" });
      assert.ok(warnings.length > 0);
    }
  }));
