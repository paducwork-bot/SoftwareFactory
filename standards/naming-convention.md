# Naming Convention — Software Factory

## Project Names

| Rule | Ví dụ đúng | Ví dụ sai |
|------|-----------|----------|
| Dùng `kebab-case` | `feed-control-bot` | `13_5_26_feedcontrolbot` |
| Mô tả rõ chức năng | `chrome-controller` | `26_6_3_chromecontroller` |
| Không dùng ngày tháng | `content-factory` | `10_5_26_project` |
| Không dùng tiền tố số | `language-extension` | `01-learning-project` |
| Tiếng Anh | `fingerprint-analysis` | `phan-tich-van-tay` |

## Directory Structure

| Loại | Format | Ví dụ |
|------|--------|-------|
| Category | Danh từ tiếng Anh, singular | `learning/`, `automation/`, `products/` |
| Project folder | `kebab-case` | `feed-control-bot/`, `chrome-controller/` |
| Shared libs | `kebab-case` | `chrome-manager/`, `deploy-utils/` |

## Releases

Format: `YYYY-MM-DD_feature-name`

```
releases/
  onlydict/
    2026-11-17_better-auth/
    2026-11-25_chat-live-stream/
    manifest.json
```

## Knowledge Base

| Loại | Format | Ví dụ |
|------|--------|-------|
| Lessons Learned | `YYYY-MM_topic.md` | `2026-11_nextjs-performance.md` |
| Patterns | `topic-name.md` | `auth-flow.md` |
| Postmortems | `YYYY-MM-DD_incident-name.md` | `2026-11-25_env-local-override.md` |
| Tech Radar | `adopt.md`, `trial.md`, `assess.md`, `hold.md` | — |

## Assessment Reports

Format: `YYYY-MM-DD_project-name_assessment-v[N].md`

Ví dụ: `2026-11-26_onlydict_assessment-v1.md`

## Code Files

Theo conventions của từng ngôn ngữ:
- **TypeScript**: `camelCase` cho files, `PascalCase` cho components
- **Python**: `snake_case` cho files và functions
- **Config files**: `kebab-case` hoặc `dot.case`

## Git Branches

Format: `type/description`

| Type | Dùng khi |
|------|---------|
| `feat/` | Tính năng mới |
| `fix/` | Sửa bug |
| `refactor/` | Refactor code |
| `docs/` | Cập nhật docs |
| `chore/` | Maintenance tasks |
