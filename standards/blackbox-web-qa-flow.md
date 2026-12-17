# Black-Box Chrome Web QA Flow Standard — SoftwareFactory (`sf webqa`)

> Luồng kiểm thử tự động trên **Google Chrome thật (CDP)** cho mọi website dự án (ví dụ OnlyDict, `https://trade.mexxai.com/`, hoặc bất kỳ web app staging/production/localhost nào) theo nguyên tắc **100% Black-Box từ URL — tuyệt đối không đọc hay chọc vào mã nguồn `projects/*`**.

---

## 1. Nguyên tắc bất biến (Hard Invariants)

1. **URL-Only Reconnaissance (Không chạm source code dự án)**:
   - Đầu vào duy nhất là **link website (`http://` hoặc `https://`)**.
   - Bộ kiểm tra biên (`BlackBoxBoundaryError`) từ chối ngay mọi đường dẫn cục bộ (`projects/...`, `file://`, `chrome://`, `javascript:`) và không cho phép đọc/ghi output hay scenario bên trong `<SF_ROOT>/projects/`.
   - Mọi thông tin (nút Đăng nhập/Đăng ký, modal, tab, trường form, OAuth, CAPTCHA, menu điều hướng, lỗi runtime) đều được thu thập trực tiếp từ DOM đã render trên Chrome thật.
2. **Cách ly Chrome Profile chuẩn SoftwareFactory**:
   - Dùng profile QA riêng `web-qa` (port CDP `9226`, lưu tập trung tại `/Volumes/WD_BLACK/Documents/SoftwareFactory/shared/chrome-profiles/web-qa`, cờ `--use-mock-keychain`, đóng êm qua CDP `Browser.close` + flush cookie).
   - Không làm ảnh hưởng phiên đăng nhập cá nhân trong `shared`, `feedcontrolbot`, hay `language-extension`.
   - Hỗ trợ `--fresh-context` (tạo incognito browser context tạm qua CDP `Target.createBrowserContext`, tự huỷ sau khi test xong — 0 tác động lên cookie hiện có).
3. **An toàn thao tác & Tôn trọng cổng bảo vệ (No CAPTCHA Bypass)**:
   - **Tuyệt đối không bypass** CAPTCHA / Cloudflare Turnstile / reCAPTCHA / hCaptcha. Gặp cổng chống bot sẽ dừng sạch với trạng thái `BLOCKED` (hoặc tạm dừng chờ người dùng xử lý trực tiếp trên Chrome khi chạy `--interactive`).
   - Khi tự động khám phá UI (`explore`), danh sách chặn song ngữ Anh/Việt ngăn tự bấm các nút phá huỷ hoặc giao dịch tài chính (`Delete`, `Xoá`, `Buy`, `Sell`, `Đặt lệnh`, `Thanh toán`, `Rút tiền`, `Đăng xuất`...).
4. **Bảo mật tài khoản test**:
   - Tài khoản test tự tạo được lưu cục bộ vào `<SF_ROOT>/shared/credentials/web-qa-accounts.json` (gitignored, quyền file `0600`).
   - Mật khẩu và token luôn được che (`<REDACTED>`) trong log, `report.json`, `report.md`, và `blueprint.json`.

---

## 2. Kiến trúc 5 giai đoạn của luồng

