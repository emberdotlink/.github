#!/usr/bin/env python3
"""PR Hygiene & Structural PR-Body Gate (stdlib-only, public-safe).

Enforces:
  1. Narrow dependency-bot exemption (Dependabot/Renovate on pure manifest/lockfile PRs only).
  2. Structural squash-safe PR body hygiene:
     - Required H2 headings: ## Why, ## Summary, ## Verification (plus ## Consequences first
       when touching Tier-1 ADR paths docs/adr/** or when require-tier1-consequences is enabled).
     - Backticked command + explicit exit code inside ## Verification.
     - Zero literal \\n, zero local/worktree/tmp/file:// paths, zero ephemeral markers
       (DO NOT MERGE, Draft/WIP, walkthrough live status / review verdicts), zero unchecked
       "- [ ]" checkboxes, drafts included.
     - Body length ceiling (<= 60 lines and <= 4,500 chars unless label `pr-body:long-ok`).
  3. Validation of every issue link the PR body includes (outside code blocks); a PR needs none.
     Each linked issue must exist, be open, be an issue rather than a PR, and live in this repo or
     an allowlisted one (cross-repo lookups fail closed without a token). Public repos also
     forbid foreign-repo #N references and internal planning tokens.

Usage:
  python3 scripts/pr_hygiene.py --self-test
  python3 scripts/pr_hygiene.py --repo-dir target-repo
"""

from __future__ import annotations

import argparse
import json
import os
import re
import subprocess
import sys
import tempfile
import urllib.error
import urllib.request
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Iterable, Sequence

BODY_MAX_LINES = 60
BODY_MAX_CHARS = 4500
BODY_LONG_OK_LABEL = "pr-body:long-ok"

ALLOWED_BOT_UNIVERSE = frozenset({"dependabot[bot]", "renovate[bot]"})
BOT_MANIFEST_RE = re.compile(
    r"^(?:.*/)?(?:Cargo\.toml|Cargo\.lock|package\.json|pnpm-lock\.yaml|bun\.lock|bun\.lockb|package-lock\.json)$"
)

ISSUE_LINK_RE = re.compile(
    r"\b(?:Closes|Fixes|Resolves|Relates\s+to|Refs|Part\s+of|Implements):?\s+"
    r"(?:([A-Za-z0-9](?:[A-Za-z0-9_.-]*[A-Za-z0-9])?/[A-Za-z0-9](?:[A-Za-z0-9_.-]*[A-Za-z0-9])?))?"
    r"#([1-9][0-9]{0,7})\b",
    re.IGNORECASE,
)

H2_HEADING_RE = re.compile(r"^##\s+(.+?)\s*$")
PLACEHOLDER_RE = re.compile(r"^(?:tbd|todo|n/a|none|placeholder|\.\.\.|-+)$", re.IGNORECASE)
VERIFICATION_CMD_RE = re.compile(r"`[^`\r\n]*\S[^`\r\n]*`")
VERIFICATION_EXIT_RE = re.compile(r"\bexit(?:\s+code)?\s+`?\d+`?\b", re.IGNORECASE)

LITERAL_ESCAPED_NEWLINE_RE = re.compile(r"\\n")
FORBIDDEN_LOCAL_PATH_RE = re.compile(
    r"(?:file://|\.worktrees/|(?:^|[\s`\"'(:=])(?:/Users/|/home/|~/|/tmp/|/private/tmp/|/var/folders/))",
    re.IGNORECASE,
)
UNCHECKED_CHECKBOX_RE = re.compile(r"(?m)^\s*-\s*\[\s\]\s+")

EPHEMERAL_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ('"DO NOT MERGE"', re.compile(r"\bdo\s+not\s+merge\b", re.IGNORECASE)),
    (
        '"Draft" / "WIP" marker',
        re.compile(
            r"(?:^\s*(?:[-*]\s*)?(?:\*\*|__)?\[?draft\]?(?:\*\*|__)?(?:\s*[-—:.,!]|\s*$)"
            r"|[\[(]\s*draft\s*[\])]"
            r"|\bdraft\s+pr\b"
            r"|\bstatus\s*:\s*draft\b"
            r"|(?:^|[\s(\[])wip(?=$|[\s\-—:.)\]]))",
            re.IGNORECASE | re.MULTILINE,
        ),
    ),
    (
        'walkthrough live status ("OPEN · CLEAN" etc.)',
        re.compile(r"\b(?:OPEN|CLOSED|MERGED|WAITING)\s*·\s*(?:CLEAN|DIRTY|BEHIND|BLOCKED|UNSTABLE|UNKNOWN|HAS_HOOKS|[0-9a-f]{7,40})\b"),
    ),
    (
        "walkthrough card chrome",
        re.compile(
            r"(?:^###\s+(?:\[BLOCKED\]\s+)?PR\s+\d+/\d+\b|^>\s*\*\*Focus\s*\(|Reply\s+`next`\s+once\s+merged|\b\d+\s+files?\s*\(\+\d+/-\d+\))",
            re.MULTILINE,
        ),
    ),
    (
        "review verdict / writer disclaimer",
        re.compile(
            r"(?:\bnot\s+yet\s+independently\s+reviewed\b"
            r"|\bthe\s+writer\s+does\s+not\s+merge\b"
            r"|\bindependent\s+review\s*:"
            r"|\*\*independent\s+review:\*\*"
            r"|^#{1,6}\s*(?:independent\s+)?review(?:\s+verdict)?\b"
            r"|\breview(?:\s+verdict)?\s*:(?:\*\*)?\s*(?:\*\*)?(?:APPROVE|APPROVED|REQUEST_CHANGES|CHANGES_REQUESTED|LGTM|MISSING|BLOCK|REJECT)(?:\*\*)?\b"
            r"|\breview\s+verdict\s*:"
            r"|\bverdict\s*:(?:\*\*)?\s*(?:\*\*)?(?:APPROVE|APPROVED|REQUEST_CHANGES|CHANGES_REQUESTED|MISSING|BLOCK|REJECT)(?:\*\*)?\b"
            r"|\b(?:APPROVE|REQUEST_CHANGES)\b[^\n]*\(\d+\s+blocking\s+findings?\))",
            re.IGNORECASE | re.MULTILINE,
        ),
    ),
)

CROSS_REPO_REF_RE = re.compile(r"(?<![\w&/.-])([A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+)#([1-9][0-9]{0,7})\b")
PUBLIC_INTERNAL_PLANNING_RE = re.compile(r"\b(?:Brief\s+\d+|PlanRevision|ADR[\s-]+#?\d+|Wave\s+\d+(?:\s+PR\s+\d+)?)\b", re.IGNORECASE)
PUBLIC_STATE_PATH_RE = re.compile(r"(?:~|\$home|\$\{home\})/\.local/state", re.IGNORECASE)
SECRET_MARKER_RE = re.compile(
    r"(?:-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----|\b(?:ghp_[A-Za-z0-9]{20,}|github_pat_[A-Za-z0-9_]{20,}|AKIA[0-9A-Z]{16})\b)"
)
SHA_HEX_RE = re.compile(r"^[0-9a-f]{7,40}$", re.IGNORECASE)


@dataclass(frozen=True)
class FileDiff:
    path: str
    old_path: str | None = None
    additions: int = 0
    deletions: int = 0


@dataclass(frozen=True)
class PrContext:
    repo: str
    number: int
    body: str
    is_draft: bool
    user_login: str
    user_type: str
    actor: str
    base_sha: str
    head_sha: str
    changed_files_api: int | None
    labels: tuple[str, ...] = ()
    files: tuple[FileDiff, ...] = ()


@dataclass(frozen=True)
class HygieneConfig:
    allow_cross_repo_issues: bool = True
    public_same_repo_only: bool = False
    issue_repos: tuple[str, ...] = ()
    require_issue_open: bool = True
    require_tier1_consequences: bool = False
    bot_allowlist: tuple[str, ...] = ("dependabot[bot]", "renovate[bot]")

    def clamped(self) -> "HygieneConfig":
        allowed_bots = tuple(
            b.strip()
            for b in self.bot_allowlist
            if b.strip() in ALLOWED_BOT_UNIVERSE
        )
        return HygieneConfig(
            allow_cross_repo_issues=False if self.public_same_repo_only else self.allow_cross_repo_issues,
            public_same_repo_only=self.public_same_repo_only,
            issue_repos=tuple(r.strip() for r in self.issue_repos if r.strip()),
            require_issue_open=self.require_issue_open,
            require_tier1_consequences=self.require_tier1_consequences,
            bot_allowlist=allowed_bots,
        )


