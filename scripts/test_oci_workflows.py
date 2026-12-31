#!/usr/bin/env python3
"""Self-tests for .github/workflows/oci-arm64-ecr.yml.

Validates static invariants (inputs, permissions, SHA pins, step structure)
and executes extracted bash/python scripts from the workflow in isolated temp
directories to verify meta-validation, artifact verification, and error paths.

Runs as: python3 scripts/test_oci_workflows.py
"""

from __future__ import annotations

import json
import os
import re
import stat
import subprocess
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
WORKFLOW = ROOT / ".github" / "workflows" / "oci-arm64-ecr.yml"


def parse_yaml(path: Path) -> dict:
    """Parse YAML via ruby -ryaml -rjson (no pip deps)."""
    result = subprocess.run(
        ["ruby", "-ryaml", "-rjson", "-e",
         "puts JSON.generate(YAML.safe_load(File.read(ARGV[0]), aliases: true))",
         str(path)],
        capture_output=True, text=True, check=True,
    )
    return json.loads(result.stdout)


def get_step_by_name(steps: list[dict], name: str) -> dict | None:
    for s in steps:
        if s.get("name") == name:
            return s
    return None


def get_step_by_uses_prefix(steps: list[dict], prefix: str) -> dict | None:
    for s in steps:
        if str(s.get("uses", "")).startswith(prefix):
            return s
    return None


def step_index(steps: list[dict], name: str) -> int | None:
    for i, s in enumerate(steps):
        if s.get("name") == name:
            return i
    return None


def parse_github_output(path: str) -> dict[str, str]:
    """Parse a GITHUB_OUTPUT file into key-value pairs."""
    result = {}
    with open(path) as f:
        for line in f:
            line = line.rstrip("\n")
            if "=" in line:
                k, v = line.split("=", 1)
                result[k] = v
    return result


# ---------------------------------------------------------------------------
# Static invariant checks
# ---------------------------------------------------------------------------

