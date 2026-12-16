# Architectural Blueprint: google-research/harness2

- **Repo**: [google-research/harness2](https://github.com/google-research/harness2) · ⭐ 28,919 · `Python` · License: `Apache-2.0`
- **Reuse Mode**: `hybrid_fork_or_learn` · **Zero-Trust Pre-Audit**: `PASS`
- **Distilled**: `2026-12-15` · **Files indexed**: `140`

## Tóm tắt giá trị cốt lõi
Recursive Agent Harnessing for an Open World A **harness** is the system around a model that enables it to act as an agent:

## Tầng kiến trúc phát hiện được
- Realtime Streaming & Live Telemetry
- Isolated Sandbox / Worktree / Security Guard
- Translation / Dictionary / Media Pipeline
- CLI-First & Local-First Harness

## Pattern & Cơ chế hay có thể học / áp dụng lại
- Luồng sự kiện realtime (SSE/WebSocket) để cập nhật tiến độ & log tức thì
- Cách ly thực thi bằng sandbox / git worktree và lớp kiểm soát an toàn trước khi chạy code
- Pipeline xử lý ngôn ngữ / phụ đề / tải & biên tập media tốc độ cao
- Giao diện CLI-first chạy local, có thể gọi tự động từ script/agent và xuất JSON

## Khi nào lôi ra dùng cho tính năng tương lai (`future_feature_hooks`)
`realtime`, `streaming`, `observability`, `sandbox`, `security`, `worktree`, `isolation`, `translation`, `subtitles`, `media-pipeline`, `i18n`, `cli`

## Lưu ý tránh bloat / Clean-room guardrails
- Chỉ mượn đúng pattern giải quyết bài toán hiện tại, tránh over-engineering sớm

## Bản đồ thư mục & File trọng yếu
- `third_party/ (48 files)`
- `harness2/ (39 files)`
- `scripts/ (8 files)`
- `dependencies/ (3 files)`

- File quan trọng: `pyproject.toml`
- File quan trọng: `README.md`
- File quan trọng: `dependencies/README.md`
- File quan trọng: `third_party/README.md`
- File quan trọng: `third_party/lab_runner/opencode/README.md`
- File quan trọng: `third_party/jb_runner/harness_baseline_oc/plugin/README.md`
- File quan trọng: `third_party/jb_runner/harness_baseline_oc/scripts/README.md`
- File quan trọng: `third_party/jb_runner/harness_baseline_oc/sub_agents/README.md`
