# Knowledge Base — Index

> Nơi tích lũy kinh nghiệm qua mọi dự án trong Software Factory.

## Cách dùng

```bash
# Tìm trong knowledge base
sf learn <keyword>

# Xem/tạo pattern
sf pattern <name>
```

## Thư mục

| Folder | Mục đích | Khi nào viết |
|--------|---------|-------------|
| `lessons-learned/` | Bài học rút ra từ dự án | Sau mỗi sprint/milestone |
| `patterns/` | Design patterns đã chứng minh | Khi tìm ra cách giải quyết hay |
| `postmortems/` | Phân tích incident/bug lớn | Sau mỗi incident |
| `tech-radar/` | Đánh giá công nghệ | Khi thử tech mới |

## Recent Entries

### Lessons Learned
- [Chrome Sticky Crash & Fail-Closed Repair](lessons-learned/2026-12_chrome-sticky-crash-and-fail-closed-repair.md) — sửa lỗi sticky Chrome crash và fail-closed repair cho Zone 3 QA.
- [OnlyDict · Độ trễ và số yêu cầu khi gõ](lessons-learned/2026-12_onlydict-interaction-latency.md) — thử 65, 210, 350 ms, thay nội dung liên tục và gõ từng phím.
- `2026-12_ios-app-store-eas-and-apple-signin.md` — Quy trình chuẩn & 6 bẫy thực tế khi build iOS lên TestFlight/App Store bằng Expo EAS + Sign in with Apple + Next.js behind Cloudflare Tunnel
- `2026-12_telegram-mtproto-autocreate-and-factory-agent.md` — Luồng tự tạo bot Telegram qua MTProto/`@BotFather` (fix lỗi Pyrogram DC5 `load_session`) & kiến trúc SoftwareFactory Telegram Agent
- `2026-11_chrome-profile-management.md` — Kinh nghiệm quản lý Chrome profiles across projects
- `2026-11_project-os-pattern.md` — project-os documentation system

### Patterns
- [Facebook Video & Reel Download](patterns/facebook-video-download.md) — luồng chuẩn tải video/Reel Facebook (DASH 1080p + ffmpeg copy + progressive fallback, WD_BLACK only) gắn với skill `.agents/skills/facebook-video-download/`.
- [Antigravity Session Patterns & Two-Tier Kaizen Governance](patterns/antigravity-session-patterns.md) — tổng hợp 10 pattern kỹ thuật lặp lại từ 519 phiên Antigravity & ma trận Auto vs Đề xuất duyệt.
- [Đo tốc độ tương tác khi mạng chậm](patterns/interaction-latency.md) — `sf pattern interaction-latency` cho nhập, dịch, tra cứu, cuộn feed và video. Có mẫu Playwright và cách so sánh trước/sau.
- `patterns/github-blueprints/` — các kiến trúc mẫu tinh gọn từ hệ sinh thái mở (`google-research-harness2.md`, `paperclipai-paperclip.md`, `garrytan-gstack.md`, `dietrichgebert-ponytail.md`, `deadinternetstudios-100x-engineer-skill.md`).
- `auth-flow.md` — Authentication patterns (Better Auth, PKCE, OAuth)
- `blackbox-web-qa.md` — URL-only Black-Box Chrome Auto Login, Signup (+ Gmail OTP/link) & UI QA flow (`sf webqa`)
- `chrome-automation.md` — Chrome/CDP automation, canonical launch flags, and graceful shutdown patterns
- `cloudflare-worker.md` — Cloudflare Workers, D1, KV, and tunnel patterns
- `repository-ownership.md` — Multi-repo ownership & canonical boundary rules
- `telegram-bot.md` — Telegram bot architecture (Cloudflare webhook, Host-layer Control Plane Agent, MTProto auto-provisioning)
- `deploy-pipeline.md` — Deploy workflow patterns

### Postmortems
- `2026-12-20_chrome-sticky-crash-and-repair.md` — Chrome sticky crash diagnosis & fail-closed recovery
- `2026-11-30_chrome-session-loss-feedcontrolbot.md` — Chrome login session loss from keychain mismatch (`--use-mock-keychain`) and abrupt `SIGTERM`/`SIGKILL`
- `2026-11-25_env-local-override.md` — Stray `.env.local` overriding production auth URL

### Tech Radar
- See `tech-radar/` for adopt/trial/assess/hold lists
