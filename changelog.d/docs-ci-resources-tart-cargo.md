### Documentation
- `skills/ci-resources/SKILL.md`: document the operator-ruled single pristine Tart macOS OCI base (`ghcr.io/cirruslabs/macos-golden-gate-base:latest`, CoW `tart clone` only, cache-GC exemption) and require persistent Paseo terminals or detached `bgrun` for long `tart pull` downloads (#PR)
- `docs/ci-runners.md`: document resolving Cargo's shared `target-dir` (`cargo metadata` or `CARGO_TARGET_DIR=target`) in local CI substitutes (#PR)
