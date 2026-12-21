# Chrome Profile & Session Lifecycle Standard — Software Factory

> Quy chuẩn bắt buộc quản lý Chrome profile, bảo toàn session/cookies, quy trình tắt/mở êm và delay/rate-limit trên toàn bộ hệ sinh thái SoftwareFactory.

---

## 1. Nguyên tắc tập trung (Centralized Only)

1. Hồ sơ automation nằm tại `/Volumes/WD_BLACK/Documents/SoftwareFactory/shared/chrome-profiles/` và được khai báo trong `factory.yaml` (`shared.chrome_profiles`). Preview và kiểm thử Chrome độc lập dùng `/Volumes/WD_BLACK/System/Chrome_Profiles/`.
2. **Tuyệt đối không lưu thư mục Chrome profile bên trong repo dự án** (không `.chrome-test-profile/`, `.chrome-feedcontrol-profile/`, `.chrome-profile-run/`, không tạo symlink `.chrome-profile` lồng ghép trong dự án).
3. **Không commit, không đọc/in nội dung bí mật**: Chrome profile chứa `Cookies`, OAuth tokens, `Login Data`, IndexedDB. Chỉ được kiểm tra metadata (tồn tại, kích thước, timestamp, số file tạm crash, trạng thái lock/CDP).

---

## 2. Kiến trúc bảo mật 3 vùng trình duyệt (3-Zone Browser Standard — P2.1)

Để cô lập tuyệt đối tài khoản cá nhân khỏi tiến trình tự động hoá và AI agents, toàn bộ trình duyệt trên Mac mini tuân thủ mô hình **3 vùng tách biệt**:

| Vùng (Zone) | Trình duyệt / Profile | Mục đích | CDP | Keychain & Quyền |
|---|---|---|---|---|
| **Zone 1 — Personal** | **Safari** (mặc định đang dùng) hoặc Chrome cá nhân tách biệt | Gmail chính, GitHub, ngân hàng, Cloudflare, Apple ID | **TẮT hoàn toàn** | Keychain chuẩn macOS · KHÔNG nằm trong `shared/chrome-profiles/` |
| **Zone 2 — Automation** | `shared/chrome-profiles/<bot>` trên `WD_BLACK` (vd: `shared`, `feedcontrolbot`) | `feedcontrolbot`, tài khoản bot / dịch vụ dự án | Chỉ loopback `127.0.0.1` | `--use-mock-keychain` · `chmod 0700` · **Cấm đăng nhập tài khoản cá nhân chính** |
| **Zone 3 — Throwaway QA** | `shared/chrome-profiles/web-qa` (hoặc ephemeral context trên `WD_BLACK`) | Kiểm thử web hộp đen, tài khoản test tổng hợp (`synthetic`) | Chỉ loopback `127.0.0.1` theo phiên | `--use-mock-keychain` · `chmod 0700` · Dọn sạch định kỳ |

> **Quy tắc cứng (Zero Personal Overlap):**
> 1. **Tuyệt đối không** dùng `shared` (hoặc bất kỳ profile nào có `--remote-debugging-port`) cho Gmail chính, GitHub admin, Cloudflare, hay tài khoản ngân hàng — các phiên đó thuộc **Zone 1 (Safari / Personal Browser)**.
> 2. Mọi profile trong `shared/chrome-profiles/` phải có quyền `0700`, chạy `--remote-debugging-address=127.0.0.1` (chỉ loopback), `--use-mock-keychain`, và không bao giờ gắn `--remote-allow-origins=*`.
> 3. Giữ mô hình **1 tiến trình Chrome / 1 logo Dock** cho từng profile Automation thông qua `ManagedChromeSession` + `ProfileLeaseRegistry` (tự tách window mới khi 2+ task chạy song song).

