# Lesson: Chrome Profile Management

**Date:** 2026-11
**Source projects:** feedcontrolbot, chromecontroller, language-extension, onlydict
**Category:** DevOps / Shared Resources

## Context

Nhiều dự án trong factory cần dùng Chrome profiles:
- `feedcontrolbot` — automation crawl social media
- `chromecontroller` — quản lý Chrome instances
- `language-extension` — test Chrome extension
- `onlydict` — test browser behavior

## Problem

Mỗi dự án tạo Chrome profile riêng:
- `feedcontrolbot/.chrome-profile-run/` — full Chrome profile (~50MB)
- `chromecontroller/profiles/` — 4 profiles
- `language-extension/.chrome-test-profile/` — test profile

**Hậu quả:**
- Mỗi dự án mới phải login lại tất cả services
- Tốn disk (mỗi profile ~50-100MB)
- Không nhất quán — dự án A có extension X, dự án B không có
- Khi thay đổi password/MFA → phải update từng profile riêng

## Solution

Factory centralizes all persistent Chrome profiles under `shared/chrome-profiles/` (registered in `factory.yaml`), with **zero Chrome profile folders stored inside individual projects**:

```
shared/chrome-profiles/
├── language-extension/   # OnlyDict web + extension QA (port 9224, --use-mock-keychain)
└── feedcontrolbot/       # FeedControlBot crawler sessions (port 9222, --use-mock-keychain)
```

Projects resolve their canonical profile path directly (never via project-local copies or symlinks), and SoftwareFactory manages them centrally:
```bash
sf chrome list
sf chrome path language-extension
sf chrome open feedcontrolbot
sf chrome close feedcontrolbot
sf chrome verify
```

## Rules Learned

1. **Không bao giờ commit Chrome profiles vào git** — chứa cookies, tokens
2. **Không inspect cookies/tokens** — chỉ check metadata (existence, size, timestamps)
3. **Backup profiles trước khi thay đổi lớn** — khó recreate login sessions
4. **Mỗi profile type có mục đích rõ** — default (interactive), testing (clean), automation (headless)
5. **Login sessions là tài sản** — treat Chrome profiles như credentials
6. **Đồng nhất Keychain mode 100% trên cùng 1 profile** — trên macOS, nếu dùng `--use-mock-keychain` (cần cho `launchd`/automation để tránh popup Keychain) thì **mọi** entrypoint kể cả script mở tay để login (`open-chrome-profile.sh`, dashboard, debug script) đều phải truyền `--use-mock-keychain` và `--profile-directory=Default`. Trộn lẫn Keychain thật và mock keychain sẽ làm hỏng giải mã `Cookies`/`token_service` (`Failed to decrypt token for service`) và mất sạch session.
7. **Không bao giờ kill ngang Chrome hoặc bắn `SIGTERM` vào helper process (`--type=*`)** — luôn đóng qua CDP `Browser.close` (hoặc `Cmd+Q`) và đợi Chrome flush `SQLitePersistentCookieStore` xuống đĩa; nếu fallback `SIGTERM`, chỉ nhắm đúng main browser PID.
8. **Tái sử dụng Chrome đang mở qua CDP thay vì spawn/kill từng job** — kiểm tra main Chrome process đang chạy trên profile; nếu có sẵn thì mở tab tạm qua CDP (`Target.createTarget`) và chỉ đóng đúng tab đó (`Target.closeTarget`) như chuẩn của `language-extension` và `feedcontrolbot`.
9. **Khi profile đã lệch `OSCrypt` (`v10`/`v11`) hoặc đọng hàng trăm file crash `.com.google.Chrome.*`** — backup profile cũ ra `/Volumes/WD_BLACK/System/Temp/...`, tạo thư mục profile sạch mới, rồi login lại bằng đúng script chuẩn.

## Related Postmortem & Pattern

- `knowledge-base/patterns/chrome-automation.md`
- `knowledge-base/postmortems/2026-11-30_chrome-session-loss-feedcontrolbot.md`
- `knowledge-base/postmortems/2026-12-20_chrome-sticky-crash-and-repair.md`
- `knowledge-base/lessons-learned/2026-12_chrome-sticky-crash-and-fail-closed-repair.md`

## Impact

- Giảm ~200MB duplicate profile data
- Tiết kiệm ~30 phút/dự án mới (login + setup)
- Nhất quán across projects
