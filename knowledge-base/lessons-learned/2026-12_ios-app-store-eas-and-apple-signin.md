# Lesson Learned: First iOS App Store / TestFlight Release via EAS & Sign in with Apple

- **Date:** 2026-12-13
- **Project:** OnlyDict (`com.onlydict.mobile` + `onlydict.com` / `admin.onlydict.com`)
- **Outcome:** First production iOS build (`1.0.0`, build `3`) built via EAS Cloud in ~2.6 min and auto-submitted to App Store Connect / TestFlight; live Sign in with Apple verified end-to-end on production web.
- **Canonical Standard Created:** `standards/ios-app-store-release.md`

---

## 6 Real-World Traps Hit & Solved

### 1. Expo `usesAppleSignIn: true` Without Native Plugin Causes `APPLE_ID_AUTH: OFF` Sync Failure
- **Symptom:** First `eas build --platform ios` failed immediately after Apple 2FA with:
  `Failed to patch capabilities: [ { capabilityType: 'APPLE_ID_AUTH', option: 'OFF' } ]` and Apple error `The bundle '<id>' cannot be deleted. Delete all the Apps related to this bundle to proceed.`
- **Root Cause:** The app used web OAuth (`expo-web-browser`) instead of installing `expo-apple-authentication`. Without that native plugin, `npx expo config --type introspect` omitted `com.apple.developer.applesignin` from `ios.entitlements`, causing EAS to try disabling Sign in with Apple on Apple Developer Portal (which Apple blocks once a Services ID is linked to the Primary App ID).
- **Fix:** Explicitly declare `"entitlements": { "com.apple.developer.applesignin": ["Default"] }` under `expo.ios` in `app.json`, and assert it via `npx expo config --type introspect --json` before running `eas build`.

### 2. Server-Side Apple Secrets Placed in Wrong Workspace `.env` & Missing Build-Time Rebuild
- **Symptom:** After generating the 180-day ES256 Apple client secret JWT, Sign in with Apple still didn't appear on `https://onlydict.com`.
- **Root Cause:** The 4 `APPLE_*` variables were pasted into `app/apps/extension/.env` instead of the production web release `.env`. Moreover, `NEXT_PUBLIC_APPLE_SIGN_IN_ENABLED=true` is inlined at `next build` time — editing `.env` without rebuilding `@workspace/web` leaves the button hidden.
- **Fix:** Always place `APPLE_CLIENT_ID`, `APPLE_CLIENT_SECRET`, `APPLE_APP_BUNDLE_IDENTIFIER`, and `NEXT_PUBLIC_APPLE_SIGN_IN_ENABLED=true` exclusively in the production **web** release `.env`, rebuild and reactivate web, clean secrets out of non-web `.env` files, and verify both `POST /api/auth/sign-in/social` (`provider: "apple"`) AND real browser login.

### 3. Running `eas init` at Monorepo Root Instead of `app/apps/mobile`
- **Symptom:** Running `eas init` from the git repository root created a stray root `app.json` and an empty `@<account>/workspace-root` project on Expo.
- **Fix:** Always `cd <project>/app/apps/mobile` before running `eas init`, `eas config`, or `eas build`. Confirm `extra.eas.projectId` lands in `app/apps/mobile/app.json` and no root `app.json` exists.

### 4. Next.js Edge Middleware Redirecting to `https://localhost:<port>/login` Behind Cloudflare Tunnel
- **Symptom:** Opening `https://admin.onlydict.com/` (or `https://admin-onlydict.mexxai.com/`) redirected unauthenticated browsers via `307` to `https://localhost:3101/login` / `https://localhost:3001/login`.
- **Root Cause:** `new URL("/login", request.url)` in Next.js 15 middleware uses the loopback upstream host combined with `x-forwarded-proto: https`.
- **Fix:** Resolve redirect origin from configured `NEXT_PUBLIC_ADMIN_APP_URL` / `BETTER_AUTH_URL` first, falling back to validated `x-forwarded-host` + `x-forwarded-proto` only when env is unset (with unit tests rejecting malformed host headers).

### 5. `LaunchAgent` `boot_wait_exec.sh --chdir` Must Be Updated Alongside `WorkingDirectory`
- **Symptom:** Scripts that only rewrite `WorkingDirectory` in a macOS LaunchAgent `.plist` leave `boot_wait_exec.sh --chdir <old-release>` and `<old-release>/node_modules/next/dist/bin/next` booting the old release.
- **Fix:** Always update `WorkingDirectory`, the `--chdir` argument, and the `next` binary path in `ProgramArguments` together, then verify the live process CWD (`lsof -a -d cwd -p <pid>`) and `/_next/static/<BUILD_ID>/_buildManifest.js`.

### 6. TestFlight "Invitation Code / Redeem" Confusion During First Device Install
- **Symptom:** Opening TestFlight on an iPhone prompted for an Invitation Code even after adding the developer to Internal Testing.
- **Cause & Resolution:** Either the invite email (*"You're invited to test..."*, often in Spam/Promotions) hadn't been opened on the iPhone, or the iPhone's Media & Purchases Apple ID differed from the Developer Apple ID. Copying the uppercase Redeem code from that invite email (or inviting the iPhone's Apple ID in Users and Access) resolves it immediately. Also clarify that `eas build --auto-submit` only uploads to TestFlight — it does **not** submit to App Store Review.

---

## Reusable Rule for Future Projects

Before any future Expo/Next.js app ships to the Apple App Store, follow **`standards/ios-app-store-release.md`** phase by phase (Phases 0–6) and verify all pre-build gates locally before triggering `eas build --platform ios --profile production --auto-submit`.
