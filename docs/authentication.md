# Authentication and access control

The platform sits behind your existing identity provider. It never issues
sessions, stores passwords or runs a login flow of its own: it **accepts** an
identity your SSO already established. `AUTH__MODE` selects how:

| Mode | Use when | What is checked |
|------|----------|-----------------|
| `disabled` (default) | Local development, trusted networks | Nothing — every request is an anonymous caller with all roles, exactly as before. |
| `jwt` | Your apps or gateway forward the user's access token | `Authorization: Bearer <JWT>` on every request: signature (your IdP's JWKS, or a static PEM for air-gapped sites), `iss`, `aud`, `exp`. HS*/`none` algorithms are refused. |
| `trusted_header` | An authenticating reverse proxy (oauth2-proxy, Envoy/Istio ext-authz, a corporate gateway) fronts the API | Identity headers, honoured **only** from `AUTH__TRUSTED_PROXY_CIDRS`. Make sure the API port is reachable only through that proxy. |

**Roles.** IdP role values map to three platform roles through
`AUTH__ADMIN_ROLES`, `AUTH__QUERY_ROLES` and `AUTH__AUDITOR_ROLES`. A caller who
maps to none is rejected, so a valid token for some unrelated application of
the same IdP gets nothing.

| Role | Can use |
|------|---------|
| `admin` | The control plane: knowledge bases, documents and ingestion jobs, applications (including the playground), providers, retrieval configs, API keys, `/api/v1/system/*`. Also holds `querier`, and holds `auditor` unless `AUTH__ADMIN_CAN_READ_AUDIT=false`. |
| `querier` | The employee chat (`/api/v1/chat`: the Applications they may use, streamed answers with citations, source Documents), `/api/v1/ask`, `/stream`, `/ask-agentic`, `/hybrid-search`, and `/v1/chat/completions` |
| `auditor` | The audit log |

Only `GET /api/v1/health` is public. The policy is applied once per router in
`backend/src/main.py`, and `tests/unit/test_route_policy.py` fails if a route
is added without one. Callers without a required role get `403`.

Example for Keycloak:

```bash
AUTH__MODE=jwt
AUTH__JWKS_URL=https://sso.corp.internal/realms/acme/protocol/openid-connect/certs
AUTH__ISSUER=https://sso.corp.internal/realms/acme
AUTH__AUDIENCE=rag-platform
AUTH__ROLES_CLAIM=realm_access.roles
```

Check how a token maps with `GET /api/v1/auth/me`. It returns the subject, the
mapped roles, groups, and the raw IdP role values. Failed authentication
returns a generic `401`; the specific reason (expired, wrong audience, unknown
key…) goes to the API log. An incomplete configuration stops the API at
startup instead.

Every response carries an `X-Request-ID` header, reused if the caller sent a
valid one. Quote it when reporting a problem.

> **Status:** identity intake, role enforcement, API-key enforcement,
> knowledge-base permissions and the audit log are all live (see
> `docs/FEATURE_REGISTER.md` and `docs/IMPLEMENTATION_ROADMAP.md`).

## Knowledge-base permissions

With authentication on, a caller retrieves only from knowledge bases they
have been **granted**. This applies on every path that searches:
`/api/v1/ask`, `/stream`, `/ask-agentic`, `/hybrid-search`, the playground,
and `/v1/chat/completions`. Grants name IdP claim values, so group membership
stays managed in your IdP:

| Grant type | Matches |
|------------|---------|
| `group` | a value in the caller's groups claim (`AUTH__GROUPS_CLAIM`) |
| `role` | a raw value in the caller's roles claim |
| `subject` | one specific caller |
| `everyone` | any authenticated querier |

Manage grants in the admin UI (**Knowledge Bases → Access**) or via
`GET`/`PUT /api/v1/knowledge-bases/{id}/grants`. The same panel, or
`GET /api/v1/knowledge-bases/access-check?subject=…&groups=…`, previews what a
given identity could retrieve.

How the rules combine:

- An assistant answers only from the knowledge bases that are both attached
  to it and granted to the caller. If none are, the caller is told so, and
  nothing is searched and no model is called.
- A host app calling `/v1` with only its application key gets the
  assistant's full set of knowledge bases. If it forwards an end user
  (`X-User-Authorization`), that user's grants apply.