| Profile (`WD_BLACK`) | Vùng (`security_zone`) | Phạm vi (`scope`) | Dự án sử dụng | CDP Port | Keychain Mode | Mục đích |
|---|---|---|---|---|---|---|
| `shared` | `automation` | `shared` (mặc định) | Các dự án automation (`*`) | `9222` | `mock` | Profile automation mặc định cho bot/dịch vụ dự án (FeedControlBot, Mission Control) — **không chứa tài khoản cá nhân** |
| `web-qa` | `throwaway_qa` | `dedicated` (QA cô lập) | Kiểm thử Web QA | `9226` | `mock` | Profile QA dùng một lần cho tài khoản test tổng hợp (`--profile web-qa`) |

### Khi nào dùng `shared` (`automation`) vs profile riêng (`dedicated` / `throwaway_qa`)?

- **Dùng `shared` (`automation`, port `9222`)** cho tác vụ automation bot/dịch vụ nội bộ để tận dụng `ManagedChromeSession` + `ProfileLeaseRegistry`.
- **Dùng `web-qa` (`throwaway_qa`, port `9226`)** hoặc tạo profile riêng (`sf chrome create <tên-dự-án>`) khi kiểm thử ứng dụng mới hoặc cần cô lập cookie hoàn toàn khỏi bot automation.

---

## 3. Quy trình chuẩn để dự án tạo profile riêng

### Bước 1: Khởi tạo & đăng ký tập trung bằng `sf chrome create`

```bash
# Tạo profile riêng, tự cấp phát CDP port duy nhất (9226, 9228, ...),
# tự đăng ký vào factory.yaml, và (tuỳ chọn) sinh sẵn script launcher chuẩn:
sf chrome create <project-name> \
  --project projects/<category>/<project-name> \
  --description "Dedicated Chrome profile for <project-name>" \
  --url "about:blank" \
  --write-launcher projects/<category>/<project-name>/bin/open-chrome-profile.sh
```

Lệnh này tự động đảm bảo:
- Thư mục nằm đúng tại `/Volumes/WD_BLACK/Documents/SoftwareFactory/shared/chrome-profiles/<project-name>/`.
- Cổng CDP được cấp theo các hồ sơ đã đăng ký trong `factory.yaml`. Nếu cổng bận khi khởi động, lệnh mở báo lỗi.
- Khoá cứng `profile_directory: Default` và `keychain_mode: mock`.

### Bước 2: Tích hợp vào dự án

- **Python**: ưu tiên dùng trực tiếp `shared/libs/chrome-manager/chrome_session.py` (`ManagedChromeSession("<project-name>")` + `PacingController`), hoặc resolve động đường dẫn `shared/chrome-profiles/<project-name>` qua biến môi trường `CHROME_PROFILE_DIR` / `SF_ROOT`.
- **Node.js / Playwright**: mở Chrome bằng `sf chrome open <project-name> --wait-ready` (hoặc script launcher vừa tạo), sau đó kết nối bằng `chromium.connectOverCDP("http://127.0.0.1:<port>")`, dùng `browser.contexts()[0].newPage()` để tận dụng phiên đã lưu, rồi chỉ đóng trang vừa tạo. Dùng `browser.newContext()` khi cần phiên tạm độc lập.
- **Đăng nhập lần đầu**: luôn mở bằng `sf chrome open <project-name>` hoặc launcher chuẩn vừa sinh ra (đảm bảo dùng `--use-mock-keychain` ngay từ lần đầu).

### Bước 3: Kiểm tra tuân thủ

```bash
sf chrome doctor
sf health
```

---

## 4. Quy tắc bắt buộc để duy trì session & tắt/mở Chrome đúng cách

Áp dụng cho **mọi** profile (`shared` và tất cả profile `dedicated`), đúc kết từ postmortem `2026-11-30_chrome-session-loss-feedcontrolbot.md`:

### 4.1. Nhất quán Keychain & bộ cờ khởi chạy 100%

Mọi điểm mở Chrome (mở tay để login, Dashboard, runner tự động, debug script) **bắt buộc dùng chung 1 bộ cờ**:

