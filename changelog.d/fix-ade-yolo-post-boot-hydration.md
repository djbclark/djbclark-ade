### Fixed

- Hardened `plugins/ade-yolo` against post-boot Paseo `v0.18.1` provider catalog hydration races by adding a bounded `"loading"` retry in `nativeEvidence` and allowing verified stamped resumes for source-backed providers (`YOLO_BY_PROVIDER` with matching `currentModeId`) and `UNATTENDED_BY_CONSTRUCTION` (`pi`) while keeping `agent.create.before`, mode drift, disabled/errored catalogs, and non-allowlisted providers fail-closed. (#1051)
