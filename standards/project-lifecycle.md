# Project Lifecycle — Software Factory

## Vòng đời dự án

```
┌──────────┐    ┌───────────────────────────────────┐    ┌──────────┐    ┌──────────┐
│ sandbox/ │───→│     projects/<category>/<name>/   │───→│ releases/│───→│ archive/ │
│  (Idea)  │    │   status: active | paused (YAML)  │    │  (Ship)  │    │  (Done)  │
└──────────┘    └───────────────────────────────────┘    └──────────┘    └──────────┘
     30d TTL          Đường dẫn vật lý cố định            Versioned       Quarterly
```

> **Nguyên tắc đường dẫn cố định:** `active` và `paused` chỉ là **trạng thái (`status:`) trong `factory.yaml`** (chuyển bằng `sf activate <name>` / `sf pause <name>`), **không tách thư mục `active/` hay tạo symlink** để tránh gãy `.venv`, LaunchAgent, `.env` và IDE workspace.

## Phase 0: Sandbox (Ý tưởng & Thử nghiệm)

**Thư mục:** `sandbox/`
**TTL:** 30 ngày — tự động cảnh báo cleanup

### Tiêu chí vào:
- Có ý tưởng hoặc experiment muốn thử nhanh
- Chưa cần đầu tư structure

### Tiêu chí ra:
- **→ projects/**: Ý tưởng khả thi, cần phát triển thêm
- **→ delete**: Ý tưởng không khả thi, hết TTL

### Checklist:
- [ ] Có README mô tả ý tưởng
- [ ] Có kết luận: tiếp tục hay dừng

## Phase 1: Projects (Phát triển)

**Thư mục:** `projects/<category>/<project-name>/`

### Tiêu chí vào:
- Đã qua sandbox validation, hoặc
- Có spec/requirements rõ ràng

### Yêu cầu (Quality Gate G0):
- [ ] `project-os/` khởi tạo từ base template (`sf config init`)
- [ ] `README.md` có one-liner và setup instructions
- [ ] `project-os/architecture.md` đã điền
- [ ] `project-os/context.md` đã điền
- [ ] `project-os/verification/feature-index.json` đã tạo và map feature hiện có
- [ ] Naming convention đúng chuẩn
- [ ] Đã đăng ký trong `factory.yaml`

### Yêu cầu dev (Quality Gate G1):
- [ ] Có tests
- [ ] Có linting/formatting config
- [ ] Có `.gitignore`
- [ ] Shared resources đã link (chrome profiles, libs, etc.)

### Tiêu chí ra:
- **→ active/**: Đủ mature, cần deploy/ship
- **→ archive/**: Dự án dừng hoặc merged vào dự án khác

## Phase 2: Active (Sản phẩm chính — `status: active`)

**Thư mục:** giữ nguyên tại `projects/<category>/<project-name>/`, bật `status: active` trong `factory.yaml` bằng `sf activate <project-name>`.

### Tiêu chí vào:
- Dự án đang được phát triển tích cực
- Có users hoặc sắp ship

### Yêu cầu (Quality Gate G2 + G3):
- [ ] Code review checklist passed
- [ ] Không có secrets committed
- [ ] Deploy checklist sẵn sàng
- [ ] Staging/local testing passed
- [ ] Monitoring/health check setup
- [ ] Rollback plan documented

### Tiêu chí ra:
- **→ `archive/` (`sf archive <project>`):** Dự án hoàn thành hoặc sunset
- **→ `status: paused` (`sf pause <project>`):** Tạm dừng nếu không còn active (không cần di chuyển thư mục)

## Phase 3: Release

**Thư mục:** `releases/<project-name>/YYYY-MM-DD_feature-name/`

### Quy trình:
1. Tạo release từ `active/` project
2. Ghi vào `releases/<project>/manifest.json`
3. Tag version nếu dùng git

### manifest.json format:
```json
{
  "project": "onlydict",
  "releases": [
    {
      "version": "2026-11-25_chat-live-stream",
      "date": "2026-11-25",
      "description": "Chat live streaming support",
      "status": "deployed",
      "notes": "..."
    }
  ]
}
```

## Phase 4: Archive

**Thư mục:** `archive/<YYYY-QN>/<project-name>/`

### Tiêu chí vào:
- Dự án hoàn thành mục tiêu
- Dự án bị dừng/abandoned
- Dự án merged vào dự án khác

### Trước khi archive:
- [ ] Extract lessons learned → `knowledge-base/lessons-learned/`
- [ ] Extract reusable patterns → `knowledge-base/patterns/`
- [ ] Extract shared code → `shared/libs/`
- [ ] Update tech-radar nếu có insight mới
- [ ] Xoá `node_modules` và build artifacts
- [ ] Ghi note lý do archive

## Assessment Schedule

| Event | Assessment Type |
|-------|----------------|
| Dự án mới vào `projects/` | G0 Init check |
| Trước khi vào `active/` | Full assessment (template chuẩn) |
| Mỗi tháng (active projects) | Quick health check |
| Mỗi quý | Full re-assessment |
| Trước release lớn | Security-focused review |
| Trước archive | Lessons extraction |
