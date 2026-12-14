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
- `2026-12_ios-app-store-eas-and-apple-signin.md` — Quy trình chuẩn & 6 bẫy thực tế khi build iOS lên TestFlight/App Store bằng Expo EAS + Sign in with Apple + Next.js behind Cloudflare Tunnel
- `2026-12_telegram-mtproto-autocreate-and-factory-agent.md` — Luồng tự tạo bot Telegram qua MTProto/`@BotFather` (fix lỗi Pyrogram DC5 `load_session`) & kiến trúc SoftwareFactory Telegram Agent
- `2026-11_chrome-profile-management.md` — Kinh nghiệm quản lý Chrome profiles across projects
- `2026-11_project-os-pattern.md` — project-os documentation system

### Patterns
- `auth-flow.md` — Authentication patterns (Better Auth, PKCE, OAuth)
- `blackbox-web-qa.md` — URL-only Black-Box Chrome Auto Login, Signup (+ Gmail OTP/link) & UI QA flow (`sf webqa`)
- `chrome-automation.md` — Chrome/CDP automation, canonical launch flags, and graceful shutdown patterns
- `telegram-bot.md` — Telegram bot architecture (Cloudflare webhook, Host-layer Control Plane Agent, MTProto auto-provisioning)
- `deploy-pipeline.md` — Deploy workflow patterns

### Postmortems
- `2026-11-30_chrome-session-loss-feedcontrolbot.md` — Chrome login session loss from keychain mismatch (`--use-mock-keychain`) and abrupt `SIGTERM`/`SIGKILL`
- `2026-11-25_env-local-override.md` — Stray `.env.local` overriding production auth URL

### Tech Radar
- See `tech-radar/` for adopt/trial/assess/hold lists
