# iOS App Store Release Standard (Expo / EAS + Web Backend)

> **Status:** Active Factory Standard (verified end-to-end 2026-12-13)
> **Scope:** Every Expo / React Native mobile app in SoftwareFactory shipping to Apple TestFlight & the iOS App Store, including web-bridged Sign in with Apple / Google OAuth backends.
> **Companion tools:** `sandbox/app-store-compliance` (`metadata-audit.py`, compliance guard), `standards/storage-and-resources.md`, `standards/deploy-checklist.md`.

---

## 0. Storage & Security Guardrails (Mandatory)

1. Always load the `WD_BLACK` environment before installing CLIs or running Expo/EAS commands:
   ```bash
   source /Volumes/WD_BLACK/System/Scripts/wd_black_env.sh
   ```
2. Install `eas-cli` exclusively onto `WD_BLACK` (never internal SSD):
   ```bash
   npm install -g eas-cli
   which eas   # must resolve under /Volumes/WD_BLACK/System/Environments/npm-global/bin/eas
   ```
3. Never commit or place server secrets inside mobile or browser-extension `.env` files:
   - Keep `AuthKey_*.p8`, `*.pem`, `.env`, `.env.*` (except `.env.example`), and `*.ipa` / `*.zip` in `.gitignore`.
   - `APPLE_CLIENT_SECRET` (the ES256 JWT) belongs **exclusively** in the production web/API server `.env`, never in `apps/mobile/.env` or `apps/extension/.env`.

---

## 1. Apple Developer Portal & Sign in with Apple (Guideline 4.8)

Apple Guideline 4.8 requires **Sign in with Apple** whenever an iOS app offers third-party login (such as Google Sign-In).

- **Option 1 (Recommended): Enable Sign in with Apple + Google** on iOS.
- **Option 2 (Email/password-only fallback):** Hide all third-party logins on iOS (`EXPO_PUBLIC_APPLE_SIGN_IN_ENABLED="false"`). *Warning:* if public email signup is also disabled, new iOS users cannot create accounts, which triggers App Review rejection — prefer Option 1.

### Required Portal Setup (`developer.apple.com`)
1. **Primary App ID** (`com.<org>.<app>`):
   - Enable **Sign in with Apple** → configure as **Enable as a primary App ID**.
   - Enable **Associated Domains** (for Universal Links `applinks:<prod-domain>`).
2. **Services ID** (`com.<org>.web`) for web-bridged OAuth:
   - Enable **Sign in with Apple** → group under the Primary App ID above.
   - Add exact production domain(s) (`<prod-domain>`, optional staging domain) and exact Return URLs:
     - `https://<prod-domain>/api/auth/callback/apple`
3. **Sign in with Apple Key (`.p8`)**:
   - Create a Key with **Sign in with Apple** linked to the Primary App ID, download `AuthKey_<KEY_ID>.p8` once, and store it outside Git.
   - Generate the 180-day ES256 client secret JWT (`iss=<TEAM_ID>`, `kid=<KEY_ID>`, `sub=com.<org>.web`, `aud=https://appleid.apple.com`):
     ```bash
     cd app
     APPLE_TEAM_ID=<TEAM_ID> \
     APPLE_KEY_ID=<KEY_ID> \
     APPLE_CLIENT_ID=com.<org>.web \
     APPLE_PRIVATE_KEY_PATH=/private/path/AuthKey_<KEY_ID>.p8 \
     pnpm auth:apple-secret
     ```
   - **Set a rotation reminder before 180 days** (the JWT is bound to the Apple Developer account/Services ID, not to a specific checkout, so one JWT works across all domains registered on that Services ID).

---

## 2. Production Web/API Backend Readiness (Before Building iOS)

Deploy and verify the **exact production domain** that the iOS app calls (`EXPO_PUBLIC_API_BASE_URL=https://<prod-domain>`) *before* building iOS:

