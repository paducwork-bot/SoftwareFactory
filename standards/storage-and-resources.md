# Storage & Resource Management Standard — Software Factory

> Quy chuẩn bắt buộc quản lý ổ đĩa, thư viện, cache và môi trường chạy trên Mac mini M4: **mọi tài nguyên cài đặt và dữ liệu dự án đều nằm trên `/Volumes/WD_BLACK`, tuyệt đối không để rò rỉ vào ổ cứng bên trong (256GB SSD).**

---

## 1. Nguyên tắc bất di bất dịch

1. **WD_BLACK là đích duy nhất** cho toàn bộ source code, thư viện (`node_modules`, `.venv`, global npm/pnpm/bun/pipx/uv/cargo/go), cache package manager, trình duyệt automation (Playwright/Puppeteer/CloakBrowser), model AI (HuggingFace/PyTorch/Ollama), Docker data, downloads, logs lớn và file tạm (`TMPDIR`).
2. **Bảo vệ ổ trong (256GB / ~228Gi usable)**: Chỉ giữ hệ điều hành macOS, ứng dụng lõi `/Applications`, binary lõi `/opt/homebrew`, và **ngoại lệ bắt buộc duy nhất**: cụm **Prefect `launchd` control-plane** (`/Users/sever/System/{Environments/prefect_env,Temp/prefect_home,Logs/prefect,Scripts,Prefect/flows}`) do hạn chế quyền `Operation not permitted` của macOS `launchd` với ổ ngoài (xem `/Volumes/WD_BLACK/Memorry/prefect.md`).
3. **Ổ `WD_BLACK` dùng APFS (Case-sensitive)**: Phải dùng chính xác chữ hoa/thường:
   - `/Volumes/WD_BLACK` (không viết `WD_Black`)
   - `/Volumes/WD_BLACK/System` (không viết `system`)
   - `/Volumes/WD_BLACK/Memorry`
   - `/Volumes/WD_BLACK/Documents/SoftwareFactory`
4. **Mount Guard**: Nếu `/Volumes/WD_BLACK` chưa mount, **dừng cài đặt ngay** — không để package manager tự động fallback về `/Users/sever`.

---

## 2. Cấu trúc thư mục chuẩn trên `/Volumes/WD_BLACK/System/`

```text
/Volumes/WD_BLACK/
├── .pnpm-store/                     # pnpm content-addressable store (duy nhất)
├── DockerData/                      # Docker Desktop VM & images (Docker.raw)
├── Downloads/                       # ~/Downloads symlink trỏ về đây
├── Memorry/                         # Runbooks vận hành host (mac4infor.md, prefect.md, summary-structure.md)
├── Documents/
│   └── SoftwareFactory/             # Workspace chính + AGENTS.md / GEMINI.md rules
└── System/
    ├── Caches/
    │   ├── Homebrew/                # HOMEBREW_CACHE
    │   ├── npm_cache/               # NPM_CONFIG_CACHE (+ symlink ~/.npm)
    │   ├── pip_cache/               # PIP_CACHE_DIR (+ symlink Caches/pip)
    │   ├── pnpm/                    # pnpm cache-dir (+ symlink ~/Library/Caches/pnpm)
    │   ├── pnpm-state/              # pnpm state-dir
    │   ├── yarn/                    # YARN_CACHE_FOLDER
    │   ├── corepack/                # COREPACK_HOME
    │   ├── bun/                     # BUN_INSTALL_CACHE_DIR (+ symlink ~/Library/Caches/bun)
    │   ├── uv/                      # UV_CACHE_DIR
    │   ├── playwright/              # PLAYWRIGHT_BROWSERS_PATH (+ symlink ~/Library/Caches/ms-playwright)
    │   ├── puppeteer/               # PUPPETEER_CACHE_DIR
    │   ├── cypress/                 # CYPRESS_CACHE_FOLDER
    │   ├── electron/                # ELECTRON_CACHE
    │   ├── cloakbrowser/            # symlink ~/.cloakbrowser
    │   ├── expo/                    # EXPO_HOME (+ symlink ~/.expo)
    │   ├── huggingface/             # HF_HOME (+ symlink ~/.cache/huggingface)
    │   ├── torch/                   # TORCH_HOME
    │   ├── ollama/                  # OLLAMA_MODELS
    │   ├── node-gyp/                # NODE_GYP_CACHE / npm_config_devdir (+ symlink ~/Library/Caches/node-gyp)
    │   ├── typescript/              # symlink ~/Library/Caches/typescript
    │   ├── go-mod/                  # GOMODCACHE
    │   ├── go-build/                # GOCACHE
    │   ├── gradle/                  # GRADLE_USER_HOME
    │   ├── android/                 # ANDROID_USER_HOME
    │   └── vscode_data/             # symlink ~/Library/Application Support/Code
    ├── Chrome_Profiles/             # Profile Chrome cố định
    ├── Environments/
    │   ├── factory_env/             # Python env dùng chung trên WD_BLACK
    │   ├── npm-global/              # NPM_CONFIG_PREFIX (global npm packages)
    │   ├── pnpm/                    # PNPM_HOME (+ symlink ~/Library/pnpm)
    │   ├── bun/                     # BUN_INSTALL (+ symlink ~/.bun)
    │   ├── pipx/                    # PIPX_HOME
    │   ├── uv-python/               # UV_PYTHON_INSTALL_DIR
    │   ├── uv-tools/                # UV_TOOL_DIR
    │   ├── cargo/                   # CARGO_HOME
    │   ├── rustup/                  # RUSTUP_HOME
    │   ├── go/                      # GOPATH
    │   └── vscode_extensions/       # symlink ~/.vscode/extensions
    ├── Logs/
    │   ├── Homebrew/                # HOMEBREW_LOGS
    │   ├── pm2/                     # PM2_HOME
    │   └── wrangler/                # WRANGLER_LOG_PATH
    ├── MovedFromInternal/           # Thư mục di dời từ ổ trong kèm symlink tương thích
    ├── Scripts/
    │   ├── wd_black_env.sh          # Nguồn biến môi trường duy nhất (được source từ ~/.zshrc)
    │   ├── audit_storage_guard.sh   # Script kiểm tra rò rỉ ổ trong
    │   └── cleanup_chrome_runtime_profiles.py
    └── Temp/                        # TMPDIR (file tạm ngắn hạn, dọn định kỳ)
```

