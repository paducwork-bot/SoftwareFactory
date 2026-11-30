# 📊 Resource Evaluation Standards — Software Factory

> Hệ thống đánh giá tài nguyên **tự động, khách quan, có bằng chứng và so sánh trực diện** (2-Layer Scoring + Auto-Tracking + Trial Protocol).

## 1. Nguyên tắc Cốt lõi

- **Không track thư viện phổ thông (`library`)**: Các npm/pip library thông thường (`zod`, `axios`, `clsx`, `dotenv`, `numpy`...) bị loại bỏ hoàn toàn vì AI coding agent đã tự biết recommend rất tốt. Registry **chỉ tập trung vào tài nguyên tạo đòn bẩy cao**:
  - `🤖 agent-skill`: Bộ skill & plugin AI Agent (`addyosmani/agent-skills`, `cloudflare/skills`, `anthropics/skills`, `mattpocock/skills`...)
  - `🔧 tool`: Công cụ workflow, browser automation, build/test/deploy (`gstack`, `cloakbrowser`, `patchright`, `playwright`, `wrangler`, `turborepo`, `biomejs`, `vitest`, `dyad`...)
  - `🏗️ framework`: Architectural frameworks (`plasmo`, `nextjs`, `hono`, `fastapi`, `expo`, `tailwindcss`)
  - `☁️ service`: Cloud/platform services (`cloudflare-d1`, `supabase`)
  - `📖 reference`: Third-party GitHub repos được clone vào project / thư mục referral (tự động phát hiện qua `.git/config`)
  - `📋 template`: Project starter templates
- **Zero subjective guessing**: Không bao giờ tự cho điểm cảm tính trước khi dùng thực tế.
- **Tự động đo trong quá trình build**: Mọi footprint (`.gstack`, `wrangler`, `D1`, `turbo`, `biome`, cloned GitHub repos, installed agent skills, frameworks/tools, imports, git longevity, fix commits, removal churn) đều được quét tự động bởi Auto-Watcher (mỗi 60s, read-only).
- **Quản lý 100% qua Web Dashboard**: Mở `http://localhost:3456` → **Resource Intelligence** để xem điểm, re-scan, enrich GitHub/npm/PyPI, so sánh head-to-head và ghi nhận Trial.

---

## 2. Hệ thống Chấm điểm 2 Tầng (0–10)

### Layer 1: ⚡ Auto Metrics (40% — Khách quan từ Ecosystem)

Tự động fetch từ **GitHub API**, **npm API** và **PyPI API** (trọng số tự chuẩn hoá theo các metric khả dụng, không phạt oan package thiếu nguồn):

| Metric | Trọng số | Nguồn |
|--------|----------|-------|
| **Freshness** (Last commit) | 20% | GitHub API (`pushed_at`) |
| **Stars** | 18% | GitHub API |
| **Weekly Downloads** | 16% | npm API |
| **Issue Health** (open vs closed ratio) | 14% | GitHub API |
| **Contributors** | 10% | GitHub API |
| **Release Frequency** (releases/year) | 9% | GitHub API |
| **TypeScript / Strong Typing** | 8% | GitHub / npm `types` |
| **License** (MIT/Apache vs GPL) | 5% | GitHub / npm / PyPI |

### Layer 2: 🔬 Auto-Experience (60% — Tự động đo từ Projects thực tế)

Tự động thu thập trên toàn bộ 15 canonical projects (đã loại double-count, gom nhóm `@radix-ui/*`..., lọc bỏ noise `@types/*` và `referral-source-code`):

| Signal | Trọng số | Ý nghĩa |
|--------|----------|---------|
| **Usage Spread** | 25% | Dùng ở bao nhiêu project thực tế |
| **Import Depth** | 25% | Số file source code thực sự `import`/`require` (CLI/config tool tính theo footprint) |
| **Longevity** | 15% | Thời gian tồn tại trong git history (ngày) |
| **Stability** | 15% | Trừ điểm nếu có nhiều fix commits nhắc tới dep hoặc bị gỡ bỏ (`removed_from`) |
| **Build Health** | 10% | Tỷ lệ project dùng dep này đang ở trạng thái build được |
| **Production Role** | 10% | Production runtime dependency vs dev-only |

*Tùy chọn bổ sung*: Có thể ghi thêm **🧪 Manual Evidence** (Setup Time, Integration LOC, Bugs Hit, Docs Ratio, Would Use Again) trên Dashboard; khi có, Layer 2 kết hợp 55% Manual Evidence + 45% Auto-Experience.

### Combined Score

```
Combined Score = (Auto Score × 0.4) + (Experience Score × 0.6)
```

> Nếu resource **chưa từng dùng trong project nào** (ví dụ skill repo mới tìm thấy trên GitHub), hệ thống chỉ hiển thị **`⚡ Auto only`** — tuyệt đối không bịa Experience Score.

---

## 3. Verdict (Kết luận)

| Verdict | Icon | Điều kiện tự động |
|---------|------|-------------------|
| `essential` | ⭐ | Experience ≥ 7.8 và dùng ≥ 2 projects (hoặc thắng Trial Protocol) |
| `effective` | ✅ | Experience ≥ 5.8 |
| `partial` | 🔶 | Experience 4.0–5.7 |
| `ineffective` | ❌ | Đã dùng nhưng Experience < 4.0 |
| `replaced` | 🔄 | Bị gỡ khỏi mọi project hoặc thua Trial Protocol |
| `not_tested` | ⏳ | Chưa dùng thực tế trong project nào |

*Verdict đặt qua Trial Protocol hoặc Manual sẽ không bị auto-scan ghi đè.*

---

## 4. Head-to-Head Comparison (Trial Protocol)

Khi 2+ resource có cùng mục đích (ví dụ: `playwright` vs `cloakbrowser` vs `patchright`, hoặc `addyosmani/agent-skills` vs `anthropics/skills` vs `mattpocock/skills`):

1. Vào **Dashboard → Resource Registry** → chọn **Quick Compare** (hoặc tick checkbox các resource cần so sánh → bấm **⚔️ Compare**).
2. Xem bảng so sánh tự động tô nổi **Winner (✓)** trên từng metric (Combined Score, Stars, Downloads, Usage Spread, File Imports, Longevity, Fix Commits, Build Health).
3. Nếu hai bên sát nút hoặc chưa test thực tế, chạy **Trial Protocol** với cùng 1 task chuẩn và đo 5 metrics cứng: Setup Time (phút), Task LOC, Issues Hit, Doc Quality, Build Time (giây).
4. Lưu kết quả trực tiếp tại mục **🏆 Record Trial Result** → hệ thống tự động gắn Winner = `⭐ essential`, Loser = `🔄 replaced`.

---

*Xem thêm: [README.md](../shared/resource-registry/README.md)*
