# Architectural Blueprint: paperclipai/paperclip

- **Repo**: [paperclipai/paperclip](https://github.com/paperclipai/paperclip) · ⭐ 121,082 · `TypeScript` · License: `MIT`
- **Reuse Mode**: `hybrid_fork_or_learn` · **Zero-Trust Pre-Audit**: `PASS`
- **Distilled**: `2026-12-11` · **Files indexed**: `2000`

## Tóm tắt giá trị cốt lõi
The open-source app everyone uses to manage agents at work

## Tầng kiến trúc phát hiện được
- Control Plane & Multi-Agent Governance
- Versioned DB Migrations & Ledger
- Plugin / MCP / Agent-Skill Architecture
- Realtime Streaming & Live Telemetry
- Isolated Sandbox / Worktree / Security Guard
- Dashboard UI & Design System
- CLI-First & Local-First Harness
- Modular Monorepo Boundaries

## Pattern & Cơ chế hay có thể học / áp dụng lại
- Cấu trúc Control Plane điều phối agent (approval gates, budget cap, heartbeat, trạng thái bền vững)
- Quản lý schema có version migration & ledger ghi vết đầy đủ mọi quyết định
- Biên kiến trúc Plugin / MCP / Adapter tách rời giúp cắm-rút năng lực không đụng core
- Luồng sự kiện realtime (SSE/WebSocket) để cập nhật tiến độ & log tức thì
- Cách ly thực thi bằng sandbox / git worktree và lớp kiểm soát an toàn trước khi chạy code
- Bố cục Dashboard & thư viện UI component tái sử dụng sạch sẽ
- Giao diện CLI-first chạy local, có thể gọi tự động từ script/agent và xuất JSON
- Phân tách monorepo rõ ràng theo tầng (core / server / ui / cli / shared)

## Khi nào lôi ra dùng cho tính năng tương lai (`future_feature_hooks`)
`control-plane`, `multi-agent`, `governance`, `orchestration`, `database`, `migrations`, `audit-trail`, `plugins`, `mcp-server`, `agent-skills`, `extensibility`, `realtime`

## Lưu ý tránh bloat / Clean-room guardrails
- Repo lớn (2000 files) — chỉ trích xuất đúng module/pattern cần dùng, không kéo nguyên repo vào project
- Không copy nguyên CI workflows hoặc install hooks chưa audit

## Bản đồ thư mục & File trọng yếu
- `packages/ (359 files)`
- `cli/ (199 files)`
- `maps/ (74 files)`
- `docker/ (30 files)`
- `integrations/ (17 files)`
- `evals/ (11 files)`
- `announcements/ (7 files)`

- File quan trọng: `.agents/skills/add-product-e2e-eval/SKILL.md`
- File quan trọng: `.agents/skills/add-runner-eval/SKILL.md`
- File quan trọng: `.agents/skills/channels-queues-and-workflows/SKILL.md`
- File quan trọng: `.agents/skills/check-pr/SKILL.md`
- File quan trọng: `.agents/skills/company-creator/SKILL.md`
- File quan trọng: `.agents/skills/create-agent-adapter/SKILL.md`
- File quan trọng: `.agents/skills/create-case/SKILL.md`
- File quan trọng: `.agents/skills/create-connector/SKILL.md`
