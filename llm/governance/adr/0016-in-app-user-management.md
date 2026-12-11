---
title: "ADR-0016: In-app user management replaces the hand-kept staging IAP allowlist"
nav_exclude: true
---

# ADR-0016: In-app user management replaces the hand-kept staging IAP allowlist

Status: Proposed
Date: 2026-12-09

Amends [ADR-0012](0012-staging-google-sign-in-iap.md). ADR-0012's transport
(IAP on the UI Cloud Run service, server-side proxy, verified assertion as
`decided_by`) is unchanged. This ADR moves *authorisation* from a Terraform IAM
allowlist into the application.

## Context

ADR-0012 put a per-service IAP IAM allowlist in Terraform. Adding or removing a
tester is a tfvars edit plus an `apply`, so every membership change is an
infrastructure change owned by the repository owner. That has three costs:

1. A tester cannot be invited without a Terraform PR and an owner apply.
2. There are no roles: an allowlisted human can approve review items, decide
   research gates and start paid workflows.
3. The allowlist is an all-or-nothing gate; there is no way to ask for access
   from inside the product.

The owner decided on 2026-12-09: **Google sign-in + in-app users**. IAP stays
the authentication layer — any Google account may authenticate — and the
application decides who is authorised and with which role.

## Decision

1. **IAP remains the authentication layer.** The UI service stays IAP-enabled.
   A signed-in user reaches the API through the existing server-side proxy, and
   the API still verifies the IAP assertion itself (ADR-0012). No password, no
   shared user id, no unsigned header.

2. **Authorisation lives in the application.** Two application-namespace node
   types in the existing Neo4j database (never the canonical graph, never a
   KGCS candidate) hold the state:
   - `App__User {email, role, status, created_at, created_by, updated_at, updated_by}`
   - `App__AccessRequest {id, email, requested_at, note, status, decided_by, decided_at, role_granted}`
   - `App__UserAudit {id, actor, action, email, before, after, at, source}` —
     append-only, the same shape as `:Canon__ReviewDecision`.

   `email` is normalised (trimmed, lower-cased) and unique. There is at most one
   `pending` access request per email. Every change appends an audit record.

   Roles are ordered `viewer < reviewer < admin`:
   - **viewer** — every read.
   - **reviewer** — viewer plus review approvals, research-gate decisions and
     starting/retrying/cancelling workflows.
   - **admin** — reviewer plus user management.

3. **`current_user` resolves `(email, role)` and fails closed.** A verified IAP
   identity with no active `AppUser` gets `403` with the machine-readable code
   `not_authorised`, except on the access-request and self endpoints. If the
   user store is unreachable the API returns `503`; it never falls open. An
   admin cannot demote or disable themselves, and the last active admin cannot
   be removed or demoted (`409`). `AUTH_MODE=dev` keeps working: `X-User-ID`
   maps to a dev admin.

4. **Bootstrap is data, not a committed email list.** A Terraform variable
   `app_admin_bootstrap` (list of emails, default empty) is passed to the API as
   an environment variable. On startup the API ensures each listed email exists
   as an active admin, idempotently, audited with source `bootstrap`. It never
   demotes an existing admin. Staging derives the bootstrap set from the emails
   already public in `app_allowed_members` (first entry admin, the rest
   reviewer) and always seeds the post-deploy test service account as a
   `reviewer`; no new personal email is committed.

5. **The IAP allowlist becomes reversible and optional.** A new Terraform
   variable `app_open_sign_in` (bool, default `false`) grants
   `roles/iap.httpsResourceAccessor` to `allAuthenticatedUsers` instead of the
   per-email `app_allowed_members` list. When it is `false`, the per-email
   binding is used exactly as before, so the change is reversible. Google's IAP
   documentation states that `allAuthenticatedUsers` grants access to "anyone
   who is authenticated with a Google account or a service account":
   <https://cloud.google.com/iap/docs/managing-access#public_access>. IAP still
   authenticates every request; the app decides authorisation.

6. **Deployment order is safe.** The bootstrap env arrives with an owner-
   approved Terraform apply that can take days, so it is applied **before** the
   code: the apply runs from the PR branch while the API still serves the master
   image (the API service image is in Terraform `ignore_changes`,
   `infra/main.tf:823`). Sign-in stays closed (`app_open_sign_in = false`), so
   that apply destroys zero per-email IAP bindings. The code then merges and
   seeds the users at startup. If the code deploys before the env apply, an
   empty store with no bootstrap source returns
   `503 authorisation_not_bootstrapped` (a deploy problem, shown by `/ready` as
   `authorisation_bootstrapped: false`), never a silent per-user `403`. Opening
   sign-in is a separate one-line follow-up after the users exist. The runbook
   records this order.

7. **Approvals are human decisions.** Every rule in the route table carries an
   explicit `human_required` marker. Review decisions (`decided_by`), research
   gates, workflow checkpoint decisions, gate-step retries, and all of
   `/api/admin/**` and access-request approve/deny are `human_required`: a
   machine caller is refused with `403 human_required` whatever its role. A
   machine caller defaults to `viewer` and may use only the reviewed,
   explicitly-listed `MACHINE_ALLOWED_ROUTES` mutating set.

### Endpoints

- `GET /api/me` — verified email, resolved role/status, whether authorised.
- `POST /api/access-requests` — a signed-in, unauthorised user asks for access;
  repeat calls return the existing pending request.
- Admin only: `GET/POST /api/admin/users`,
  `PATCH /api/admin/users/{email}`, `GET /api/admin/access-requests`,
  `POST /api/admin/access-requests/{id}/approve|deny`.

## Alternatives Considered

### Identity Platform with GitHub/Microsoft providers

Rejected by the owner. It needs human-handled OAuth client secrets for each
provider; the deploy identity cannot create them, and it would replace a working
Google sign-in with more moving parts.

### A Google Group allowlist (IAP group membership)

Rejected by the owner. A group has no roles, so every member can do every
action; and VT may block adding Gmail members to a group.

### Keep the Terraform allowlist and add roles in Terraform

Rejected. It does not remove the "adding a tester is an infra change" problem and
puts per-person roles in version control without an audit trail in the product.

## Consequences

### Positive

- Adding, removing or re-roled tester is an admin action on a page, recorded in
  an append-only audit trail.
- Roles are enforced server-side, not only in the UI.
- The IAP change is reversible with one boolean.
- No personal email is committed; bootstrap reads the already-public list.

### Negative / Tradeoffs

- A new application data surface in Neo4j that must be schema-managed and
  tested.
- With `allAuthenticatedUsers`, any Google account can *authenticate*; the app
  is the only authorisation boundary, so a bug in the user store is a security
  bug. The API therefore fails closed (`503`) when the store is unreachable.
- The machine-caller path (a Cloud Run IAM-authenticated service with no IAP
  assertion) defaults to `viewer`; its only mutating access is the explicit
  `MACHINE_ALLOWED_ROUTES` set for calls those jobs actually make today. It is
  refused every `human_required` route with `403 human_required` whatever its
  role, and is never granted user management.

## Impacted Areas

- [x] Security/privacy
- [x] Integrations
- [x] Implementation
- [x] Operations

## Related Documents

- ADR-0012 (staging Google sign-in via IAP)
- `llm/features/in-app-users.md`
- `docs/operations/adding-a-tester.md`
- `infra/main.tf`, `packages/api/src/agentic_kg_api/dependencies.py`,
  `packages/core/src/agentic_kg/app_users.py`