### Required Production Web `.env` Variables
```env
APPLE_CLIENT_ID=com.<org>.web
APPLE_CLIENT_SECRET=<180-day-ES256-JWT>
APPLE_APP_BUNDLE_IDENTIFIER=com.<org>.<app>
NEXT_PUBLIC_APPLE_SIGN_IN_ENABLED=true
```
- **Build-time rule:** Because `NEXT_PUBLIC_APPLE_SIGN_IN_ENABLED` is inlined during `next build`, editing `.env` alone is not enough — you **must stage a fresh release, rebuild `@workspace/web`, and restart** the service.
- **Zero stray overrides:** Verify zero `.env.local` or `.env.development` files exist in the staged release directory.
- **LaunchAgent plist rule:** If `LaunchAgent` uses a wrapper like `boot_wait_exec.sh --chdir <release> -- node <release>/node_modules/next/dist/bin/next`, update **all three**: `WorkingDirectory`, `--chdir`, and the `next` binary path, then verify the live PID's CWD (`lsof -a -d cwd -p <pid>`) and `/_next/static/<BUILD_ID>/_buildManifest.js`.

### Critical Backend & Reverse-Proxy Invariants
1. **Better Auth `trustedOrigins`:** Must allow Apple's `https://appleid.apple.com` origin on `POST /api/auth/callback/apple` (`response_mode=form_post`); otherwise Apple callbacks fail with HTTP `403`.
2. **Apple Hide My Email:** Accept both `privaterelay.appleid.com` and `private.icloud.com` domains.
3. **Reverse-Proxy Redirects (Cloudflare Tunnel):** Middleware redirects (e.g., admin auth middleware) must NEVER construct redirects from bare `new URL("/login", request.url)` because behind `cloudflared` Next.js resolves `request.url` to `https://localhost:<port>/...`. Always resolve the redirect origin from configured `NEXT_PUBLIC_*_URL` / `BETTER_AUTH_URL` first, falling back to validated `x-forwarded-host` + `x-forwarded-proto`.

### Live Verification Gate on `https://<prod-domain>`
Confirm every check passes on the live HTTPS origin before running EAS Build:
- [ ] `GET https://<prod-domain>/api/health` → `200`
- [ ] `GET https://<prod-domain>/.well-known/apple-app-site-association` → `200` with JSON containing `<TEAM_ID>.com.<org>.<app>`
- [ ] `GET https://<prod-domain>/privacy`, `/terms`, `/support` → all `200`
- [ ] `DELETE /api/account` deployed and requires auth (`401` anonymously)
- [ ] `POST https://<prod-domain>/api/auth/sign-in/social` with `{"provider":"apple","callbackURL":"https://<prod-domain>/"}` → `200`, returns `https://appleid.apple.com/auth/authorize?...client_id=com.<org>.web...redirect_uri=https%3A%2F%2F<prod-domain>%2Fapi%2Fauth%2Fcallback%2Fapple...response_mode=form_post` and sets session state cookie
- [ ] **Real browser login test:** Click **Continue with Apple** on `https://<prod-domain>` with a real Apple ID and verify session persists after reload (API initiation alone is not proof of end-to-end login)

---

## 3. Mobile Compliance & Expo Configuration Gate

### Mandatory `app.json` & `eas.json` Rules
1. **Web-OAuth Apple Sign In Entitlement Trap (CRITICAL):**
   - If the Expo app uses `expo-web-browser` (`ASWebAuthenticationSession`) instead of the native `expo-apple-authentication` config plugin, setting `"usesAppleSignIn": true` alone does **not** add `com.apple.developer.applesignin` to Expo's introspected `ios.entitlements`.
   - Without that entitlement, `eas build` attempts to sync capabilities by sending `{ capabilityType: 'APPLE_ID_AUTH', option: 'OFF' }`, which Apple rejects when a Services ID is attached to the Primary App ID.
   - **Always declare the entitlement explicitly in `app.json` under `expo.ios`:**
     ```json
     "ios": {
       "bundleIdentifier": "com.<org>.<app>",
       "usesAppleSignIn": true,
       "associatedDomains": ["applinks:<prod-domain>"],
       "entitlements": {
         "com.apple.developer.applesignin": ["Default"]
       },
       "infoPlist": {
         "ITSAppUsesNonExemptEncryption": false
       }
     }
     ```
