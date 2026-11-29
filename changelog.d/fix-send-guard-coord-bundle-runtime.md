### Fixed

- The archived-send guard's enrolled-role lookup now runs the coordination CLI from the installed coord bundle (`~/.local/share/djbclark-ade/coord/current`, or `$ADE_COORD_BUNDLE_ROOT`) when the calling checkout has no `lib/ade-coord/node_modules`, instead of refusing every send to an enrolled owner; failed lookups still refuse. (#1081)
