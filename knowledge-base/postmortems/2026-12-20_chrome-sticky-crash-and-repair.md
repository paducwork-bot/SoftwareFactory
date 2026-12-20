# Postmortem: Chrome `shared` Sticky-Crash (`unclean_last_exit:Crashed`) & UI Recovery Dead-End

**Date:** 2026-12-20
**Severity:** 🟡 Medium
**Duration:** ~45 phút (2026-12-20 12:57 → 14:07)
**Project:** SoftwareFactory (`scripts/chrome_profiles.py`, `dashboard/`, `feedcontrolbot`)
**Author:** Antigravity + `/critic` (GPT-6.3 Astra)

## Summary

Sau khi Mac mini reboot lúc `12:57`, profile Chrome dùng chung `shared` bị thoát đột ngột và giữ cờ `profile.exit_type: "Crashed"` kèm stale lock. Khi người dùng bấm **Dọn Lock** trên Dashboard (`softwarefactory.mexxai.com/chrome`), hệ thống xóa khóa cũ nhưng không có luồng phục hồi tường minh cho `exit_type`, khiến UI rơi vào ngõ cụt (badge xanh `OK` kèm cảnh báo vàng `⚠ unclean_last_exit:Crashed`, nút `Đóng êm` bị disable). Thực nghiệm trên Chrome `159.0.8154.110` xác nhận hiệu ứng **sticky-crash** (`ExitTypeService::waiting_for_user_to_ack_crash`): một khi `Preferences` dính `"Crashed"`, ngay cả khi mở lại rồi thoát êm bằng `Cmd+Q` hay `Browser.close` (không có post-close normalize), Chrome vẫn ghi lại `"Crashed"` vĩnh viễn.

## Timeline

| Time | Event |
|------|-------|
| 12:57:16 | Mac mini shutdown/reboot (`last reboot: Sun Dec 20 12:57`) trong khi Chrome `shared` đang chạy (`Reporting and NEL`, `GPUCache`, `DawnCache` mtime `12:57:16`). |
| 13:18:58 | Chrome `shared` khởi chạy lại (`browser_last_live_timestamp: 13:18:58.245`, `Default/Cookies` `13:18:58.981`, `Session` `13:19:00`). |
| 13:19:22 | Chromium `JsonPrefStore` flush định kỳ (~24s sau launch) ghi `Local State` (`13:19:22.816`) và `Default/Preferences` (`13:19:22.842`, `profile.exit_type: "Crashed"`). Sau đó tiến trình dừng ngoài `sf chrome close` (`shared.last_closed` vẫn là `2026-12-17 17:11:36`) để lại stale lock. |
| 13:39:59 | Người dùng mở trang `/chrome`, thấy trạng thái `STALE LOCK` và nút `Dọn Lock`. |
| 13:40:15 | Người dùng bấm `Dọn Lock` (`POST /api/chrome-profiles/close`). `close_profile()` đi nhánh `not_running` (`graceful=False`) → xóa stale lock (mtime `shared/` = `13:40:15.136`) nhưng bỏ qua normalize `Preferences`, rồi disable nút `Đóng êm`. |
| 13:41:08 | Người dùng báo lỗi kèm ảnh chụp `⚠ Doctor PASS (1 cảnh báo): shared: unclean_last_exit:Crashed`. |
| 13:42–13:58 | Điều tra pháp chứng, thực nghiệm trực tiếp trên Chrome 159 (profile tạm `WD_BLACK`), và phản biện Gate 1 với `/critic` (2/4 vòng) để chốt 2 quyết định kiến trúc A1 + A2 cùng người dùng. |
| 14:07:10 | Triển khai bản vá fail-closed, chạy `sf chrome repair shared` (`Crashed` → `Normal`, 0 warnings trên `shared`), kiểm thử 43/43 unit + 5/5 live Chrome + 15/15 `feedcontrolbot`, và hoàn tất Gate 2 review với `/critic`. |

## Root Cause

