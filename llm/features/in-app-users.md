# Feature: In-app user management (roles, access requests, admin page)

Last updated: 2026-12-09
Status: SPECIFIED
Owner decision: 2026-12-09 — "Google sign-in + in-app users".
ADR: [`llm/governance/adr/0016-in-app-user-management.md`](../governance/adr/0016-in-app-user-management.md)

## Problem

Staging sign-in is IAP (ADR-0012). Who may use the app is a per-email IAM
allowlist in Terraform, so adding a tester is an infrastructure change owned by
the owner, there are no roles, and there is no way to ask for access from inside
the product. The owner wants Google sign-in with **any** Google account allowed
to authenticate, and the **application** to decide who is authorised and with
which role.

## Goal

Replace the hand-kept staging allowlist with in-app user management:

- IAP stays the authentication layer.
- The application owns authorisation (roles) and records an audit trail.
- Adding/removing a tester is an admin action, not a Terraform change.
- No personal email address is committed to the public repository.

## Data model (application namespace)

All three node types live in the existing Neo4j database but are application
state, never canonical graph content and never a KGCS candidate.

| Node | Properties |
|---|---|
| `App__User` | `email` (normalised lower-case, unique), `role` ∈ `viewer\|reviewer\|admin`, `status` ∈ `active\|disabled`, `created_at`, `created_by`, `updated_at`, `updated_by` |
| `App__AccessRequest` | `id`, `email`, `requested_at`, `note` (≤ 500 chars), `status` ∈ `pending\|approved\|denied`, `decided_by`, `decided_at`, `role_granted` |
| `App__UserAudit` | `id`, `actor`, `action`, `email`, `before` (JSON), `after` (JSON), `at`, `source` |

Rules:

- Email normalisation: trim, lower-case; uniqueness constraint on `App__User.email`.
- At most one `pending` `App__AccessRequest` per email.
- Every change appends a `App__UserAudit` record (append-only, like
  `:Canon__ReviewDecision`).
- Schema change goes through the existing `SchemaManager` with a version bump.

## Roles and route mapping

`viewer < reviewer < admin`. Enforcement is server-side; the UI only hides
actions.

| Role | Capability |
|---|---|
| viewer | every read (GET) |
| reviewer | viewer + review approvals, research-gate decisions, start/retry/cancel workflows, extraction/ingest, content edits |
| admin | reviewer + `/api/admin/*` user management |

Mutating-route mapping (method + path template → minimum role):

| Method | Path | Role |
|---|---|---|
| POST | `/api/search` | viewer |
| POST | `/api/extract`, `/api/extract/batch` | reviewer |
| POST | `/api/ingest` | reviewer |
| PUT/DELETE | `/api/problems/{problem_id}` | reviewer |
| POST | `/api/concepts`, `/api/concepts/{concept_id}/link-paper`, `/api/concepts/{concept_id}/problems` | reviewer |
| POST/DELETE | `/api/methods`, `/api/methods/{method_id}/link-paper`, `/api/methods/{method_id}` | reviewer |
| POST/DELETE | `/api/models`, `/api/models/{model_id}/link-paper`, `/api/models/{model_id}` | reviewer |
| POST | `/api/topics/{topic_id}/assign` | reviewer |
| POST | `/api/review/{item_id}` | reviewer |
| POST | `/api/reviews/{review_id}/assign\|unassign\|resolve` | reviewer |
| POST | `/api/research/gates/{cycle_id}/{workflow_run_id}` | reviewer |
| POST | `/api/agents/workflows` | reviewer |
| POST | `/api/agents/workflows/{run_id}/checkpoints/{checkpoint_type}` | reviewer |
| POST | `/api/agents/workflows/{run_id}/evaluation/retry`, `/retry` | reviewer |
| DELETE | `/api/agents/workflows/{run_id}` | reviewer |
| POST | `/api/access-requests` | any signed-in identity (unauthorised allowed) |
| GET/POST/PATCH | `/api/admin/users*`, `/api/admin/access-requests*` | admin |

`GET` routes are viewer unless they are public (`/health`, `/ready`, `/`,
`/api/auth/check`, `GET /api/auth/me`, `GET /api/me`, `POST /api/access-requests`).
The route table is the single source; a test enumerates the FastAPI app and
fails if a route has no rule.

