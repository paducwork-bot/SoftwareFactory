# SoftwareFactory Black-Box Chrome Web QA Library (`shared/libs/web-qa`)

Zero-dependency Python 3 library driving real Google Chrome over CDP (`ManagedChromeSession`) to test any project website **strictly from its live URL without ever touching project source code**.

## Components

- `web_qa/account_vault.py`: URL-only boundary validation (`validate_target_url`, `ensure_non_project_path`), synthetic QA credential generator, gitignored `0600` local vault (`shared/credentials/web-qa-accounts.json`), and secret redaction.
- `web_qa/dom_inspector.py`: Bilingual (EN/VI) read-only DOM inspector discovering auth states, login/signup/logout/OAuth triggers (including Google GSI iframes), modal/page forms, split multi-box OTP inputs, CAPTCHA/OTP gates, and safe exploration targets.
- `web_qa/cdp_driver.py`: Pure-Python loopback WebSocket + CDP tab driver supporting persistent profile tabs, clean isolated incognito contexts (`Target.createBrowserContext`), popup tab attachment, and auxiliary Gmail tabs, plus real-time console/exception/network telemetry.
- `web_qa/google_oauth.py`: Google / Gmail OAuth flow driver (popup & same-tab redirect, Account Chooser, Consent screen) + `gmail-status` / `gmail-setup` Chrome profile session helpers.
- `web_qa/mail_verifier.py`: 3-tier read-only Gmail verification fetcher (`gmail-cli` -> `imap` -> `chrome-gmail`) with EN/VI OTP code and verification/magic link extraction.
- `web_qa/totp.py`: Zero-dependency offline RFC 6238 TOTP generator (Base32 secret & `otpauth://totp/...` URI, `SHA1`/`SHA256`/`SHA512`, `6–8` digits, `5–300s` period, fresh-step guard) + read-only 2FA setup DOM inspector (`INSPECT_TOTP_SETUP_JS`) with screenshot-blur selectors.
- `web_qa/blackbox_engine.py`: Full `discover` -> `signup` (with auto Gmail OTP/link) / `login` (Email + optional offline TOTP 2FA or `--via-google`) -> optional `setup_2fa` (enrolls TOTP, blurs QR/secret in screenshots, saves to `0600` vault) -> `reload_persistence` -> `explore` / `scenario` -> `logout_relogin` orchestrator.
- `web_qa/reporting.py`: Redacted JSON + Markdown + Blueprint + Screenshot evidence writer under `assessments/web-qa/`.

## Quick Programmatic Usage

```python
import sys
sys.path.insert(0, "/Volumes/WD_BLACK/Documents/SoftwareFactory/shared/libs/web-qa")

from web_qa import BlackBoxWebQAFlow, FlowConfig

flow = BlackBoxWebQAFlow(
    FlowConfig(
        target_url="https://trade.mexxai.com/",
        mode="full",
        verify_roundtrip=True,
    )
)
report = flow.execute()
print(report["verdict"], report["artifacts"]["report_md"])
```

See [standards/blackbox-web-qa-flow.md](../../../standards/blackbox-web-qa-flow.md) for full CLI and operational documentation.
