#!/usr/bin/env python3
"""Run the shell steps of .github/workflows/policy-lint.yml the way GitHub Actions does.

1. Policy rules: every rule (no-ignore, checkout-credentials, docker-pin, container-pin)
   must reject a planted violation with a non-zero exit code.
2. Ref localization: only direct job-level emberdotlink/.github/.github/workflows/*.ya?ml@main
   refs (without `..`) are localized to `$/...`; step-level uses, composite actions, other
   repos, traversal paths, and non-main refs stay untouched for zizmor to reject.

Pass `--write-zizmor-fixtures <dir>` to emit the localized allow/deny fixtures and zizmor
config for end-to-end `zizmor-action` verification in check.yml.
"""

from __future__ import annotations

import argparse
import subprocess
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
WORKFLOW = ROOT / ".github" / "workflows" / "policy-lint.yml"

ZIZMOR_CONFIG = """\
rules:
  unpinned-uses:
    config:
      policies:
        "*": hash-pin
"""

BAD_RULES_WORKFLOW = (
    "# ziz" + "mor: ign" + "ore[unpinned-uses] x\n"
    "x-img: &img docker://alpine:3.20\n"
    "jobs:\n"
    "  j:\n"
    "    container: node:20\n"
    "    services: !x\n"
    "      db:\n"
    "        image: postgres:16\n"
    '      cache: ${{ fromJSON(\'{"image":"redis:7"}\') }}\n'
    "    steps:\n"
    "      - uses: *img\n"
    "        with: !x\n"
    "          !x Persist-Credentials: true\n"
)

ALLOW_WORKFLOW = """\
name: allow
on: pull_request
permissions: {}
jobs:
  ok_unquoted:
    permissions:
      contents: read
    uses: emberdotlink/.github/.github/workflows/pr-hygiene.yml@main # trailing
  ok_quoted:
    permissions:
      contents: read
    uses: "emberdotlink/.github/.github/workflows/oci-arm64-smoke.yaml@main"
"""

DENY_WORKFLOW = """\
name: deny
on: pull_request
permissions: {}
jobs:
  bad_step:
    runs-on: ubuntu-slim
    permissions:
      contents: read
    steps:
      - uses: emberdotlink/.github/.github/workflows/pr-hygiene.yml@main
  bad_action:
    permissions:
      contents: read
    uses: emberdotlink/.github/actions/demo@main
  bad_ref:
    permissions:
      contents: read
    uses: emberdotlink/.github/.github/workflows/pr-hygiene.yml@v1
  bad_repo:
    permissions:
      contents: read
    uses: emberdotlink/other/.github/workflows/pr-hygiene.yml@main
  bad_traversal:
    permissions:
      contents: read
    uses: emberdotlink/.github/.github/workflows/a..b.yml@main
"""


def extract_step(job: str, name: str) -> str:
    res = subprocess.run(
        ["yq", "-r", f'.jobs["{job}"].steps[] | select(.name == "{name}") | .run', str(WORKFLOW)],
        capture_output=True,
        text=True,
        check=True,
    )
    script = res.stdout.strip()
    if not script:
        raise RuntimeError(f"Step {job!r}/{name!r} not found or empty in {WORKFLOW}")
    return script


def run_step(job: str, name: str, cwd: Path) -> subprocess.CompletedProcess[str]:
    script = extract_step(job, name)
    return subprocess.run(["bash", "-e", "-c", script], cwd=cwd, capture_output=True, text=True)


def test_policy_rules() -> list[str]:
    failures: list[str] = []
    with tempfile.TemporaryDirectory(prefix="pl-rules-") as tmp:
        wf = Path(tmp) / ".github" / "workflows" / "bad.yml"
        wf.parent.mkdir(parents=True)
        wf.write_text(BAD_RULES_WORKFLOW, encoding="utf-8")
        res = run_step("policy-lint", "Policy rules", Path(tmp))
        out = res.stdout + res.stderr
        if res.returncode == 0:
            failures.append("Policy rules unexpectedly exited 0 on planted violations")
        for rule in ("no-ignore", "checkout-credentials", "docker-pin", "container-pin"):
            if f"title=policy-lint/{rule}::" not in out:
                failures.append(f"Policy rules did not report {rule}:\n{out}")
    return failures


def localize_fixture(target_dir: Path, filename: str, content: str) -> tuple[subprocess.CompletedProcess[str], str]:
    wf = target_dir / ".github" / "workflows" / filename
    wf.parent.mkdir(parents=True, exist_ok=True)
    wf.write_text(content, encoding="utf-8")
    res = run_step("policy-lint", "Localize first-party @main reusable workflow refs", target_dir)
    return res, wf.read_text(encoding="utf-8")


def test_localize(fixtures_dir: Path | None) -> list[str]:
    failures: list[str] = []
    if fixtures_dir is not None:
        base = fixtures_dir
        base.mkdir(parents=True, exist_ok=True)
        (base / "zizmor.yml").write_text(ZIZMOR_CONFIG, encoding="utf-8")
    else:
        tmp_obj = tempfile.TemporaryDirectory(prefix="pl-localize-")
        base = Path(tmp_obj.name)

    try:
        res_allow, allow_out = localize_fixture(base / "allow", "allow.yml", ALLOW_WORKFLOW)
        if res_allow.returncode != 0:
            failures.append(f"Localize failed on allow.yml (rc={res_allow.returncode}): {res_allow.stderr}")
        if "uses: $/.github/workflows/pr-hygiene.yml # trailing" not in allow_out:
            failures.append(f"Unquoted first-party @main ref was not localized:\n{allow_out}")
        if 'uses: "$/.github/workflows/oci-arm64-smoke.yaml"' not in allow_out:
            failures.append(f"Quoted first-party @main ref was not localized:\n{allow_out}")

        res_deny, deny_out = localize_fixture(base / "deny", "deny.yml", DENY_WORKFLOW)
        if res_deny.returncode != 0:
            failures.append(f"Localize failed on deny.yml (rc={res_deny.returncode}): {res_deny.stderr}")
        if deny_out != DENY_WORKFLOW:
            failures.append(f"Non-allowlisted ref was unexpectedly rewritten:\n{deny_out}")
    finally:
        if fixtures_dir is None:
            tmp_obj.cleanup()
    return failures


def main() -> int:
    parser = argparse.ArgumentParser(description="Test policy-lint.yml rules and @main localization")
    parser.add_argument("--write-zizmor-fixtures", type=Path, default=None, help="Directory to write localized fixtures and zizmor.yml")
    args = parser.parse_args()

    failures = test_policy_rules() + test_localize(args.write_zizmor_fixtures)
    if failures:
        for f in failures:
            print(f"FAIL: {f}", file=sys.stderr)
        return 1
    print("test_policy_lint: PASS (policy rules + @main localization)")
    return 0


if __name__ == "__main__":
    sys.exit(main())