@dataclass(frozen=True)
class IssueLookupResult:
    status: str  # "ok" | "not_found" | "is_pr" | "closed" | "token_missing" | "api_error"
    detail: str = ""


@dataclass
class CheckOutcome:
    passed: bool
    classification: str  # "bot-exempt" | "checked" | "failed"
    errors: list[tuple[str, str]] = field(default_factory=list)
    metrics: dict[str, Any] = field(default_factory=dict)


def normalize_posix_path(path: str) -> str:
    p = path.replace("\\", "/").strip()
    while p.startswith("./"):
        p = p[2:]
    return p


def strip_fenced_code_blocks(text: str) -> str:
    """Removes Markdown fenced code blocks (``` or ~~~) while preserving line count structure."""
    lines = text.replace("\r\n", "\n").replace("\r", "\n").split("\n")
    out: list[str] = []
    fence_char: str | None = None
    fence_len = 0
    for line in lines:
        stripped = line.lstrip()
        if fence_char is None:
            m = re.match(r"^(`{3,}|~{3,})", stripped)
            if m:
                fence_char = m.group(1)[0]
                fence_len = len(m.group(1))
                out.append("")
                continue
            out.append(line)
        else:
            if re.match(rf"^{re.escape(fence_char)}{{{fence_len},}}\s*$", stripped):
                fence_char = None
                fence_len = 0
            out.append("")
    return "\n".join(out)


def strip_inline_code(text: str) -> str:
    return re.sub(r"(`+)[^\n]*?\1", "", text)


def parse_h2_sections(body_no_fences: str) -> tuple[list[str], dict[str, str]]:
    order: list[str] = []
    buckets: dict[str, list[str]] = {}
    current: str | None = None
    for line in body_no_fences.split("\n"):
        m = H2_HEADING_RE.match(line)
        if m:
            heading = m.group(1).strip()
            key = heading.lower()
            if key not in buckets:
                order.append(key)
                buckets[key] = []
            current = key
            continue
        if current is not None:
            buckets[current].append(line)
    return order, {k: "\n".join(v).strip() for k, v in buckets.items()}


def extract_issue_links(body: str, current_repo: str) -> list[tuple[str, int, str]]:
    """Returns [(owner/repo, issue_number, raw_match), ...] outside code blocks and inline backticks."""
    cleaned = strip_inline_code(strip_fenced_code_blocks(body))
    links: list[tuple[str, int, str]] = []
    seen: set[tuple[str, int]] = set()
    for m in ISSUE_LINK_RE.finditer(cleaned):
        target_repo = m.group(1) or current_repo
        number = int(m.group(2))
        key = (target_repo.lower(), number)
        if key not in seen:
            seen.add(key)
            links.append((target_repo, number, m.group(0)))
    return links


def validate_pr_body_structure(
    pr: PrContext,
    cfg: HygieneConfig,
    touched_paths: Sequence[str],
) -> list[tuple[str, str]]:
    errors: list[tuple[str, str]] = []
    raw_body = (pr.body or "").replace("\r\n", "\n").replace("\r", "\n")
    trimmed_body = raw_body.strip()

    if not trimmed_body:
        errors.append(
            (
                "HYGIENE-BODY-EMPTY",
                "PR body is empty. FIX: Generate a canonical PR body with `pr-walkthrough.mjs pr-body` containing ## Why, ## Summary, and ## Verification.",
            )
        )
        return errors

    # 1. Length ceilings (unless pr-body:long-ok label is present).
    labels_lower = {lbl.lower() for lbl in pr.labels}
    if BODY_LONG_OK_LABEL not in labels_lower:
        line_count = len(trimmed_body.split("\n"))
        char_count = len(trimmed_body)
        if line_count > BODY_MAX_LINES or char_count > BODY_MAX_CHARS:
            errors.append(
                (
                    "HYGIENE-BODY-TOO-LONG",
                    f"PR body is {line_count} lines / {char_count} chars (max {BODY_MAX_LINES} lines / {BODY_MAX_CHARS} chars). "
                    f"FIX: Trim the PR body or add label '{BODY_LONG_OK_LABEL}' if justified.",
                )
            )

    # 2. Shell-quoting corruption (literal \n), local paths, ephemeral markers, unchecked boxes.
    if LITERAL_ESCAPED_NEWLINE_RE.search(trimmed_body):
        errors.append(
            (
                "HYGIENE-BODY-ESCAPED-NEWLINE",
                "PR body contains literal '\\n' (shell-quoting corruption). FIX: Render via `pr-walkthrough.mjs pr-body --out` and pass `--body-file`.",
            )
        )
    if FORBIDDEN_LOCAL_PATH_RE.search(trimmed_body):
        errors.append(
            (
                "HYGIENE-BODY-LOCAL-PATH",
                "PR body contains a local workstation/worktree/tmp/file:// path. FIX: Replace with repo-relative paths only.",
            )
        )

    body_no_fences = strip_fenced_code_blocks(trimmed_body)
    for label, pattern in EPHEMERAL_PATTERNS:
        if pattern.search(body_no_fences):
            errors.append(
                (
                    "HYGIENE-BODY-EPHEMERAL",
                    f"PR body contains banned ephemeral marker ({label}). FIX: Remove ephemeral draft/walkthrough/review-verdict text from the PR description.",
                )
            )
            break

    # Drafts too: a ruleset run never re-checks on ready_for_review, so a draft's pass would outlive the draft.
    if UNCHECKED_CHECKBOX_RE.search(body_no_fences):
        errors.append(
            (
                "HYGIENE-BODY-UNCHECKED",
                "PR body contains unchecked '- [ ]' checklist item(s). FIX: Complete and check off or remove unchecked items, then re-run the check.",
            )
        )

    # 3. Required H2 headings + Tier-1 ADR ## Consequences first.
    heading_order, sections = parse_h2_sections(body_no_fences)
    touches_adr = any(normalize_posix_path(p).startswith("docs/adr/") for p in touched_paths)
    require_consequences = cfg.require_tier1_consequences or touches_adr

    required_headings = ["why", "summary", "verification"]
    if require_consequences:
        required_headings.insert(0, "consequences")

    missing_or_empty: list[str] = []
    for key in required_headings:
        content = sections.get(key, "")
        if key not in sections or not content or PLACEHOLDER_RE.match(content):
            missing_or_empty.append(f"## {key.title()}")
    if missing_or_empty:
        errors.append(
            (
                "HYGIENE-BODY-HEADINGS",
                f"PR body is missing required non-empty H2 section(s): {', '.join(missing_or_empty)}. "
                "FIX: Include ## Why, ## Summary, ## Verification (plus ## Consequences first for docs/adr/** PRs).",
            )
        )

    if require_consequences and heading_order and "consequences" in heading_order:
        if heading_order[0] != "consequences":
            errors.append(
                (
                    "HYGIENE-BODY-CONSEQUENCES-ORDER",
                    "Tier-1 ADR PR must place '## Consequences' as the first H2 section. FIX: Move ## Consequences above all other H2 sections.",
                )
            )

    # 4. Verification section requires a backticked command + explicit exit code.
    verif_body = sections.get("verification", "")
    if verif_body:
        verif_lines = [ln.strip() for ln in verif_body.split("\n") if ln.strip()]
        has_valid_receipt = any(
            VERIFICATION_CMD_RE.search(ln) and VERIFICATION_EXIT_RE.search(ln)
            for ln in verif_lines
        )
        if not has_valid_receipt:
            errors.append(
                (
                    "HYGIENE-BODY-VERIFICATION",
                    "## Verification must include at least one receipt with a backticked command and explicit exit code (e.g. `- `cmd` — exit 0`).",
                )
            )

    # 5. Public-repo sanitization (scans full trimmed_body including code blocks and inline backticks).
    if cfg.public_same_repo_only:
        for m in CROSS_REPO_REF_RE.finditer(trimmed_body):
            if m.group(1).lower() != pr.repo.lower():
                errors.append(
                    (
                        "HYGIENE-PUBLIC-SAME-REPO",
                        f"Public repo {pr.repo} forbids cross-repo references. FIX: Remove foreign-repo references and explain the change directly for a public reader.",
                    )
                )
                break
        if PUBLIC_INTERNAL_PLANNING_RE.search(trimmed_body):
            errors.append(
                (
                    "HYGIENE-PUBLIC-INTERNAL-REF",
                    "Public PR body contains an internal planning reference (Brief/ADR/Wave/PlanRevision). FIX: Describe the change in public terms only.",
                )
            )
        if PUBLIC_STATE_PATH_RE.search(trimmed_body):
            errors.append(
                (
                    "HYGIENE-PUBLIC-STATE-PATH",
                    "Public PR body contains a local state path (~/.local/state). FIX: Remove local state paths.",
                )
            )
        if SECRET_MARKER_RE.search(trimmed_body):
            errors.append(
                (
                    "HYGIENE-PUBLIC-SECRET-MARKER",
                    "PR body contains a credential or private-key marker. FIX: Remove all secrets/keys immediately.",
                )
            )

    return errors


