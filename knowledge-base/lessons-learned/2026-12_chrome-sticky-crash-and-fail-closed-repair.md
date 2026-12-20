# Lesson: Chrome Sticky-Crash, Strict Graceful Close & Fail-Closed Repair

**Date:** 2026-12-20
**Source projects:** SoftwareFactory (`scripts/chrome_profiles.py`, `dashboard/`, `feedcontrolbot`), đối chiếu nâng cấp cho `agent-browser-factory` (`chromecontroller`)
**Category:** Reliability / Browser Lifecycle / Security Hardening

---

## Context

Khi quản lý persistent Chromium/Chrome/CloakBrowser profile trên macOS (`--user-data-dir` trên `WD_BLACK`), sự cố reboot máy, OOM hoặc kill tiến trình để lại `Default/Preferences` với `profile.exit_type: "Crashed"` (hoặc `"SessionEnded"`) và các khóa `Singleton*`. Sự cố ngày `2026-12-20` trên profile `shared` (và quá trình phản biện hai cổng với `/critic` GPT-6.3 Astra) rút ra các quy tắc kỹ thuật bắt buộc cho **mọi** hệ thống quản lý trình duyệt trong và ngoài workspace.

---

## Key Technical Findings (Đã thực nghiệm trên Chrome `159.0.8154.110`)

1. **Hiệu ứng Sticky-Crash (`ExitTypeService::waiting_for_user_to_ack_crash`):**
   - Một khi `Default/Preferences` đã mang `exit_type: "Crashed"`, lần mở tiếp theo Chromium đặt `waiting_for_user_to_ack_crash_ = true`.
   - Dù người dùng đóng êm hoàn toàn (`Cmd+Q` hoặc `Browser.close` không qua wrapper normalize), Chromium **vẫn giữ nguyên `"Crashed"` mãi mãi** cho đến khi người dùng bấm hộp thoại "Restore pages?" hoặc `Preferences` được reset sạch.
2. **Độ trễ flush `JsonPrefStore` (~15–25 giây):**
   - Khi khởi chạy từ `Normal`, Chromium không ghi `exit_type: "Crashed"` ngay ở giây thứ 0; `Preferences` chỉ được flush xuống đĩa sau ~15–25s. Do đó **không được tự sửa `Crashed` → `Normal` trước `Popen`** vì nếu browser chết sớm trước khi kịp flush, bằng chứng crash sẽ bị xóa sạch.
3. **Phân biệt bằng chứng thoát êm thật vs crash/kill:**
   - Thoát êm thật (`Browser.close` trả JSON `{"id":1,"result":{}}` hoặc macOS `NSRunningApplication.terminate()`) tự xóa sạch 4 khóa ProcessSingleton: `SingletonLock`, `SingletonSocket`, `SingletonCookie`, `RunningChromeVersion`.
   - `SIGTERM` (ghi `SessionEnded`) và `SIGKILL` (giữ `Crashed`) trên macOS Chrome đều để lại 4 khóa này trên đĩa.

---

## Mandatory Engineering Rules (Áp dụng cho mọi dự án Chrome/CloakBrowser)

### 1. Tách rạch ròi 3 vai trò: `doctor` (Read-Only) · `open` (Không tự sửa) · `repair` (Tường minh)
- `doctor` / `inspect` phải **100% read-only**, không bao giờ âm thầm sửa file.
- `open` không tự normalize `Preferences` để giữ nguyên bằng chứng pháp chứng khi có lỗi.
- Phải cung cấp thao tác **`repair` tường minh** (CLI + API + nút UI) cho profile **đã dừng** để tránh dead-end khi `Dọn Lock` xong vẫn kẹt `unclean_last_exit:Crashed` mà nút `Đóng êm` bị khóa.
- Không nhồi thêm việc tự xóa file dữ liệu/file tạm `.com.google.Chrome.*` vào `repair` — chỉ dọn khóa stale đã xác minh và reset `exit_type` (`Crashed`/`SessionEnded` → `Normal`, `exited_cleanly: true`).

