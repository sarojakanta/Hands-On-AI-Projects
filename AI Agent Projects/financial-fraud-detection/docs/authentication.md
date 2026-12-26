# Authentication

Local OAuth2 password flow with JWT access tokens and rotating refresh tokens. All checks run
in the backend; the Streamlit UI is only a client.

## Components

| File | Responsibility |
|---|---|
| `auth/passwords.py` | Argon2id hashing (argon2-cffi defaults), password policy, timing-safe verify |
| `auth/tokens.py` | JWT creation and validation; refresh-token generation and hashing |
| `auth/service.py` | Login, lockout, refresh rotation and reuse detection, logout, password change |
| `api/deps.py` | `get_principal` (bearer token → `Principal`) and `require(*permissions)` |
| `api/routes/auth.py` | `/auth/token`, `/auth/refresh`, `/auth/logout`, `/auth/me`, `/auth/change-password` |
| `services/user_service.py` | Admin user management |
| `security/rate_limit.py` | Sliding-window limiter for login and for the whole API |

## Login and token lifecycle

```mermaid
sequenceDiagram
    participant UI as Streamlit
    participant API as FastAPI
    participant DB as Database

    UI->>API: POST /auth/token (form: username, password)
    API->>API: login rate limit (per IP)
    API->>DB: load user, check lock, verify Argon2 hash
    alt bad credentials
        API->>DB: failed_attempts++, lock at limit, audit (committed)
        API-->>UI: 401 generic message
    else ok
        API->>DB: store SHA-256(refresh token), audit LOGIN_SUCCESS
        API-->>UI: access JWT (15 min) + refresh token (7 days)
    end
    UI->>API: GET /api/v1/... Authorization: Bearer JWT
    API->>API: verify signature, alg, iss, aud, exp, typ
    API->>DB: jti not revoked, user active, ver == token_version, load permissions
    API-->>UI: 200 / 403
    UI->>API: on 401: POST /auth/refresh
    API->>DB: rotate: revoke old, issue new (same family)
```

### Access token (JWT, HS256 by default)

Claims: `sub` (user id), `username`, `roles`, `ver`, `jti`, `iat`, `exp`, `iss`, `aud`, `typ="access"`.

Validation pins the algorithm (this rejects `alg=none` and algorithm confusion), and requires
`exp`, `iat`, `sub`, `jti`, `iss` and `aud`. Then the server checks:

1. `jti` is not in `revoked_access_tokens` (logout);
2. the user exists and is active;
3. `ver` equals `users.token_version`.

The role list inside the token is informational. **Permissions are loaded from the database on
every request**, so a forged or stale role claim grants nothing, and a role change applies
immediately.

### Revocation

| Event | Effect |
|---|---|
| Logout | Access token `jti` denylisted; the refresh-token family is revoked |
| Password change or admin reset | `token_version += 1`, so every access token dies; all refresh tokens are revoked |
| Role change or deactivation | Same as password change |
| Admin "sign out everywhere" | Same as password change |
| Refresh-token reuse | The whole family is revoked and `token_version` is bumped (a stolen token was replayed) |

An integer version is used instead of comparing timestamps: JWT `iat` has one-second resolution,
which would leave a window in which a token issued just before a password change is still accepted.

### Refresh tokens

The token is an opaque 64-character random string. Only its SHA-256 hash is stored. Each use
rotates it: the old row is marked `rotated` and a new one is issued in the same `family_id`.
Presenting a rotated token again revokes the entire family.

## Brute-force protection

| Control | Default | Setting |
|---|---|---|
| Account lockout | 5 consecutive failures lock the account for 15 min | `MAX_FAILED_LOGINS`, `LOCKOUT_MINUTES` |
| Login rate limit | 10 login or refresh attempts per minute per client IP | `LOGIN_RATE_LIMIT_PER_MINUTE` |
| API rate limit | 600 requests per minute per client IP (`/health` exempt) | `API_RATE_LIMIT_PER_MINUTE` |
| User enumeration | Unknown user, wrong password, locked and inactive accounts all return the same 401; unknown users still cost one Argon2 verification | n/a |

The rate limiters keep their counters in process memory. With several API workers they must move
to a shared store such as Redis. The interface is designed for that swap.

## Password policy

- 12 to 128 characters (the upper bound prevents hashing-based DoS).
- At least three of: lowercase, uppercase, digit, symbol.
- Not a common password, and not a common password plus digits.
- Must not contain the username.

Passwords never appear in logs, audit records, error responses or API output.

## Roles and permissions

| Permission | ADMIN | FRAUD_ANALYST | INVESTIGATOR | READ_ONLY |
|---|:-:|:-:|:-:|:-:|
| dashboard:read, reports:read | ✓ | ✓ | ✓ | ✓ |
| transactions:read, alerts:read, alerts:triage, investigations:read | ✓ | ✓ | | |
| investigations:read_assigned | ✓ | | ✓ | |
| investigations:note, investigations:recommend, knowledge:read | ✓ | ✓ | ✓ | |
| investigations:run, reports:generate, approvals:read, approvals:decide | ✓ | ✓ | | |
| users:manage, rules:manage, ml:manage, transactions:ingest, llm:configure, knowledge:manage, audit:read | ✓ | | | |

Source of truth: `security/permissions.py`. Running `init-db` syncs it into the database.

User administration has two safety rules: an admin cannot deactivate themselves or remove their
own ADMIN role, and the last active ADMIN cannot be removed.

## Creating users

```powershell
.\.venv\Scripts\python -m app.cli seed-demo-users     # admin, analyst, investigator, viewer (not in production)
.\.venv\Scripts\python -m app.cli create-user --username jdoe --email jdoe@example.com --role FRAUD_ANALYST
```

`seed-demo-users` prints random passwords **once** to your terminal. `create-user` prompts for
the password, or reads it from `FRAUD_PLATFORM_NEW_PASSWORD` for automation. The password is never
accepted as a command-line argument, because that would leave it in shell history.

## Streamlit session handling

The cached `ApiClient` is shared by all browser sessions and stores no credentials. Each
session's tokens live in `st.session_state`, which is server-side memory and never written to
browser storage. On a 401 the client refreshes once and retries; if that fails, the user is
returned to the sign-in page. Signing out calls `/auth/logout`. Pages the user lacks permission
for are hidden, but that is a usability feature: the API enforces access regardless.

## Known limitations (POC)

- The JWT key is symmetric (HS256). Production should consider asymmetric keys (RS256/EdDSA)
  and key rotation with `kid`.
- If `JWT_SECRET_KEY` is empty in development, an ephemeral key is used and restarts sign everyone out.
- `X-Forwarded-For` is not trusted, so rate limiting uses the direct peer IP. Configure trusted
  proxies before deploying behind a load balancer.
- No MFA and no SSO/OIDC yet. The OAuth2 password flow is a local simulation, as specified.
- Expired rows in `revoked_access_tokens` and `refresh_tokens` are deleted at every API start and by
  `python -m app.cli cleanup-tokens` (refresh tokens after `TOKEN_RETENTION_DAYS`, so a reused rotated
  token is still detected until it expires).
- Login and refresh limits can be shared by several API processes with `RATE_LIMIT_STORE=database`;
  behind a reverse proxy set `TRUSTED_PROXIES` so limits apply per real client.