```bash
"/Applications/Google Chrome.app/Contents/MacOS/Google Chrome" \
  --user-data-dir="/Volumes/WD_BLACK/Documents/SoftwareFactory/shared/chrome-profiles/<profile>" \
  --profile-directory=Default \
  --remote-debugging-address=127.0.0.1 \
  --remote-debugging-port="<unique-port>" \
  --use-mock-keychain \
  --no-first-run \
  --no-default-browser-check \
  --new-window -- "<start-url>"
```

- URL truyền vào bắt buộc chỉ thuộc `http://`, `https://`, hoặc `about:blank` (cấm truyền cờ mở đầu bằng `-`, `file://`, `javascript:`, hay ký tự shell).

- **Cấm tuyệt đối** mở cùng 1 `--user-data-dir` lúc có `--use-mock-keychain`, lúc không có: macOS sẽ lệch khóa giải mã `OSCrypt` (`v10`/`v11`), gây `Failed to decrypt token for service` và mất sạch cookie/login session.

### 4.2. Attach-First & Tách Window Theo Task/Dự Án (1 Process Chrome = 1 Logo Dock)

- Trước khi spawn Chrome, luôn kiểm tra main process + DevTools endpoint `http://127.0.0.1:<port>/json/version`.
- Nếu Chrome của profile đó đã mở sẵn (dù do người dùng mở, dự án khác đang chạy, hay 1 task khác của cùng dự án đang chạy):
  - **Không bao giờ** spawn tiến trình Chrome thứ 2 vào cùng `--user-data-dir` (tránh lỗi lock & tránh hiện 2 logo Chrome dưới macOS Dock).
  - Dùng **short lifecycle lock + session lease & idle-window pool (`ProfileLeaseRegistry`)** trong `/Volumes/WD_BLACK/System/Temp/sf-chrome-state/leases/<profile>/`:
    - **Cùng 1 session mở nhiều tab**: giữ tất cả trong **đúng 1 window** của session đó (không đẻ window mới cho mỗi tab).
    - **Chạy tuần tự (task trước đã xong, không có task nào khác đang chạy)**: **tái sử dụng window/tab đang rảnh** của task vừa xong (`idle_windows`) thay vì mở thêm window mới.
    - **2+ task chạy song song cùng lúc**: mới tự tách sang **window riêng** bằng CDP `Target.createTarget(..., newWindow=True)` để 2 task đang chạy không bao giờ đụng chung 1 window.
  - Xong việc chỉ đóng đúng tab/window của mình (`Target.closeTarget`) — hoặc đưa window vào `idle_windows` nếu `keep_open=True` — và chỉ gọi `close_profile()` khi **lease cuối cùng** thoát và Chrome vốn do automation tự khởi chạy (`auto_launched=True`, `keep_open=False`).
- Mở thủ công qua `sf chrome open <profile> [url]` hoặc Dashboard: mặc định chế độ `if_busy` (tách window mới khi có task khác đang chạy, dùng lại window rảnh khi không có task chạy; truyền `--new-window` nếu luôn muốn mở thêm cửa sổ).

CLI, Dashboard và `ManagedChromeSession` dùng chung khóa `flock` theo hồ sơ. File `.flock` có thể tồn tại sau khi mở khóa. Chỉ số `active_leases` trong `sf chrome status --json` cho biết số tác vụ đang giữ phiên. Một ứng dụng tự kết nối thẳng CDP cần đăng ký với `borrow_live_profile()` trong suốt thời gian sử dụng để được bảo vệ.

- Chỉ kết nối khi PID Chrome đúng thư mục đang lắng nghe trên `127.0.0.1`. Cổng mở hoặc tệp `DevToolsActivePort` riêng lẻ chưa đủ để xác nhận.
- Khi có tác vụ đang chạy, lệnh đóng trả lỗi. Mở thêm bằng Dashboard hoặc CLI sẽ giữ Chrome sau khi tác vụ tự động kết thúc. Phiên `exclusive=True` chặn cả tác vụ thường và lệnh mở thủ công.
- Mission Control giữ phiên trong lúc REA đọc trang. Web QA bỏ qua tab ẩn danh và tab chưa xác minh khi chọn tab để dùng lại.

