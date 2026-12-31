#!/usr/bin/env python3
"""Test policy-lint.yml shell steps and optionally emit zizmor fixtures."""

import re
import subprocess
import sys
import tempfile
from pathlib import Path

WORKFLOW = Path(__file__).resolve().parent.parent / ".github" / "workflows" / "policy-lint.yml"

BAD_RULES = (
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

ALLOW = """\
name: allow
on: pull_request
permissions: {}
jobs:
  ok_unquoted:
    uses: emberdotlink/.github/.github/workflows/pr-hygiene.yml@main # trailing
  ok_quoted:
    uses: "emberdotlink/.github/.github/workflows/oci-arm64-smoke.yaml@main"
"""

DENY = """\
jobs:
  bad_step:
    steps:
      - uses: emberdotlink/.github/.github/workflows/pr-hygiene.yml@main
  bad_action:
    uses: emberdotlink/.github/actions/demo@main
  bad_ref:
    uses: emberdotlink/.github/.github/workflows/pr-hygiene.yml@v1
  bad_repo:
    uses: emberdotlink/other/.github/workflows/pr-hygiene.yml@main
  bad_traversal:
    uses: emberdotlink/.github/.github/workflows/a..b.yml@main
"""


def step_run(name: str) -> str:
    res = subprocess.run(
        ["yq", "-r", f'.jobs["policy-lint"].steps[] | select(.name == "{name}") | .run', str(WORKFLOW)],
        capture_output=True, text=True, check=True,
    )
    assert res.stdout.strip(), f"Step {name!r} not found in {WORKFLOW}"
    return res.stdout


def run_step(name: str, cwd: Path) -> subprocess.CompletedProcess:
    return subprocess.run(["bash", "-e", "-c", step_run(name)], cwd=cwd, capture_output=True, text=True)


def write_wf(root: Path, name: str, content: str) -> Path:
    wf = root / ".github" / "workflows" / name
    wf.parent.mkdir(parents=True, exist_ok=True)
    wf.write_text(content, encoding="utf-8")
    return wf


def main() -> None:
    with tempfile.TemporaryDirectory(prefix="policy-lint-test-") as tmp:
        base = Path(sys.argv[1]) if len(sys.argv) > 1 else Path(tmp)

        # 1. Policy rules must fire on all 4 rules (and all 3 container/services targets).
        rules_dir = Path(tmp) / "rules"
        write_wf(rules_dir, "bad.yml", BAD_RULES)
        res = run_step("Policy rules", rules_dir)
        out = res.stdout + res.stderr
        assert res.returncode != 0, f"Policy rules unexpectedly passed:\n{out}"
        for rule in ("no-ignore", "checkout-credentials", "docker-pin", "container-pin"):
            assert f"title=policy-lint/{rule}::" in out, f"Missing {rule}:\n{out}"
        for line in (5, 8, 9):
            assert f"line={line}\n" in out, f"Missing container-pin line={line}:\n{out}"

        # 2. Localize allows direct job-level @main reusable workflows and rejects bypasses.
        write_wf(base / "raw", "allow.yml", ALLOW)
        allow_wf = write_wf(base / "allow", "allow.yml", ALLOW)
        res = run_step("Localize first-party @main reusable workflow refs", base / "allow")
        assert res.returncode == 0, res.stderr
        allow_out = allow_wf.read_text(encoding="utf-8")
        assert "uses: $/.github/workflows/pr-hygiene.yml # trailing" in allow_out, allow_out
        assert 'uses: "$/.github/workflows/oci-arm64-smoke.yaml"' in allow_out, allow_out

        deny_wf = write_wf(Path(tmp) / "deny", "deny.yml", DENY)
        res = run_step("Localize first-party @main reusable workflow refs", Path(tmp) / "deny")
        assert res.returncode == 0, res.stderr
        assert deny_wf.read_text(encoding="utf-8") == DENY, deny_wf.read_text(encoding="utf-8")

        # 3. Extract authoritative zizmor.yml from policy-lint.yml for check.yml.
        m = re.search(r"cat <<'EOF' > \"\$RUNNER_TEMP/zizmor\.yml\"\n(.*?)\nEOF", step_run("Stage raw workflow, action and Dependabot blobs"), re.S)
        assert m, "zizmor.yml heredoc not found in Stage step"
        (base / "zizmor.yml").write_text(m.group(1) + "\n", encoding="utf-8")

    print("test_policy_lint: PASS")


if __name__ == "__main__":
    main()