def check_static_invariants(doc: dict) -> list[str]:
    errors: list[str] = []

    # context_artifact input (Ruby YAML parses bare `on:` as boolean true;
    # JSON serializes it as the string "true")
    on_key = next(k for k in doc if k in ("on", "true", True))
    inputs = doc[on_key]["workflow_call"]["inputs"]
    ca = inputs.get("context_artifact")
    if ca is None:
        errors.append("missing context_artifact input")
    else:
        if ca.get("type") != "string":
            errors.append("context_artifact type must be string")
        if ca.get("required") is not False:
            errors.append("context_artifact must be required: false")

    # Assert defaults on archive_subdir, context_artifact, context_artifact_id, and cache_mode
    if inputs.get("archive_subdir", {}).get("default") != "":
        errors.append('archive_subdir must have default: ""')
    if inputs.get("context_artifact", {}).get("default") != "":
        errors.append('context_artifact must have default: ""')
    ca_id = inputs.get("context_artifact_id")
    if ca_id is None or ca_id.get("type") != "string" or ca_id.get("required") is not False or ca_id.get("default") != "":
        errors.append('context_artifact_id must be optional string with default ""')
    cm = inputs.get("cache_mode")
    if cm is None or cm.get("type") != "string" or cm.get("required") is not False or cm.get("default") != "max":
        errors.append('cache_mode must be optional string with default "max"')

    # Workflow-level permissions
    if doc.get("permissions") != {"contents": "read"}:
        errors.append(f"workflow permissions must be {{contents: read}}, got {doc.get('permissions')}")

    publish = doc["jobs"]["publish"]

    # Branch gate must match the caller repo's default branch on push/workflow_dispatch only
    expected_if = (
        "(github.event_name == 'push' || github.event_name == 'workflow_dispatch') && "
        "github.ref == format('refs/heads/{0}', github.event.repository.default_branch)"
    )
    if publish.get("if") != expected_if:
        errors.append(f"publish job if must be {expected_if!r}, got {publish.get('if')!r}")

    # Job-level permissions
    expected_perms = {"contents": "read", "id-token": "write", "attestations": "write"}
    if publish.get("permissions") != expected_perms:
        errors.append(f"publish job permissions must be {expected_perms}, got {publish.get('permissions')}")

    # runs-on
    if publish.get("runs-on") != "ubuntu-24.04-arm":
        errors.append(f"runs-on must be ubuntu-24.04-arm, got {publish.get('runs-on')}")

    steps = publish["steps"]

    # Checkout
    if get_step_by_uses_prefix(steps, "actions/checkout@") is None:
        errors.append("missing actions/checkout step")

    # download-artifact steps (by immutable ID and by name)
    dl_id = get_step_by_name(steps, "Download build context artifact (by immutable ID)")
    if dl_id is not None:
        if not str(dl_id.get("uses", "")).startswith("actions/download-artifact@"):
            errors.append(f"download-by-id step must use actions/download-artifact: {dl_id.get('uses')}")
        if "inputs.context_artifact_id" not in dl_id.get("if", ""):
            errors.append(f"download-by-id if condition must check inputs.context_artifact_id: {dl_id.get('if')}")
        if set(dl_id.get("with", {}).keys()) != {"artifact-ids", "path"}:
            errors.append(f"download-by-id must have only artifact-ids+path, got {set(dl_id.get('with', {}).keys())}")

    dl = get_step_by_name(steps, "Download build context artifact (by name)")
    if dl is not None:
        if not str(dl.get("uses", "")).startswith("actions/download-artifact@"):
            errors.append(f"download step must use actions/download-artifact: {dl.get('uses')}")
        cond = dl.get("if", "")
        if "inputs.context_artifact" not in cond or "inputs.context_artifact_id == ''" not in cond:
            errors.append(f"download-artifact if condition must gate on empty context_artifact_id: {cond}")
        with_keys = set(dl.get("with", {}).keys())
        if with_keys != {"name", "path"}:
            errors.append(f"download-artifact must have only name+path, got {with_keys}")

    # Step ordering
    ordered_steps = [
        "Validate inputs and OIDC configuration",
        "Download build context artifact (by immutable ID)",
        "Download build context artifact (by name)",
        "Verify downloaded context artifact",
        "Build and push native linux/arm64 OCI image",
    ]
    indices = [step_index(steps, name) for name in ordered_steps]
    if any(i is None for i in indices):
        missing = [n for n, i in zip(ordered_steps, indices) if i is None]
        errors.append(f"missing expected steps: {missing}")
    elif indices != sorted(indices):
        errors.append(f"step ordering violated: {list(zip(ordered_steps, indices))}")

    # Verify step must have if condition covering both name and ID
    verify = get_step_by_name(steps, "Verify downloaded context artifact")
    if verify and ("inputs.context_artifact" not in verify.get("if", "") or "inputs.context_artifact_id" not in verify.get("if", "")):
        errors.append("Verify step must check both inputs.context_artifact and inputs.context_artifact_id")

    # attest-build-provenance: must exist and run unconditionally (no if)
    attest = get_step_by_uses_prefix(steps, "actions/attest-build-provenance@")
    if attest is None:
        errors.append("missing attest-build-provenance step")
    else:
        if attest.get("with", {}).get("push-to-registry") is not True:
            errors.append("attest must have push-to-registry: true")
        if "if" in attest:
            errors.append("attest-build-provenance must run unconditionally (no if condition)")

    # Build step must pass context, file, and cache_mode from meta outputs
    build = get_step_by_name(steps, "Build and push native linux/arm64 OCI image")
    if build is not None:
        build_with = build.get("with", {})
        if build_with.get("context") != "${{ steps.meta.outputs.build_context }}":
            errors.append(f"build step context mismatch: {build_with.get('context')}")
        if build_with.get("file") != "${{ steps.meta.outputs.build_file }}":
            errors.append(f"build step file mismatch: {build_with.get('file')}")
        if "mode=${{ steps.meta.outputs.cache_mode }}" not in str(build_with.get("cache-to", "")):
            errors.append(f"build step cache-to missing meta cache_mode: {build_with.get('cache-to')}")

    return errors


