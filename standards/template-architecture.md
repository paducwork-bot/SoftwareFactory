# Template Architecture — Software Factory

## Mô hình: `1 Universal Base + 7 Core Templates + Reusable Patterns`

Thay vì tạo template theo nghiệp vụ (CRM, E-commerce, Dictionary…), SoftwareFactory tách rạch ròi 3 lớp:

1. **Universal Base (`shared/agent-config/base-project-os/`):** Áp dụng cho **100% dự án**, độc lập với ngôn ngữ lập trình (`project-os/`, `verification/feature-index.json`, `README.md`, `.gitignore`, Quality Gates `G0–G4`).
2. **Core Templates (`shared/templates/`):** Tách theo ranh giới **Runtime / Toolchain / Packaging** thật sự khác biệt.
3. **Reusable Patterns (`knowledge-base/patterns/`):** Tính năng nghiệp vụ (Auth, Database, Billing, Chrome CDP, Telegram Bot, Deploy…) được lắp ghép linh hoạt thay vì nhân bản template.

---

## Danh mục 7 Core Templates

### Đợt 1 — Core Active (Ưu tiên sử dụng & kiểm chứng hàng ngày)

| Template | Stack mặc định | Khi nào chọn? | Alias cũ tương thích |
|---|---|---|---|
| `web-app` | Next.js + React + TypeScript + Vitest | SaaS, CRM (SaleHub), Website, Admin Dashboard | `nextjs-app` |
| `edge-service` | Cloudflare Workers + Hono + TypeScript + Vitest | API nhẹ, Webhook, Telegram Bot, Cron edge | `cloudflare-worker`, `tg-bot` |
| `python-engine` | Python + `pyproject.toml` (`uv`/`ruff`/`pytest`) | AI/ML, Playwright/CDP automation, media/data, CLI | `python-automation` |
| `browser-extension` | WXT + React + TypeScript + Vitest | Extension MV3 cho Chrome, Edge, Firefox, Safari | `chrome-extension` |

### Đợt 2 — Ready to Use (Có sẵn khung chuẩn để khởi tạo ngay khi cần)

| Template | Stack mặc định | Khi nào chọn? |
|---|---|---|
| `backend-service` | Node.js + Hono + TypeScript + Docker + Vitest | Backend stateful, WebSocket, Chromium, thư viện native hoặc CPU/RAM vượt giới hạn Workers |
| `desktop-app` | Tauri v2 + React + TypeScript + Rust + Vitest | Ứng dụng cài trên máy tính có giao diện (Editor, Word/Photoshop-style, local-first tool) |
| `mobile-app` | React Native + Expo + TypeScript + Vitest | Ứng dụng iOS, iPad và Android dùng chung logic TypeScript |

Xem danh sách live bất cứ lúc nào:

```bash
sf templates
sf new <project-name> --category <cat> --template <template-id>
```

---

## Single Project vs Multi-app Monorepo

- **Bắt đầu đơn giản (Single Project):** Dự án mới có 1 bề mặt → chọn trực tiếp 1 trong 7 template.
- **Nâng lên Monorepo khi có ≥ 2 bề mặt chia sẻ business logic** (ví dụ `OnlyDict`: Web + Admin + Extension + Mobile): tổ chức `apps/` + `packages/` bằng `pnpm` Workspaces + Turborepo cho phần TypeScript, giữ toolchain riêng cho Rust (`src-tauri/`) hoặc Python (`services/`).

---

## Nguyên tắc Kỹ thuật Quan trọng

1. **Template phải độc lập với phần cứng host:** Không hardcode `/Volumes/WD_BLACK` vào template (quy tắc ổ đĩa là cấu hình của máy thông qua `AGENTS.md` và `wd_black_env.sh`).
2. **Desktop (`desktop-app` / Tauri):**
   - Không mặc định "build 1 lần ra cả 3 HĐH": mỗi OS (macOS notarization, Windows signing, Linux AppImage/deb) cần build environment và signing riêng.
   - "Offline" phải được thiết kế rõ ở tầng dữ liệu (SQLite / local files / sync), không tự nhiên có chỉ vì dùng Tauri.
   - RAM & hiệu năng thực tế phụ thuộc vào kiến trúc app, WebView và cách xử lý dữ liệu lớn.
3. **Extension (`browser-extension` / WXT):** Hỗ trợ đa trình duyệt (Chrome/Edge/Firefox); riêng phân phối Safari vẫn cần Xcode native app wrapper.
4. **Mọi template đều phải pass `G0` + `G1` cơ bản** ngay sau khi `sf new` (có sẵn `project-os/`, `feature-index.json`, `.gitignore`, `.env.example`, config typecheck/lint và smoke test).
