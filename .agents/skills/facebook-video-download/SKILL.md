---
name: facebook-video-download
description: >-
  Download Facebook videos and Reels (facebook.com/reel, /watch, /videos, /share/r,
  /share/v, fb.watch) at maximum available quality (DASH 1080p+ video + audio muxed
  losslessly with ffmpeg, or H.264 progressive fallback) strictly onto /Volumes/WD_BLACK.
  Use when the user asks to download, save, or grab a Facebook video or Reel URL.
---

# Facebook Video & Reel Download Workflow (WD_BLACK Only)

Canonical script: [download_fb_video.py](./scripts/download_fb_video.py)

## Prerequisites & Guardrails

- **WD_BLACK only:** Never save video outputs or temporary files onto the internal SSD (`/Users/sever`). The script enforces `/Volumes/WD_BLACK/System` mount check and rejects any `--output` path outside `/Volumes/WD_BLACK/`.
- **Dependencies:** Uses only Python 3 stdlib + `curl` + `ffmpeg` + `ffprobe` (no `yt-dlp` or external `pip` packages required).
- **Default destination:** `<cwd>/data/downloads/` when running inside a project on `WD_BLACK` (usually gitignored), or pass `-o /Volumes/WD_BLACK/...`.

## Step 1: Fast Path (Public Videos & Reels — Zero Browser Overhead)

Run the canonical script directly against the Facebook URL:

```bash
python3 /Volumes/WD_BLACK/Documents/SoftwareFactory/.agents/skills/facebook-video-download/scripts/download_fb_video.py \
  "<FACEBOOK_URL>" \
  --json
```

Useful flags:
- `--probe-only`: inspect available DASH (`1080p`/`720p`, AV1/H.264, audio) and progressive streams without downloading.
- `-o <path>`: specify a target directory or `.mp4` path under `/Volumes/WD_BLACK/`.
- `--prefer-h264`: prefer H.264 (`avc1` DASH or `browser_native_hd_url` progressive MP4) over AV1 for older video players.
- `--transcode-h264`: download full resolution (e.g., `1080p` AV1) and transcode video to H.264 (`libx264`) while stream-copying audio.

The script automatically:
1. Normalizes mobile hosts (`m.facebook.com`/`mbasic.facebook.com` → `www.facebook.com`) and follows short links (`fb.watch`, `/share/r/`, `/share/v/`).
2. Matches the target `video_id` so recommended Reels on the same page are not downloaded by mistake.
3. Extracts `dash_manifest_xml_string` (or fallback JSON `representations`) for full-resolution video + audio and muxes losslessly (`ffmpeg -c copy -movflags +faststart`), falling back to `browser_native_hd_url` / `playable_url_quality_hd` / `browser_native_sd_url`.
4. Runs `ffprobe` + head/tail `ffmpeg` decode integrity checks before atomically moving `.mp4.part` → `.mp4`, and deletes all temp files in `/Volumes/WD_BLACK/System/Temp/`.

## Step 2: Fallback for Private / Group / Login-Required Videos (Exit Code `3`)

If the script exits with code `3` (`AUTH_REQUIRED_OR_UNAVAILABLE`), the video requires an authenticated Facebook session (closed group, friends-only, or login wall):

1. **Never** read/copy cookies or touch Zone 1 personal Chrome.
2. Check if the managed SoftwareFactory Zone 2 `shared` Chrome profile is logged into Facebook (`sf chrome cdp-state shared` / `sf chrome open shared`).
3. Open a temporary tab to the video URL in that managed profile, save the rendered page HTML (or GraphQL response containing `dash_manifest_xml_string` / `browser_native_hd_url`) to `/Volumes/WD_BLACK/System/Temp/fb_auth_page.html`, and run:
   ```bash
   python3 /Volumes/WD_BLACK/Documents/SoftwareFactory/.agents/skills/facebook-video-download/scripts/download_fb_video.py \
     "<FACEBOOK_URL>" \
     --html-file /Volumes/WD_BLACK/System/Temp/fb_auth_page.html \
     --json
   ```
4. Delete `/Volumes/WD_BLACK/System/Temp/fb_auth_page.html` and close only the temporary tab you opened.
5. If login/2FA/CAPTCHA is needed, pause and hand control back to the user.

## Step 3: Report to User

Return a clickable `file://` link to the saved `.mp4`, along with title, resolution, video/audio codecs, duration, and file size.
