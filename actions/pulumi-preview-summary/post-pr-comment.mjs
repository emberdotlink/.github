import { lstatSync, readFileSync } from "node:fs";
import { parseArgs } from "node:util";
import { formatCommentMarker, isDirectCliInvocation, resolveCommentMarkerId } from "./pulumi-preview-summary.mjs";

const DEFAULT_API_BASE_URL = "https://api.github.com";
const BOT_LOGIN = "github-actions[bot]";
const MAX_COMMENT_BYTES = 65_536;
const MAX_PAGES = 50;
const TIMEOUT_MS = 15_000;
const REPO_RE = /^(?!\.{1,2}\/)[A-Za-z0-9_.-]+\/(?!\.{1,2}$)[A-Za-z0-9_.-]+$/;
const COMMIT_SHA_RE = /^[0-9a-f]{40}(?:[0-9a-f]{24})?$/i;
const MARKER_ID_RE = /^[A-Za-z0-9._/:@-]{1,200}$/;

const safeError = (msg) => Object.assign(new Error(msg), { safeMessage: msg });
const hasLine1Marker = (body, marker) =>
  typeof body === "string" && (body === marker || body.startsWith(`${marker}\n`) || body.startsWith(`${marker}\r\n`));

async function githubFetchJson(fetchImpl, url, { method = "GET", token, body }) {
  let res;
  try {
    res = await fetchImpl(url, {
      method,
      redirect: "error",
      signal: AbortSignal.timeout(TIMEOUT_MS),
      headers: {
        Accept: "application/vnd.github+json",
        Authorization: `Bearer ${token}`,
        "X-GitHub-Api-Version": "2022-11-28",
        "User-Agent": "emberdotlink-pulumi-preview-summary",
        ...(body !== undefined ? { "Content-Type": "application/json" } : {}),
      },
      ...(body !== undefined ? { body: JSON.stringify(body) } : {}),
    });
  } catch (err) {
    throw safeError(err?.name === "TimeoutError" || err?.name === "AbortError" ? "request timed out" : "network error");
  }
  if (!res.ok) throw safeError(`HTTP ${res.status}`);
  try {
    return { data: await res.json(), link: typeof res.headers?.get === "function" ? res.headers.get("link") : null };
  } catch { throw safeError("invalid JSON response"); }
}

async function fetchPaginatedArray(fetchImpl, url, { token, apiBase }) {
  const items = [];
  let nextUrl = url;
  for (let page = 0; page < MAX_PAGES && nextUrl; page += 1) {
    const { data, link } = await githubFetchJson(fetchImpl, nextUrl, { token });
    if (!Array.isArray(data)) throw safeError("unexpected non-array response");
    items.push(...data);
    let rawNext = null;
    for (const part of typeof link === "string" ? link.split(",") : []) {
      const m = /^\s*<([^>]+)>/.exec(part);
      if (m && /;\s*rel\s*=\s*(?:"next"|next)(?:\s*;|\s*$)/i.test(part.slice(m[0].length))) { rawNext = m[1]; break; }
    }
    if (!rawNext) return items;
    let parsed;
    try { parsed = new URL(rawNext); } catch { throw safeError("invalid pagination link"); }
    if (parsed.origin !== apiBase.origin || parsed.username || parsed.password || !parsed.pathname.startsWith(`${apiBase.pathPrefix}/`)) {
      throw safeError("refused cross-origin pagination URL");
    }
    nextUrl = parsed.toString();
  }
  if (nextUrl) throw safeError(`exceeded maximum pagination limit (${MAX_PAGES} pages)`);
  return items;
}

function readCommentFile(commentFile) {
  if (typeof commentFile !== "string" || !commentFile) throw safeError("invalid comment-file path");
  let stat;
  try { stat = lstatSync(commentFile); } catch (err) {
    if (err?.code === "ENOENT") return null;
    throw safeError("unable to inspect comment-file");
  }
  if (stat.isSymbolicLink() || !stat.isFile()) throw safeError("comment-file must be a regular non-symlink file");
  if (stat.size === 0) return null;
  if (stat.size > MAX_COMMENT_BYTES) throw safeError(`comment-file exceeds ${MAX_COMMENT_BYTES} bytes`);
  const body = readFileSync(commentFile, "utf8");
  return body.trim() ? body : null;
}