Every rule also carries an explicit `human_required` marker. Routes that
record or apply a human decision (`decided_by`, review approve/reject/resolve/
assign, research gates, workflow checkpoint decisions, a gate-step retry) and
everything under `/api/admin/**` and access-request approve/deny are
`human_required`. A machine caller is refused such a route with
`403 human_required`, whatever its role. A machine caller is a viewer by
default and may use only the reviewed `MACHINE_ALLOWED_ROUTES` mutating set
(today `POST /api/search`, `POST /api/agents/workflows`,
`DELETE /api/agents/workflows/{run_id}`); every other mutating route is refused.

## Acceptance criteria

- **AC-1** `AppUser`, `AccessRequest` and an append-only audit record exist in
  the application namespace, with an email uniqueness constraint and a schema
  version bump applied by `SchemaManager`.
- **AC-2** `current_user` returns `(email, role)`. A verified IAP identity with
  no active `AppUser` gets `403` with `detail.code = "not_authorised"` on every
  route except `GET /api/me`, `GET /api/auth/me` and `POST /api/access-requests`.
- **AC-3** Role rules are enforced server-side for every route; viewers cannot
  mutate, reviewers cannot manage users, admins can do both.
- **AC-4** `POST /api/access-requests` is idempotent per email (repeat returns
  the existing pending request) and rejects an already-active user.
- **AC-5** Admin endpoints list/add/update users and list/approve/deny access
  requests. An admin cannot demote or disable themselves; the last active admin
  cannot be removed or demoted (`409`).
- **AC-6** If the user store is unreachable the API returns `503` on routes that
  need it; it never allows.
- **AC-7** Bootstrap from `app_admin_bootstrap` / `app_bootstrap_reviewers` is
  idempotent, audited with source `bootstrap`, and never demotes an existing
  admin. The post-deploy test service account is seeded as an active reviewer.
- **AC-8** `AUTH_MODE=dev` keeps working: `X-User-ID` maps to a dev admin.
- **AC-9** Terraform variable `app_open_sign_in` (default false) switches the
  IAP grant between per-email `app_allowed_members` and
  `allAuthenticatedUsers`; the per-email path still works when false. Staging
  keeps it **false** in this change and bootstraps from the already-public
  `app_allowed_members`; opening sign-in is a separate one-line follow-up PR
  after the users exist, so this change's plan destroys zero per-email IAP
  bindings.
- **AC-10** UI: a "Request access" page for a signed-in but unauthorised Google
  account; an admin "Users" page (list/add/role/disable + pending requests);
  the sidebar shows the signed-in email and role and hides actions the role
  cannot perform.
- **AC-11** `docs/operations/adding-a-tester.md` makes the normal case an admin
  action, and keeps the one-time owner OAuth-consent step (External audience /
  Test users) with a note that it has no Terraform resource.
- **AC-12** Tests: real-shaped IAP assertions through the API (locally generated
  ES256 keys); a generated route × role matrix; last-admin and self-demotion
  guards; one-pending-request; email normalisation; store-down → 503; bootstrap
  idempotent/audited/no-demote; a testcontainers Neo4j integration test for the
  store and constraint.

## Non-goals

- No change to the canonical graph, KGCS, or the KGIS ledger.
- No Identity Platform, no GitHub/Microsoft providers, no Google Group
  allowlist.
- No Terraform apply in this change; the plan is reviewed and the apply is the
  owner's.

## Deployment order

1. Orchestrator dispatches a Terraform apply from the PR branch; the owner
   approves. The API service gets the bootstrap env while still running the
   master image (which ignores it); the service image is in `ignore_changes`
   (`infra/main.tf:823`), so the plan neither rolls the image nor destroys the
   per-email IAP bindings (`app_open_sign_in = false`).
2. Merge the code; the deploy seeds the users at startup. If the code deploys
   before the env apply, an empty store with no bootstrap source returns
   `503 authorisation_not_bootstrapped` (not a silent `403`) and `/ready` reports
   `authorisation_bootstrapped: false`.
3. Follow-up PR flips `app_open_sign_in = true`, applies, owner approves. Any
   Google account may authenticate; the app authorises by `AppUser`. New testers
   are added on the Users page or by approving a request.
