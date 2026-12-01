#!/usr/bin/env python3
"""Execute one bounded wake pass for a single role under admission.lock."""
from __future__ import annotations

import argparse
import json
from pathlib import Path
import sys


def _coord():
    """Load sibling ade_coord.py from trusted path."""
    import importlib.util

    path = Path(__file__).resolve().with_name("ade_coord.py")
    name = "ade_coord"
    found = sys.modules.get(name)
    if found is not None and Path(found.__file__).resolve() == path:
        return found
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    try:
        spec.loader.exec_module(module)
    except Exception:
        sys.modules.pop(name, None)
        raise
    return module


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--role", required=True)
    args = parser.parse_args()
    coord = _coord()
    try:
        cfg = coord.config()
        if not cfg or args.role not in cfg.get("roles", {}):
            raise coord.CoordinationError("ROLE_NOT_ENROLLED")
        wake_mod = coord._sibling("ade_coord_wake")
        res = wake_mod.wake(cfg, args.role)
        if res.get("status") == "deferred-busy":
            try:
                cur = coord.call("role get", {"role_id": args.role}, cfg=cfg)
                res = {**res, "owner_agent": cur["record"]["owner"]["agent"]}
            except Exception:  # noqa: BLE001 - the owner lookup is an optional annotation of the result
                pass
        print(json.dumps({"ok": True, "result": res}))
        return 0
    except Exception as error:  # noqa: BLE001 - CLI boundary: every failure becomes an opaque JSON error code, never a traceback
        code = str(error) if isinstance(error, coord.CoordinationError) else "UNKNOWN"
        print(json.dumps({"ok": False, "error": {"code": code}}))
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
