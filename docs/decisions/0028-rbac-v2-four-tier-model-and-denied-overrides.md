# ADR-0028: RBAC v2 4-Tier Role Model, `denied_permissions` & Multi-Server Invites

**Status**: Accepted (Implemented)  
**Date**: 2026-11-26  
**Author**: Project Owner  

## Context

The initial RBAC/ABAC implementation ([ADR-0005](0005-jwt-rs256-auth.md)) lacked a clean separation between instance owners, instance administrators, per-server administrators, and read-only viewers, and had no mechanism to subtract specific capabilities from a user's base role or grant access to multiple servers in a single invite.

## Decision

Adopt **RBAC v2** enforced across all live HTTP routes via a single route-permission contract:

1. **Canonical 4-Tier Role Hierarchy**: Standardize roles in Alembic migration `b1e2100000035` (`b1e2100000035_rbac_v2_overrides_and_multi_server_invites.py`) into `owner`, `admin`, `server_admin`, and `viewer`.
2. **Per-User Permission Overrides & All-Servers Toggle**: Support explicit `denied_permissions` overrides and an all-servers access toggle so administrators can grant broad access while revoking sensitive actions per user (`update_user_access.py`, `access_policy.py`, `permissions.py`).
3. **Multi-Server Invites**: Extend invite records (`create_invite.py`, `accept_invite.py`) so an invite token can assign a user to multiple servers atomically on registration.
4. **CI-Enforced Route Contract**: Validate every live FastAPI route 1:1 against `contracts/permissions.yaml` via `scripts/check-route-contract` (219/219 routes in `v0.1.0`).

## Consequences

- **Positive**: Least-privilege delegation for multi-admin hosts, zero unguarded endpoints (CI fails if any route is missing from `contracts/permissions.yaml`), and streamlined onboarding via multi-server invites.
- **Trade-off**: Adding or modifying any API route requires updating `contracts/permissions.yaml` in the same change.

## Verified References

- Commit `2f3bad5` (`fix: harden RBAC v2, security red-team remediations, restore safety, and UX polish`)
- Alembic migration `backend/alembic/versions/b1e2100000035_rbac_v2_overrides_and_multi_server_invites.py`
- `backend/app/modules/auth/application/access_policy.py`, `backend/app/modules/auth/infrastructure/permissions.py`, `contracts/permissions.yaml`, `scripts/check-route-contract`