### 4.3. Tắt êm (Graceful Shutdown) & cửa sổ flush Cookie

Chromium `SQLitePersistentCookieStore` flush cookie theo chu kỳ (~30s) hoặc khi thoát êm. Khi script tự mở Chrome (`owned=True`):

1. **Cookie flush settle delay (`cookie_flush_settle_seconds: 3.0s`)**: sau thao tác cuối (đặc biệt sau login hoặc thao tác cập nhật cookie/localStorage), chờ tối thiểu `3.0s` trước khi ra lệnh đóng Chrome — không bao giờ đóng ngay sau 0–1s.
2. **Bước 1 — CDP `Browser.close` (timeout `15.0s`)**: dò lần lượt port thực tế của main process (`--remote-debugging-port`), `DevToolsActivePort`, rồi `factory.yaml`; gửi `Browser.close` qua browser WebSocket (tự bỏ qua hộp thoại `beforeunload`) và chờ Chrome + Network Service ghi sạch SQLite `Cookies`/`Local State` và tự xoá `SingletonLock`.
3. **Bước 2 (macOS) — AppKit `NSRunningApplication.terminate()` (tương đương `Cmd+Q`, timeout `10.0s`)**: nếu CDP không phản hồi, gửi yêu cầu thoát chuẩn macOS cho main Chrome PID (có kiểm tra bundle identifier là Chrome/Chromium). Khác với `SIGTERM`, AppKit terminate ghi `exit_type: "Normal"` và xoá sạch `Singleton*` locks.
4. **Bước 3 — `SIGTERM` chỉ cho main browser PID (timeout `10.0s`)**: chỉ dùng khi cả CDP lẫn AppKit đều không đóng được (lưu ý trên macOS Chrome `SIGTERM` ghi `exit_type: "SessionEnded"`). Lọc bỏ toàn bộ helper chứa `--type=*` như `--type=utility`, `--type=renderer`, `--type=gpu-process`.
5. **Bước 4 — `SIGKILL` (phương án cuối)**: chỉ dùng sau khi `SIGTERM` main PID đã timeout.
6. **Chờ helper flush & gỡ kẹt sticky-crash**: sau khi main PID đã thoát, chờ thụ động tối đa ~`3s` cho các helper (`NetworkService`/`StorageService`) tự kết thúc. Chỉ khi đóng êm thành công (Bước 1 nhận JSON response `Browser.close` hợp lệ — không tính ngắt socket/timeout — hoặc Bước 2 AppKit terminate thành công, **0 main/helper PID còn sống**, và Chrome đã tự xóa sạch 4 khóa `Singleton*`/`RunningChromeVersion`), mới chuẩn hoá lại `Default/Preferences` (`profile.exit_type: "Normal"`) qua `dir_fd` + `O_NOFOLLOW` nếu phiên trước bị dính cờ Chromium `waiting_for_user_to_ack_crash`.
7. **Dọn stale lock & phục hồi tường minh (`sf chrome repair`)**: `sf chrome doctor` luôn chỉ đọc (read-only) và `sf chrome open` không tự sửa `Preferences` để giữ nguyên bằng chứng nếu phiên trước tắt đột ngột. Khi hồ sơ đã dừng nhưng còn stale lock hoặc cảnh báo `unclean_last_exit:Crashed` / `SessionEnded`, dùng `sf chrome repair <profile>` hoặc nút **Khắc phục** trên Dashboard (`POST /api/chrome-profiles/repair`). Lệnh chạy trong `lifecycle_lock`, kiểm tra 0 lease, 0 main/helper PID, không có symlink trên toàn đường dẫn (`dir_fd` + `O_NOFOLLOW`), dọn stale lock và reset `exit_type` về `Normal` (ghi audit metadata-only, không che các cảnh báo khác như `cookies_mtime_lag_hours`).
8. **Restart cooldown (`restart_cooldown_seconds: 2.5s`)**: sau khi đóng profile, chờ tối thiểu `2.5s` trước khi mở lại cùng profile để tránh race lock SQLite/OS.

