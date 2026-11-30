# Lesson: Project OS Documentation Pattern

**Date:** 2026-11
**Source projects:** onlydict, feedcontrolbot, language-extension
**Category:** Documentation / Agent Engineering

## Context

Ba dự án đã áp dụng `project-os/` documentation system với kết quả rất tốt cho agent productivity.

## Pattern

```
project-os/
├── README.md           # Document map — entry point
├── context.md          # What & why
├── architecture.md     # How — system design
├── engineering.md      # Coding rules
├── safety.md           # Security & destructive-op rules
├── setup.md            # How to get started
├── current-state.md    # What's done, what's next
├── decisions/          # Architecture Decision Records
├── verification/       # Feature registry, flow map and test coverage
└── specs/              # Feature specifications
    ├── active/
    └── planned/
```

## Why It Works

1. **Agent orientation** — Agent đọc `current-state.md` → biết ngay trạng thái dự án
2. **Scoped reading** — Không cần đọc hết, chỉ đọc file liên quan đến task
3. **Safety rails** — `safety.md` ngăn agent làm điều nguy hiểm
4. **Decision history** — `decisions/` giải thích tại sao, không chỉ cái gì

## Evolution Across Projects

| Project | Maturity | Notable additions |
|---------|----------|-------------------|
| feedcontrolbot | 7/10 | domain-model.md, operations.md |
| language-extension | 9/10 | contexts/ routing system, deploy-runbook.md, agent word budgets |
| onlydict | 8/10 | deploy-runbook.md, specs lifecycle |

## Lessons

1. **context.md giá trị nhất cho agents mới** — đọc 1 file biết project làm gì
2. **current-state.md phải cập nhật thường xuyên** — stale state = agent confusion
3. **safety.md ngăn được incidents** — đặc biệt với destructive ops
4. **ADR format nên nhất quán** — Context → Decision → Alternatives → Consequences
5. **Agent context routing** (language-extension) là evolution tốt — routing.json chỉ agent đọc gì
6. **Feature map là hợp đồng cho agent loop** — registry và flow nodes giúp agent chọn đúng code, test và repair scope trước khi sửa

## Factory Integration

Base template tại `shared/agent-config/base-project-os/` lấy best practices từ cả 3 projects.
Mọi project mới phải khởi tạo `project-os/verification/`; dùng `status: mapped` cho inventory ban đầu và chỉ dùng `covered` khi có executable verification suite.
