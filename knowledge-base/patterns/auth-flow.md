# Pattern: Authentication Flow

## Context

Dùng khi dự án cần authentication — web, extension, mobile, API.

## Patterns đã chứng minh

### 1. Better Auth + PostgreSQL (onlydict)
- Server-owned auth — cookies HttpOnly + SameSite=Lax + Secure
- DB-backed rate limiting
- Rotating refresh tokens with replay detection
- Role separation: migrator vs runtime DB credentials

### 2. PKCE Auth Bridge (Chrome Extension → Web)
- SHA-256 challenge/verifier
- Atomic consume via IndexedDB transaction
- tabId binding
- 256-bit random state

### 3. Native Client Auth (Mobile)
- Short-lived access tokens
- expo-secure-store (WHEN_UNLOCKED_THIS_DEVICE_ONLY)
- Parent session revocation

### 4. API Auth (Internal Services)
- Bearer token or x-api-secret header
- Constant-time comparison
- Per-endpoint rate limiting

## Anti-Patterns

- ❌ Auth tokens in URL query params
- ❌ Secrets in client bundles
- ❌ Trust x-forwarded-for without proxy validation
- ❌ Shared rate limit bucket for all users
- ❌ Password policy inconsistency between admin and user flows

## Projects Using This

- **onlydict**: Full Better Auth + PKCE + Mobile + Admin
- **feedcontrolbot**: API auth (internal secret)

## References

- `knowledge-base/lessons-learned/` — relevant lessons
- OnlyDict assessment: Security section rated 7.5/10