2. **Core App Store Compliance Safeguards:**
   - **Privacy Manifest (`ITMS-91053`):** Declare `privacyManifests` (`NSPrivacyTracking`, `NSPrivacyAccessedAPITypes`, `NSPrivacyCollectedDataTypes`) matching App Store Connect Privacy Nutrition Labels 1:1.
   - **Guideline 5.1.1(v):** Working in-app account deletion calling `DELETE /api/account` and clearing Keychain tokens.
   - **Guideline 3.1.1:** Hide external checkout/upgrade URLs on `Platform.OS === "ios"`.
   - **Guideline 5.1.2(i) & EU AI Act Art. 50:** Explicit AI consent modal before first AI request + clear AI disclosure.
   - **Guideline 1.2 (if UGC/Community exists):** EULA link (`/terms`), client content filter, Report button, and Block/Unblock user controls.
   - **Permissions:** Feature-specific `NSCameraUsageDescription` / `NSPhotoLibraryUsageDescription`; remove unused permissions (e.g. `RECORD_AUDIO`).
3. **`eas.json` production profile:**
   - Set `"cli": { "appVersionSource": "remote" }` and `"production": { "autoIncrement": true }` so build numbers auto-increment cleanly.
   - Pin explicit production public env vars (`EXPO_PUBLIC_API_BASE_URL`, `EXPO_PUBLIC_APPLE_SIGN_IN_ENABLED`, `EXPO_PUBLIC_AUTH_EMAIL_FLOWS_ENABLED`) inside `eas.json` (never secrets).

### Automated Pre-Build Gate (Run Before Every Upload)
```bash
source /Volumes/WD_BLACK/System/Scripts/wd_black_env.sh
cd <project>/app/apps/mobile

# 1. Unit tests, typecheck & iOS JS bundle export
pnpm test
pnpm typecheck
EXPO_PUBLIC_API_BASE_URL=https://<prod-domain> \
EXPO_PUBLIC_APPLE_SIGN_IN_ENABLED=true \
EXPO_PUBLIC_AUTH_EMAIL_FLOWS_ENABLED=false \
pnpm build

# 2. Verify introspected iOS entitlements include BOTH applesignin & associated-domains
npx expo config --type introspect --json | python3 -c '
import json, sys
e = json.load(sys.stdin).get("ios", {}).get("entitlements", {})
assert "com.apple.developer.applesignin" in e, f"Missing applesignin entitlement: {e}"
assert "com.apple.developer.associated-domains" in e, f"Missing associated-domains entitlement: {e}"
print("Entitlements OK:", e)
'

# 3. App Store metadata audit (must have critical=0, high=0)
python3 /Volumes/WD_BLACK/Documents/SoftwareFactory/sandbox/app-store-compliance/scripts/metadata-audit.py metadata
```

---

## 4. Build & Upload to TestFlight (Local EAS vs Cloud vs Manual Xcode)

