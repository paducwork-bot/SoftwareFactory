# Architectural Blueprint: DietrichGebert/ponytail

- **Repo**: [DietrichGebert/ponytail](https://github.com/DietrichGebert/ponytail) · ⭐ 213,626 · `JavaScript` · License: `MIT`
- **Reuse Mode**: `hybrid_fork_or_learn` · **Zero-Trust Pre-Audit**: `PASS`
- **Distilled**: `2026-12-15` · **Files indexed**: `234`

## Tóm tắt giá trị cốt lõi
Makes your AI agent think like the laziest senior dev in the room. The best code is the code you never wrote.

## Tầng kiến trúc phát hiện được
- Plugin / MCP / Agent-Skill Architecture
- Realtime Streaming & Live Telemetry
- CLI-First & Local-First Harness

## Pattern & Cơ chế hay có thể học / áp dụng lại
- Biên kiến trúc Plugin / MCP / Adapter tách rời giúp cắm-rút năng lực không đụng core
- Luồng sự kiện realtime (SSE/WebSocket) để cập nhật tiến độ & log tức thì
- Giao diện CLI-first chạy local, có thể gọi tự động từ script/agent và xuất JSON

## Khi nào lôi ra dùng cho tính năng tương lai (`future_feature_hooks`)
`plugins`, `mcp-server`, `agent-skills`, `extensibility`, `realtime`, `streaming`, `observability`, `cli`, `local-first`, `automation`, `ai-agents`, `claude`

## Lưu ý tránh bloat / Clean-room guardrails
- Không copy nguyên CI workflows hoặc install hooks chưa audit

## Bản đồ thư mục & File trọng yếu
- `benchmarks/ (30 files)`
- `hooks/ (25 files)`
- `skills/ (8 files)`
- `commands/ (7 files)`
- `scripts/ (6 files)`
- `i18n/ (4 files)`
- `pi-extension/ (4 files)`

- File quan trọng: `package.json`
- File quan trọng: `README.md`
- File quan trọng: `benchmarks/README.md`
- File quan trọng: `examples/README.md`
- File quan trọng: `pi-extension/package.json`
- File quan trọng: `benchmarks/agentic/README.md`
- File quan trọng: `skills/ponytail-audit/SKILL.md`
- File quan trọng: `skills/ponytail-debt/SKILL.md`
