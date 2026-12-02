### Fixed

- Drop retired coordination roles' aliases and worker assignments from the local registry projection and allow revoking their existing broker bindings. (#PR)
- Prune superseded coordination runtime releases while keeping the active, rollback, and live releases. (#PR)
- Cover coordination wake escalation and registry retry recovery, and align configured Python interpreter trust checks. (#PR)