def is_bot_exempt(pr: PrContext, cfg: HygieneConfig, touched_paths: Sequence[str]) -> bool:
    if pr.user_type != "Bot":
        return False
    if pr.user_login not in cfg.bot_allowlist:
        return False
    if pr.actor not in cfg.bot_allowlist and pr.actor != "github-merge-queue[bot]":
        return False
    if not touched_paths:
        return False
    return all(BOT_MANIFEST_RE.match(normalize_posix_path(p)) is not None for p in touched_paths)


def evaluate_pr(
    pr: PrContext,
    raw_cfg: HygieneConfig,
    issue_lookup: Callable[[str, int], IssueLookupResult],
) -> CheckOutcome:
    cfg = raw_cfg.clamped()
    touched_paths: list[str] = []
    for f in pr.files:
        touched_paths.append(normalize_posix_path(f.path))
        if f.old_path:
            touched_paths.append(normalize_posix_path(f.old_path))

    total_add = sum(f.additions for f in pr.files)
    total_del = sum(f.deletions for f in pr.files)
    gross_lines = total_add + total_del
    file_count = len(pr.files)

    metrics: dict[str, Any] = {
        "repo": pr.repo,
        "pr_number": pr.number,
        "changed_files": file_count,
        "additions": total_add,
        "deletions": total_del,
        "gross_lines": gross_lines,
        "is_draft": pr.is_draft,
    }

    # Fail closed if local git diff undercounts GitHub API changed_files (e.g. shallow checkout truncation).
    if pr.changed_files_api is not None and pr.changed_files_api <= 3000 and file_count < pr.changed_files_api:
        return CheckOutcome(
            passed=False,
            classification="failed",
            errors=[
                (
                    "HYGIENE-DIFF-MISMATCH",
                    f"Local git diff found {file_count} changed files but GitHub PR API reports {pr.changed_files_api}. "
                    "FIX: Ensure full fetch-depth: 0 checkout and re-run workflow.",
                )
            ],
            metrics=metrics,
        )

    # 1. Narrow dependency-bot exemption (Dependabot/Renovate on pure manifest/lockfile PRs only).
    if is_bot_exempt(pr, cfg, touched_paths):
        return CheckOutcome(passed=True, classification="bot-exempt", metrics=metrics)

    errors: list[tuple[str, str]] = []

    # 2. Structural PR-body hygiene checks (required on ALL non-exempt PRs).
    errors.extend(validate_pr_body_structure(pr, cfg, touched_paths))

    # 3. Every issue link the PR includes must be valid; a PR needs none.
    allowed_issue_repos = {pr.repo.lower()}
    if cfg.allow_cross_repo_issues and not cfg.public_same_repo_only:
        allowed_issue_repos.update(r.lower() for r in cfg.issue_repos)

    has_public_cross_repo_err = any(c == "HYGIENE-PUBLIC-SAME-REPO" for c, _ in errors)
    for target_repo, num, raw_tok in extract_issue_links(pr.body or "", pr.repo):
        if cfg.public_same_repo_only and target_repo.lower() != pr.repo.lower():
            if not has_public_cross_repo_err:
                errors.append(
                    (
                        "HYGIENE-PUBLIC-SAME-REPO",
                        f"Public repo {pr.repo} forbids cross-repo references. "
                        "FIX: Remove cross-repo references and explain the change directly for a public reader.",
                    )
                )
                has_public_cross_repo_err = True
            continue
        if target_repo.lower() not in allowed_issue_repos:
            errors.append(
                (
                    "HYGIENE-DISALLOWED-ISSUE-REPO",
                    f"Issue link '{raw_tok}' targets disallowed repository '{target_repo}'. "
                    f"FIX: Link an open issue in {sorted(allowed_issue_repos)}, or remove the link.",
                )
            )
            continue
        lookup = issue_lookup(target_repo, num)
        if lookup.status == "ok":
            continue
        if lookup.status == "is_pr":
            errors.append(
                (
                    "HYGIENE-INVALID-ISSUE",
                    f"Reference '#{num}' in {target_repo} is Pull Request #{num} (pull_request != null), NOT an Issue. "
                    "FIX: Link an actual open GitHub Issue number (e.g. 'Closes #<N>'), or remove the link.",
                )
            )
        elif lookup.status == "closed":
            errors.append(
                (
                    "HYGIENE-ISSUE-CLOSED",
                    f"Issue #{num} in {target_repo} is state='closed' (require-issue-open=true). "
                    "FIX: Link an open Issue instead of a closed one, or remove the link.",
                )
            )
        elif lookup.status == "token_missing":
            errors.append(
                (
                    "HYGIENE-CROSS-REPO-TOKEN-MISSING",
                    f"Cannot verify cross-repo issue {target_repo}#{num} without CROSS_REPO_GH_TOKEN. "
                    "FIX: Link a same-repo Issue #<N>, or scope the read-only issues App's org variable and secret to this repo.",
                )
            )
        else:
            errors.append(
                (
                    "HYGIENE-ISSUE-NOT-FOUND",
                    f"Could not verify issue {target_repo}#{num} ({lookup.status}: {lookup.detail}). "
                    "FIX: Link an existing open GitHub Issue, or remove the link.",
                )
            )

    return CheckOutcome(
        passed=not errors,
        classification="checked" if not errors else "failed",
        errors=errors,
        metrics=metrics,
    )


def _assert_safe_sha(label: str, sha: str) -> str:
    s = sha.strip()
    if not SHA_HEX_RE.match(s):
        raise ValueError(f"Invalid {label} SHA '{sha}'")
    return s


def git_diff_files(
    repo_dir: Path,
    base_sha: str,
    head_sha: str,
    pr_number: int | None = None,
) -> list[FileDiff]:
    """Computes exact FileDiff records locally via git diff --numstat -z (no code execution)."""
    base = _assert_safe_sha("base", base_sha)
    head = _assert_safe_sha("head", head_sha)
    if isinstance(pr_number, int) and pr_number > 0:
        has_head = subprocess.run(
            ["git", "-c", "core.fsmonitor=false", "-C", str(repo_dir), "cat-file", "-e", f"{head}^{{commit}}"],
            capture_output=True,
        )
        if has_head.returncode != 0:
            subprocess.run(
                [
                    "git",
                    "-c",
                    "core.fsmonitor=false",
                    "-C",
                    str(repo_dir),
                    "fetch",
                    "--no-tags",
                    "origin",
                    f"refs/pull/{pr_number}/head",
                ],
                check=True,
                capture_output=True,
            )
    rev_range = f"{base}...{head}"

    num_proc = subprocess.run(
        ["git", "-c", "core.fsmonitor=false", "-C", str(repo_dir), "diff", "--no-ext-diff", "--no-textconv", "--numstat", "-z", "-M", rev_range, "--"],
        check=True,
        capture_output=True,
    )

    # Parse --numstat -z entries:
    # Normal: "add\tdel\tpath\0"
    # Rename: "add\tdel\t\0old_path\0new_path\0"
    results: list[FileDiff] = []
    num_tokens = num_proc.stdout.split(b"\0")
    j = 0
    while j < len(num_tokens):
        tok = num_tokens[j]
        if not tok:
            j += 1
            continue
        entry = tok.decode("utf-8", "replace")
        fields = entry.split("\t", 2)
        if len(fields) != 3:
            j += 1
            continue
        add_s, del_s, path_field = fields
        if path_field == "":
            old_path = num_tokens[j + 1].decode("utf-8", "replace")
            new_path = num_tokens[j + 2].decode("utf-8", "replace")
            j += 3
        else:
            old_path = None
            new_path = path_field
            j += 1
        is_binary = add_s == "-" or del_s == "-"
        additions = 0 if is_binary else int(add_s)
        deletions = 0 if is_binary else int(del_s)
        results.append(FileDiff(path=new_path, old_path=old_path, additions=additions, deletions=deletions))
    return results


