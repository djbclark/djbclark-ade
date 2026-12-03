### Added

- Added the `vm-and-containers` hub skill plus dedicated `kiri`, `tart`, and `apple-container` operational skills (covering Kiri domain port safety on `8180`/`4432` vs Caddy `80`/`443`, `KIRI_HOST_LOOPBACK=off`, `TART_NO_AUTO_PRUNE=1` CoW cloning, `bgrun-container-guard`, Tailscale `vmnet` route repair, `vmnet` bridge ordering, and remote `hyades-podman` routing) (#1260)

### Changed

- Refocused `ci-resources` on CI runner selection (`docs/ci-runners.md`, WarpBuild fallback, execution verification) with cross-links to `vm-and-containers`, `kiri`, `tart`, and `apple-container` (#1260)