---

## 3. Khóa cấu hình đa lớp (Defense in Depth)

Hệ thống được khóa ở **4 lớp** để tránh rò rỉ kể cả khi chạy qua IDE, subshell hay AI agent không nạp `.zshrc`:

1. **Biến môi trường tập trung**: `/Volumes/WD_BLACK/System/Scripts/wd_black_env.sh` được gọi từ `~/.zshrc`.
2. **File config gốc của từng Package Manager**:
   - `~/.npmrc` → khóa `prefix`, `cache`, `devdir`
   - `~/.config/pnpm/rc` và `~/Library/Preferences/pnpm/rc` → khóa `store-dir`, `cache-dir`, `state-dir`, `global-dir`, `global-bin-dir`
   - `~/.config/pip/pip.conf` → khóa `cache-dir`
   - `~/.bunfig.toml` → khóa `globalDir`, `globalBinDir`, `install.cache.dir`
3. **Symlink bảo vệ tại các đường dẫn mặc định ở ổ trong**:
   - `~/Library/Caches/ms-playwright`, `~/Library/Caches/pnpm`, `~/Library/pnpm`, `~/.bun`, `~/Library/Caches/bun`, `~/.cache/huggingface`, `~/Library/Caches/node-gyp`, `~/Library/Caches/typescript`, `~/.expo`, `~/.cloakbrowser`, `~/.npm`, `~/Downloads`, `~/Library/Application Support/Code`, `~/Library/Application Support/IELTS Studio`, `~/.vscode/extensions`, `~/.vscode-server`, `~/.gstack`, `~/.codex/sessions`.
4. **Rule bắt buộc cho AI Agent & Script kiểm toán**:
   - `AGENTS.md` và `GEMINI.md` tại gốc `SoftwareFactory`.
   - Lệnh `sf storage` (gọi `/Volumes/WD_BLACK/System/Scripts/audit_storage_guard.sh`) kiểm tra ngay mọi vi phạm hoặc rò rỉ mới.

---

## 4. Quy trình kiểm tra trước & sau khi cài thư viện

```bash
# Kiểm tra nhanh trạng thái bảo vệ ổ trong & toàn bộ đường dẫn package manager
sf storage
# Hoặc chạy trực tiếp không cần load sf CLI:
/Volumes/WD_BLACK/System/Scripts/audit_storage_guard.sh
```

### Ngưỡng cảnh báo bắt buộc
- **Ổ trong (`/`) còn trống < 20 GB** → Cảnh báo đỏ, kiểm tra ngay `sf storage --detail`.
- **`WD_BLACK` còn trống < 200 GB** → Dọn `node_modules` ở dự án archived/paused (`sf cleanup --node-modules`), dọn Chrome runtime profiles (`cleanup_chrome_runtime_profiles.py`).
- **Prefect internal**: `prefect_home > 1 GB` hoặc `logs > 200 MB` → chạy WAL checkpoint / VACUUM theo `WD_BLACK/Memorry/prefect.md`.

---

## 5. Quy tắc khi cài mới công cụ / dự án

- **Node.js**: Ưu tiên `pnpm` (dùng chung 1 store duy nhất `/Volumes/WD_BLACK/.pnpm-store` để tránh nhân bản `node_modules`). Khi cần gói global, kiểm tra `npm prefix -g` phải trả về `/Volumes/WD_BLACK/System/Environments/npm-global`.
- **Python**: Tạo `.venv` nằm trực tiếp trong thư mục dự án trên `WD_BLACK`, hoặc dùng chung `/Volumes/WD_BLACK/System/Environments/factory_env`. Tuyệt đối không dùng `pip install --user`.
- **Browser / AI / Media**: Không bao giờ ghi model, browser binary, video hoặc dataset ra `/Users/sever`.
- **App desktop tạo dữ liệu lớn trên `~/Library/Application Support/`**: Định kỳ chạy `sf storage` để phát hiện app phát sinh > 500 MB ở ổ trong và chuyển sang `/Volumes/WD_BLACK/System/MovedFromInternal/` kèm symlink (sau khi đã thoát app).