1. **Chromium Sticky-Crash (`waiting_for_user_to_ack_crash`):**
   - Thực nghiệm trên Chrome `159.0.8154.110` cho thấy:
     - Chromium không ghi `exit_type: "Crashed"` ngay lúc `t=0s` mà flush định kỳ qua `JsonPrefStore` sau ~15–25s chạy.
     - Nếu phiên trước để lại `exit_type: "Crashed"`, lần mở sau Chromium bật `waiting_for_user_to_ack_crash_ = true`. Khi người dùng đóng êm (`Cmd+Q` hoặc `Browser.close` không qua `sf chrome close`), Chromium **vẫn giữ `"Crashed"` mãi mãi**.
     - `SIGKILL` và `SIGTERM` trên macOS Chrome đều để lại 4 khóa ProcessSingleton (`SingletonLock`, `SingletonSocket`, `SingletonCookie`, `RunningChromeVersion`), trong khi thoát êm thực sự luôn tự xóa sạch 4 khóa này.
2. **Ngõ cụt phục hồi trên CLI & Dashboard (`Dọn Lock` → dead-end):**
   - `sf chrome doctor` chỉ đọc (đúng thiết kế), nhưng không có lệnh `sf chrome repair` hay nút **Khắc phục** riêng biệt.
   - Bấm `Dọn Lock` gọi `/api/chrome-profiles/close` vào nhánh `not_running` chỉ xóa lock rồi tắt nút, để lại cảnh báo `unclean_last_exit:Crashed` không thể gỡ từ UI.
3. **Lỗ hổng fail-open / TOCTOU phát hiện thêm qua đối chiếu & `/critic`:**
   - `cdp_call()` trước đây coi `EOFError`/`ConnectionResetError` trên `Browser.close` như `{}` thành công — có thể đánh dấu nhầm crash/kill đúng lúc ngắt socket là `graceful=True`.
   - `_close_locked.finish()` chưa kiểm tra 4 khóa `Singleton*` còn sót và nuốt lỗi `clean_stale_locks` / normalize.
   - `_normalize_clean_exit_preferences()` và `lifecycle_lock()` thao tác theo path thay vì `dir_fd` + `O_DIRECTORY | O_NOFOLLOW` + re-check `(st_dev, st_ino)` + `fsync(dir_fd)`.
   - `_read_profile_exit_type()` trả `None` cho cả trường hợp `Preferences` JSON bị hỏng/không đọc được.
   - `feedcontrolbot` (`feedcrawler/chrome.py`) mở trực tiếp `shared` (`CHROME_PROFILE_MODE=original`) mà chưa dùng chung `flock` coordinator (`sf-chrome-state/locks/shared.lifecycle.flock`).

## Impact

- Không mất dữ liệu hay cookie (`Default/Cookies`, `History`, `Web Data`, `Login Data For Account` journals đều `0 B`, `cookies_drift_hours: null`, `orphaned_temp_files: 0`, 0 crash dump).
- Người dùng bị kẹt cảnh báo vàng `unclean_last_exit:Crashed` trên Dashboard và không có thao tác khắc phục an toàn.

## Resolution

- **Quyết định A1 (Phục hồi tường minh, không tự sửa khi `open`):**
  - Giữ `open_profile()` không tự sửa `Preferences` và `doctor` 100% read-only để không xóa bằng chứng crash.
  - Thêm `repair_profile()` (`sf chrome repair`, `POST /api/chrome-profiles/repair`, nút **Khắc phục** trên Dashboard) chạy trong `lifecycle_lock`, fail-closed (manifest allowlist, 0 lease, 0 main/helper PID, 0 live `SingletonLock`, từ chối `nested_profile_dir` và `Preferences` JSON hỏng/không đọc được, `dir_fd` + `O_NOFOLLOW` + re-check `(st_dev, st_ino)` + `fsync`), ghi audit metadata-only (`recovery/<profile>.history.jsonl`), tách biệt `ok`, `repaired`, `clean`, `audit_recorded`, `observation_error`.
- **Quyết định A2 (Siết chặt `Đóng êm`):**
  - Tách `cdp_call_detailed()` (`response`, `sent_disconnected`, `timeout`, `connect_failed`, `error`); `_send_cdp_browser_close()` chỉ trả `True` khi Chrome trả JSON response `id: 1` hợp lệ.
  - `_close_locked.finish()` chỉ normalize khi `graceful=True` **và** không còn bất kỳ khóa nào trong 4 khóa `_SINGLETON_LOCK_FILES`, đồng thời fail-closed nếu normalize hoặc `clean_stale_locks(strict=True)` lỗi.