def github_api_request(
    url: str,
    token: str,
    method: str = "GET",
    payload: dict[str, Any] | None = None,
) -> tuple[int, Any]:
    headers = {
        "Accept": "application/vnd.github+json",
        "Authorization": f"Bearer {token}",
        "X-GitHub-Api-Version": "2022-11-28",
        "User-Agent": "emberdotlink-pr-hygiene",
    }
    data = json.dumps(payload).encode("utf-8") if payload is not None else None
    if data is not None:
        headers["Content-Type"] = "application/json"
    req = urllib.request.Request(url, data=data, headers=headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=20) as resp:
            body = resp.read().decode("utf-8", "replace")
            return resp.status, json.loads(body) if body else {}
    except urllib.error.HTTPError as err:
        body = err.read().decode("utf-8", "replace")
        try:
            parsed = json.loads(body) if body else {}
        except json.JSONDecodeError:
            parsed = {"message": body}
        return err.code, parsed


def make_github_issue_lookup(
    current_repo: str,
    gh_token: str,
    cross_repo_token: str,
    require_open: bool,
    api_base: str = "https://api.github.com",
    api_request: Callable[..., tuple[int, Any]] = github_api_request,
) -> Callable[[str, int], IssueLookupResult]:
    cache: dict[tuple[str, int], IssueLookupResult] = {}

    def lookup(target_repo: str, number: int) -> IssueLookupResult:
        key = (target_repo.lower(), number)
        if key in cache:
            return cache[key]
        same_repo = target_repo.lower() == current_repo.lower()
        token = gh_token if same_repo else cross_repo_token
        if not token:
            res = IssueLookupResult(
                status="token_missing" if not same_repo else "api_error",
                detail="missing token",
            )
            cache[key] = res
            return res
        status, data = api_request(f"{api_base}/repos/{target_repo}/issues/{number}", token)
        if status == 404:
            res = IssueLookupResult(status="not_found", detail="HTTP 404")
        elif status != 200 or not isinstance(data, dict):
            msg = data.get("message", "") if isinstance(data, dict) else ""
            res = IssueLookupResult(status="api_error", detail=f"HTTP {status} {msg}".strip())
        elif data.get("pull_request") is not None:
            res = IssueLookupResult(status="is_pr", detail="issue endpoint returned a pull_request")
        elif require_open and str(data.get("state", "")).lower() != "open":
            res = IssueLookupResult(status="closed", detail=f"state={data.get('state')}")
        else:
            res = IssueLookupResult(status="ok")
        cache[key] = res
        return res

    return lookup


def merge_queue_members(
    repo: str, base_ref: str, head_sha: str, gh_token: str, api_base: str, api_request: Callable[..., tuple[int, Any]]
) -> list[int] | None:
    """PR numbers in the merge group whose head is head_sha: its queue entry and every entry ahead of it.
    None if the queue cannot be read completely, has no entry for head_sha, or a member has no PR number."""
    owner, name = repo.split("/", 1)
    query = """
    query($owner: String!, $name: String!, $branch: String!) {
      repository(owner: $owner, name: $name) {
        mergeQueue(branch: $branch) {
          entries(first: 100) { nodes { position headCommit { oid } pullRequest { number } } }
        }
      }
    }
    """
    branch = base_ref.removeprefix("refs/heads/")
    status, data = api_request(
        f"{api_base}/graphql",
        gh_token,
        method="POST",
        payload={"query": query, "variables": {"owner": owner, "name": name, "branch": branch}},
    )
    if status != 200 or not isinstance(data, dict) or data.get("errors"):
        return None
    nodes = ((((data.get("data") or {}).get("repository") or {}).get("mergeQueue") or {}).get("entries") or {}).get("nodes")
    if not isinstance(nodes, list) or not all(isinstance(n, dict) and isinstance(n.get("position"), int) for n in nodes):
        return None
    entries = [(n["position"], (n.get("headCommit") or {}).get("oid"), (n.get("pullRequest") or {}).get("number")) for n in nodes]
    mine = [pos for pos, oid, _ in entries if oid == head_sha]
    if len(mine) != 1:
        return None
    members = [num for pos, _, num in entries if pos <= mine[0]]
    if not all(isinstance(num, int) for num in members):
        return None
    return sorted(members)


def resolve_merge_group_prs(
    repo: str,
    repo_dir: Path,
    base_sha: str,
    head_sha: str,
    actor: str,
    gh_token: str,
    api_base: str = "https://api.github.com",
    api_request: Callable[..., tuple[int, Any]] = github_api_request,
    diff_fn: Callable[[Path, str, str], list[FileDiff]] = git_diff_files,
    rev_list_fn: Callable[[Path, str, str], list[str]] | None = None,
    base_ref: str = "",
) -> list[PrContext]:
    """Resolves ALL open PRs in a merge_group batch and hydrates authoritative REST PR metadata."""
    owner, name = repo.split("/", 1)
    pr_numbers: set[int] = set()

    # A squash merge queue writes new commits that commits/{sha}/pulls links to no PR until they land, so with a
    # base_ref the queue's own entries are the only source of members; skip the GraphQL associatedPullRequests
    # and per-commit REST walk completely when base_ref is set.
    members = None
    if base_ref:
        members = merge_queue_members(repo, base_ref, head_sha, gh_token, api_base, api_request)
        if members is None:
            return []
        pr_numbers = set(members)
    else:
        query = """
        query($owner: String!, $name: String!, $expr: String!) {
          repository(owner: $owner, name: $name) {
            object(expression: $expr) {
              ... on Commit {
                associatedPullRequests(first: 20) {
                  nodes {
                    number
                    state
                  }
                }
              }
            }
          }
        }
        """
        status, data = api_request(
            f"{api_base}/graphql",
            gh_token,
            method="POST",
            payload={"query": query, "variables": {"owner": owner, "name": name, "expr": head_sha}},
        )
        if status == 200 and isinstance(data, dict):
            nodes = (
                data.get("data", {})
                .get("repository", {})
                .get("object", {})
                .get("associatedPullRequests", {})
                .get("nodes", [])
            )
            for node in nodes or []:
                if (
                    isinstance(node, dict)
                    and isinstance(node.get("number"), int)
                    and str(node.get("state", "")).upper() == "OPEN"
                ):
                    pr_numbers.add(node["number"])

        # Walk commits in base_sha..head_sha so multi-PR merge_group batches never skip earlier PRs.
        if rev_list_fn is not None:
            commit_shas = rev_list_fn(repo_dir, base_sha, head_sha)
        else:
            rev_proc = subprocess.run(
                ["git", "-c", "core.fsmonitor=false", "-C", str(repo_dir), "rev-list", f"{_assert_safe_sha('base', base_sha)}..{_assert_safe_sha('head', head_sha)}"],
                check=True,
                capture_output=True,
                text=True,
            )
            commit_shas = [ln.strip() for ln in rev_proc.stdout.splitlines() if ln.strip()]

        for sha in commit_shas:
            st, items = api_request(f"{api_base}/repos/{repo}/commits/{sha}/pulls", gh_token)
            if st == 200 and isinstance(items, list):
                for item in items:
                    if (
                        isinstance(item, dict)
                        and isinstance(item.get("number"), int)
                        and str(item.get("state", "")).lower() == "open"
                    ):
                        pr_numbers.add(item["number"])

    # Hydrate every PR via authoritative REST GET /repos/{repo}/pulls/{num} so commits, changed_files,
    # and Bot user.login (with [bot] suffix) are always accurate.
    contexts: list[PrContext] = []
    for num in sorted(pr_numbers):
        st, pr = api_request(f"{api_base}/repos/{repo}/pulls/{num}", gh_token)
        if st != 200 or not isinstance(pr, dict):
            raise RuntimeError(f"Failed to hydrate merge_group PR #{num} via REST API (HTTP {st})")
        if str(pr.get("state", "")).lower() != "open":
            if members and num in members:
                raise RuntimeError(f"merge_group member PR #{num} is not open")
            continue
        b_sha = str((pr.get("base") or {}).get("sha") or "")
        h_sha = str((pr.get("head") or {}).get("sha") or "")
        user = pr.get("user") or {}
        login = str(user.get("login", ""))
        user_type = str(user.get("type", "User"))
        labels = tuple(lbl["name"] for lbl in pr.get("labels") or [] if isinstance(lbl, dict) and "name" in lbl)
        changed_api = pr.get("changed_files")
        is_draft = bool(pr.get("draft", False))
        files = tuple(git_diff_files(repo_dir, b_sha, h_sha, pr_number=num) if diff_fn is git_diff_files else diff_fn(repo_dir, b_sha, h_sha))
        contexts.append(
            PrContext(
                repo=repo,
                number=num,
                body=str(pr.get("body") or ""),
                is_draft=is_draft,
                user_login=login,
                user_type=user_type,
                actor=actor,
                base_sha=b_sha,
                head_sha=h_sha,
                changed_files_api=changed_api,
                labels=labels,
                files=files,
            )
        )
    return contexts


