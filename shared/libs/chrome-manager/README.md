# SoftwareFactory Chrome Manager (`shared/libs/chrome-manager`)

Thư viện Python dùng chung cho SoftwareFactory. Mỗi hồ sơ có một tiến trình Chrome chính. Các tác vụ đồng thời dùng cửa sổ riêng và phối hợp đóng trình duyệt sau khi tác vụ cuối cùng kết thúc.

## 1. Dùng profile mặc định hợp nhất (`shared`, port `9222`)

Mặc định toàn bộ dự án trong SoftwareFactory dùng chung profile `shared` (port `9222`) — chỉ cần bỏ trống `profile` hoặc truyền `project="<tên-dự-án>"`:

```python
import sys
from pathlib import Path

sys.path.insert(0, "/Volumes/WD_BLACK/Documents/SoftwareFactory/shared/libs/chrome-manager")
from chrome_session import ManagedChromeSession, RiskCircuitOpenError

with ManagedChromeSession() as sess:  # tự resolve default_profile = shared (:9222)
    urls = ["https://example.com/a", "https://example.com/b"]
    for idx, url in enumerate(urls):
        with sess.temp_tab(url) as target_id:
            sess.pacing.sleep_request()  # jitter 1.5s–3.5s
            # ... thao tác qua CDP / Playwright connectOverCDP(sess.cdp_http_url) ...
            sess.pacing.record_success()
        sess.pacing.after_item(has_more=(idx + 1 < len(urls)))  # target delay / chunk pause
```

## 2. Dùng profile riêng của dự án

Tạo profile riêng tập trung tại SoftwareFactory (không tạo thư mục trong project):

```bash
sf chrome create my-project \
  --project projects/tools/my-project \
  --description "Dedicated Chrome profile for my-project" \
  --write-launcher projects/tools/my-project/bin/open-chrome-profile.sh
```

Sau đó truyền tên profile mới vào `ManagedChromeSession("my-project")`:
- Cấp cổng CDP riêng theo `factory.yaml` khi tạo hồ sơ.
- Tự động khoá `--profile-directory=Default` và `--use-mock-keychain`.
- Nếu Chrome đang mở sẵn → **attach qua CDP theo cơ chế `ProfileLeaseRegistry` + `idle_windows`**:
  - Cùng 1 session hoặc chạy nối tiếp sau khi task trước đã xong → **dùng lại window đang rảnh** (không đẻ thêm window).
  - Khi có **2+ task đang chạy song song** trên cùng 1 profile → tự động **tách sang window riêng (`Target.createTarget` với `newWindow: true`)** trong cùng 1 process Chrome (chỉ 1 logo Dock).
  - Xong chỉ đóng đúng tab/window của mình (`Target.closeTarget`) và **giữ nguyên Chrome đang chạy** cho các task khác hoặc user.
- Nếu tự mở Chrome → chỉ đóng Chrome khi **lease cuối cùng** kết thúc (chờ `cookie_flush_settle_seconds` `3s` → gửi `Browser.close` tối đa `15s` → macOS AppKit terminate → fallback `SIGTERM` main PID `10s`, và ghi mốc `restart_cooldown_seconds` `2.5s`).

Với công cụ chỉ đọc tab đang mở, giữ phiên trong toàn bộ thời gian dùng CDP. Khi không có tiến trình phù hợp hoặc hồ sơ đang bị khóa độc quyền, `port` sẽ là `None`.

```python
from chrome_session import borrow_live_profile

with borrow_live_profile(Path("/Volumes/WD_BLACK/Documents/SoftwareFactory"), "shared") as port:
    if port is None:
        raise RuntimeError("Chrome chưa sẵn sàng")
    # Chạy công cụ CDP tại đây, chờ công cụ kết thúc trước khi thoát khối with.
```

## 3. Tích hợp với Playwright (Node.js / TypeScript)

```bash
# Mở Chrome mặc định dùng chung (chờ CDP sẵn sàng, port 9222)
sf chrome open --wait-ready
```

```ts
import { chromium } from "@playwright/test";

// Kết nối vào Chrome đang mở qua CDP (port 9222 mặc định cho shared, hoặc port route của project)
const browser = await chromium.connectOverCDP("http://127.0.0.1:9222");
// Phiên tạm để kiểm thử cô lập. Dùng browser.contexts()[0] nếu cần phiên đã lưu.
const context = await browser.newContext();
try {
  const page = await context.newPage();
  await page.goto("http://localhost:3000");
  // ...
} finally {
  // Chỉ đóng context của mình — KHÔNG kill browser đang giữ session
  await context.close();
  await browser.close();
}
```
