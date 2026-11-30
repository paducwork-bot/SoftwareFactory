# 📦 Resource Intelligence — Software Factory

> Hệ thống tự động phát hiện, đo lường, đánh giá và so sánh các tài nguyên đòn bẩy cao (**AI Agent Skills, Tools, Frameworks, Cloud Services, Reference GitHub Repos, Templates**) — loại bỏ hoàn toàn các `library` phổ thông vì AI agent đã tự recommend được.

## Cách hoạt động (Zero Manual Input)

1. **Auto-Watcher chạy ngầm** trong Dashboard Server (`http://localhost:3456`): cứ 60 giây kiểm tra read-only các manifest (`package.json`, `requirements.txt`, `pyproject.toml`, `wrangler.toml`, `turbo.json`, `biome.json`, `.gstack`, `.git/HEAD`). Khi có thay đổi sẽ tự động chạy full scan.
2. **Layer 1 — ⚡ Auto Metrics (40%)**: Lấy tự động từ GitHub API (dùng `gh auth token`), npm API và PyPI API (Stars, Downloads/wk, Freshness, Issue Health, Contributors, Releases/yr, TypeScript, License).
3. **Layer 2 — 🔬 Auto-Experience (60%)**: Đo tự động từ 15 canonical projects (Usage Spread, Real File Imports, Git Longevity, Fix Commits, Removed-Dep Churn, Build Health, Production Role) + tự phát hiện `.gstack`, `CloakBrowser`, `Cloudflare D1`, `Wrangler`, `Turborepo`, `Biome` và AI Agent Skills đã cài.
4. **Head-to-Head Comparison & Trial Protocol**: Chọn 2+ resource cùng mục đích trên Web Dashboard (hoặc dùng nút Quick Compare) để so sánh trực diện mọi chỉ số và chốt Winner.

## Thao tác trên Web Dashboard

Mở `http://localhost:3456` → **📦 Resources**:
- **🔄 Re-scan (Full)**: Quét lại toàn bộ projects ngay lập tức.
- **⚡ Enrich (GitHub/npm)**: Cập nhật dữ liệu mới nhất từ GitHub, npm, PyPI.
- **+ Add Resource**: Dán link GitHub/npm/PyPI mới — hệ thống tự động fetch Stars & tính Auto Score ngay lập tức.
- **⚔️ Quick Compare / Compare**: So sánh trực diện các repo cùng mục đích và lưu kết quả Trial.

## File Structure

```
shared/resource-registry/
├── README.md           ← Tài liệu hướng dẫn
└── registry.json       ← Nguồn dữ liệu chuẩn (auto-updated)
```