export async function postPrComment({
  repo = "", eventName = "", commitSha = "", stackName = "", stackDir = "", pulumiStack = "", commentFile = "",
  token = "", apiBaseUrl = DEFAULT_API_BASE_URL, fetchImpl = globalThis.fetch,
  log = (msg) => process.stdout.write(`${msg}\n`), warn = (msg) => process.stdout.write(`::warning::${msg}\n`),
}) {
  if (eventName !== "push") {
    log(`Skipping PR comment for event '${eventName || "unknown"}'.`);
    return { action: "skipped", reason: "unsupported_event" };
  }

  const markerId = resolveCommentMarkerId({ stackName, stackDir, pulumiStack });
  let apiBase = null;
  try {
    const u = new URL(apiBaseUrl || DEFAULT_API_BASE_URL);
    if (u.protocol === "https:" && !u.username && !u.password && !u.search && !u.hash) {
      apiBase = { normalized: u.toString().replace(/\/+$/, ""), origin: u.origin, pathPrefix: u.pathname.replace(/\/+$/, "") };
    }
  } catch { /* apiBase stays null */ }
  const badInput =
    typeof repo !== "string" || !REPO_RE.test(repo) ? "invalid repository" :
    typeof commitSha !== "string" || !COMMIT_SHA_RE.test(commitSha) ? "invalid commit-sha" :
    !MARKER_ID_RE.test(markerId) ? "invalid stack identifier" :
    !apiBase ? "invalid GITHUB_API_URL" : null;
  if (badInput) { warn(`Skipping PR comment: ${badInput}.`); return { action: "warning", reason: "invalid_input" }; }

  let body;
  try { body = readCommentFile(commentFile); } catch (err) {
    warn(`Skipping PR comment: ${err.safeMessage ?? "invalid comment-file"}.`);
    return { action: "warning", reason: "invalid_input" };
  }
  if (body === null) { log("Skipping PR comment: preview summary file not found or empty."); return { action: "skipped", reason: "missing_comment_file" }; }

  const cleanToken = typeof token === "string" ? token.trim() : "";
  if (!cleanToken) { warn("Skipping PR comment: github-token is not set."); return { action: "skipped", reason: "missing_token" }; }

  const marker = formatCommentMarker(markerId);
  const repoBase = `${apiBase.normalized}/repos/${repo}`;
  let stage = "pr_lookup_failed";
  let prNumber = null;
  let existingId = null;
  try {
    const pulls = await fetchPaginatedArray(fetchImpl, `${repoBase}/commits/${commitSha}/pulls?per_page=100`, { token: cleanToken, apiBase });
    const merged = pulls.filter((p) => p && typeof p.merged_at === "string" && p.merged_at && Number.isSafeInteger(p.number) && p.number > 0);
    merged.sort((a, b) => (b.merged_at !== a.merged_at ? (b.merged_at > a.merged_at ? 1 : -1) : b.number - a.number));
    prNumber = merged[0]?.number ?? null;
    if (prNumber === null) { log(`No merged PR associated with commit ${commitSha.slice(0, 7)}; skipping PR comment.`); return { action: "skipped", reason: "no_merged_pr" }; }

    stage = "comment_list_failed";
    const comments = await fetchPaginatedArray(fetchImpl, `${repoBase}/issues/${prNumber}/comments?per_page=100`, { token: cleanToken, apiBase });
    for (const c of comments) {
      if (c?.user?.login === BOT_LOGIN && Number.isSafeInteger(c.id) && c.id > 0 && hasLine1Marker(c.body, marker)) existingId = c.id;
    }

    stage = existingId ? "update_failed" : "create_failed";
    const { data } = await githubFetchJson(
      fetchImpl,
      existingId ? `${repoBase}/issues/comments/${existingId}` : `${repoBase}/issues/${prNumber}/comments`,
      { method: existingId ? "PATCH" : "POST", token: cleanToken, body: { body } },
    );
    const commentId = existingId ?? (Number.isSafeInteger(data?.id) && data.id > 0 ? data.id : null);
    log(existingId ? `Updated preview summary comment ${existingId} on PR #${prNumber} for stack ${markerId}.` : `Posted preview summary comment on PR #${prNumber} for stack ${markerId}.`);
    return { action: existingId ? "updated" : "created", prNumber, commentId };
  } catch (err) {
    warn(`Failed during PR comment ${stage} on ${prNumber ? `PR #${prNumber} for stack ${markerId}` : `commit ${commitSha.slice(0, 7)}`} (${err?.safeMessage ?? "unexpected error"}).`);
    return { action: "warning", reason: stage, ...(prNumber ? { prNumber } : {}), ...(existingId ? { commentId: existingId } : {}) };
  }
}

if (isDirectCliInvocation(import.meta.url)) {
  const { values } = parseArgs({
    options: Object.fromEntries(["repo", "event-name", "commit-sha", "stack-name", "stack-dir", "pulumi-stack", "comment-file"].map((k) => [k, { type: "string", default: "" }])),
    strict: true,
  });
  await postPrComment({
    repo: values.repo || process.env.GITHUB_REPOSITORY || "", eventName: values["event-name"], commitSha: values["commit-sha"],
    stackName: values["stack-name"], stackDir: values["stack-dir"], pulumiStack: values["pulumi-stack"], commentFile: values["comment-file"],
    token: process.env.GH_TOKEN ?? "", apiBaseUrl: process.env.GITHUB_API_URL || DEFAULT_API_BASE_URL,
  });
}