# ---------------------------------------------------------------------------
# Extract real run: scripts from workflow steps
# ---------------------------------------------------------------------------

def extract_meta_script(doc: dict) -> str:
    step = get_step_by_name(doc["jobs"]["publish"]["steps"],
                            "Validate inputs and OIDC configuration")
    assert step, "meta step not found"
    return step["run"]


def extract_verify_script(doc: dict) -> str:
    step = get_step_by_name(doc["jobs"]["publish"]["steps"],
                            "Verify downloaded context artifact")
    assert step, "verify step not found"
    return step["run"]


# ---------------------------------------------------------------------------
# Run the meta validation script in isolation
# ---------------------------------------------------------------------------

def run_meta(*, tmpdir: str, context: str = ".", dockerfile: str = "Dockerfile",
             context_artifact: str = "", context_artifact_id: str = "",
             archive_subdir: str = "", repository: str = "ember/test",
             aws_region: str = "us-west-2", session_prefix: str = "test",
             cache_scope: str = "", cache_mode: str = "max",
             script: str) -> subprocess.CompletedProcess:
    """Run the meta validation script with given inputs in a temp git repo."""
    repo_dir = os.path.join(tmpdir, "repo")
    os.makedirs(repo_dir, exist_ok=True)

    # Create a minimal git repo so git rev-parse works
    subprocess.run(["git", "init", "-q", repo_dir], check=True,
                   capture_output=True)
    subprocess.run(["git", "-C", repo_dir, "config", "user.email", "t@t"],
                   check=True, capture_output=True)
    subprocess.run(["git", "-C", repo_dir, "config", "user.name", "t"],
                   check=True, capture_output=True)
    # Create archive_subdir content if needed
    if archive_subdir:
        subdir_path = os.path.join(repo_dir, archive_subdir)
        os.makedirs(subdir_path, exist_ok=True)
        Path(os.path.join(subdir_path, "dummy")).write_text("x")
    # Create dockerfile if it looks like a valid relative file path (skip for
    # intentionally-bad values like ".", "..", absolute paths, traversals)
    # and context_artifact is NOT set (proving meta doesn't depend on repo-root Dockerfile)
    if (not context_artifact and not context_artifact_id and dockerfile and not os.path.isabs(dockerfile)
            and dockerfile not in (".", "..")
            and "/../" not in f"/{dockerfile}/"):
        df_full = os.path.join(repo_dir, dockerfile)
        os.makedirs(os.path.dirname(df_full), exist_ok=True)
        Path(df_full).write_text("FROM scratch\n")
    subprocess.run(["git", "-C", repo_dir, "add", "."], check=True,
                   capture_output=True)
    subprocess.run(["git", "-C", repo_dir, "commit", "-q", "-m", "init",
                     "--allow-empty"], check=True, capture_output=True)

    output_file = os.path.join(tmpdir, "github_output")
    Path(output_file).write_text("")

    env = {
        "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
        "HOME": tmpdir,
        "OCI_AWS_ROLE_ARN": "arn:aws:iam::123456789012:role/test",
        "REPOSITORY": repository,
        "AWS_REGION": aws_region,
        "ARCHIVE_SUBDIR": archive_subdir,
        "CONTEXT_ARTIFACT": context_artifact,
        "CONTEXT_ARTIFACT_ID": context_artifact_id,
        "DOCKERFILE": dockerfile,
        "CONTEXT": context,
        "CACHE_SCOPE": cache_scope,
        "CACHE_MODE": cache_mode,
        "SESSION_PREFIX": session_prefix,
        "RUNNER_TEMP": tmpdir,
        "GITHUB_OUTPUT": output_file,
    }

    return subprocess.run(
        ["bash", "-c", script],
        capture_output=True, text=True, cwd=repo_dir, env=env,
    )