def pull_request_context(
    event_pr: dict[str, Any],
    repo: str,
    actor: str,
    repo_dir: Path,
    gh_token: str,
    api_base: str = "https://api.github.com",
    api_request: Callable[..., tuple[int, Any]] = github_api_request,
    diff_fn: Callable[[Path, str, str], list[FileDiff]] = git_diff_files,
) -> PrContext:
    """Title, body, draft and labels come from the live PR: a ruleset run never triggers on `edited`, and a re-run
    replays the original payload, so the payload's copy is stale once the author fixes the body."""
    number = int(event_pr.get("number", 0))
    st, live = api_request(f"{api_base}/repos/{repo}/pulls/{number}", gh_token)
    if st != 200 or not isinstance(live, dict):
        raise RuntimeError(f"Failed to read PR #{number} via REST API (HTTP {st})")
    base_sha = str((event_pr.get("base") or {}).get("sha", ""))
    head_sha = str((event_pr.get("head") or {}).get("sha", ""))
    user = event_pr.get("user") or {}
    return PrContext(
        repo=repo,
        number=number,
        body=str(live.get("body") or ""),
        is_draft=bool(live.get("draft", False)),
        user_login=str(user.get("login", "")),
        user_type=str(user.get("type", "User")),
        actor=actor,
        base_sha=base_sha,
        head_sha=head_sha,
        changed_files_api=event_pr.get("changed_files"),
        labels=tuple(lbl["name"] for lbl in live.get("labels") or [] if isinstance(lbl, dict) and "name" in lbl),
        files=tuple(diff_fn(repo_dir, base_sha, head_sha)),
    )


def _parse_bool(raw: str | None, default: bool) -> bool:
    if raw is None or raw.strip() == "":
        return default
    return raw.strip().lower() in ("1", "true", "yes", "on")


def config_from_env() -> HygieneConfig:
    issue_repos = tuple(
        r.strip() for r in os.environ.get("ISSUE_REPOS", "").split(",") if r.strip()
    )
    bot_allowlist = tuple(
        b.strip()
        for b in os.environ.get("BOT_ALLOWLIST", "dependabot[bot],renovate[bot]").split(",")
        if b.strip()
    )
    return HygieneConfig(
        allow_cross_repo_issues=_parse_bool(os.environ.get("ALLOW_CROSS_REPO_ISSUES"), True),
        public_same_repo_only=_parse_bool(os.environ.get("PUBLIC_SAME_REPO_ONLY"), False),
        issue_repos=issue_repos,
        require_issue_open=_parse_bool(os.environ.get("REQUIRE_ISSUE_OPEN"), True),
        require_tier1_consequences=_parse_bool(os.environ.get("REQUIRE_TIER1_CONSEQUENCES"), False),
        bot_allowlist=bot_allowlist,
    ).clamped()


def escape_gha_annotation(text: str) -> str:
    return text.replace("%", "%25").replace("\r", "%0D").replace("\n", "%0A")


def format_summary(outcomes: Sequence[CheckOutcome]) -> str:
    def md_cell(text: str) -> str:
        return (
            text.replace("\\", "\\\\")
            .replace("|", "\\|")
            .replace("<", "&lt;")
            .replace(">", "&gt;")
            .replace("\r", " ")
            .replace("\n", " ")
        )

    all_passed = all(o.passed for o in outcomes)
    lines = [f"### PR Hygiene Gate — {'PASS' if all_passed else 'FAIL'}", ""]
    if all_passed:
        for o in outcomes:
            pr_num = o.metrics.get("pr_number", "?")
            files = o.metrics.get("changed_files", 0)
            gross = o.metrics.get("gross_lines", 0)
            lines.append(f"- PR #{pr_num}: `{o.classification}` ({files} files, {gross} changed lines)")
    else:
        lines.extend(["| PR | Code | Details |", "| --- | --- | --- |"])
        for o in outcomes:
            pr_num = o.metrics.get("pr_number", "?")
            for code, msg in o.errors:
                lines.append(f"| #{pr_num} | `{md_cell(code)}` | {md_cell(msg)} |")
    lines.append("")
    return "\n".join(lines)


def write_summary(outcomes: Sequence[CheckOutcome]) -> None:
    summary_path = os.environ.get("GITHUB_STEP_SUMMARY")
    if not summary_path:
        return
    with open(summary_path, "a", encoding="utf-8") as fh:
        fh.write(format_summary(outcomes))


