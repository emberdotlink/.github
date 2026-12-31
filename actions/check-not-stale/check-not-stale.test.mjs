import assert from "node:assert/strict";
import { execFileSync, spawnSync } from "node:child_process";
import { mkdirSync, mkdtempSync, rmSync, writeFileSync } from "node:fs";
import { tmpdir } from "node:os";
import path from "node:path";
import test from "node:test";
import { fileURLToPath } from "node:url";

const SCRIPT = path.join(
  path.dirname(fileURLToPath(import.meta.url)),
  "check-not-stale.sh",
);

function git(cwd, args) {
  return execFileSync("git", args, {
    cwd,
    encoding: "utf8",
    env: {
      ...process.env,
      GIT_AUTHOR_NAME: "Test",
      GIT_AUTHOR_EMAIL: "test@example.com",
      GIT_COMMITTER_NAME: "Test",
      GIT_COMMITTER_EMAIL: "test@example.com",
    },
  }).trim();
}

function writeRel(root, relPath, content) {
  const full = path.join(root, relPath);
  mkdirSync(path.dirname(full), { recursive: true });
  writeFileSync(full, content);
}

function makeFixture(t) {
  const dir = mkdtempSync(path.join(tmpdir(), "check-not-stale-"));
  t.after(() => rmSync(dir, { recursive: true, force: true }));

  const bare = path.join(dir, "origin.git");
  const writer = path.join(dir, "writer");
  const runner = path.join(dir, "runner");

  git(dir, ["init", "--bare", "--initial-branch=main", bare]);
  git(dir, ["clone", bare, writer]);

  writeRel(writer, "apps/aws/eks/index.ts", "export const v = 1;\n");
  writeRel(writer, "apps/aws/eks/test/eks.test.ts", "export const t = 1;\n");
  writeRel(writer, "apps/aws/ecr/index.ts", "export const ecr = 1;\n");
  writeRel(writer, "tsconfig.base.json", "{}\n");
  writeRel(writer, ".github/workflows/apply.yml", "name: apply\n");
  writeRel(writer, "README.md", "# root\n");

  git(writer, ["add", "."]);
  git(writer, ["commit", "-m", "initial"]);
  const sha1 = git(writer, ["rev-parse", "HEAD"]);
  git(writer, ["push", "-u", "origin", "main"]);

  git(dir, ["clone", bare, runner]);
  return { dir, bare, writer, runner, sha1 };
}

function pushCommit(writer, files, message) {
  for (const [rel, content] of Object.entries(files)) {
    writeRel(writer, rel, content);
  }
  git(writer, ["add", "."]);
  git(writer, ["commit", "-m", message]);
  const sha = git(writer, ["rev-parse", "HEAD"]);
  git(writer, ["push", "origin", "main"]);
  return sha;
}

function runAction(cwd, env) {
  return spawnSync("bash", [SCRIPT], {
    cwd,
    encoding: "utf8",
    env: {
      PATH: process.env.PATH,
      ...env,
    },
  });
}

const DEFAULT_PATHS = [
  "apps/aws/eks",
  "tsconfig*.json",
  ".github/workflows/apply.yml",
].join("\n");

const DEFAULT_EXCLUDES = [
  "apps/aws/*/test/**",
  "**/*.md",
].join("\n");

test("passes at live main and when newer origin/main commits touch only unrelated or excluded paths", (t) => {
  const { writer, runner, sha1 } = makeFixture(t);

  const atTip = runAction(runner, {
    INPUT_PATHS: DEFAULT_PATHS,
    INPUT_EXCLUDES: DEFAULT_EXCLUDES,
    GITHUB_SHA: sha1,
  });
  assert.equal(atTip.status, 0, atTip.stderr);

  pushCommit(
    writer,
    {
      "apps/aws/ecr/index.ts": "export const ecr = 2;\n",
      "apps/aws/eks/test/eks.test.ts": "export const t = 2;\n",
      "apps/aws/eks/README.md": "# docs\n",
      "README.md": "# updated\n",
    },
    "unrelated and excluded updates",
  );
  git(runner, ["checkout", "--detach", sha1]);

  const afterUnrelated = runAction(runner, {
    INPUT_PATHS: DEFAULT_PATHS,
    INPUT_EXCLUDES: DEFAULT_EXCLUDES,
    GITHUB_SHA: sha1,
  });
  assert.equal(afterUnrelated.status, 0, afterUnrelated.stderr);
});

