# Pattern: Chrome/CDP Automation

## Context

Dùng khi cần automation browser — crawling, testing, bot.

## Approaches

### 1. Playwright (chromecontroller)
- Dùng Playwright Python cho browser automation
- Multi-profile management
- Headless + headed modes

### 2. Chrome CDP Direct (feedcontrolbot)
- Chrome DevTools Protocol trực tiếp
- Cookie/session management
- Media download pipelines

### 3. Chrome Extension Testing (language-extension, onlydict)
- Plasmo framework cho Chrome extension
- Shadow DOM isolation cho content scripts
- Chrome test profile cho manual testing

## Centralized Chrome Profile Pattern (SoftwareFactory Managed)

```bash
# Factory centralized profiles (single source of truth in factory.yaml)
shared/chrome-profiles/
├── shared/               # Default shared profile for all other projects (port 9220, --use-mock-keychain)
├── feedcontrolbot/       # Dedicated FeedControlBot crawler (port 9222, --use-mock-keychain)
└── language-extension/   # Dedicated OnlyDict web + extension QA (port 9224, --use-mock-keychain)

# Manage via SoftwareFactory CLI (zero project-local profile folders or symlinks)
sf chrome list
sf chrome open shared                       # Dùng profile chung (port 9220)
sf chrome create my-bot --project projects/automation/my-bot --write-launcher projects/automation/my-bot/bin/open-chrome-profile.sh
sf chrome close my-bot                      # Đóng êm (settle + CDP Browser.close + AppKit + main PID fallback)
sf chrome repair my-bot                     # Phục hồi tường minh khi profile dừng bị stale lock / unclean_last_exit
sf chrome doctor                            # Kiểm tra chỉ đọc (cấu trúc, crash temp, lock, exit_type & stray profiles)
```

- Tiêu chuẩn đầy đủ về session, tắt/mở và delay: `standards/chrome-profile-standard.md`
- Thư viện Python dùng lại sẵn có lock + attach-first + pacing + circuit-breaker: `shared/libs/chrome-manager/chrome_session.py`

## Canonical Launch & Graceful Shutdown Pattern (macOS)

Áp dụng bắt buộc cho mọi dự án macOS dùng persistent `--user-data-dir` (đặc biệt khi chạy qua `launchd`/Prefect hoặc có nhiều entrypoint như runner + dashboard + debug script):

### 1. Single Canonical Launch Entrypoint (Không bao giờ lệch Keychain)

Mọi nơi mở cùng một Chrome profile (crawler, dashboard, debug script, mở tay để đăng nhập) **phải dùng chung đúng 1 bộ flag**:

```bash
exec "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome" \
  --user-data-dir="$PROFILE_DIR" \
  --profile-directory=Default \
  --remote-debugging-address=127.0.0.1 \
  --remote-debugging-port="$DEBUG_PORT" \
  --use-mock-keychain \
  --no-first-run \
  --no-default-browser-check \
  --new-window "$START_URL"
```

- **Tuyệt đối không trộn lẫn** có `--use-mock-keychain` và không có `--use-mock-keychain` trên cùng 1 profile: trên macOS, hai chế độ dùng 2 khóa `OSCrypt` khác nhau (mock key vs `Chrome Safe Storage` trong macOS Keychain). Trộn lẫn sẽ gây `Failed to decrypt token for service`, lệch mã hóa `v10`/`v11`, và mất sạch cookie/login session.
- Luôn cung cấp **1 script mở tay chuẩn** cho dự án (ví dụ `language-extension/project-os/scripts/open-chrome-test-profile.sh`, `feedcontrolbot/app/feedcrawler-runner/bin/open-chrome-profile.sh`) và dùng 1 helper `build_chrome_args()` dùng chung trong code.

### 2. Long-Lived Browser + Attach Qua CDP (Ưu tiên)

- Khi Chrome đã mở sẵn trên profile (ví dụ user mở qua script chuẩn hoặc Dashboard): automation nên **detect main process + DevTools port đang chạy** rồi mở tab tạm (`Target.createTarget` hoặc `chromium.connectOverCDP`), xong việc chỉ đóng đúng tab/context của mình (`Target.closeTarget`) — **không spawn thêm tiến trình thứ 2 và không kill Chrome của user**.

### 3. Graceful Shutdown Hierarchy (Khi chạy ngầm không có user)

Chromium `SQLitePersistentCookieStore` commit cookie theo chu kỳ ~30s hoặc khi thoát êm. Khi automation tự mở Chrome để chạy batch:

1. **Ưu tiên 1 — CDP `Browser.close`**: gửi lệnh `Browser.close` qua browser WebSocket (`/json/version` → `webSocketDebuggerUrl`) và chờ tối đa ~15 giây để Chrome flush sạch `Cookies`/SQLite và tự xoá `SingletonLock`.
2. **Ưu tiên 2 — `SIGTERM` chỉ cho main browser PID**: nếu CDP không phản hồi, chỉ gửi `SIGTERM` cho **duy nhất tiến trình Chrome chính** (lọc bỏ toàn bộ helper có `--type=*` như `--type=utility` Network Service, `--type=renderer`, `--type=gpu-process`). Bắn `SIGTERM` đồng loạt vào helper sẽ giết Network Service trước khi kịp ghi `Cookies`.
3. **Phương án cuối — `SIGKILL`**: chỉ dùng sau khi `SIGTERM` đã timeout (~10s).
4. **Dọn stale lock an toàn**: chỉ xoá `SingletonLock`/`SingletonSocket`/`SingletonCookie`/`DevToolsActivePort` khi đã xác nhận không còn main Chrome process nào đang chạy trên `profile_dir` và PID trong `SingletonLock` đã chết.

### 4. Dấu hiệu chẩn đoán sớm profile bị lỗi

- `stderr` có `Failed to decrypt token for service AccountId-...` → lệch keychain (`--use-mock-keychain` vs Keychain thật).
- `Default/Cookies` có `mtime` đứng im dù Chrome vẫn mở/đóng nhiều lần, hoặc xuất hiện nhiều file rác `.com.google.Chrome.Network Persistent State.*` / `.com.google.Chrome.TransportSecurity.*` và stale `SingletonLock` → Chrome bị kill ngang trước khi flush.

## Rules

1. **Profiles are credentials** — never commit to git
2. **One profile, one purpose** — don't share between interactive and automated
3. **One profile, one keychain mode** — never mix `--use-mock-keychain` and real macOS Keychain on the same `user-data-dir`
4. **Graceful shutdown only** — always close via CDP `Browser.close` or `Cmd+Q`; never `SIGTERM`/`SIGKILL` `--type=*` helper processes
5. **Headless profiles** — no GPU, no extensions unless needed
6. **Session rotation** — refresh tokens/cookies periodically
7. **Fingerprint awareness** — automation profiles may need fingerprint protection

## Projects Using This

- **chromecontroller**: Multi-profile management system
- **feedcontrolbot**: Social media crawling (`feedcrawler/chrome.py` + `bin/open-chrome-profile.sh`)
- **language-extension**: Extension testing (`project-os/scripts/open-chrome-test-profile.sh`)
- **onlydict**: Browser testing

## References

- `knowledge-base/lessons-learned/2026-11_chrome-profile-management.md`
- `knowledge-base/lessons-learned/2026-12_chrome-sticky-crash-and-fail-closed-repair.md`
- `knowledge-base/postmortems/2026-11-30_chrome-session-loss-feedcontrolbot.md`
- `knowledge-base/postmortems/2026-12-20_chrome-sticky-crash-and-repair.md`
