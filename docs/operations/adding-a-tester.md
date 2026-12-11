---
title: Adding a tester (in-app users + Google sign-in)
nav_exclude: true
---

# Adding a tester to staging

Staging uses Google sign-in through Identity-Aware Proxy (IAP) on the UI Cloud
Run service. IAP **authenticates** every request; the **application** decides
who is authorised and with which role (ADR-0016). The API is private: the UI
proxies every request server-side and forwards the IAP-verified identity, so
approvals and research-gate decisions are recorded against a real Google email.
There is no password and no shared user id.

## The normal case: an action on the Users page

An **admin** opens the **Users** page in the app and either:

1. **Adds the email directly** — enter the person's Google email and a role and
   click *Add user*; or
2. **Approves a request** — the tester opens the UI, signs in with their Google
   account, and uses the **Request access** page. The pending request appears on
   the admin's Users page; choose a role and click *Approve* (or *Deny*).

There is no Terraform change and no owner IAM script. Removing a tester is the
same page: *Disable* the user, or change their role. Every change appends an
immutable audit record (who, when, what, before, after).

Roles, enforced server-side:

| Role | Can do |
|---|---|
| **viewer** | every read |
| **reviewer** | viewer + review approvals, research-gate decisions, start/retry/cancel workflows, extraction/ingest, content edits |
| **admin** | reviewer + user management |

Guard rails: an admin cannot disable or demote themselves, and the last active
admin cannot be removed or demoted. If the user store is unreachable the API
returns `503` rather than allowing anything.

### One-time bootstrap / migration

On startup the API seeds the emails in Terraform's `app_admin_bootstrap` (admins)
and `app_bootstrap_reviewers` (reviewers). Staging derives these from the
already-public `app_allowed_members`: the first entry becomes admin, the rest
reviewers. Terraform also always seeds the post-deploy Playwright service
account (`agentic-kg-e2e-staging@…`) as an active reviewer, so the automated UI
suite keeps working. Bootstrap is idempotent, audited with source `bootstrap`,
and never demotes an existing admin.

## First-time owner step IAP needs for non-VT accounts

IAP can authenticate any Google account, but a project whose OAuth consent screen
is **Internal** (or whose app is in **Testing**) will refuse accounts outside its
allowed audience. This is a **one-time owner step in the Google Cloud console**;
there is deliberately **no Terraform resource** for it (the CI identity cannot
create an OAuth client/brand).

1. Open **Google Auth Platform → Audience** (or the Cloud Run service →
   **Security → Edit policy → Configure consent screen**).
2. Set the **User type** to **External**.
3. While the app is in **Testing**, add the testers under **Test users** — a
   tester outside the organisation cannot sign in until their email is there.
   (Publishing the app removes the Test-users list but needs verification for
   sensitive scopes; the app only needs basic profile/email.)
4. After the Terraform apply that enables open sign-in (below), any Google
   account that completes consent may reach the app and ask for access.

If the first `app_iap_enabled = true` apply stops at the UI service, the owner
must also enable IAP once in the Cloud Run console and re-run the apply; see
ADR-0012's owner-bootstrap section.

## Deployment order (bootstrap first, open sign-in last)

The bootstrap env and the IAP change are deliberately split so the app never
opens to unknown accounts before authorisation is live, and so a code deploy
never precedes its env. `app_open_sign_in` is **false in this change**:
opening sign-in is a separate one-line follow-up PR after the users exist, so
the plan from this branch destroys zero per-email IAP bindings.

1. **Orchestrator dispatches a Terraform apply from the PR branch; owner
   approves.** The API service receives the env (`APP_ADMIN_BOOTSTRAP`,
   `APP_BOOTSTRAP_REVIEWERS`, `AUTH_MACHINE_ROLE`) while it still runs the
   **master image** (which ignores the new vars). IAP still admits only
   `app_allowed_members`. The API service's image is in Terraform
   `ignore_changes` (`infra/main.tf:823`, `template[0].containers[0].image`), so
   this apply does not roll the image back or forward.