```text
[URL Website]
     │
     ▼
1. DISCOVER (URL-only live DOM recon)
   ├─ Xác định auth_state (authenticated / unauthenticated / unknown)
   ├─ Dò trigger & mở bề mặt Login / Signup (hỗ trợ cả trang riêng, modal, 2-hop Header -> Modal -> Tab)
   ├─ Phân loại ngữ nghĩa input (email, username, display_name, password, confirm_password, terms_checkbox)
   ├─ Phát hiện OAuth / CAPTCHA / Email Verification / Error overlay
   └─ Xuất blueprint.json + ảnh chụp màn hình
     │
     ▼
2. SIGNUP + AUTO MAIL OTP / VERIFICATION LINK (Tạo tài khoản test tự động)
   ├─ Tự dùng Gmail plus-addressing (`<gmail>+sfqa-<site>-<ts>@gmail.com`) để mọi mail xác nhận đổ về 1 hộp thư Gmail thật
   ├─ Điền form an toàn cho SPA (CDP Input.insertText + fallback native setter React/Vue)
   ├─ Nếu web yêu cầu OTP (ô đơn hoặc 6 ô tách rời) hoặc link kích hoạt -> tự động đọc Gmail theo 3 tầng (`gmail-cli` -> `IMAP` -> `chrome-gmail`)
   ├─ Tự nhập mã OTP / mở link xác minh và xác nhận trạng thái đã đăng nhập
   └─ Lưu tài khoản vào shared/credentials/web-qa-accounts.json (0600)
     │
     ▼
3. LOGIN (EMAIL HOẶC GOOGLE / GMAIL OAUTH) & SESSION PERSISTENCE
   ├─ Tái sử dụng session đang đăng nhập trên Chrome profile (hoặc tự điền từ vault / --email --password)
   - Hỗ trợ `--via-google` / `--auth-provider google` (hoặc tự fallback nếu web OAuth-only hoặc passwordless magic-link): bấm nút "Continue with Google" / GSI iframe, xử lý cả popup lẫn redirect, chọn tài khoản Gmail & xác nhận consent
   - Tự động hoàn tất **luồng Onboarding nhiều bước** sau khi đăng nhập/đăng ký (điền workspace/company/website/description, chọn dropdown `<select>` & ARIA combobox, radio, thẻ lựa chọn role/goal, tick điều khoản, tự bỏ qua bước mời đồng đội/kết nối ngoài, chọn gói miễn phí và dừng sạch nếu gặp paywall thẻ tín dụng hoặc CAPTCHA)
   - Nếu chưa có tài khoản & bật --auto-register -> tự động gọi Bước 2
   - Hỗ trợ **2FA (Authenticator app / TOTP RFC 6238)** hoàn toàn offline: nhận diện riêng màn 2FA (`totp_2fa_detected`) tách khỏi OTP email, tự sinh mã 6–8 chữ số (`SHA1`/`SHA256`/`SHA512`) từ khóa Base32 hoặc `otpauth://totp/...` truyền qua `SF_WEBQA_TOTP_SECRET` / `--totp-secret` hoặc đã lưu trong vault `0600` (không bao giờ gửi secret ra web ngoài). Nếu thiếu secret sẽ dừng sạch với blocker `needs_totp_2fa` (hoặc chờ người dùng nhập tay khi chạy `--interactive`).
   - Hỗ trợ **tự thiết lập 2FA (`setup-2fa` / `--setup-2fa`)**: tìm trang bảo mật (hoặc `--setup-2fa-url`), xác nhận lại mật khẩu nếu có, đọc khóa Base32 / `otpauth://` từ DOM (tự làm mờ QR & secret trước khi chụp ảnh PNG), gửi mã TOTP xác minh và lưu secret đã che vào vault `0600`.
   - Reload toàn trang (F5) để xác nhận cookie/token giữ phiên ổn định
     │
     ▼
4. OPERATE / EXPLORE (Thao tác kiểm thử giao diện)
   ├─ Duyệt tự động các route nội bộ cùng origin (--max-pages), bấm tab an toàn, thử ô search vô hại
   ├─ Hoặc chạy kịch bản thao tác JSON black-box (--scenario <file.json>)
   └─ Ghi nhận real-time: console.error, JS uncaught exception, HTTP >=400, lỗi blank screen/overlay
     │
     ▼
