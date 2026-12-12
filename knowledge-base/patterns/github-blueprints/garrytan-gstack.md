# Architectural Blueprint: garrytan/gstack

- **Repo**: [garrytan/gstack](https://github.com/garrytan/gstack) · ⭐ 143,540 · `TypeScript` · License: `MIT`
- **Reuse Mode**: `hybrid_fork_or_learn` · **Zero-Trust Pre-Audit**: `PASS`
- **Distilled**: `2026-12-11` · **Files indexed**: `2000`

## Tóm tắt giá trị cốt lõi
Ship agent-written code you can trust: review, QA, a destructive-command guard and PRs that carry their own evidence, for Claude Code and other coding agents.

## Tầng kiến trúc phát hiện được
- Control Plane & Multi-Agent Governance
- Versioned DB Migrations & Ledger
- Plugin / MCP / Agent-Skill Architecture
- Realtime Streaming & Live Telemetry
- Isolated Sandbox / Worktree / Security Guard
- Browser / CDP / Extension Automation
- Translation / Dictionary / Media Pipeline
- Dashboard UI & Design System

## Pattern & Cơ chế hay có thể học / áp dụng lại
- Cấu trúc Control Plane điều phối agent (approval gates, budget cap, heartbeat, trạng thái bền vững)
- Quản lý schema có version migration & ledger ghi vết đầy đủ mọi quyết định
- Biên kiến trúc Plugin / MCP / Adapter tách rời giúp cắm-rút năng lực không đụng core
- Luồng sự kiện realtime (SSE/WebSocket) để cập nhật tiến độ & log tức thì
- Cách ly thực thi bằng sandbox / git worktree và lớp kiểm soát an toàn trước khi chạy code
- Kỹ thuật tự động hóa CDP / stealth browser hoặc kiến trúc Chrome Extension
- Pipeline xử lý ngôn ngữ / phụ đề / tải & biên tập media tốc độ cao
- Bố cục Dashboard & thư viện UI component tái sử dụng sạch sẽ

## Khi nào lôi ra dùng cho tính năng tương lai (`future_feature_hooks`)
`control-plane`, `multi-agent`, `governance`, `orchestration`, `database`, `migrations`, `audit-trail`, `plugins`, `mcp-server`, `agent-skills`, `extensibility`, `realtime`

## Lưu ý tránh bloat / Clean-room guardrails
- Repo lớn (2000 files) — chỉ trích xuất đúng module/pattern cần dùng, không kéo nguyên repo vào project
- Không copy nguyên CI workflows hoặc install hooks chưa audit

## Bản đồ thư mục & File trọng yếu
- `lib/ (577 files)`
- `browse/ (349 files)`
- `bin/ (230 files)`
- `crew/ (89 files)`
- `make-pdf/ (55 files)`
- `design/ (52 files)`
- `hosts/ (52 files)`
- `ios-qa/ (45 files)`
- `autoplan/ (33 files)`
- `captain/ (21 files)`

- File quan trọng: `ARCHITECTURE.md`
- File quan trọng: `DESIGN.md`
- File quan trọng: `README.md`
- File quan trọng: `SKILL.md`
- File quan trọng: `autoplan/SKILL.md`
- File quan trọng: `autoplan/sections/design-phase.md`
- File quan trọng: `benchmark-models/SKILL.md`
- File quan trọng: `benchmark/SKILL.md`
