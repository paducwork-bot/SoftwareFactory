# Facebook Video & Reel Download Pattern (DASH + Progressive · WD_BLACK Only)

> **Canonical Antigravity Skill:** `.agents/skills/facebook-video-download/SKILL.md`
> **Canonical Script:** `.agents/skills/facebook-video-download/scripts/download_fb_video.py`

## Khi nào dùng

Khi cần tải video hoặc Reel từ Facebook (`facebook.com/reel/...`, `/watch/?v=...`, `/videos/...`, `/share/r/...`, `/share/v/...`, `fb.watch/...`) với chất lượng gốc cao nhất (`1080p` DASH + audio) mà không cần cài `yt-dlp` và luôn giữ toàn bộ file tạm/output trên `/Volumes/WD_BLACK`.

## Luồng chuẩn

1. **Fast Path (Public video — không cần mở trình duyệt):**
   ```bash
   python3 /Volumes/WD_BLACK/Documents/SoftwareFactory/.agents/skills/facebook-video-download/scripts/download_fb_video.py "<URL>"
   ```
   - Tự kiểm tra mount `/Volumes/WD_BLACK/System` và chặn ghi ra ổ nội bộ (`/Users/sever`).
   - Chuẩn hóa URL (`m.facebook.com` → `www.facebook.com`) và theo redirect của `fb.watch`, `/share/r/`, `/share/v/`.
   - Ghép đúng `video_id` mục tiêu để tránh lấy nhầm Reel gợi ý kế tiếp.
   - Ưu tiên tách `dash_manifest_xml_string` (fallback JSON `representations`) → lấy video độ phân giải cao nhất (thường `1080p` AV1) + audio AAC → ghép lossless bằng `ffmpeg -c copy -movflags +faststart`.
   - Fallback tự động sang progressive MP4 (`browser_native_hd_url` → `playable_url_quality_hd` → `browser_native_sd_url`).
   - Hỗ trợ `--probe-only` (xem stream không tải), `--prefer-h264` (ưu tiên tương thích trình phát cũ), `--transcode-h264` (giữ `1080p` nhưng chuyển sang H.264), `--json`.
   - Kiểm tra toàn vẹn bằng `ffprobe` + decode 3 giây đầu/cuối bằng `ffmpeg` trước khi đổi tên atomic `.mp4.part` → `.mp4` và dọn sạch `/Volumes/WD_BLACK/System/Temp/fb_dl_*`.

2. **Private / Group / Login-Required Fallback (exit code `3`):**
   - Dùng profile Chrome quản lý Zone 2 `shared` (`sf chrome cdp-state shared`), lưu HTML đã render vào `/Volumes/WD_BLACK/System/Temp/fb_auth_page.html` rồi truyền `--html-file` cho chính script trên.
   - Tuyệt đối không đọc/copy cookie thô và không đụng Zone 1 Personal Chrome.