5. ROUNDTRIP & EVIDENCE REPORT
   ├─ Tuỳ chọn --verify-roundtrip: Đăng xuất -> Xác nhận đã thoát -> Đăng nhập lại
   └─ Xuất báo cáo tại assessments/web-qa/<site-slug>/<run-id>/ (report.md, report.json, blueprint.json, screenshots/*.png)
```

---

## 3. Lệnh sử dụng nhanh (`sf webqa`)

```bash
# Load CLI (nếu chưa source trong ~/.zshrc)
source /Volumes/WD_BLACK/Documents/SoftwareFactory/scripts/factory-cli.sh

# 0. Kiểm tra Gmail / thiết lập đăng nhập Gmail 1 lần trên Chrome QA profile (port 9226)
sf webqa init-profile
sf webqa gmail-status --check-chrome
sf webqa gmail-setup --profile web-qa   # Đăng nhập Gmail 1 lần duy nhất để dùng Google OAuth & chrome-gmail

# 1. Khảo sát thuần từ link website (không chạm mã nguồn dự án)
sf webqa discover https://trade.mexxai.com/

# 2. Đăng nhập bằng tài khoản Gmail (Google OAuth: hỗ trợ cả popup lẫn redirect)
sf webqa run https://<onlydict-url>/ --via-google --gmail-account paduc.work@gmail.com --verify-roundtrip

# 3. Tạo tài khoản mới bằng Gmail plus-addressing & TỰ ĐỘNG lấy mã OTP / link kích hoạt từ Gmail
sf webqa run https://<onlydict-url>/ --signup-new --email-base paduc.work@gmail.com --verify-roundtrip

# 4. Chạy trọn luồng cho trade.mexxai.com (discover -> signup/login -> F5 -> explore -> logout/relogin)
sf webqa run https://trade.mexxai.com/ --verify-roundtrip --keep-open

# 5. Kiểm tra thủ công bộ đọc mã OTP / link từ Gmail
sf webqa mail-check --to paduc.work@gmail.com --site onlydict.com --mail-source auto

# 6. Chạy tạo tài khoản sạch trong incognito context (không ảnh hưởng cookie đang lưu)
sf webqa run https://<site-url>/ --signup-new --fresh-context

# 7. Đăng nhập có 2FA (TOTP offline) hoặc tự bật 2FA & kiểm tra roundtrip đăng xuất -> đăng nhập lại
SF_WEBQA_EMAIL=qa@example.com SF_WEBQA_PASSWORD=... SF_WEBQA_TOTP_SECRET=... sf webqa login https://<site-url>/ --auth-provider email
SF_WEBQA_EMAIL=qa@example.com SF_WEBQA_PASSWORD=... sf webqa setup-2fa https://<site-url>/ --setup-2fa-url /settings/security --verify-roundtrip

# 8. Xem / lưu khóa TOTP / xoá danh sách tài khoản test đã tạo (mật khẩu & secret luôn được che)
sf webqa accounts list
SF_WEBQA_TOTP_SECRET=<base32-or-otpauth-uri> sf webqa accounts set-totp https://<site-url>/ --email qa@example.com
sf webqa accounts clear https://trade.mexxai.com/
```

---

## 4. Kịch bản thao tác tuỳ biến (`--scenario`)

Có thể truyền file JSON đặt bên ngoài `projects/` (ví dụ `sandbox/qa-scenarios/trade-smoke.json`):

```json
{
  "name": "trade-smoke",
  "steps": [
    { "action": "screenshot", "label": "after_login" },
    { "action": "click_text", "text": "Markets" },
    { "action": "wait", "seconds": 1.0 },
    { "action": "assert_no_errors" },
    { "action": "reload" },
    { "action": "screenshot", "label": "markets_reloaded" }
  ]
}
```

Các action hỗ trợ: `goto`, `click_text`, `click`, `fill`, `press`, `wait`, `reload`, `screenshot` (hỗ trợ `redact_selectors` / `redact_2fa`), `capture_totp_secret`, `fill_totp` (hỗ trợ `fresh_step`, `min_remaining`, `submit`, `trust_device`), `setup_2fa`, `assert_text`, `assert_url_contains`, `assert_no_errors`.

---

## 5. Mã thoát CLI (Exit Codes)

| Exit Code | Verdict | Ý nghĩa |
|---|---|---|
| `0` | `PASS` / `WARN` | Luồng chạy hoàn tất (kiểm tra `report.md` nếu có cảnh báo runtime/console) |
| `1` | `FAIL` | Có bước thất bại (ví dụ lỗi form, không tìm thấy form khi đăng nhập, lỗi hệ thống) |
| `2` | `ERROR` | Vi phạm ranh giới URL-only hoặc tham số CLI không hợp lệ |
| `3` | `BLOCKED` | Gặp CAPTCHA / OTP xác minh email / OAuth-only (chạy lại với `--interactive` để xử lý trên Chrome) |