### Option A: Local EAS Build + EAS Submit (Default / Recommended on Mac mini)
Free and unlimited (consumes zero EAS Cloud iOS build quota — saving the Free tier's 15 iOS builds/month shared across the Expo account for CI or clean-room fallback), faster on Apple Silicon, and still reuses EAS remote signing credentials (Distribution Certificate, Provisioning Profile, and App Store Connect API Key).

1. **One-time Mac setup & EAS project link (run `eas init` inside the mobile app dir, NEVER at monorepo root!):**
   ```bash
   source /Volumes/WD_BLACK/System/Scripts/wd_black_env.sh
   HOMEBREW_NO_AUTO_UPDATE=1 brew install cocoapods fastlane
   # If Homebrew's postinstall sandbox cannot write into WD_BLACK HOMEBREW_CACHE, run:
   # HOMEBREW_CACHE=/private/tmp/brew-pi HOMEBREW_TEMP=/private/tmp HOMEBREW_LOGS=/private/tmp TMPDIR=/private/tmp \
   #   brew postinstall ca-certificates openssl@4 ruby && rm -rf /private/tmp/brew-pi
   # Ensure Apple WWDR G3/G6 intermediate certs are in login.keychain-db so `security find-identity -v` validates certs:
   security add-certificates -k ~/Library/Keychains/login.keychain-db \
     /Applications/Xcode.app/Contents/SharedFrameworks/DVTFoundation.framework/Versions/A/Resources/AppleWWDRCA-2030.cer \
     /Applications/Xcode.app/Contents/SharedFrameworks/DVTFoundation.framework/Versions/A/Resources/AppleWWDRCAG6.cer

   cd <project>/app/apps/mobile
   eas whoami   # or `eas login` if not signed in
   eas init --account <expo-account>
   eas config --platform ios --profile production
   ```
   *(Verify `extra.eas.projectId` and `owner` were added to `app/apps/mobile/app.json`, and no stray `app.json` was created at repo root. Keep CocoaPods cache symlinked to `/Volumes/WD_BLACK/System/Caches/CocoaPods` to protect the internal SSD.)*

2. **Build locally & upload to TestFlight (2-step so failed uploads do not require recompiling):**
   ```bash
   source /Volumes/WD_BLACK/System/Scripts/wd_black_env.sh
   export PATH="/opt/homebrew/bin:$PATH"
   export FASTLANE_GEM_HOME="/Volumes/WD_BLACK/System/Environments/fastlane-gems"
   export EAS_LOCAL_BUILD_WORKINGDIR="/Volumes/WD_BLACK/System/Temp/eas-local-build"
   OUT_IPA="/Volumes/WD_BLACK/System/Temp/<app>-production.ipa"
   KEY_TMP="$(mktemp -d /private/tmp/eas-keychain.XXXXXX)" && chmod 700 "$KEY_TMP"
   trap 'rm -rf "$KEY_TMP" "$EAS_LOCAL_BUILD_WORKINGDIR"' EXIT

   cd <project>/app/apps/mobile
   # Keep the tiny ephemeral keychain/.p12 on local APFS for macOS securityd:
   TMPDIR="$KEY_TMP" eas build --platform ios --profile production --local --non-interactive --output "$OUT_IPA"
   rm -rf "$KEY_TMP"

   # Upload to App Store Connect / TestFlight (omit --what-to-test; EAS restricts changelog to Enterprise):
   eas submit --platform ios --profile production --path "$OUT_IPA" --non-interactive --wait
   rm -f "$OUT_IPA"
   ```
   - Projects with a wrapper script (e.g. `rub-mobile`'s `npm run eas:ios` → `scripts/eas-ios-local.sh`) handle the `WD_BLACK` paths, ephemeral keychain cleanup, and `.ipa` deletion automatically (retaining the `.ipa` on submit failure or `--keep-ipa`).
   - **Important:** EAS Submit only uploads the `.ipa` into **App Store Connect → TestFlight / Builds**. It does **NOT** submit the app for App Store Review or publish it publicly.
   - **Housekeeping:** `eas build --local` leaves `.xcarchive` bundles under `~/Library/Developer/Xcode/Archives` (~60–100 MB each, useful for dSYMs); prune older archives periodically.

### Option B: EAS Cloud Build + EAS Submit (Fallback)
Use only when building off-Mac (e.g., Linux CI) or debugging a local Xcode/CocoaPods issue. Counts against the Expo Free plan monthly allowance (15 iOS builds/month shared across all projects on the account).
```bash
source /Volumes/WD_BLACK/System/Scripts/wd_black_env.sh
cd <project>/app/apps/mobile
eas build --platform ios --profile production --auto-submit
```
- **First-time interactive prompts:** Enter your Apple Developer account **email + password + 6-digit 2FA code** (not the 10-character Team ID) and allow EAS to generate/store the **Apple Distribution Certificate**, **Provisioning Profile**, and **App Store Connect API Key**. Subsequent local or cloud builds reuse those stored credentials automatically.

### Option C: Manual Local Xcode Archive (Alternative without EAS CLI)
Requires `cocoapods` installed on the Mac mini. Always pass public env vars explicitly so local `.env` files cannot override them:
```bash
cd <project>/app/apps/mobile
EXPO_PUBLIC_API_BASE_URL=https://<prod-domain> \
EXPO_PUBLIC_APPLE_SIGN_IN_ENABLED=true \
EXPO_PUBLIC_AUTH_EMAIL_FLOWS_ENABLED=false \
npx expo prebuild --platform ios --clean
cd ios && pod install && open <AppName>.xcworkspace
# Xcode: Any iOS Device (arm64) -> Product -> Archive -> Distribute App -> App Store Connect
```

---

## 5. Installing & Testing on a Real iPhone via TestFlight

1. Install Apple's **TestFlight** app from the iOS App Store on your physical iPhone.
2. In **App Store Connect → `<App>` → TestFlight**:
   - Wait ~5–15 minutes for the uploaded build to move from *Processing* → *Ready to Test*.
   - Under **Internal Testing** (instant, no Apple review required): create a group, add your Apple Developer account, enable **Automatic Distribution**, and attach the build.
3. Open **TestFlight** on the iPhone and tap **Install**.

### Troubleshooting: TestFlight Asks for an "Invitation Code / Redeem"
- Check the inbox (including **Spam / Promotions**) of the invited Apple Developer email for *"You're invited to test `<App>`"*.
- Tap **View in TestFlight** directly on the iPhone, **or** copy the uppercase **Redeem code** below that button and paste it into **TestFlight → Redeem** (this works even if the iPhone uses a different personal Apple ID than the Developer account).
- Alternatively, invite the iPhone's exact Apple ID under **App Store Connect → Users and Access** (role: Developer) and add it to the **Internal Testing** group.
- *Distinction:* TestFlight uses an **Apple ID** solely to download the build onto the iPhone; your app's **demo reviewer account** is only used to sign in *inside* the installed app.

### Mandatory Physical-Device QA Before Submission
- [ ] Sign in with Apple end-to-end (`<scheme>://auth/callback` returns cleanly into app)
- [ ] Sign in with Google end-to-end
- [ ] Core app screens (no clipped text, no broken assets, clean dark/light theme)
- [ ] AI consent modal appears before first AI request and persists/revokes in Settings
- [ ] **Settings → Delete Account** tested on a disposable account; verify re-login fails afterward

---

## 6. Final App Store Connect Submission Checklist

Only perform these once your final TestFlight build is verified on a real device:

- [ ] Provision a **dedicated non-2FA demo reviewer account** on `https://<prod-domain>` populated with sample data and active quota; enter credentials in **App Review Information → Sign-In Information**.
- [ ] Paste review instructions (`app/apps/mobile/metadata/review_information/notes.txt`) into **App Review Notes**, enter an international phone number (`+84...`), and attach a short physical-device screen recording link.
- [ ] Capture fresh screenshots from the **exact build being submitted** (never login/splash screens; no personal email/tokens visible):
  - **iPhone 6.9" / 6.5" (Dynamic Island):** 5–6 screenshots
  - **iPad 13":** 3–5 screenshots (required whenever `supportsTablet: true`)
- [ ] Copy audited localized metadata (`en-US`, `vi`, etc.) from `app/apps/mobile/metadata/`.
- [ ] Fill **App Privacy (Nutrition Labels)** matching `app.json` `privacyManifests` 1:1.
- [ ] Complete **2026 Age Rating** and **Social Media Capability** questionnaires honestly (including AI chat & UGC disclosures).
- [ ] Verify **Apple Developer Program** agreements (including regional attachments) and **EU DSA Trader Status**.
- [ ] Set **Storefront Availability** (exclude China mainland unless MIIT/CAC filing is completed).
- [ ] Select the final tested build in **App Store → iOS App → Build**, update `.app-review-readiness.json`, and click **Submit for Review**.