- **Đồng bộ `feedcontrolbot`:** `feedcrawler/chrome.py` dùng chung `flock` với `O_NOFOLLOW` (fail-closed nếu `WD_BLACK` chưa mount), kiểm tra `helpers_exited` + 0 singleton locks + `dir_fd` `O_NOFOLLOW` + re-check `(st_dev, st_ino)`.

## Lessons Learned

1. Không tự động sửa `Preferences` trong lúc mở trình duyệt (`open`) — chi phí giao dịch/rollback cao và dễ che mất crash xảy ra trước khi Chromium kịp flush `JsonPrefStore` (~25s). Luôn tách rõ **chẩn đoán read-only (`doctor`)** với **phục hồi tường minh (`repair`)**.
2. Đừng bao giờ đánh dấu `graceful=True` từ tín hiệu mơ hồ (`not_running`, `already_closed`, `SIGTERM`, ngắt socket CDP `sent_disconnected`, hay exception từ `context.close()`). Luôn yêu cầu bằng chứng phản hồi rõ ràng + 0 helper + 0 khóa ProcessSingleton còn sót.
3. Mọi thao tác ghi `Preferences`, xóa lock và mở `.flock` đều phải dùng `dir_fd` + `O_DIRECTORY | O_NOFOLLOW` + re-check `(st_dev, st_ino)` + `fsync(dir_fd)` để chống TOCTOU/symlink swap toàn đường dẫn.
4. Không gộp `missing`, `valid`, `unreadable`, `invalid` thành chung một giá trị `None` khi đọc `Preferences` — JSON hỏng phải bị phát hiện và từ chối repair thay vì báo `clean: true`.
5. Tách rõ hậu kiểm quan sát (`inspect_profile`, `api_chrome_overview`) ra khỏi trạng thái mutation đã commit — lỗi ở bước đọc lại sau khi đã sửa đĩa không được biến kết quả thành lỗi chung khiến caller retry mù.

## Action Items

- [x] Thêm `repair_profile()`, `sf chrome repair`, `POST /api/chrome-profiles/repair` và nút **Khắc phục** trên Dashboard
- [x] Siết chặt `cdp_call_detailed()`, kiểm tra 4 khóa Singleton trước normalize và `dir_fd` + `O_NOFOLLOW` + `(st_dev, st_ino)` cho `chrome_profiles.py` & `feedcrawler/chrome.py`
- [x] Cập nhật `standards/chrome-profile-standard.md` và ghi bài học vào `knowledge-base/lessons-learned/2026-12_chrome-sticky-crash-and-fail-closed-repair.md`
- [ ] Áp dụng cùng chuẩn hardening cho dự án ngoài workspace **Agent Browser Factory** (`/Volumes/WD_BLACK/Documents/ChromeAutomation/chromecontroller`) — đã kiểm tra thấy các lỗi tương đồng ở `hub_cli.py`, `hub_api.py`, `hub_client.py`, `dashboard/app.js`

## Could This Happen in Other Projects?

- **CÓ — Agent Browser Factory (`/Volumes/WD_BLACK/Documents/ChromeAutomation/chromecontroller`):** Kiểm tra thực tế cho thấy `chromecontroller` đang gặp cùng lớp vấn đề (và thậm chí rộng hơn): `_snapshot_ps_commands()` fail-open (`return []`), `stop_profile_process()` đánh dấu `graceful=True` cho `not_running`/`already_closed`/`SIGTERM`, `_close_running_item()` / `_on_browser_closed_externally()` / `hub_client.py` / `launch_profile()` đánh dấu `graceful=True` ngay cả khi Playwright `context.close()` ném lỗi hoặc browser chết đột ngột, `read_profile_exit_type()` nuốt JSON hỏng thành `None`, thiếu `repair_profile` + UI `Khắc phục`, và các thao tác `Preferences`/lock/flock chưa dùng `dir_fd` + `O_NOFOLLOW` + `(st_dev, st_ino)`.