- Admins are bound by grants like everyone else unless
  `AUTH__ADMIN_BYPASS_RETRIEVAL=true`.
- Cached answers are only reused between callers with an identical set of
  permitted knowledge bases.

**Turning it on for an existing deployment.** With the default
`AUTH__UNGRANTED_KB_ACCESS=deny`, enabling `AUTH__MODE` makes every knowledge
base unreadable until it has grants. To migrate gradually, start with
`allow`: knowledge bases that have no grants yet stay readable by all
queriers. Add grants, check them with the access preview, then switch to
`deny`.

## Document restrictions

A **Document restriction** narrows who may read one Document inside a
knowledge base, so a single sensitive file does not need its own knowledge
base. A caller reads a Document only if they hold a Grant on its knowledge
base **and** (the Document has no restrictions **or** they match at least one).
Restrictions can never widen access, and an unrestricted Document inherits the
Grants. They use the same `group` / `role` / `subject` / `everyone` vocabulary
as Grants and hide the Document from every answer, citation and search on every
path (legacy routes, the agentic graph, the playground, chat, `/v1`).

Set and clear them in the admin UI (**Knowledge Bases → a Document →
Restrict**) or via `GET`/`PUT`/`DELETE /api/v1/documents/{id}/restrictions`
(`PUT` replaces the whole set; an empty set clears it). The response warns about
any value that matches no claim value the platform has seen (named by a Grant,
configured as a role mapping, or carried by a caller in the audit log), which
is usually a typo that would hide the Document from everyone.
`GET /api/v1/documents/{id}/access-check?subject=…&groups=…&roles=…` shows
whether an identity could read a Document and why.

A change updates the already-indexed chunks in place (no re-ingestion). The
index needs the lucene engine, so older deployments run `make reindex` once
(see ADR-0001) so narrow filters still return full result sets. API-key
callers and `AUTH__MODE=disabled` are unrestricted, as for Grants, and cached
answers are never shared between callers holding different Principals (and are
dropped when a restriction changes).

## API keys on `/v1/chat/completions`

Each application gets API keys (`sk-...`). With `API_KEYS__ENFORCE=true`, a
request must present an active key **issued for that application**. A key for
a different application is rejected. With the default `false`, a valid key's
use is recorded, but requests without one are still served (as the
authenticated user when `AUTH__MODE` is on). The admin UI's Endpoint panel
shows which applies.

A host application can authenticate with its key **and** say which end user
it's acting for, by forwarding that user's IdP token. The request is then
attributed to the user, not the application:

```python
client = OpenAI(
    base_url="http://rag.internal:8000/v1",
    api_key=APP_KEY,
    default_headers={"X-User-Authorization": f"Bearer {user_access_token}"},
)
```

An invalid forwarded token is rejected (`401`). It never falls back to the
application's own access.

## Admin UI sign-in

The admin UI picks how to authenticate from `RAG_PUBLIC_AUTH_MODE` in the
frontend container's environment, read at start-up (no rebuild needed):

| Value | Use with | Behaviour |
|-------|----------|-----------|
| `none` (default) | `AUTH__MODE=disabled` | No credentials, as before. |
| `proxy` | `AUTH__MODE=trusted_header` | The UI and API sit behind the same authenticating proxy. Requests carry the proxy's session cookie. |
| `oidc` | `AUTH__MODE=jwt` | Authorization-code + PKCE sign-in against your IdP as a public client. The access token is kept in memory only. |

For `oidc`, register a public client whose redirect URI is
`https://<ui-host>/auth/callback`. Then set the variables through a compose
override. `compose.yml` itself needs no change:

```yaml
# compose.override.yml
services:
  frontend:
    environment:
      RAG_PUBLIC_AUTH_MODE: oidc
      RAG_PUBLIC_OIDC_ISSUER: https://sso.corp.internal/realms/acme
      RAG_PUBLIC_OIDC_CLIENT_ID: rag-admin-ui
      # RAG_PUBLIC_OIDC_SCOPE defaults to "openid profile email"
```

The older `NEXT_PUBLIC_*` build args are still accepted as defaults.

The IdP's access token must carry the audience in `AUTH__AUDIENCE`. The
sidebar shows the signed-in subject and roles. An expired session raises a
"sign in again" banner.
