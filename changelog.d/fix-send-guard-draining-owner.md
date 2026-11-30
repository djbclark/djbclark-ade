### Fixed
- The archived-send guard now lets a message reach the owner of a `draining` coordination role (new `ade_coord.message_owner`), so a lead can tell a drained owner to archive; any other non-active state still fails closed, and `current_role` keeps its active-only contract for lead succession and `ade-revive` (#1089).
