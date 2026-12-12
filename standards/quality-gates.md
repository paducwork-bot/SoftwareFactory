# Quality Gates — Software Factory

## Overview

Mỗi project phải qua các quality gates trước khi chuyển phase.
Dùng `sf check <project> [--gate G0|G1|G2|G3|G4|all]` để kiểm tra tự động (engine thống nhất tại `scripts/factory_health.py`).

## G0: Project Init

**Khi nào:** Dự án mới được tạo hoặc chuyển từ sandbox sang projects.

| # | Check | Tự động? |
|---|-------|----------|
| 1 | Có `project-os/` directory | ✅ |
| 2 | Có `project-os/README.md` | ✅ |
| 3 | Có `project-os/architecture.md` (đã điền, không phải template trống) | 🔍 Manual |
| 4 | Có `project-os/context.md` (đã điền) | 🔍 Manual |
| 5 | Có `README.md` ở root | ✅ |
| 6 | Tên project theo naming convention | ✅ |
| 7 | Đã đăng ký trong `factory.yaml` | ✅ |
| 8 | Chrome profile tuân thủ `standards/chrome-profile-standard.md` (dùng `shared` hoặc tạo tập trung qua `sf chrome create`, không để trong project) | ✅ |
| 9 | Có `project-os/verification/README.md` và `feature-index.json` hợp lệ | ✅ |

## G1: Development Ready

**Khi nào:** Trước khi bắt đầu phát triển tính năng chính.

| # | Check | Tự động? |
|---|-------|----------|
| 1 | Có test files | ✅ |
| 2 | Có linting/formatting config | ✅ |
| 3 | Có `.gitignore` | ✅ |
| 4 | Dependencies documented | 🔍 Manual |
| 5 | Dev setup instructions trong `setup.md` | 🔍 Manual |
| 6 | `engineering.md` có coding standards | 🔍 Manual |
| 7 | Feature map cập nhật với feature mới/thay đổi | 🔍 Manual |

## G2: Code Review

**Khi nào:** Trước khi merge PR hoặc ship feature.

| # | Check | Tự động? |
|---|-------|----------|
| 1 | Tests pass | ✅ |
| 2 | Linting pass | ✅ |
| 3 | Type check pass | ✅ |
| 4 | Không có secrets committed | ✅ |
| 5 | Code review (agent hoặc human) | 🔍 Manual |
| 6 | `current-state.md` updated | 🔍 Manual |
| 7 | Breaking changes documented | 🔍 Manual |

## G3: Deploy Ready

**Khi nào:** Trước khi deploy lên staging/production.

| # | Check | Tự động? |
|---|-------|----------|
| 1 | G2 passed | ✅ |
| 2 | Staging/local testing passed | 🔍 Manual |
| 3 | Environment variables documented | 🔍 Manual |
| 4 | Deploy runbook exists | ✅ |
| 5 | Rollback plan documented | 🔍 Manual |
| 6 | No `.env.local` or stray config overrides | ✅ |

## G4: Post-Deploy

**Khi nào:** Sau khi deploy xong.

| # | Check | Tự động? |
|---|-------|----------|
| 1 | Health check passes | ✅ |
| 2 | Monitoring/alerting setup | 🔍 Manual |
| 3 | Release logged in `releases/manifest.json` | ✅ |
| 4 | `current-state.md` updated | 🔍 Manual |
| 5 | Lessons learned documented (nếu có insight) | 🔍 Manual |

## Full Assessment

**Khi nào:** Dự án chuyển sang `status: active` trong `factory.yaml`, hoặc quarterly review.

Dùng template chuẩn tại `standards/assessment-template.md`.

Thang điểm tối thiểu để bật `status: active`:
- Trung bình ≥ 6.0/10
- Không có issue 🔴 nào chưa có plan xử lý
- Security ≥ 6.0/10
