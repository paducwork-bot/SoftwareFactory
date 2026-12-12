# Pattern: Black-Box Chrome Auto Login & Register Flow (`sf webqa`)

## Context

Dùng khi cần **tự đăng ký tài khoản test, tự đăng nhập (Email/Password hoặc Google OAuth), tự lấy mã OTP/link xác nhận từ Gmail, và thao tác kiểm thử UI trên Google Chrome thật** cho bất kỳ website dự án nào — đảm bảo **100% lấy thông tin từ link website, tuyệt đối không chọc vào mã nguồn `projects/*`**.

## Architecture in SoftwareFactory

- **CLI**: `sf webqa` → `scripts/web_qa_flow.py`
- **Core Library**: `shared/libs/web-qa/web_qa/` (`account_vault.py`, `dom_inspector.py`, `cdp_driver.py`, `google_oauth.py`, `mail_verifier.py`, `blackbox_engine.py`, `reporting.py`)
- **Dedicated Chrome QA Profile**: `shared/chrome-profiles/web-qa/` (port `9226`, `--use-mock-keychain`, quản lý bởi `ManagedChromeSession`)
- **Local Test Account Vault (gitignored, mode `0600`)**: `shared/credentials/web-qa-accounts.json`
- **Reports & Screenshots (gitignored)**: `assessments/web-qa/<site-slug>/<run-id>/`
- **Standard & Agent Skill**: `standards/blackbox-web-qa-flow.md` & `shared/agent-config/skills/blackbox-web-qa/SKILL.md`

## Canonical Commands

```bash
source /Volumes/WD_BLACK/Documents/SoftwareFactory/scripts/factory-cli.sh

# Khảo sát thuần URL (zero project access)
sf webqa discover https://<site-url>/

# Tự tạo tài khoản mới (tự dùng Gmail plus-addressing & tự lấy OTP/link từ Gmail)
sf webqa signup https://<site-url>/ --mail-source auto

# Chạy trọn luồng: discover -> signup/login -> F5 -> explore an toàn -> logout & re-login
sf webqa run https://<site-url>/ --signup-new --verify-roundtrip

# Đăng nhập bằng Gmail / Google OAuth (cần chạy `sf webqa gmail-setup --profile web-qa` 1 lần trước)
sf webqa run https://<site-url>/ --via-google --verify-roundtrip

# Nếu trang có Cloudflare Turnstile / CAPTCHA: điền sẵn form và chờ người dùng tích tay
sf webqa signup https://<site-url>/ --interactive --keep-open
```

## Proven Real-World Rules

1. **Username mặc định thuần chữ+số (6–18 ký tự, không `_`)**: tương thích cả những trang cấm ký tự đặc biệt như ViOTP.
2. **Mật khẩu mặc định không chứa `$`**: tránh xung đột allowlist ký tự đặc biệt và shell expansion.
3. **Không bao giờ bypass CAPTCHA**: phát hiện Cloudflare Turnstile / reCAPTCHA / hCaptcha → dừng sạch `BLOCKED` (hoặc tạm dừng chờ tích tay trong `--interactive`, sau khi tích xanh mới submit).
4. **An toàn khi explore**: danh sách chặn song ngữ Anh/Việt ngăn tự bấm các nút phá huỷ/tài chính (`Delete`, `Xoá`, `Buy`, `Sell`, `Đặt lệnh`, `Nạp tiền`, `Rút tiền`, `Thanh toán`...).