test("fails closed on stale watched dir or glob even after actions/checkout clobbers origin/main to github.sha", (t) => {
  for (const [label, filePath, content] of [
    ["stack dir", "apps/aws/eks/index.ts", "export const v = 2;\n"],
    ["glob file", "tsconfig.base.json", "{\"strict\":true}\n"],
  ]) {
    const { writer, runner, sha1 } = makeFixture(t);
    pushCommit(writer, { [filePath]: content }, `update ${label}`);

    // Replicate actions/checkout@v7 fetch-depth: 0 on a stale push:
    // fetches all history, then overwrites refs/remotes/origin/main with github.sha.
    git(runner, ["fetch", "origin", "+refs/heads/*:refs/remotes/origin/*"]);
    git(runner, ["fetch", "origin", `+${sha1}:refs/remotes/origin/main`]);
    git(runner, ["checkout", "--force", "-B", "main", "refs/remotes/origin/main"]);
    assert.equal(git(runner, ["rev-parse", "origin/main"]), sha1);

    const res = runAction(runner, {
      INPUT_PATHS: DEFAULT_PATHS,
      INPUT_EXCLUDES: DEFAULT_EXCLUDES,
      GITHUB_SHA: sha1,
    });
    assert.equal(res.status, 1, `expected stale failure for ${label}`);
    assert.match(res.stderr, /STOP: commit .* is stale relative to origin\/main/);
    assert.match(res.stderr, new RegExp(filePath.replace(/[.*+?^${}()|[\]\\]/g, "\\$&")));
  }
});

test("fails closed on shallow clone", (t) => {
  const { dir, bare, sha1 } = makeFixture(t);
  const shallow = path.join(dir, "shallow");
  git(dir, ["clone", "--depth", "1", `file://${bare}`, shallow]);

  const res = runAction(shallow, {
    INPUT_PATHS: DEFAULT_PATHS,
    GITHUB_SHA: sha1,
  });
  assert.equal(res.status, 1);
  assert.match(res.stderr, /shallow repository/);
});

test("fails closed when HEAD is not an ancestor of live origin main", (t) => {
  const { runner } = makeFixture(t);
  writeRel(runner, "apps/aws/eks/local.ts", "export const local = 1;\n");
  git(runner, ["add", "."]);
  git(runner, ["commit", "-m", "unpushed local commit"]);
  const localSha = git(runner, ["rev-parse", "HEAD"]);

  const res = runAction(runner, {
    INPUT_PATHS: DEFAULT_PATHS,
    GITHUB_SHA: localSha,
  });
  assert.equal(res.status, 1);
  assert.match(res.stderr, /not an ancestor of origin's live main/);
});

test("fails closed on GITHUB_SHA mismatch, dead path, empty paths, and HTTPS auth misconfiguration", (t) => {
  const { runner, sha1 } = makeFixture(t);

  const mismatch = runAction(runner, {
    INPUT_PATHS: DEFAULT_PATHS,
    GITHUB_SHA: "0".repeat(40),
  });
  assert.equal(mismatch.status, 1);
  assert.match(mismatch.stderr, /does not match GITHUB_SHA/);

  const deadPath = runAction(runner, {
    INPUT_PATHS: "apps/aws/nonexistent",
    GITHUB_SHA: sha1,
  });
  assert.equal(deadPath.status, 1);
  assert.match(deadPath.stderr, /matches no non-excluded tracked files/);

  const shadowedPath = runAction(runner, {
    INPUT_PATHS: "apps/aws/eks",
    INPUT_EXCLUDES: "apps/**",
    GITHUB_SHA: sha1,
  });
  assert.equal(shadowedPath.status, 1);
  assert.match(shadowedPath.stderr, /matches no non-excluded tracked files/);

  const emptyPaths = runAction(runner, {
    INPUT_PATHS: "\n\n",
    GITHUB_SHA: sha1,
  });
  assert.equal(emptyPaths.status, 1);
  assert.match(emptyPaths.stderr, /at least one repo-relative path/);

  const missingToken = runAction(runner, {
    GITHUB_ACTIONS: "true",
    GITHUB_REPOSITORY: "emberdotlink/infra",
    INPUT_PATHS: DEFAULT_PATHS,
    GITHUB_SHA: sha1,
  });
  assert.equal(missingToken.status, 1);
  assert.match(missingToken.stderr, /github-token is required/);

  const nonHttpsServer = runAction(runner, {
    GITHUB_ACTIONS: "true",
    GITHUB_REPOSITORY: "emberdotlink/infra",
    GITHUB_SERVER_URL: "http://example.invalid",
    GH_TOKEN: "ghs_dummy",
    INPUT_PATHS: DEFAULT_PATHS,
    GITHUB_SHA: sha1,
  });
  assert.equal(nonHttpsServer.status, 1);
  assert.match(nonHttpsServer.stderr, /non-HTTPS GITHUB_SERVER_URL/);
});