---

### 4.4. Kiểm chứng sau khi khởi động lại

Cookie có hạn dùng và `localStorage` có thể tồn tại qua lần khởi động lại khi dùng đúng hồ sơ. Cookie chỉ có hiệu lực trong một phiên, `sessionStorage`, dữ liệu ẩn danh và phiên do máy chủ thu hồi có vòng đời riêng. Trạng thái `Normal` chỉ cho biết cách thoát của Chrome. Để kiểm tra bằng HTTP cục bộ, chạy lệnh sau từ thư mục SoftwareFactory. Bộ thử chỉ tạo hồ sơ dùng một lần trên WD_BLACK.

```bash
source /Volumes/WD_BLACK/System/Scripts/wd_black_env.sh
SF_CHROME_LIVE=1 python3 -B scripts/test_chrome_live.py -v
```

### 4.5. Quyền & giao thức điều khiển Chrome cho AI Agent (`sf-chrome-qa` Zone 3 & `sf-tool-broker` Zone 2)

Để vừa dùng được xuyên mọi dự án độc lập (`.git` riêng như `onlydict`, `feedcontrolbot`, `app-clone`, `VideoContent`…) vừa tách biệt phiên QA khỏi phiên bot/OAuth:

1. **Kênh mặc định cho Antigravity toàn cục (`sf-chrome-qa` · Zone 3 `web-qa`):**
   - Được đóng gói thành plugin toàn cục tại `~/.gemini/config/plugins/sf-chrome-qa/` (gồm `mcp_config.json` gọi `scripts/sf_chrome_mcp_launcher.py --profile web-qa`, `rules/AGENTS.md` và `skills/sf-chrome-qa/SKILL.md`), tự resolve cổng từ `factory.yaml` (`:9226`) và binary chuẩn trên `WD_BLACK` (fail-closed, không fallback `PATH`).
   - Gọi trực tiếp các tool của MCP `sf-chrome-qa` (`list_pages`, `new_page`, `select_page`, `navigate_page`, `take_snapshot`, `take_screenshot`, `click`, `fill`, `close_page`). **Không** dùng subagent `browser` mặc định khi nó tìm `/Users/sever/Library/Application Support/Google/Chrome/DevToolsActivePort` (Zone 1 Personal) và **không** yêu cầu người dùng bật `chrome://inspect/#remote-debugging` trên Chrome cá nhân.
2. **Kênh Zone 2 `shared` (`:9222`) khi cần phiên đã đăng nhập:**
   - Dashboard Chat dùng `sf-tool-broker` (`mcp_broker.py`), tự kiểm tra `get_profile_cdp_state(..., "shared")` và fail-closed khi lệch cổng (`cdp_port_mismatch`) hoặc bị tiến trình lạ chiếm cổng.
   - Các phiên độc lập chỉ dùng `shared` khi tác vụ thực sự cần phiên bot/OAuth đã đăng nhập (kiểm tra trước bằng `sf chrome cdp-state shared`).
3. **Nếu Chrome `web-qa` chưa chạy:** Khởi chạy bằng `sf chrome open web-qa --wait-ready` (giữ đúng `--user-data-dir` trên `WD_BLACK` và `--use-mock-keychain`), không tự spawn Chrome trần. Kiểm tra sức khỏe toàn hệ thống bằng `sf chrome doctor --mcp`.
4. **Vệ sinh tab & phiên:** Luôn chạy `list_pages` trước; mở tab riêng (`new_page`) hoặc tái sử dụng `about:blank`, tuyệt đối không đè hoặc đóng nhầm các tab công việc khác; khi dừng/xong việc chỉ đóng đúng tab mình đã mở (`close_page`), không tắt cả tiến trình Chrome đang có tab khác hoạt động.
5. **Giới hạn bảo mật & điểm dừng bàn giao cho người dùng:** `rules/AGENTS.md` là hướng dẫn routing, không phải security boundary. Không đọc/in cookie, `Login Data`, token hay App Secret; không đăng nhập tài khoản Zone 1 cá nhân vào `web-qa` hay `shared`; luôn **dừng lại bàn giao cho người dùng thao tác tay** khi gặp màn hình đăng nhập, nhập lại mật khẩu, 2FA, SMS OTP, CAPTCHA, Business Verification, hoặc xác nhận điều khoản/thanh toán.