def run_self_test() -> int:
    """Comprehensive offline self-test suite covering issue links, PR body structure, bots, public mode, and git diff."""
    failures: list[str] = []

    def check_case(name: str, cond: bool, detail: str = "") -> None:
        if cond:
            print(f"ok   {name}")
        else:
            failures.append(f"{name}: {detail}")
            print(f"FAIL {name}: {detail}")

    valid_body = (
        "Closes #42\n\n"
        "## Why\n"
        "Tightens input validation to stop malformed requests.\n\n"
        "## Summary\n"
        "- **Validator** — rejects malformed payloads (`docs/guide.md`).\n\n"
        "## Verification\n"
        "- `python3 scripts/pr_hygiene.py --self-test` — exit 0 (20/20 pass)\n"
    )

    def evaluate_with_api_answer(status: int, data: Any) -> CheckOutcome:
        """Runs the gate with the real GitHub issue lookup over a canned answer for linked issue #42."""
        cfg = HygieneConfig()

        def fake_api(url: str, token: str) -> tuple[int, Any]:
            if url.endswith("/repos/example-org/app-repo/issues/42"):
                return status, data
            return 404, {"message": "Not Found"}

        lookup = make_github_issue_lookup("example-org/app-repo", "tok", "", cfg.require_issue_open, api_request=fake_api)
        return evaluate_pr(make_pr(), cfg, lookup)

    def make_pr(**overrides: Any) -> PrContext:
        base = dict(
            repo="example-org/app-repo",
            number=101,
            body=valid_body,
            is_draft=False,
            user_login="developer",
            user_type="User",
            actor="developer",
            base_sha="aaaaaaa",
            head_sha="bbbbbbb",
            changed_files_api=1,
            labels=(),
            files=(FileDiff(path="docs/guide.md", additions=5, deletions=2),),
        )
        base.update(overrides)
        return PrContext(**base)

    open_lookup = lambda repo, num: IssueLookupResult("ok")
    closed_lookup = lambda repo, num: IssueLookupResult("closed")

    # 1. Valid PR with a linked open issue passes (through real GitHub lookup).
    res = evaluate_with_api_answer(200, {"state": "open"})
    check_case("valid PR with linked open issue passes", res.passed and res.classification == "checked", str(res))

    # 2. An issue link is optional: a large feat PR with a valid body and no link passes.
    res = evaluate_pr(
        make_pr(
            body=valid_body.split("\n\n", 1)[1],
            files=(FileDiff(path="src/export.py", additions=150, deletions=50),),
        ),
        HygieneConfig(),
        closed_lookup,
    )
    check_case("unlinked 200-line feat PR with valid body passes", res.passed and res.classification == "checked", str(res))

    # 7. Linked issues reject PR-as-issue, closed issue, HTTP 404/500, missing cross-repo token; links inside code are ignored.
    r_pr = evaluate_with_api_answer(200, {"state": "open", "pull_request": {}})
    check_case("issue link rejects PR number linked as issue", any(c == "HYGIENE-INVALID-ISSUE" for c, _ in r_pr.errors), str(r_pr.errors))

    r_closed = evaluate_with_api_answer(200, {"state": "closed"})
    check_case("issue link rejects closed issue", any(c == "HYGIENE-ISSUE-CLOSED" for c, _ in r_closed.errors), str(r_closed.errors))

    r_404 = evaluate_with_api_answer(404, {"message": "Not Found"})
    check_case("issue link fails closed on issue HTTP 404", not r_404.passed and any(c == "HYGIENE-ISSUE-NOT-FOUND" for c, _ in r_404.errors), str(r_404.errors))

    r_500 = evaluate_with_api_answer(500, {"message": "Server Error"})
    check_case("issue link fails closed on issue HTTP 500", not r_500.passed and any(c == "HYGIENE-ISSUE-NOT-FOUND" for c, _ in r_500.errors), str(r_500.errors))

    def unexpected_api(url: str, token: str) -> tuple[int, Any]:
        raise AssertionError(f"unexpected API call without cross-repo token: {url}")

    r_tok = evaluate_pr(
        make_pr(body=valid_body.replace("Closes #42", "Refs example-org/tracker#99")),
        HygieneConfig(issue_repos=("example-org/tracker",)),
        make_github_issue_lookup("example-org/app-repo", "tok", "", True, api_request=unexpected_api),
    )
    check_case("issue link distinguishes missing cross-repo token", any(c == "HYGIENE-CROSS-REPO-TOKEN-MISSING" for c, _ in r_tok.errors), str(r_tok.errors))

    spoofed_body = "```markdown\nCloses #42\n```\n\n## Why\nSpoof test.\n\n## Summary\n- **X** — y (`docs/guide.md`).\n\n## Verification\n- `echo ok` — exit 0\n"
    r_spoof = evaluate_pr(make_pr(body=spoofed_body), HygieneConfig(), closed_lookup)
    check_case("code-block issue link is not validated", r_spoof.passed, str(r_spoof.errors))

    double_tick_spoof = "``Closes #42``\n\n## Why\nDouble tick spoof.\n\n## Summary\n- **X** — y (`docs/guide.md`).\n\n## Verification\n- `echo ok` — exit 0\n"
    r_double = evaluate_pr(make_pr(body=double_tick_spoof), HygieneConfig(), closed_lookup)
    check_case("double-backtick issue link is not validated", r_double.passed, str(r_double.errors))

    # 8. Tier-1 ADR PR requires ## Consequences FIRST.
    adr_no_conseq = evaluate_pr(
        make_pr(files=(FileDiff(path="docs/adr/001-example.md", additions=5, deletions=1),)),
        HygieneConfig(),
        open_lookup,
    )
    check_case("Tier-1 ADR missing ## Consequences fails", any(c == "HYGIENE-BODY-HEADINGS" for c, _ in adr_no_conseq.errors), str(adr_no_conseq.errors))

    adr_wrong_order = evaluate_pr(
        make_pr(
            body="Closes #42\n\n## Summary\n- item\n\n## Consequences\n- Enforces isolation.\n\n## Why\nBecause.\n\n## Verification\n- `cmd` — exit 0\n",
            files=(FileDiff(path="docs/adr/001-example.md", additions=5, deletions=1),),
        ),
        HygieneConfig(),
        open_lookup,
    )
    check_case("Tier-1 ADR ## Consequences not first H2 fails", any(c == "HYGIENE-BODY-CONSEQUENCES-ORDER" for c, _ in adr_wrong_order.errors), str(adr_wrong_order.errors))

    adr_valid = evaluate_pr(
        make_pr(
            body="Closes #42\n\n## Consequences\n- Enforces strict isolation.\n\n" + valid_body.split("\n\n", 1)[1],
            files=(FileDiff(path="docs/adr/001-example.md", additions=5, deletions=1),),
        ),
        HygieneConfig(),
        open_lookup,
    )
    check_case("Tier-1 ADR with ## Consequences first passes", adr_valid.passed, str(adr_valid.errors))

    # 9. PR body structural hygiene: literal \n, local path, ephemeral markers, unchecked box, verification, length + label.
    for name, bad_body, code in [
        ("literal \\n", valid_body + "\\nExtra", "HYGIENE-BODY-ESCAPED-NEWLINE"),
        ("local /Users path", valid_body.replace("docs/guide.md", "/Users/alice/repo/guide.md"), "HYGIENE-BODY-LOCAL-PATH"),
        ("local /tmp path", valid_body.replace("`python3 scripts/pr_hygiene.py --self-test`", "`python3 /tmp/run.py`"), "HYGIENE-BODY-LOCAL-PATH"),
        ("DO NOT MERGE", valid_body.replace("Tightens", "DO NOT MERGE — tightens"), "HYGIENE-BODY-EPHEMERAL"),
        ("OPEN · CLEAN", valid_body.replace("Tightens", "OPEN · CLEAN · abcdef12"), "HYGIENE-BODY-EPHEMERAL"),
        ("bold review verdict", valid_body.replace("Tightens", "**Review:** APPROVE"), "HYGIENE-BODY-EPHEMERAL"),
        ("unchecked checkbox on ready PR", valid_body + "\n- [ ] pending task\n", "HYGIENE-BODY-UNCHECKED"),
        ("missing verification exit code", valid_body.replace("— exit 0 (20/20 pass)", "— passed"), "HYGIENE-BODY-VERIFICATION"),
        ("missing required heading", "Closes #42\n\n## Summary\n- item\n\n## Verification\n- `cmd` — exit 0\n", "HYGIENE-BODY-HEADINGS"),
    ]:
        r = evaluate_pr(make_pr(body=bad_body), HygieneConfig(), open_lookup)
        check_case(f"body hygiene catches {name}", any(c == code for c, _ in r.errors), str(r.errors))

    # Unchecked checkbox fails even while draft: marking ready never triggers a ruleset re-run.
    draft_checkbox = evaluate_pr(make_pr(body=valid_body + "\n- [ ] finish follow-up\n", is_draft=True), HygieneConfig(), open_lookup)
    check_case("unchecked checkbox fails on draft PR", any(c == "HYGIENE-BODY-UNCHECKED" for c, _ in draft_checkbox.errors), str(draft_checkbox.errors))

    # Length ceiling blocked by default, allowed with pr-body:long-ok label.
    long_body = valid_body + "\n" + "\n".join(f"- detail line {i}" for i in range(60))
    r_long = evaluate_pr(make_pr(body=long_body), HygieneConfig(), open_lookup)
    check_case("body length ceiling enforced", any(c == "HYGIENE-BODY-TOO-LONG" for c, _ in r_long.errors), str(r_long.errors))
    r_long_ok = evaluate_pr(make_pr(body=long_body, labels=(BODY_LONG_OK_LABEL,)), HygieneConfig(), open_lookup)
    check_case("pr-body:long-ok label bypasses length ceiling", r_long_ok.passed, str(r_long_ok.errors))

    # 10. Public repo profile (public_same_repo_only=True).
    pub_cfg = HygieneConfig(public_same_repo_only=True, allow_cross_repo_issues=False)
    pub_body = valid_body.split("\n\n", 1)[1]
    r_pub_ok = evaluate_pr(make_pr(body=pub_body), pub_cfg, open_lookup)
    check_case("public repo passes without issue link", r_pub_ok.passed and r_pub_ok.classification == "checked", str(r_pub_ok))
    r_pub_cross = evaluate_pr(make_pr(body="Refs other-org/private-repo#10\n\n" + pub_body), pub_cfg, open_lookup)
    check_case(
        "public repo rejects cross-repo ref once without echoing leaked repo name",
        sum(1 for c, _ in r_pub_cross.errors if c == "HYGIENE-PUBLIC-SAME-REPO") == 1
        and all("private-repo" not in msg for _, msg in r_pub_cross.errors),
        str(r_pub_cross.errors),
    )
    r_pub_backtick = evaluate_pr(make_pr(body=pub_body.replace("Tightens", "See `other-org/private-repo#99`")), pub_cfg, open_lookup)
    check_case("public repo rejects cross-repo ref inside backticks", any(c == "HYGIENE-PUBLIC-SAME-REPO" for c, _ in r_pub_backtick.errors), str(r_pub_backtick.errors))
    r_pub_fenced = evaluate_pr(make_pr(body=pub_body + "\n```text\nRefs other-org/private-repo#99\nADR-001 Brief 4\n```\n"), pub_cfg, open_lookup)
    check_case(
        "public repo rejects cross-repo ref and internal planning inside fenced block",
        any(c == "HYGIENE-PUBLIC-SAME-REPO" for c, _ in r_pub_fenced.errors)
        and any(c == "HYGIENE-PUBLIC-INTERNAL-REF" for c, _ in r_pub_fenced.errors),
        str(r_pub_fenced.errors),
    )
    r_pub_internal = evaluate_pr(make_pr(body=pub_body.replace("Tightens", "Implements ADR-001 and Brief 4")), pub_cfg, open_lookup)
    check_case("public repo rejects internal planning token", any(c == "HYGIENE-PUBLIC-INTERNAL-REF" for c, _ in r_pub_internal.errors), str(r_pub_internal.errors))

    # 11. Bot exemption: allowed on pure Cargo.lock, revoked if human pushes or workflow touched.
    bot_ok = evaluate_pr(
        make_pr(
            body="Bumps rustls.",
            user_login="dependabot[bot]",
            user_type="Bot",
            actor="dependabot[bot]",
            files=(FileDiff(path="Cargo.lock", additions=200, deletions=180),),
        ),
        HygieneConfig(),
        open_lookup,
    )
    check_case("dependabot pure lockfile PR exempted", bot_ok.passed and bot_ok.classification == "bot-exempt", str(bot_ok))

    bot_mq = evaluate_pr(
        make_pr(
            body="Bumps rustls.",
            user_login="dependabot[bot]",
            user_type="Bot",
            actor="github-merge-queue[bot]",
            files=(FileDiff(path="Cargo.lock", additions=200, deletions=180),),
        ),
        HygieneConfig(),
        open_lookup,
    )
    check_case("dependabot pure lockfile PR exempted in merge queue", bot_mq.passed and bot_mq.classification == "bot-exempt", str(bot_mq))

    bot_human_push = evaluate_pr(
        make_pr(
            body="Bumps rustls.",
            user_login="dependabot[bot]",
            user_type="Bot",
            actor="human-dev",
            files=(FileDiff(path="Cargo.lock", additions=10, deletions=10),),
        ),
        HygieneConfig(),
        open_lookup,
    )
    check_case("human push onto dependabot PR revokes exemption", not bot_human_push.passed, str(bot_human_push))

    bot_workflow = evaluate_pr(
        make_pr(
            body="Bumps action.",
            user_login="dependabot[bot]",
            user_type="Bot",
            actor="dependabot[bot]",
            files=(FileDiff(path=".github/workflows/ci.yml", additions=1, deletions=1),),
        ),
        HygieneConfig(),
        open_lookup,
    )
    check_case("dependabot touching .github/workflows/ is NOT exempted", not bot_workflow.passed, str(bot_workflow))

    # 12. Real local git diff test (rename + executable bit + numstat verification).
    with tempfile.TemporaryDirectory(prefix="pr-hygiene-git-") as tmp:
        repo = Path(tmp)
        env = {
            **os.environ,
            "GIT_AUTHOR_NAME": "Test",
            "GIT_AUTHOR_EMAIL": "test@example.com",
            "GIT_COMMITTER_NAME": "Test",
            "GIT_COMMITTER_EMAIL": "test@example.com",
        }
        def run_git(*args: str) -> str:
            return subprocess.run(["git", "-C", str(repo), *args], check=True, capture_output=True, text=True, env=env).stdout.strip()

        run_git("init", "-b", "main")
        (repo / "docs" / "adr").mkdir(parents=True)
        (repo / "docs" / "adr" / "001.md").write_text("\n".join(f"line-{i}" for i in range(10)) + "\n", encoding="utf-8")
        run_git("add", ".")
        run_git("commit", "-m", "chore: init")
        base_sha = run_git("rev-parse", "HEAD")
        run_git("checkout", "-b", "feat/test")
        (repo / "docs" / "notes").mkdir(parents=True)
        run_git("mv", "docs/adr/001.md", "docs/notes/001.md")
        # Edit 2 of 10 lines (~65% similarity) to prove -M matches GitHub rename detection (1 file, not 2).
        (repo / "docs" / "notes" / "001.md").write_text(
            "\n".join(["changed-0", "changed-1"] + [f"line-{i}" for i in range(2, 10)]) + "\n",
            encoding="utf-8",
        )
        (repo / "docs" / "helper.sh").write_text("#!/bin/sh\necho hi\n", encoding="utf-8")
        run_git("add", ".")
        run_git("commit", "-m", "chore: move and add script")
        head_sha = run_git("rev-parse", "HEAD")

        diffs = git_diff_files(repo, base_sha, head_sha)
        by_path = {d.path: d for d in diffs}
        check_case(
            "git_diff_files detects 65%-similarity rename old_path (1 file)",
            len(diffs) == 2
            and "docs/notes/001.md" in by_path
            and by_path["docs/notes/001.md"].old_path == "docs/adr/001.md"
            and "docs/helper.sh" in by_path,
            str(diffs),
        )

    # 13. Batched merge_group resolves ALL open PRs (not just head_sha's PR) and hydrates authoritative REST fields.
    def fake_mg_api(url: str, token: str, method: str = "GET", payload: Any = None) -> tuple[int, Any]:
        if url.endswith("/graphql"):
            return 200, {
                "data": {
                    "repository": {
                        "object": {
                            "associatedPullRequests": {
                                "nodes": [
                                    {"number": 202, "state": "OPEN"},
                                    {"number": 99, "state": "CLOSED"},
                                ]
                            }
                        }
                    }
                }
            }
        if "/commits/ccc1111/pulls" in url:
            return 200, [{"number": 201, "state": "open"}, {"number": 50, "state": "closed"}]
        if "/commits/ccc2222/pulls" in url:
            return 200, [{"number": 202, "state": "open"}]
        if url.endswith("/pulls/201"):
            return 200, {
                "number": 201,
                "state": "open",
                "title": "chore: batch pr one",
                "body": valid_body,
                "draft": False,
                "commits": 5,
                "changed_files": 1,
                "base": {"sha": "1111111"},
                "head": {"sha": "2222222"},
                "user": {"login": "developer", "type": "User"},
                "labels": [],
            }
        if url.endswith("/pulls/202"):
            return 200, {
                "number": 202,
                "state": "open",
                "title": "build(deps): bump lockfile",
                "body": "bot bump",
                "draft": False,
                "commits": 1,
                "changed_files": 1,
                "base": {"sha": "2222222"},
                "head": {"sha": "3333333"},
                "user": {"login": "dependabot[bot]", "type": "Bot"},
                "labels": [],
            }
        return 404, {}

    mg_contexts = resolve_merge_group_prs(
        repo="example-org/app-repo",
        repo_dir=Path("."),
        base_sha="0000000",
        head_sha="3333333",
        actor="dependabot[bot]",
        gh_token="tok",
        api_request=fake_mg_api,
        diff_fn=lambda _d, _b, _h: [FileDiff(path="Cargo.lock", additions=2, deletions=1)],
        rev_list_fn=lambda _d, _b, _h: ["ccc2222", "ccc1111"],
    )
    check_case(
        "batched merge_group resolves both open PRs, filters closed, and hydrates changed_files/bot login",
        [c.number for c in mg_contexts] == [201, 202]
        and mg_contexts[0].changed_files_api == 1
        and mg_contexts[1].user_login == "dependabot[bot]"
        and mg_contexts[1].user_type == "Bot",
        str(mg_contexts),
    )

    # 14. A squash merge queue's commits are linked to no PR by the API: the queue's entries decide membership.
    def squash_api(
        entries: list[tuple[int, str, int | None]] | None,
        open_prs: tuple[str, ...] = ("201", "202"),
        associated: int | None = None,
        partial_error: bool = False,
    ):
        def api(url: str, token: str, method: str = "GET", payload: Any = None) -> tuple[int, Any]:
            if url.endswith("/graphql") and "mergeQueue" in str(payload):
                if entries is None:
                    return 200, {"errors": [{"message": "Resource not accessible by integration"}], "data": None}
                nodes = [{"position": p, "headCommit": {"oid": o}, "pullRequest": {"number": n} if n else None} for p, o, n in entries]
                body: dict[str, Any] = {"data": {"repository": {"mergeQueue": {"entries": {"nodes": nodes}}}}}
                if partial_error:
                    body["errors"] = [{"message": "Could not resolve to a PullRequest", "path": ["repository", "mergeQueue"]}]
                return 200, body
            if url.endswith("/graphql"):
                return 200, {"data": {"repository": {"object": {"associatedPullRequests": {"nodes": []}}}}}
            if "/commits/" in url:
                return 200, [{"number": associated, "state": "open"}] if associated else []
            num = url.rsplit("/", 1)[-1]
            if num in open_prs:
                return fake_mg_api(url, token, method, payload)
            if num == "203":
                return 200, {"number": 203, "state": "closed"}
            return 404, {}
        return api

    def resolve_squash(api: Callable[..., tuple[int, Any]]) -> list[int] | str:
        try:
            return [c.number for c in resolve_merge_group_prs(
                repo="example-org/app-repo", repo_dir=Path("."), base_sha="0000000", head_sha="3333333",
                actor="developer", gh_token="tok", api_request=api, diff_fn=lambda _d, _b, _h: [],
                rev_list_fn=lambda _d, _b, _h: ["ddd2222", "ddd1111"], base_ref="refs/heads/main",
            )]
        except RuntimeError as e:
            return str(e)

    for label, api, expected in (
        ("a batch resolves every entry up to head_sha", squash_api([(1, "ccc0000", 201), (2, "3333333", 202)]), [201, 202]),
        ("entries behind head_sha are not members", squash_api([(1, "3333333", 201), (2, "ccc9999", 202)]), [201]),
        ("no entry for head_sha resolves nothing (gate fails)", squash_api([(1, "ccc0000", 201)]), []),
        ("a member that is not open fails the gate", squash_api([(1, "ccc0000", 203), (2, "3333333", 202)]), "merge_group member PR #203 is not open"),
        ("a member without a PR number resolves nothing", squash_api([(1, "ccc0000", None), (2, "3333333", 202)]), []),
        ("an unreadable queue resolves nothing despite a commit association", squash_api(None, associated=201), []),
        ("a commit association outside the queue is not a member", squash_api([(1, "3333333", 202)], associated=201), [202]),
        ("a partial GraphQL error resolves nothing", squash_api([(1, "3333333", 202)], partial_error=True), []),
    ):
        got = resolve_squash(api)
        check_case(f"squash merge queue: {label}", got == expected, str(got))

    # 15. A re-run after the author fixes the body reads the live PR, not the replayed event payload.
    stale_event = {
        "number": 101,
        "title": "feat(api): add strict payload validation",
        "body": "no structure",
        "draft": False,
        "labels": [],
        "commits": 1,
        "changed_files": 1,
        "base": {"sha": "aaaaaaa"},
        "head": {"sha": "bbbbbbb"},
        "user": {"login": "developer", "type": "User"},
    }
    live_api = lambda url, token, method="GET", payload=None: (
        (200, {**stale_event, "body": valid_body}) if url.endswith("/repos/example-org/app-repo/pulls/101") else (404, {})
    )
    live_ctx = pull_request_context(
        stale_event, "example-org/app-repo", "developer", Path("."), "tok",
        api_request=live_api, diff_fn=lambda _d, _b, _h: [FileDiff(path="docs/guide.md", additions=5, deletions=2)],
    )
    check_case("pull_request run judges the live body, not the replayed payload", evaluate_pr(live_ctx, HygieneConfig(), open_lookup).passed, live_ctx.body)
    try:
        pull_request_context(stale_event, "example-org/app-repo", "developer", Path("."), "tok", api_request=lambda *a, **k: (500, {}), diff_fn=lambda _d, _b, _h: [])
        check_case("unreadable live PR fails closed", False, "no error raised")
    except RuntimeError:
        check_case("unreadable live PR fails closed", True)

    # 16. Step summary renders escaped Markdown table on failure and PASS summary on success.
    fail_md = format_summary([CheckOutcome(False, "failed", [("HYGIENE-BODY-HEADINGS", "Missing ## Why \\| <script> | fix\r\nit")], {"pr_number": 111})])
    check_case(
        "step summary escapes backslash, pipe, HTML, and CR/LF in failure table",
        "### PR Hygiene Gate — FAIL" in fail_md
        and r"| #111 | `HYGIENE-BODY-HEADINGS` | Missing ## Why \\\| &lt;script&gt; \| fix  it |" in fail_md
        and "```json" not in fail_md,
        fail_md,
    )
    pass_md = format_summary([CheckOutcome(True, "checked", [], {"pr_number": 112, "changed_files": 2, "gross_lines": 18})])
    check_case("step summary renders PASS summary on success", "### PR Hygiene Gate — PASS" in pass_md and "#112" in pass_md, pass_md)

    print(f"pr_hygiene self-test: {len(failures)} failure(s)")
    return 1 if failures else 0


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="PR Hygiene & Structural PR-Body Gate")
    parser.add_argument("--self-test", action="store_true", help="Run built-in unit and git-diff self-tests")
    parser.add_argument("--repo-dir", default=".", help="Path to target repository git checkout")
    args = parser.parse_args(argv)

    if args.self_test:
        return run_self_test()

    event_name = os.environ.get("EVENT_NAME") or os.environ.get("GITHUB_EVENT_NAME", "")
    event_path = os.environ.get("GITHUB_EVENT_PATH_INPUT") or os.environ.get("GITHUB_EVENT_PATH", "")
    repo = os.environ.get("GITHUB_REPOSITORY", "")
    actor = os.environ.get("GITHUB_ACTOR", "")
    gh_token = os.environ.get("GH_TOKEN") or os.environ.get("GITHUB_TOKEN", "")
    cross_repo_token = os.environ.get("CROSS_REPO_GH_TOKEN", "")

    if not event_path or not repo:
        print("::error title=PR Hygiene Gate Failed::[HYGIENE-CONFIG] GITHUB_EVENT_PATH and GITHUB_REPOSITORY are required.", file=sys.stderr)
        return 2

    event = json.loads(Path(event_path).read_text(encoding="utf-8"))
    cfg = config_from_env()
    repo_dir = Path(args.repo_dir).resolve()
    lookup = make_github_issue_lookup(repo, gh_token, cross_repo_token, cfg.require_issue_open)

    pr_contexts: list[PrContext] = []
    if event_name == "merge_group":
        mg = event.get("merge_group") or {}
        base_sha = str(mg.get("base_sha", ""))
        head_sha = str(mg.get("head_sha", ""))
        pr_contexts = resolve_merge_group_prs(
            repo, repo_dir, base_sha, head_sha, actor, gh_token, base_ref=str(mg.get("base_ref", ""))
        )
        if not pr_contexts:
            outcome = CheckOutcome(
                passed=False,
                classification="failed",
                errors=[
                    (
                        "HYGIENE-MERGE-GROUP-UNASSOCIATED",
                        f"Could not resolve any pull requests for merge_group {base_sha[:8]}..{head_sha[:8]}.",
                    )
                ],
            )
            write_summary([outcome])
            for code, msg in outcome.errors:
                print(f"::error title=PR Hygiene Gate Failed::{escape_gha_annotation(f'[{code}] {msg}')}")
            return 1
    else:
        pr = event.get("pull_request")
        if not isinstance(pr, dict):
            print(f"::error title=PR Hygiene Gate Failed::[HYGIENE-EVENT] Unsupported event '{event_name}' without pull_request payload.", file=sys.stderr)
            return 2
        pr_contexts = [pull_request_context(pr, repo, actor, repo_dir, gh_token)]

    outcomes = [evaluate_pr(ctx, cfg, lookup) for ctx in pr_contexts]
    write_summary(outcomes)

    failed = False
    for outcome in outcomes:
        pr_num = outcome.metrics.get("pr_number", "?")
        if outcome.passed:
            print(f"PASS PR #{pr_num}: classification={outcome.classification} files={outcome.metrics.get('changed_files')} gross_lines={outcome.metrics.get('gross_lines')}")
        else:
            failed = True
            for code, msg in outcome.errors:
                print(f"::error title=PR Hygiene Gate Failed::{escape_gha_annotation(f'[{code}] (PR #{pr_num}) {msg}')}")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
