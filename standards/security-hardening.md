# SoftwareFactory & Mac mini M4 — Security Hardening & Operations Standard

> Tiêu chuẩn bảo mật thống nhất cho toàn bộ hệ sinh thái **SoftwareFactory** và máy chủ **Mac mini M4** (5 lớp: Network · Authentication · Execution · Credentials · Governance).
> Kiểm tra định kỳ bằng `sf security` ([audit_security_guard.sh](../scripts/audit_security_guard.sh)).

---

## 1. Năm lớp bảo mật cốt lõi

| Lớp | Kiểm soát bắt buộc | Vị trí thực thi |
|---|---|---|
| **1. Network** | macOS Application Firewall + Stealth Mode ON; `9router :20128`, Dashboard `:3456`, Preview `:3457`, Wildcard Preview Router `:3458`, Chrome CDP `9220–9299` chỉ bind `127.0.0.1`; SMB không share `WD_BLACK` & tắt Guest Access; SSH chỉ dùng khóa (`PasswordAuthentication no`, `PermitRootLogin no`); ARD/VNC chỉ chạy qua Tailscale; 4 domain quản trị sau Cloudflare Access | macOS Host, `~/.cloudflared/*.yml`, Cloudflare Zero Trust |
| **2. Authentication** | Fail-closed bắt buộc; mật khẩu băm `hashlib.scrypt` (16-byte salt); xác thực kép Cookie `sf_session` v3 (`HttpOnly; SameSite=Lax`, TTL 24h, thu hồi `jti` tức thì khi logout) + Scoped Bearer tokens (SHA-256) tại `/Volumes/WD_BLACK/System/SoftwareFactory/auth/` (`0700`/`0600`); kiểm tra `Host` (`421`) mọi HTTP method; `X-Frame-Options: DENY`, `CSP (frame-ancestors 'none')`, `HSTS` | `dashboard/auth_store.py`, `dashboard/server.py`, `sf auth` |
| **3. Execution** | Hai kill-switch mặc định an toàn (`SF_ALLOW_PUBLIC_TUNNEL_MUTATION=0`, `SF_DISABLE_SCOUT_EXEC=1`); preview mission mới dùng `p-<name>-<code>.mexxai.com` qua Wildcard Preview Router (`127.0.0.1:3458`, chỉ forward `3240–3299`, lưu route `0600` tại `/Volumes/WD_BLACK/System/SoftwareFactory/preview-routes.json`, không sửa `cloudflared` và chỉ publish khi bấm Deploy); GitHub Scout chạy trong Docker `--network none --read-only --cap-drop ALL` hoặc Seatbelt fail-closed; Workspace Terminal, HTTP Agent, AI CLI, Verifier H1/H2 và Kaizen Benchmark chạy qua Seatbelt (bỏ `shell=True`, tắt Docker socket mặc định cho agent); Preview tách origin riêng (`preview-<port>.localhost:3457` + HMAC ticket) và khóa SSRF | `dashboard/preview_router.mjs`, `dashboard/preview_router_store.py`, `dashboard/control_plane/{sandbox,verifier,github_scout,kaizen_benchmark,mission_engine}.py`, `dashboard/ssrf_policy.py`, `dashboard/preview_browser.py` |
| **4. Credentials** | Mọi secret nằm ngoài Git và phân quyền `0700`/`0600`; Telegram/Gmail OAuth secrets không truyền vào env AI CLI; Gmail attachment khóa mặc định trên Draft và giới hạn trong `shared/mail-attachments/`; redact output trước khi lưu `ai-cli-runs.json`; tách 3 vùng trình duyệt (Safari Personal vs Automation WD_BLACK vs Throwaway QA); tách backup key khỏi repo dự án | `dashboard/tool_connectors.py`, `dashboard/mcp_servers/{gmail_mcp,telegram_mtproto_mcp}.py`, `standards/chrome-profile-standard.md`, `standards/offsite-backup.md` |
| **5. Governance** | `merge_policy = auto_branch` bắt buộc cho `factory`, `onlydict`/`language-extension`, `bottradeforex-clone`; Telegram `/approve <run_id> <hash8>` chống duyệt diff cũ; cấu hình trần token/chu kỳ Kaizen linh hoạt qua `sf kaizen budget`; Git hooks + Quality Gates G2/G3 + `sf security` | `scripts/sf_kaizen_cli.py`, `dashboard/control_plane/telegram_agent.py`, `scripts/audit_security_guard.sh` |