## 5. Quy tắc Delay, Pacing & Bảo vệ tài nguyên

Mọi giá trị mặc định được quản lý tại `factory.yaml` → `shared.chrome_profiles.lifecycle_policy` và thực thi tự động qua `shared/libs/chrome-manager/chrome_session.py`:

| Thông số | Mặc định chuẩn | Mục đích |
|---|---|---|
| `request_delay_min_seconds` – `max` | `1.5s – 3.5s` | Jitter ngẫu nhiên giữa các thao tác API/DOM/tab — cấm vòng lặp `0ms` |
| `target_delay_min_seconds` – `max` | `3.0s – 7.0s` | Jitter ngẫu nhiên giữa các trang/tài khoản/target khác nhau |
| `chunk_size` | `20` target/batch | Chia nhỏ batch xử lý để không gây spike request hoặc nghẽn RAM |
| `chunk_pause_min_seconds` – `max` | `20.0s – 30.0s` | Nghỉ bắt buộc giữa các batch |
| `risk_failure_threshold` | `3` lỗi liên tiếp | Circuit breaker tự dừng ngay khi gặp `429`, login expired, hoặc challenge |
| `risk_cooldown_seconds` | `900s` (15 phút) | Thời gian nghỉ tối thiểu khi circuit breaker mở; chuyển sang login tay qua `sf chrome open <profile>` |

- **Điều phối đồng thời theo profile (`ProfileLeaseRegistry` + short lifecycle lock)**: nhiều dự án hoặc nhiều task chạy song song trên cùng 1 profile được tách thành các window riêng (`newWindow: true`) trong cùng 1 process Chrome (1 logo Dock). Truyền `exclusive=True` vào `ManagedChromeSession` chỉ khi tác vụ thực sự cần khoá độc quyền cả profile (`ProfileLock`).
- **Giới hạn RAM (24 GB Mac mini M4)**: hạn chế mở đồng thời nhiều phiên Chrome nặng cùng lúc với Docker build / render video / ASR ML.

---

## 6. Kiểm tra sức khoẻ & xử lý sự cố (`sf chrome doctor`)

Chạy định kỳ hoặc sau bất kỳ lỗi bất thường nào:

```bash
sf chrome doctor
sf chrome status
sf chrome repair shared   # Phục hồi an toàn sau reboot/crash khi Chrome đã dừng
```

Các dấu hiệu cảnh báo sớm profile bị lỗi session:
- `orphaned_crash_temp_files > 0`: tồn đọng file `.com.google.Chrome.*` trong `Default/` → có tiến trình bị kill ngang chưa qua `Browser.close`.
- `cookies_mtime_lag_hours > 24`: `Local State` mới hơn `Default/Cookies` quá 24 giờ dù vẫn chạy Chrome → kiểm tra lại cờ `--use-mock-keychain` và log `Failed to decrypt token for service`.
- `stale_lock_files`: tồn tại `SingletonLock` khi Chrome không chạy → cần kiểm tra quy trình shutdown của script vừa chạy.

> Khi profile bị hỏng mã hoá keychain, **tuyệt đối không tự ý xoá mất dữ liệu**: sao lưu ra `/Volumes/WD_BLACK/System/Temp/<profile>-bak-<YYYYMMDD>`, tạo lại thư mục sạch, rồi mở bằng `sf chrome open <profile>` để đăng nhập lại 1 lần duy nhất.
