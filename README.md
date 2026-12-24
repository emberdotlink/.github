# emberdotlink/.github

Organization-wide community health files and shareable Renovate presets for `emberdotlink` repositories.

## Renovate presets

- `github>emberdotlink/.github` (`default.json`): baseline defaults, digest/SHA pinning, 3-day release cooldown (`timestamp-required`), weekly grouped GitHub Actions and Dockerfile updates, and security alert priority.
- `github>emberdotlink/.github:bun` (`bun.json`): Bun toolchain tracking across workflows, Dockerfiles, and `@types/bun`.
- `github>emberdotlink/.github:pulumi` (`pulumi.json`): Pulumi CLI/SDK and npm dependency grouping.
- `github>emberdotlink/.github:rust` (`rust.json`): Rust toolchain and Cargo dependency grouping.