2. **Merge the code.** The deploy seeds the users at startup (first bootstrap
   admin, the rest reviewers, plus the Playwright e2e service account), so
   current testers are not locked out. If the code does deploy before the env
   apply, the API does not silently refuse everyone: with an empty store and no
   bootstrap source it logs one ERROR line and returns
   `503 authorisation_not_bootstrapped`, and `/ready` reports
   `authorisation_bootstrapped: false` — a deploy problem, not a per-user
   `403`. (A deployment that already carries an authorisation source seeds from
   `APP_ALLOWED_MEMBERS` if present.)
3. **Follow-up PR: set `app_open_sign_in = true`, apply, owner approves.** This
   replaces the per-email IAP bindings with `allAuthenticatedUsers`. IAP now
   lets any authenticated Google account reach the UI; the app's user store
   decides what they may do. New testers arrive via the Users page or an
   approved request.

To revert, set `app_open_sign_in = false` and apply: the per-email
`app_allowed_members` bindings replace `allAuthenticatedUsers` again.

Google's IAP documentation defines `allAuthenticatedUsers` as "anyone who is
authenticated with a Google account or a service account":
<https://cloud.google.com/iap/docs/managing-access#public_access>.

## Machine callers (for operators, not testers)

The API is private (`allUsers` removed) when `app_iap_enabled = true`. Automated
callers authenticate with a Google ID token whose audience is the API URL:

```bash
API_URL="$(gcloud run services describe agentic-kg-api-staging \
  --region=us-central1 --format='value(status.url)')"
TOKEN="$(gcloud auth print-identity-token --audiences="$API_URL")"
curl -fsS -H "Authorization: Bearer $TOKEN" "$API_URL/health"
```

- The UI uses its runtime service account's metadata token.
- `check_api_key` does the same from inside GCP.
- CI smoke/E2E mints the token with `token_format: id_token` and passes it as
  `STAGING_ID_TOKEN`.
- A machine caller (no IAP assertion, a Cloud Run ID token) is a `viewer` by
  default. It may use only the explicit `MACHINE_ALLOWED_ROUTES` set
  (`POST /api/search`, `POST /api/agents/workflows`,
  `DELETE /api/agents/workflows/{run_id}`). Every human-decision route —
  review, research gates, workflow checkpoint decisions and retries, all of
  `/api/admin/**`, access-request approve/deny — returns `403 human_required`
  to it whatever its role. It can never approve anything.
- `GET /api/auth/check` still requires `X-API-Key` (ADR-0007), independent of
  the human identity.

## Troubleshooting

| Symptom | Likely cause |
|---|---|
| `403` from the UI `run.app` URL | IAP refused the account: the OAuth audience is Internal, or (while Testing) the email is not under **Test users**. This is the owner step above, not the app. |
| Page shows **Request access** | The Google account authenticated but has no active `AppUser`. An admin approves the request on the Users page (or adds the email). |
| `403 not_authorised` from the API | The same: the verified IAP email is not an active user. The body has `detail.code = "not_authorised"`. |
| `403 forbidden` from the API | The user exists but their role cannot perform the action (e.g. a viewer starting a workflow). Change the role on the Users page. |
| Sidebar shows "Not signed in" / `401 IAP authentication required` | The UI proxy never received an IAP assertion, or the second hop dropped it. Search the UI logs for `[iap-proxy]` (header **names**, never values) and the API logs for a missing assertion. The proxy forwards the assertion under both `x-goog-iap-jwt-assertion` and `x-iap-jwt-assertion`. |
| `401 invalid IAP assertion` | The forwarded assertion's audience does not match `IAP_AUDIENCE` on the API. The API logs the reason plus the token's `aud`/`iss` (never the token). Correct the UI service name/region, or set `IAP_AUDIENCE_ALIASES`. |
| `503 user store unavailable` | Neo4j is unreachable; authorisation fails closed. Check `/ready`. |
| `503 authorisation_not_bootstrapped` | Code deployed before the bootstrap env apply: the store is empty and no source is configured. Apply the Terraform env from the branch (step 1), then merge. `/ready` reports `authorisation_bootstrapped: false`. |
| Rollout fails for the API health probe | A rotation workflow ran before the API was redeployed with the IAM binding; re-run it. |
