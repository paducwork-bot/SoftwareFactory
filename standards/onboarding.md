# Onboarding Guide — Software Factory

## Chào mừng đến Software Factory! 🏭

Đây là hướng dẫn cho bất kỳ ai (người hoặc agent) bắt đầu làm việc với factory.

## 1. Hiểu cấu trúc

```bash
# Load Factory CLI
source /Volumes/WD_BLACK/Documents/SoftwareFactory/scripts/factory-cli.sh

# Xem tổng quan
sf tree
sf health
sf storage
sf list
```

## 2. Tìm project

```bash
# Xem danh sách dự án
sf list --active        # Chỉ dự án đang active
sf list --all           # Tất cả

# Xem trạng thái dự án
sf status onlydict

# Nhảy vào dự án
sf cd onlydict
```

## 3. Tìm tài nguyên

```bash
# Chrome profiles (shared hoặc tạo profile riêng chuẩn hoá)
sf chrome list
sf chrome open shared
# Dự án cần cô lập session / chạy cron / extension riêng:
# sf chrome create <project-name> --project projects/<cat>/<project-name>
sf chrome doctor

# Knowledge base
sf learn                # Xem tất cả
sf learn "auth"         # Tìm theo keyword

# Patterns
sf pattern auth-flow    # Xem pattern cụ thể
```

## 4. Tạo dự án mới

```bash
# Tạo từ template
sf new my-project --template nextjs-app --category products

# Hoặc tạo trống
sf new experiment-x --category tools

# Dùng Chrome profile tập trung (mặc định `shared` port 9220, hoặc `sf chrome create <name>` nếu cần riêng)
sf chrome path shared

# Chạy quality check
sf lint
```

## 5. Quy trình làm việc

### Trước khi code
1. `sf learn <topic>` — tìm kinh nghiệm liên quan
2. Đọc `project-os/current-state.md`
3. Đọc `project-os/engineering.md`

### Trong khi code
1. Follow `standards/code-review-checklist.md`
2. Dùng shared resources (`shared/libs/`, `shared/agent-config/skills/`)
3. Không tạo lại thứ đã có

### Sau khi code
1. `sf check` — quality gate
2. Update `project-os/current-state.md`
3. Ghi lessons learned nếu có insight mới

### Khi deploy
1. Follow `standards/deploy-checklist.md`
2. Update `releases/manifest.json`

## 6. Đóng góp vào factory

Khi tìm thấy pattern hay hoặc bài học:
```bash
sf pattern <name>       # Tạo pattern mới
# Hoặc tạo file trực tiếp trong knowledge-base/
```

## 7. Tài liệu tham khảo

| File | Nội dung |
|------|---------|
| `factory.yaml` | Config tổng quan factory |
| `standards/naming-convention.md` | Quy tắc đặt tên |
| `standards/project-lifecycle.md` | Vòng đời dự án |
| `standards/quality-gates.md` | Tiêu chí chất lượng |
| `standards/assessment-template.md` | Mẫu đánh giá dự án |
| `standards/code-review-checklist.md` | Checklist review |
| `standards/deploy-checklist.md` | Checklist deploy |
| `standards/storage-and-resources.md` | Chuẩn quản lý ổ đĩa & tài nguyên (WD_BLACK only) |
| `standards/chrome-profile-standard.md` | Chuẩn Chrome profile tập trung, duy trì session, tắt/mở êm & delay |
| `AGENTS.md` / `GEMINI.md` | Quy tắc bắt buộc cho AI Agent |
