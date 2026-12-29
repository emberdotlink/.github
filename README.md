# emberdotlink/.github

Organization-wide community health files and shareable Renovate presets for `emberdotlink` repositories.

## Renovate presets

- `github>emberdotlink/.github` (`default.json`): baseline defaults, digest/SHA pinning, 3-day release cooldown (`timestamp-required`), weekly grouped GitHub Actions and Dockerfile updates, and security alert priority.
- `github>emberdotlink/.github:bun` (`bun.json`): Bun toolchain tracking across workflows, Dockerfiles, and `@types/bun`.
- `github>emberdotlink/.github:pulumi` (`pulumi.json`): Pulumi CLI/SDK and npm dependency grouping.
- `github>emberdotlink/.github:rust` (`rust.json`): Rust toolchain and Cargo dependency grouping.

## Reusable & Organization Workflows

- `.github/workflows/oci-arm64-smoke.yml`: Keyless native `linux/arm64` PR smoke build with read-only BuildKit GHA cache restore and optional offline non-root UID check.
- `.github/workflows/oci-arm64-ecr.yml`: Native `linux/arm64` OCI build, GitHub OIDC Amazon ECR push (`push`/`workflow_dispatch` on default branch only), configurable BuildKit `cache_mode` (`min`/`max`), and SLSA build provenance attestation.
- `.github/workflows/pr-hygiene.yml`: Read-only, zero-secret PR body and same-repo issue-link hygiene workflow for public repositories (fork-PR safe).

## Repository Checks

- `.github/workflows/check.yml`: Repo-local security gate running `zizmor` (`strict-collection`, `online-audits`) plus guardrails against `zizmor` config/ignore bypasses, `persist-credentials: true`, and unpinned `docker://` refs on `pull_request` and `merge_group`.