---

## 2. Đánh giá Egress Firewall (LuLu) & Lộ trình tách User `sf-runner` (P2.4)

### 2.1. Đánh giá LuLu (Outbound Egress Firewall)
- **Tương thích quy tắc WD_BLACK (`GEMINI.md`):** LuLu là macOS Network System Extension của Objective-See, bắt buộc cài vào `/Applications/LuLu.app` (~15 MB, rất nhẹ, không tạo cache lớn trên SSD nội bộ).
- **Quy tắc Allowlist bắt buộc trước khi bật chế độ Block** (để không làm đứt dịch vụ 24/7 hay kết nối ARD/Tailscale):
  1. `tailscaled` / Tailscale.app & Apple Remote Desktop (`ARDAgent`) — bảo toàn quản trị từ xa.
  2. `/opt/homebrew/bin/cloudflared` (3 tunnel production).
  3. `/opt/homebrew/bin/node` (`9router`, Next.js production apps, Playwright).
  4. `/opt/homebrew/bin/python3` (Dashboard, Prefect, Control Plane).
  5. `/Applications/Google Chrome.app` (chỉ profile Automation/QA) & `/Applications/Antigravity.app`.
- **Khuyến nghị triển khai:** Cài ở chế độ **Passive / Alert + Log** trong 48 giờ đầu để ghi nhận đủ allowlist cho automation, sau đó mới chuyển sang Block mặc định cho tiến trình lạ.

### 2.2. Lộ trình tách tài khoản Standard User `sf-runner` (Phased Migration)
Không chuyển toàn bộ dịch vụ 24/7 sang user mới trong cùng một lần. Tài khoản `sever` giữ vai trò quản trị + dữ liệu cá nhân (Safari, Apple ID, iCloud Keychain); `sf-runner` (Standard User, không có quyền `sudo`) chạy dịch vụ theo 3 đợt:

| Giai đoạn | Nhóm dịch vụ chuyển sang `sf-runner` | Điều kiện tiền đề cần kiểm tra |
|---|---|---|
| **Phase A** | Các tiến trình read-only / stateless (GitHub Scout static audit, `9router` loopback, static build runners) | Tạo group ACL dùng chung trên `/Volumes/WD_BLACK/Documents/SoftwareFactory` (chỉ đọc code + ghi `Temp/Logs` riêng); kiểm tra `launchd` user domain (`gui/<uid_runner>`) |
| **Phase B** | Prefect flows, Autonomous Kaizen workers, Control Plane verifiers | Kiểm tra quyền truy cập Docker socket (chỉ cấp khi thực sự cần), quyền `/Volumes/WD_BLACK/System/SoftwareFactory/factory.db` và thư mục `auth/` riêng |
| **Phase C** | Chrome Automation (`feedcontrolbot`, `web-qa`) | Kiểm tra macOS TCC permissions (Screen Recording/Automation nếu cần), `--use-mock-keychain` trên profile thuộc `sf-runner`, tách hoàn toàn khỏi Login Keychain của `sever` |

> **Điều kiện dừng/rollback:** Nếu bất kỳ LaunchAgent nào gặp `Operation not permitted` với ổ ngoài `/Volumes/WD_BLACK` hoặc TCC, giữ dịch vụ đó dưới `sever` cùng Seatbelt sandbox cho tới khi xử lý dứt điểm quyền ACL/TCC.

---

## 3. Lịch bảo trì định kỳ (P4)

