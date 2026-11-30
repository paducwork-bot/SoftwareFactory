# Lesson: Chrome Profile Management

**Date:** 2026-11
**Source projects:** feedcontrolbot, chromecontroller, language-extension, onlydict
**Category:** DevOps / Shared Resources

## Context

Nhiều dự án trong factory cần dùng Chrome profiles:
- `feedcontrolbot` — automation crawl social media
- `chromecontroller` — quản lý Chrome instances
- `language-extension` — test Chrome extension
- `onlydict` — test browser behavior

## Problem

Mỗi dự án tạo Chrome profile riêng:
- `feedcontrolbot/.chrome-profile-run/` — full Chrome profile (~50MB)
- `chromecontroller/profiles/` — 4 profiles
- `language-extension/.chrome-test-profile/` — test profile

**Hậu quả:**
- Mỗi dự án mới phải login lại tất cả services
- Tốn disk (mỗi profile ~50-100MB)
- Không nhất quán — dự án A có extension X, dự án B không có
- Khi thay đổi password/MFA → phải update từng profile riêng

## Solution

Factory centralized chrome profiles at `shared/chrome-profiles/`:

```
shared/chrome-profiles/
├── default/      # Main profile — đã login sẵn
├── testing/      # Clean profile cho testing
└── automation/   # Profile cho bots — headless compatible
```

Projects link via symlink:
```bash
sf chrome use automation
# → Creates: .chrome-profile → ../../shared/chrome-profiles/automation
```

## Rules Learned

1. **Không bao giờ commit Chrome profiles vào git** — chứa cookies, tokens
2. **Không inspect cookies/tokens** — chỉ check metadata (existence, size, timestamps)
3. **Backup profiles trước khi thay đổi lớn** — khó recreate login sessions
4. **Mỗi profile type có mục đích rõ** — default (interactive), testing (clean), automation (headless)
5. **Login sessions là tài sản** — treat Chrome profiles như credentials

## Impact

- Giảm ~200MB duplicate profile data
- Tiết kiệm ~30 phút/dự án mới (login + setup)
- Nhất quán across projects
