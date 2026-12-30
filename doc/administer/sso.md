---
title: Single sign-on
description: "Sign in with your OpenID Connect provider, GitHub or Google."
---

This guide details how to configure **Single Sign-On (SSO)** for the web cockpit and the API.

Majordome supports industry-standard **OpenID Connect (OIDC)** and OAuth2 providers, including:
- **Okta**
- **Microsoft Entra ID (Azure AD)**
- **Auth0**
- **Keycloak**
- **GitHub OAuth**
- **Google Workspace**

---

## 1. High-Level Architecture

```mermaid
flowchart TD
    User["Developer Browser"] -->|1. Sign In / Click SSO| Web["Next.js Cockpit (apps/web)"]
    Web -->|2. Redirect to /api/auth/{provider}/login| API["FastAPI Control Plane (apps/api)"]
    API -->|3. Authorize Code Flow| IdP["Corporate Identity Provider\n(Okta, Azure AD, Auth0, Google, GitHub)"]
    IdP -->|4. Issue Code to /api/auth/{provider}/callback| API
    API -->|5. Provision UserModel & OrganizationModel| DB[("PostgreSQL Database")]
    API -->|6. Set HTTP-Only Session Cookie & Redirect /| User
    Web -->|7. Query /api/auth/me| API
```

1. **Unified Backend Authentication (`apps/api`):** The FastAPI Control Plane manages the entire OAuth 2.0 and OIDC lifecycle (`/api/auth/*`), issues secure signed HTTP-only session cookies (`majordome_session`), and automatically persists user accounts in PostgreSQL.
2. **One identity, a membership per organization:** a person signing in through SSO is one account (keyed by the identity provider's issuer and subject), created at first sign-in, with a membership (and a role) in the organization the sign-in maps to. The organization is created if it does not exist yet. See [Several organizations](#several-organizations).
3. **Frontend Integration (`apps/web`):** The Next.js frontend acts as a clean, lightweight client using the `useAuth()` hook to consume `/api/auth/me`.

---

## 2. Setting Up Corporate OIDC (Okta, Azure AD, Auth0, Keycloak)

### Step 1: Register Application in Identity Provider

Create an OpenID Connect application in your IdP console with the following settings:

| Setting | Value |
| :--- | :--- |
| **Application Type** | Web Application |
| **Grant Types** | Authorization Code with PKCE |
| **Redirect URI (Callback)** | `https://<your-majordome-domain>/api/auth/oidc/callback` |
| **Scopes** | `openid`, `email`, `profile` |
| **Token Claims (Custom)** | Add `org_id` to ID/Access tokens; `roles` only matters for bearer tokens sent to the API (see section 6); a signed-in member's role is their membership's, set in Majordome |

---

### Step 2: Configure Environment Variables

#### Backend & Platform Environment:
```bash
# Session Secret
SESSION_SECRET="generate-a-strong-32-char-secret-openssl-rand-hex-32"

# Corporate OIDC Provider
OIDC_ISSUER="https://auth.company.com"                  # Or https://dev-xxx.okta.com, https://login.microsoftonline.com/<tenant>/v2.0
OIDC_CLIENT_ID="your-client-id"
OIDC_CLIENT_SECRET="your-client-secret"
```

#### Backend Environment (`apps/api`):
```bash
# Bearer tokens of the provider sent to the API (optional, see "Bearer tokens")
OIDC_AUDIENCE="your-client-id"                          # Or custom audience like "majordome"

# Production Mode (Disables local developer mock bypass)
DEV_AUTH_BYPASS="false"
```

### Verified addresses

The e-mail address decides the organization a person enters, whether an invitation is theirs and whether they are an administrator, so the provider must say it verified it: a sign-in without `email_verified: true` (in the ID token or the profile) is refused with *"Your identity provider has not verified this e-mail address"*.

Some providers never send that claim, **Microsoft Entra ID** among them. If yours assigns the addresses itself, so nobody can type another person's, set `OIDC_ASSUME_EMAIL_VERIFIED=true` (Helm: `auth.oidc.assumeEmailVerified`). An address the provider says is *not* verified is still refused.

---

## 3. Setting Up Google Workspace SSO & Domain Restriction

Majordome supports native Google Workspace authentication with domain verification directly configurable from the UI.

### Step 1: Create OAuth Credentials in Google Cloud Console
1. Navigate to **Google Cloud Console** > **APIs & Services** > **OAuth consent screen**.
2. Select **User Type: Internal** (this ensures only accounts within your Google Workspace organization can authenticate).
3. Under **Credentials** > **Create Credentials** > **OAuth client ID**:
   - **Application type:** `Web application`
   - **Authorized redirect URI:** `https://<your-majordome-domain>/api/auth/google/callback`
4. Copy the generated **Client ID** and **Client Secret**.

### Step 2: Configure Environment Variables
```bash
# API (apps/api): it runs the whole sign-in
MAJORDOME_PUBLIC_URL="https://majordome.company.com"
SESSION_SECRET="generate-a-strong-32-char-secret-openssl-rand-hex-32"
GOOGLE_CLIENT_ID="<your-client-id>.apps.googleusercontent.com"
GOOGLE_CLIENT_SECRET="<your-client-secret>"

# Only accounts of this domain may sign in (also pre-filters Google's account chooser)
GOOGLE_ALLOWED_DOMAIN="company.com"
# The first administrator
INITIAL_ADMIN_EMAIL="you@company.com"
DEV_AUTH_BYPASS="false"
```

### Step 3: Configure Domain Restriction in Organization Settings UI
Administrators can enforce and adjust domain restrictions at runtime without redeploying:
1. Navigate to **Settings** > **Organization** > **General** (`/settings/org`).
2. Enter your permitted corporate e-mail domains in `sso_allowed_domains` (e.g. `company.com, birota.io`).
3. Turn on `sso_enforce_domain_match`.
4. Click **Save changes**. Any attempt to sign in to this organization with an e-mail from an unlisted domain is then refused.

---

### Who may sign in with Google or GitHub

Anyone can have a Google or GitHub account, so Majordome lets in only the people it has a reason to know:

* an address in an allowed domain (`SSO_ALLOWED_DOMAINS`, `GOOGLE_ALLOWED_DOMAIN`, or the organization's `sso_allowed_domains`);
* a member of an organization of this installation, including one an administrator created with a password: their first Google or GitHub sign-in with that address opens the same account, and its password stops working, because the administrator may know it;
* a person with an open invitation (**Settings > Members & teams**), who enters the organization that invited them with the role it gives;
* the administrators named in `INITIAL_ADMIN_EMAIL` and `ADMIN_EMAILS`.

Everyone else is refused. `SSO_OPEN_SIGN_IN=true` admits anyone with an account, as versions up to 0.18 did when no domain was set; the **Setup health** card warns while it is on and no domain is enforced. When you configure domains, an address outside them is refused, even with an invitation or in the administrators' list. Sign-in through your own OIDC provider is not concerned: that provider decides who your people are.

---

The address is the one the provider has verified: for GitHub, the account's **primary** address, which may be private and need not be the one shown on the profile. An account belongs to one provider: someone who signs in with Google and later with GitHub is a new person there, even with the same address, and needs a reason of their own to enter.

## 4. Setting Up GitHub OAuth

GitHub sign-in is off until you set `GITHUB_SIGN_IN_ENABLED=true`. The same client also links members' GitHub accounts, and configuring it for that opens no sign-in.

### Step 1: Create GitHub OAuth App
1. Navigate to **GitHub Organization Settings** > **Developer settings** > **OAuth Apps** > **New OAuth App**.
2. **Application name:** `Majordome Cockpit`
3. **Homepage URL:** `https://majordome.company.com`
4. **Authorization callback URL:** `https://majordome.company.com/api/auth/github/callback`

Majordome asks for the `user:email` scope to read the verified address. A **GitHub App** used as the client ignores scopes: give it the account permission *Email addresses: Read-only*, or people are refused with "has not verified this e-mail address".

### Step 2: Configure Variables
```bash
# API (apps/api)
MAJORDOME_PUBLIC_URL="https://majordome.company.com"
SESSION_SECRET="generate-a-strong-32-char-secret-openssl-rand-hex-32"
GITHUB_CLIENT_ID="gh-client-id"
GITHUB_CLIENT_SECRET="gh-client-secret"
GITHUB_SIGN_IN_ENABLED="true"
SSO_ALLOWED_DOMAINS="company.com"
INITIAL_ADMIN_EMAIL="you@company.com"
DEV_AUTH_BYPASS="false"
```

---

## 5. Deploying SSO via Kubernetes Helm Chart

Configure sign-in under `auth` in your Helm values (`prod-values.yaml`), with secrets given inline or read from a Kubernetes Secret:

```yaml
global:
  domain: "majordome.company.com"

auth:
  enabled: true
  nextauthUrl: "https://majordome.company.com" # the public address; defaults to the domain
  existingSecret: "corporate-sso-secrets" # holds the key that signs session cookies
  existingSecretNextAuthKey: "SESSION_SECRET"
  oidc:
    issuer: "https://auth.company.com"
    clientId: "your-client-id"
    existingSecret: "corporate-sso-secrets"
    existingSecretClientSecretKey: "OIDC_CLIENT_SECRET"
    # audience: "majordome" # only for bearer tokens sent to the API
```

The Secret it names:

```yaml
apiVersion: v1
kind: Secret
metadata:
  name: corporate-sso-secrets
  namespace: majordome
type: Opaque
stringData:
  SESSION_SECRET: "strong-random-32-characters"
  OIDC_CLIENT_SECRET: "your-client-secret"
```

Google and GitHub are set the same way, under `auth.google` and `auth.github`.

---

## 6. Token Claims & Role-Based Access Control (RBAC)

When users authenticate via OIDC, the backend inspects token claims:

| Claim | Type | Required | Description |
| :--- | :--- | :--- | :--- |
| `sub` | string | Yes | Unique user identifier in your IdP. |
| `email` | string | Yes | Developer's corporate email address. |
| `org_id` | string | Recommended | Organization / tenant ID. Defaults to `default_org` if omitted. |
| `roles` | list | Optional | Not used, unless bearer tokens are trusted for what they claim (below). A person's role comes from their membership in the organization (changed under **Settings → Members & teams**), re-read within 15 seconds, so a change applies without signing in again. |

The groups a token lists can give a role and teams, and the provider can add and deactivate people itself: see [Groups and provisioning](/administer/groups-and-scim).

### Bearer tokens

A script may call the API with a token of your OIDC provider (`Authorization: Bearer ...`). Set `OIDC_AUDIENCE` to the audience those tokens are issued for: without it none is accepted, because the provider issues tokens to other applications too. The signing keys are found through the issuer's discovery document (`OIDC_JWKS_URL` or `OIDC_PUBLIC_KEY` for a provider without one).

The token's subject must be somebody who signed in to Majordome through that provider, and they act with the role they hold **now** in the organization of its `org_id` claim (without one, the organization their sign-in maps to). Someone who was demoted or removed is held to that at once, whatever the token says.

Earlier versions took the organization and the `roles` a token claims, and accepted any audience when `OIDC_AUDIENCE` was not set. `OIDC_BEARER_TRUST_CLAIMS=true` (Helm: `auth.oidc.trustBearerClaims`) restores that, for clients that are nobody's account; prefer an [API token](/api/index#personal-api-tokens).

## 7. How long a sign-in lasts

A sign-in lasts 30 days. It ends earlier, on every device and within 15 seconds, when:

* the person changes their password (the browser they change it in stays signed in);
* an administrator resets it;
* an administrator [removes the person](/administer/organization#removing-a-member) from the organization, or the identity provider [deactivates them](/administer/groups-and-scim);
* the person chooses **Sign out everywhere** in *Settings → Profile*. API tokens and runners are not sign-ins: revoke those on their own pages.

### Admin Role Privileges
Administrators (`admin` or `owner`) may:
- Change organization-wide settings via `PUT /v1/admin/settings/{domain}`, and lock organization defaults so members cannot change them.
- Manage members, invitations and the capabilities each role holds.
- Manage the organization's credentials, agents (and who may use them) and, with `manage_spend_limits`, the spend limits.

### Initial Administrator Bootstrapping
When launching Majordome for the first time, administrators can be bootstrapped seamlessly through two mechanisms:

1. **Zero-Configuration First User Rule:**
   If an organization has no members yet, the first person who signs in to it (via Google, GitHub, or OIDC) is automatically provisioned as its **Administrator** (a membership with role `admin`, acting as `admin` and `member`). With Google or GitHub, that person must be one of those [who may sign in](#who-may-sign-in-with-google-or-github): set an allowed domain or `INITIAL_ADMIN_EMAIL`. Members of other organizations do not count.
2. **Explicit Administrator Emails (`INITIAL_ADMIN_EMAIL` & `ADMIN_EMAILS`):**
   You can specify administrator emails via environment variables or Helm values:
   ```bash
   INITIAL_ADMIN_EMAIL="admin@company.com"
   ADMIN_EMAILS="lead@company.com, ops@company.com"
   ```
   Any user signing in whose email matches `INITIAL_ADMIN_EMAIL` or is included in `ADMIN_EMAILS` is automatically granted the `admin` role in the organization they sign in to, and their membership is promoted if they were previously a `member`.

### Several organizations

A person is one identity (keyed by the identity provider's issuer and subject, so a changed e-mail address still finds them) with a membership, and a role, in each organization they belong to. SSO creates a membership in the organization the sign-in maps to (`org_id` claim, `MAJORDOME_SSO_ORG_MODE`), and never moves anyone out of another. In `single` mode, where the default organization is only the place for people without another one, someone who was invited to another organization enters that one and does not become a member of the default one; the `org_id` claim, `domain` mode and `ADMIN_EMAILS` always lead where they say. A member of two organizations switches between them from the organization menu (`POST /v1/auth/switch-org`, which checks the membership). Administrators can also invite people to their organization with a link for their e-mail address (**Settings → Members & teams**); see [Organization settings](/administer/organization).

---

## 8. Local Offline Development Mode

For local development or air-gapped environments without an active identity provider:
1. Leave `OIDC_ISSUER`, `GITHUB_CLIENT_ID`, and `OIDC_JWKS_URL` unset.
2. Set `DEV_AUTH_BYPASS="true"` (anonymous admin, honours tenant headers) or just `MAJORDOME_DEV_LOGIN="true"` (login form only, server-assigned roles) in the backend environment. Neither works when `ENVIRONMENT=production`.
3. Access the Cockpit at `http://localhost:7070/login` (`http://localhost:3000/login` from source) and press **Sign in**.

---

## Password sign-in (no identity provider)

A self-hosted install without Okta, Entra ID, Google or GitHub can use built-in accounts. Enable it with
`LOCAL_AUTH_ENABLED=true` (Helm: `auth.local.enabled`); it needs the PostgreSQL store.

1. **First administrator.** Set `INITIAL_ADMIN_EMAIL` and `INITIAL_ADMIN_PASSWORD` (at least 12 characters). On
   start the platform creates that account once; an existing account is never modified, so leaving the variable
   in place cannot reset a password that was later changed.
2. **Members.** Administrators create members (`POST /v1/admin/users`) and receive a random one-time password to
   hand over; the member must choose their own at first sign-in, and can do nothing else until they have. The key button on a member's row in **Settings → Members & teams**
   (`POST /v1/admin/users/{id}/reset-password`) issues a new one and unlocks the account. Only an owner may do this for an owner. It is refused for a person
   who also belongs to another organization, because their one password opens both; set
   `LOCAL_AUTH_RESET_ACROSS_ORGS=true` if the same people administer all your organizations.
3. **Storage and policy.** Only an argon2id hash is stored. Passwords are 12-128 characters and must not contain
   the e-mail address.
4. **Guessing is bounded.** Five failed attempts from one address lock that account for that address for 15
   minutes; 50 failures from any addresses lock it for everybody (the counts are in the database, so every replica
   agrees; a reset unlocks), and one source address is limited to 20 attempts a minute. The address is the caller's
   behind the proxies listed in [`MAJORDOME_TRUSTED_PROXIES`](/install/configuration). A wrong
   password and an unknown e-mail give the same response and take the same time, so accounts cannot be
   enumerated. Failures and successes are written to the audit log (`login` events).
5. **Coexists with SSO.** SSO members have no password hash and cannot use the password door.