| Tần suất | Hạng mục kiểm tra | Công cụ / Thao tác |
|---|---|---|
| **Mỗi commit / PR** | Quét secret mới, tệp credential, kiểm tra G2 | Git `pre-commit` / `pre-push`, `sf check <proj> --gate G2` |
| **Trước deploy** | Auth, security headers, rate limiting, ingress & Cloudflare Access (G3) | `sf check <proj> --gate G3`, `curl -sI https://<domain>/` |
| **Hàng tuần** | Kiểm toán tổng thể 5 lớp, dịch vụ mạng, bản vá macOS/Homebrew | `sf security`, `sf storage`, `softwareupdate -l` |
| **Hàng tháng** | Rà credential & Bearer tokens (`sf auth token list`), OAuth scopes, Tailscale devices, Cloudflare Access logs, diễn tập giải mã backup | `bash scripts/verify-onlydict-backup-restore.sh`, `sf auth status` |
| **Hàng quý** | Kiểm toán danh sách dự án active, `~/Library/LaunchAgents`, `/Library/LaunchDaemons`, khóa backup & quyền `sf-runner` | `sf health`, rà soát thủ công LaunchAgents/Daemons |

---

## 4. Quy trình ứng phó sự cố 5 bước (Incident Response Playbook — P4)

Khi phát hiện nghi ngờ lộ secret, tiến trình lạ, truy cập trái phép hoặc hành vi agent bất thường:

1. **Cách ly (Contain):**
   - Khóa ngay hai kill-switch: đảm bảo `SF_ALLOW_PUBLIC_TUNNEL_MUTATION=0`, `SF_DISABLE_SCOUT_EXEC=1`.
   - Tạm dừng dịch vụ bị ảnh hưởng (`launchctl bootout gui/$(id -u)/<label>`) hoặc ngắt Cloudflare Tunnel liên quan nếu bị tấn công từ Internet.
   - Không chạy `git reset --hard` hay xóa log vội.
2. **Bảo toàn bằng chứng (Preserve):**
   - Sao chép log liên quan (`/Volumes/WD_BLACK/System/Logs/`, `~/.cloudflared/cloudflared.err.log`, `factory.db` snapshot) vào thư mục sự cố `chmod 700` trên `/Volumes/WD_BLACK/Documents/SoftwareFactory/Backups/incident-<YYYYMMDD-HHMM>/`.
   - Ghi nhận danh sách tiến trình (`ps -axo pid,ppid,lstart,command`) và socket mạng (`lsof -nP -iTCP`).
3. **Thu hồi & cấp lại credential (Revoke & Rotate):**
   - Từ môi trường sạch (Safari trên máy quản trị): thu hồi ngay API keys, OAuth tokens (Google/GitHub/Cloudflare/Telegram), Bearer tokens (`sf auth token revoke <id>`), và chạy `sf auth bootstrap` để xoay vòng mật khẩu + `session_secret` (hủy lập tức toàn bộ phiên đăng nhập cũ).
   - Nếu nghi lộ SSH key: thay thế `~/.ssh/authorized_keys` và kiểm tra kết nối dự phòng trước khi đóng phiên hiện tại.
4. **Kiểm tra tính toàn vẹn (Verify Integrity):**
   - Quét `~/Library/LaunchAgents`, `/Library/LaunchDaemons`, crontab, `~/.zshrc`, `~/.ssh/authorized_keys`, `~/.cloudflared/*.yml` và `git status`/`git diff` trên các repo quan trọng.
   - Chạy `sf security` và `sf storage` để xác nhận không có cửa hậu hoặc rò rỉ dữ liệu.
5. **Khôi phục có kiểm chứng & Postmortem (Recover & Learn):**
   - Khởi động lại từng dịch vụ sau khi xác minh cấu hình sạch; kiểm tra khôi phục dữ liệu từ bản backup đã qua `verify-onlydict-backup-restore.sh` nếu cần.
   - Ghi postmortem vào `knowledge-base/lessons-learned/` và bổ sung test hồi quy vào `scripts/test_security_hardening_p1.py` hoặc `scripts/audit_security_guard.sh` để ngăn tái diễn.