### 2. Không bao giờ đánh dấu `graceful=True` khi nguyên nhân thoát mơ hồ
- **Cấm** đặt `graceful=True` trong các nhánh: `not_running`, `already_closed`, `SIGTERM`, `SIGKILL`, CDP socket ngắt giữa chừng (`sent_disconnected` / `BrokenPipeError` / `EOFError`), Playwright `context.close()` ném exception, hoặc tiến trình chết ngoài kiểm soát (`_on_browser_closed_externally` mà không có `returncode == 0`).
- Chỉ cho phép normalize `Preferences` trong luồng `close` khi hội đủ cả 3 điều kiện:
  1. Kênh đóng êm được xác nhận tường minh (`Browser.close` có JSON response `id: 1` không chứa `error`, hoặc macOS `AppKit.terminate()`, hoặc Playwright `context.close()` hoàn tất không exception).
  2. Toàn bộ main PID và helper (`NetworkService`/`StorageService`) đã thoát (`helpers_exited == True`).
  3. Không còn bất kỳ khóa nào trong 4 khóa `_SINGLETON_LOCK_FILES` (`SingletonLock`, `SingletonSocket`, `SingletonCookie`, `RunningChromeVersion`).
- Nếu normalize hoặc `clean_stale_locks(strict=True)` lỗi I/O trong luồng `close` → trả `ok: False` (fail-closed) và không ghi `record_profile_closed()`.

### 3. Fail-Closed Process Detection & JSON Corruption Detection
- `_snapshot_ps_commands()` **tuyệt đối không được trả `[]` khi `ps` lỗi/timeout/output rỗng** — phải ném exception để không bao giờ hiểu nhầm "Chrome đã tắt" rồi xóa lock hoặc sửa `Preferences` đang chạy.
- Tách trạng thái đọc `Preferences` thành 4 mức rõ ràng: `missing`, `valid`, `unreadable`, `invalid` (JSON hỏng / sai schema). Tuyệt đối không gom lỗi đọc/parse JSON thành `None` rồi báo profile `clean: true` hoặc `"Đóng êm"`.

### 4. Bảo vệ toàn chuỗi đường dẫn bằng `dir_fd` + `O_NOFOLLOW` + `(st_dev, st_ino)` + `fsync`
- Mọi thao tác đọc/sửa `Preferences`, dọn khóa `Singleton*`, ghi audit và mở file `.flock` dùng `dir_fd` mở tuần tự bằng `O_RDONLY | O_DIRECTORY | O_NOFOLLOW` trên từng thành phần thư mục thuộc quyền sở hữu của profile/state root.
- Trước khi `os.replace(tmp, "Preferences", src_dir_fd=sub_fd, dst_dir_fd=sub_fd)`:
  1. Kiểm tra lại 0 main/helper PID.
  2. Kiểm tra lại `(st_dev, st_ino)` của `Preferences` qua `os.stat("Preferences", dir_fd=sub_fd, follow_symlinks=False)` khớp với inode đã đọc ban đầu (chống thay thế file giữa lúc đọc và ghi).
  3. `os.fchmod(wfd, orig_mode)` trên fd, `os.fsync(wfd)`, `os.replace(...)`, và `os.fsync(sub_fd)` (fail-closed nếu lỗi I/O khác `EINVAL`/`ENOTSUP`).
- Mọi entrypoint truy cập cùng một profile (CLI, Dashboard, worker, dự án phụ như `feedcontrolbot`) bắt buộc chia sẻ **cùng một `flock` file** (fail-closed nếu state root trên `WD_BLACK` chưa mount).

### 5. Hợp đồng phản hồi tách biệt Mutation vs Observation vs Audit
- Trả rõ các trường: `ok`, `repaired`, `clean`, `audit_recorded`, `remaining_warnings`, `remaining_issues`, `observation_error`.
- Bọc bước quan sát sau mutation (`inspect_profile`, `api_chrome_overview`) trong error boundary riêng để lỗi đọc lại không bao giờ che giấu việc mutation đã commit.
- Trên UI: ẩn nút `Khắc phục` với profile `INVALID`, đang chạy, hoặc đang có lease; disable nút khi đang gửi request và tự refresh overview.

---

## Related Documents

- Postmortem: `knowledge-base/postmortems/2026-12-20_chrome-sticky-crash-and-repair.md`
- Baseline lesson: `knowledge-base/lessons-learned/2026-11_chrome-profile-management.md`
- Standard: `standards/chrome-profile-standard.md`
- Pattern: `knowledge-base/patterns/chrome-automation.md`
