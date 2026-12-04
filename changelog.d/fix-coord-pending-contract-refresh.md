### Fixed

- An acknowledged enrolled self-handoff can retry after a daemon upgrade when
  the replacement provider retirement contract matches independently verified
  evidence. The retry requires the original active role snapshot and checkpoint
  and only refreshes a pending attempt before retirement begins. (#1280)