# ---------------------------------------------------------------------------
# Run the verify script in isolation
# ---------------------------------------------------------------------------

def run_verify(*, artifact_dir: str, dockerfile: str = "Dockerfile",
               script: str) -> subprocess.CompletedProcess:
    env = {
        "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
        "ARTIFACT_DIR": artifact_dir,
        "DOCKERFILE": dockerfile,
    }
    return subprocess.run(
        ["bash", "-c", script],
        capture_output=True, text=True, env=env,
    )


# ---------------------------------------------------------------------------
# Test cases
# ---------------------------------------------------------------------------

def test_all(meta_script: str, verify_script: str) -> tuple[int, int]:
    passed = 0
    failed = 0

    def ok(name: str, cond: bool, detail: str = ""):
        nonlocal passed, failed
        if cond:
            passed += 1
            print(f"  PASS: {name}")
        else:
            failed += 1
            print(f"  FAIL: {name}{f' — {detail}' if detail else ''}")

    # 1. Default repo-checkout caller
    with tempfile.TemporaryDirectory() as td:
        r = run_meta(tmpdir=td, context=".", dockerfile="Dockerfile",
                     context_artifact="", archive_subdir="", script=meta_script)
        ok("default caller succeeds", r.returncode == 0, r.stderr)
        outputs = parse_github_output(os.path.join(td, "github_output"))
        ok("default: short_sha is 12 hex", bool(re.fullmatch(r"[0-9a-f]{12}", outputs.get("short_sha", ""))),
           f"got {outputs.get('short_sha')}")
        ok("default: cache_scope", outputs.get("cache_scope") == "ember-test-arm64",
           f"got {outputs.get('cache_scope')}")
        ok("default: build_context=.", outputs.get("build_context") == ".",
           f"got {outputs.get('build_context')}")
        ok("default: build_file=Dockerfile", outputs.get("build_file") == "Dockerfile",
           f"got {outputs.get('build_file')}")
        ok("default: no artifact_dir", "artifact_dir" not in outputs,
           f"got {outputs.get('artifact_dir')}")

    # 2. archive_subdir caller
    with tempfile.TemporaryDirectory() as td:
        r = run_meta(tmpdir=td, archive_subdir="adapter",
                     dockerfile="deploy/images/Dockerfile",
                     context_artifact="", script=meta_script)
        ok("archive_subdir caller succeeds", r.returncode == 0, r.stderr)
        outputs = parse_github_output(os.path.join(td, "github_output"))
        ok("archive_subdir: short_sha is 12 hex",
           bool(re.fullmatch(r"[0-9a-f]{12}", outputs.get("short_sha", ""))),
           f"got {outputs.get('short_sha')}")
        ok("archive_subdir: cache_scope", outputs.get("cache_scope") == "ember-test-arm64",
           f"got {outputs.get('cache_scope')}")
        expected_ctx = os.path.join(td, "oci-ctx-adapter")
        ok("archive_subdir: build_context",
           outputs.get("build_context") == expected_ctx,
           f"got {outputs.get('build_context')}")
        ok("archive_subdir: build_file",
           outputs.get("build_file") == os.path.join(expected_ctx, "Dockerfile"),
           f"got {outputs.get('build_file')}")
        ok("archive_subdir: adapter.tar exists",
           os.path.isfile(os.path.join(expected_ctx, "adapter.tar")),
           f"checked {expected_ctx}/adapter.tar")
        ok("archive_subdir: Dockerfile exists",
           os.path.isfile(os.path.join(expected_ctx, "Dockerfile")),
           f"checked {expected_ctx}/Dockerfile")
        ok("archive_subdir: no artifact_dir", "artifact_dir" not in outputs,
           f"got {outputs.get('artifact_dir')}")

    # 3. Valid context_artifact (example-app mcp-github style)
    with tempfile.TemporaryDirectory() as td:
        # Pre-populate a stale file inside the artifact dir to verify meta wipes it
        stale_dir = os.path.join(td, "oci-ctx-artifact")
        os.makedirs(stale_dir, exist_ok=True)
        Path(os.path.join(stale_dir, "stale.txt")).write_text("leftover")

        r = run_meta(tmpdir=td,
                     repository="ember/ember-mcp-github",
                     cache_scope="ember/ember-mcp-github",
                     session_prefix="example-app-mcp-github",
                     context_artifact="mcp-github-ctx",
                     dockerfile="Dockerfile", script=meta_script)
        ok("context_artifact meta validation passes", r.returncode == 0, r.stderr)
        outputs = parse_github_output(os.path.join(td, "github_output"))
        ok("context_artifact: short_sha is 12 hex",
           bool(re.fullmatch(r"[0-9a-f]{12}", outputs.get("short_sha", ""))),
           f"got {outputs.get('short_sha')}")
        ok("context_artifact: cache_scope",
           outputs.get("cache_scope") == "ember-ember-mcp-github-arm64",
           f"got {outputs.get('cache_scope')}")
        artifact_dir = outputs.get("artifact_dir", "")
        ok("context_artifact: artifact_dir present and exact",
           artifact_dir == os.path.join(td, "oci-ctx-artifact"),
           f"got {artifact_dir}")
        ok("context_artifact: build_context matches artifact_dir",
           outputs.get("build_context") == artifact_dir,
           f"got {outputs.get('build_context')}")
        ok("context_artifact: build_file",
           outputs.get("build_file") == os.path.join(artifact_dir, "Dockerfile"),
           f"got {outputs.get('build_file')}")
        # Verify stale file was wiped by rm -rf + mkdir -p
        ok("context_artifact: stale file wiped",
           not os.path.exists(os.path.join(artifact_dir, "stale.txt")),
           "stale.txt still exists")

        # Now set up a real artifact dir and run verify
        os.makedirs(artifact_dir, exist_ok=True)
        Path(os.path.join(artifact_dir, "Dockerfile")).write_text("FROM scratch\n")
        Path(os.path.join(artifact_dir, "github-mcp-server.tar")).write_text("tar")
        ca_dir = os.path.join(artifact_dir, "ca-wrapper")
        os.makedirs(ca_dir, exist_ok=True)
        Path(os.path.join(ca_dir, "main.go")).write_text("package main\n")
        rv = run_verify(artifact_dir=artifact_dir, dockerfile="Dockerfile",
                        script=verify_script)
        ok("context_artifact verify passes (mcp-github)", rv.returncode == 0, rv.stderr)

    # 4. Valid context_artifact with nested dockerfile
    with tempfile.TemporaryDirectory() as td:
        r = run_meta(tmpdir=td, context_artifact="my-ctx",
                     dockerfile="sub/Dockerfile", script=meta_script)
        ok("context_artifact with nested dockerfile meta passes", r.returncode == 0, r.stderr)
        outputs = parse_github_output(os.path.join(td, "github_output"))
        ok("nested dockerfile: short_sha is 12 hex",
           bool(re.fullmatch(r"[0-9a-f]{12}", outputs.get("short_sha", ""))),
           f"got {outputs.get('short_sha')}")
        artifact_dir = outputs.get("artifact_dir", "")
        ok("nested dockerfile: cache_scope",
           outputs.get("cache_scope") == "ember-test-arm64",
           f"got {outputs.get('cache_scope')}")
        ok("nested dockerfile: build_context matches artifact_dir",
           outputs.get("build_context") == artifact_dir,
           f"got {outputs.get('build_context')}")
        ok("nested dockerfile: build_file",
           outputs.get("build_file") == os.path.join(artifact_dir, "sub", "Dockerfile"),
           f"got {outputs.get('build_file')}")
        os.makedirs(os.path.join(artifact_dir, "sub"), exist_ok=True)
        Path(os.path.join(artifact_dir, "sub", "Dockerfile")).write_text("FROM scratch\n")
        rv = run_verify(artifact_dir=artifact_dir, dockerfile="sub/Dockerfile",
                        script=verify_script)
        ok("context_artifact with nested dockerfile verify passes", rv.returncode == 0, rv.stderr)

    # 5. Reject context_artifact + archive_subdir
    with tempfile.TemporaryDirectory() as td:
        r = run_meta(tmpdir=td, context_artifact="ctx", archive_subdir="sub",
                     dockerfile="Dockerfile", script=meta_script)
        ok("reject context_artifact + archive_subdir", r.returncode != 0,
           f"exit={r.returncode}")

    # 6. Reject context_artifact + custom context
    with tempfile.TemporaryDirectory() as td:
        r = run_meta(tmpdir=td, context_artifact="ctx", context="src",
                     dockerfile="Dockerfile", script=meta_script)
        ok("reject context_artifact + custom context", r.returncode != 0,
           f"exit={r.returncode}")

    # 7. Reject invalid context_artifact names
    invalid_names = [
        ("../evil", "traversal"),
        ("a/b", "slash"),
        ("-bad", "leading dash"),
        (".hidden", "leading dot"),
        ("foo..bar", "double dot"),
        ("a" * 129, ">128 chars"),
        ("$(echo hi)", "shell metachar"),
    ]
    for name, reason in invalid_names:
        with tempfile.TemporaryDirectory() as td:
            r = run_meta(tmpdir=td, context_artifact=name,
                         dockerfile="Dockerfile", script=meta_script)
            ok(f"reject invalid artifact name ({reason})", r.returncode != 0,
               f"exit={r.returncode}")

    # 8. Reject absolute or traversing dockerfile with context_artifact
    bad_dockerfiles = [
        ("/etc/passwd", "absolute"),
        ("../Dockerfile", "parent traversal"),
        ("sub/../../Dockerfile", "nested traversal"),
        (".", "bare dot"),
    ]
    for df, reason in bad_dockerfiles:
        with tempfile.TemporaryDirectory() as td:
            r = run_meta(tmpdir=td, context_artifact="ctx",
                         dockerfile=df, script=meta_script)
            ok(f"reject bad dockerfile with artifact ({reason})",
               r.returncode != 0, f"exit={r.returncode}")

    # 9. Reject empty downloaded artifact directory
    with tempfile.TemporaryDirectory() as td:
        artifact_dir = os.path.join(td, "empty-artifact")
        os.makedirs(artifact_dir)
        rv = run_verify(artifact_dir=artifact_dir, dockerfile="Dockerfile",
                        script=verify_script)
        ok("reject empty artifact dir", rv.returncode != 0,
           f"exit={rv.returncode}")

    # 10. Reject missing Dockerfile inside artifact
    with tempfile.TemporaryDirectory() as td:
        artifact_dir = os.path.join(td, "no-dockerfile")
        os.makedirs(artifact_dir)
        Path(os.path.join(artifact_dir, "data.tar")).write_text("tar")
        rv = run_verify(artifact_dir=artifact_dir, dockerfile="Dockerfile",
                        script=verify_script)
        combined = (rv.stdout or "") + (rv.stderr or "")
        ok("reject missing dockerfile in artifact",
           rv.returncode != 0
           and "::error::dockerfile not found" in combined
           and "Traceback" not in combined,
           f"exit={rv.returncode}")

    # 11. Reject Dockerfile that is a directory
    with tempfile.TemporaryDirectory() as td:
        artifact_dir = os.path.join(td, "df-is-dir")
        os.makedirs(os.path.join(artifact_dir, "Dockerfile"))
        rv = run_verify(artifact_dir=artifact_dir, dockerfile="Dockerfile",
                        script=verify_script)
        ok("reject dockerfile that is a directory", rv.returncode != 0,
           f"exit={rv.returncode}")

    # 12. Reject Dockerfile that is a symlink
    with tempfile.TemporaryDirectory() as td:
        artifact_dir = os.path.join(td, "df-symlink")
        os.makedirs(artifact_dir)
        real_df = os.path.join(artifact_dir, "RealDockerfile")
        Path(real_df).write_text("FROM scratch\n")
        os.symlink("RealDockerfile", os.path.join(artifact_dir, "Dockerfile"))
        rv = run_verify(artifact_dir=artifact_dir, dockerfile="Dockerfile",
                        script=verify_script)
        ok("reject dockerfile that is internal symlink", rv.returncode != 0,
           f"exit={rv.returncode}")

    # 13. Reject escaping/absolute/dangling symlinks and special files
    # Escaping relative symlink — create a real file OUTSIDE artifact_dir
    with tempfile.TemporaryDirectory() as td:
        artifact_dir = os.path.join(td, "escape-rel")
        os.makedirs(artifact_dir)
        Path(os.path.join(artifact_dir, "Dockerfile")).write_text("FROM scratch\n")
        # Real file outside artifact_dir
        Path(os.path.join(td, "secret.txt")).write_text("secret")
        os.symlink("../secret.txt", os.path.join(artifact_dir, "bad"))
        rv = run_verify(artifact_dir=artifact_dir, dockerfile="Dockerfile",
                        script=verify_script)
        ok("reject escaping relative symlink", rv.returncode != 0,
           f"exit={rv.returncode}")
    # Absolute symlink
    with tempfile.TemporaryDirectory() as td:
        artifact_dir = os.path.join(td, "abs-sym")
        os.makedirs(artifact_dir)
        Path(os.path.join(artifact_dir, "Dockerfile")).write_text("FROM scratch\n")
        os.symlink("/etc/passwd", os.path.join(artifact_dir, "leaked"))
        rv = run_verify(artifact_dir=artifact_dir, dockerfile="Dockerfile",
                        script=verify_script)
        ok("reject absolute symlink in artifact", rv.returncode != 0,
           f"exit={rv.returncode}")
    # Dangling symlink
    with tempfile.TemporaryDirectory() as td:
        artifact_dir = os.path.join(td, "dangle")
        os.makedirs(artifact_dir)
        Path(os.path.join(artifact_dir, "Dockerfile")).write_text("FROM scratch\n")
        os.symlink("nonexistent", os.path.join(artifact_dir, "broken"))
        rv = run_verify(artifact_dir=artifact_dir, dockerfile="Dockerfile",
                        script=verify_script)
        ok("reject dangling symlink in artifact", rv.returncode != 0,
           f"exit={rv.returncode}")
    # FIFO (special file)
    with tempfile.TemporaryDirectory() as td:
        artifact_dir = os.path.join(td, "fifo")
        os.makedirs(artifact_dir)
        Path(os.path.join(artifact_dir, "Dockerfile")).write_text("FROM scratch\n")
        os.mkfifo(os.path.join(artifact_dir, "pipe"))
        rv = run_verify(artifact_dir=artifact_dir, dockerfile="Dockerfile",
                        script=verify_script)
        ok("reject FIFO in artifact", rv.returncode != 0,
           f"exit={rv.returncode}")

    # 14. Allow safe internal relative symlink (not Dockerfile)
    with tempfile.TemporaryDirectory() as td:
        artifact_dir = os.path.join(td, "safe-sym")
        os.makedirs(artifact_dir)
        Path(os.path.join(artifact_dir, "Dockerfile")).write_text("FROM scratch\n")
        Path(os.path.join(artifact_dir, "real.txt")).write_text("hello")
        os.symlink("real.txt", os.path.join(artifact_dir, "link.txt"))
        rv = run_verify(artifact_dir=artifact_dir, dockerfile="Dockerfile",
                        script=verify_script)
        ok("allow safe internal symlink (non-Dockerfile)", rv.returncode == 0,
           rv.stderr)

    # 15. Reject empty ARTIFACT_DIR (defense-in-depth: cannot fall back to cwd)
    with tempfile.TemporaryDirectory() as td:
        # Create a Dockerfile in cwd to prove empty ARTIFACT_DIR doesn't use it
        cwd_dir = os.path.join(td, "cwd-trap")
        os.makedirs(cwd_dir)
        Path(os.path.join(cwd_dir, "Dockerfile")).write_text("FROM scratch\n")
        env = {
            "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
            "ARTIFACT_DIR": "",
            "DOCKERFILE": "Dockerfile",
        }
        rv = subprocess.run(
            ["bash", "-c", verify_script],
            capture_output=True, text=True, env=env, cwd=cwd_dir,
        )
        ok("reject empty ARTIFACT_DIR", rv.returncode != 0,
           f"exit={rv.returncode}")

    # 16. context_artifact_id validation and mutual exclusion
    with tempfile.TemporaryDirectory() as td:
        r = run_meta(tmpdir=td, context_artifact_id="123456789", script=meta_script)
        ok("valid context_artifact_id alone succeeds", r.returncode == 0, r.stderr)
        out = parse_github_output(os.path.join(td, "github_output"))
        ok("context_artifact_id sets artifact_dir", out.get("artifact_dir") == os.path.join(td, "oci-ctx-artifact"), str(out))
    for bad_id in ("abc123", "1" * 21, "123;id"):
        with tempfile.TemporaryDirectory() as td:
            r = run_meta(tmpdir=td, context_artifact_id=bad_id, script=meta_script)
            ok(f"reject invalid context_artifact_id ({bad_id[:10]})", r.returncode != 0, f"exit={r.returncode}")
    with tempfile.TemporaryDirectory() as td:
        r = run_meta(tmpdir=td, context_artifact_id="12345", archive_subdir="sub", script=meta_script)
        ok("reject context_artifact_id + archive_subdir", r.returncode != 0, f"exit={r.returncode}")
    with tempfile.TemporaryDirectory() as td:
        r = run_meta(tmpdir=td, context_artifact_id="12345", context="./sub", script=meta_script)
        ok("reject context_artifact_id + custom context", r.returncode != 0, f"exit={r.returncode}")

    # 17. cache_mode validation and output emission
    for mode in ("min", "max"):
        with tempfile.TemporaryDirectory() as td:
            r = run_meta(tmpdir=td, cache_mode=mode, script=meta_script)
            ok(f"cache_mode={mode} succeeds", r.returncode == 0, r.stderr)
            out = parse_github_output(os.path.join(td, "github_output"))
            ok(f"cache_mode={mode} emitted", out.get("cache_mode") == mode, str(out))
    with tempfile.TemporaryDirectory() as td:
        r = run_meta(tmpdir=td, cache_mode="bogus", script=meta_script)
        ok("reject invalid cache_mode", r.returncode != 0, f"exit={r.returncode}")

    return passed, failed


def main() -> int:
    print("=== OCI workflow static invariants ===")
    doc = parse_yaml(WORKFLOW)
    static_errors = check_static_invariants(doc)
    for e in static_errors:
        print(f"  FAIL: {e}")
    if not static_errors:
        print("  OK: all static invariants verified")

    print("\n=== OCI workflow script execution tests ===")
    meta_script = extract_meta_script(doc)
    verify_script = extract_verify_script(doc)
    passed, failed = test_all(meta_script, verify_script)
    total_failed = failed + len(static_errors)

    print(f"\n{passed} passed, {total_failed} failed")
    return 1 if total_failed else 0


if __name__ == "__main__":
    sys.exit(main())
