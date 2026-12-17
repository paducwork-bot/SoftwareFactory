# SoftwareFactory AI Auto-Tooling Index

> **Dành cho mọi AI Agent (Dashboard Chat, Planning, Director, Mission, Antigravity, Claude Code, Codex CLI).**
> Tự động chọn tài nguyên / pattern phù hợp với yêu cầu trước khi tự viết lại từ đầu. Mọi cài đặt/cache bắt buộc nằm trên `/Volumes/WD_BLACK`.
> Cập nhật tự động: `2026-12-17T07:22:07.446776Z` · Nguồn gốc: `shared/resource-registry/registry.json`.

## 1. Active Capability Slot Champions (Ưu tiên dùng trước)

| Slot | Champion | Path / URL |
|---|---|---|
| `agent-skills-orchestration` | **DietrichGebert/ponytail** | `https://github.com/DietrichGebert/ponytail` |
| `browser-automation` | **microsoft/playwright** | `/Volumes/WD_BLACK/System/Caches/playwright` |
| `code-pruning-analysis` | **softwarefactory/kaizen-3d-scanner** | `dashboard/control_plane/kaizen_benchmark.py` |
| `testing-verification-harness` | **softwarefactory/stdlib-test-runners** | `scripts/test_autonomous_kaizen.py` |
| `visual-parity-diff` | **Manish-Tamang/dittu** | `/Volumes/WD_BLACK/System/Tools/dittu-run.sh` |
| `web-perf-benchmark` | **softwarefactory/kaizen-http-probe** | `dashboard/control_plane/kaizen_benchmark.py` |
| `web-reverse-engineering` | **morluto/rea** | `/Volumes/WD_BLACK/System/Tools/rea-run.sh` |

## 2. High-Leverage Resources (16 Gems · Auto-Select Pool)

| ID / Name | Type | Verdict | Best For / TL;DR | Quick Use / Ref |
|---|---|---|---|---|
| `dietrichgebert-ponytail` · **DietrichGebert/ponytail** | `agent-skill` | `essential` | Makes your AI agent think like the laziest senior dev in the room. The best code is the code you never wr (`agent-skills-orchestration, slot-champion, agent-skills, ai-agents`) | `https://github.com/DietrichGebert/ponytail` |
| `addyosmani-agent-skills` · **Production Agent Skills** | `agent-skill` | `essential` | Production-grade engineering skills for AI coding agents. Skills encode the workflows, quality gates, and (`skills, cursor, codex, antigravity`) | `https://github.com/addyosmani/agent-skills` |
| `gstack` · **gstack (Garry Tan)** | `tool` | `essential` | gstack: ship agent-written code you can trust. Review that catches blocking bugs, a guard that catches de (`devtools, claude-code, browse, qa`) | `https://github.com/garrytan/gstack` |
| `cloudflare-skills` · **Cloudflare Official Agent Skills** | `agent-skill` | `essential` | A collection of Agent Skills for building on Cloudflare, Workers, the Agents SDK, and the wider Cloudflar (`agent-skills, cloudflare, workers, antigravity`) | `https://github.com/cloudflare/skills` |
| `cloakbrowser` · **CloakBrowser** | `tool` | `effective` | Stealth Chromium that passes every bot detection test. Not a patched config. Not a JS injection. A real C (`stealth, browser, chromium, anti-detect`) | `https://github.com/CloakHQ/CloakBrowser` |
| `patchright` · **Patchright** | `tool` | `effective` | Undetected version of the Playwright testing and automation library. 🔍 IP Filtering: Proxies are guarante (`stealth, browser, playwright, automation`) | `https://github.com/Kaliiiiiiiiii-Vinyzu/patchright` |
| `morluto-rea` · **morluto/rea** | `tool` | `effective` | Reverse engineer anything, Reimagine everything. RE anything from app behavior down to native binaries.   (`factory-toolchain, wd-black-tool, auto-discovered`) | `https://github.com/morluto/rea` |
| `decolua-9router` · **decolua/9router** | `tool` | `effective` | Unlimited FREE AI coding. Connect Claude Code, Codex, Cursor, Cline, Copilot, Antigravity to FREE Claude/ (`factory-toolchain, wd-black-tool, auto-discovered`) | `https://github.com/decolua/9router` |
| `ref-douyin-tiktok-download-api` · **Evil0ctal/Douyin_TikTok_Download_API** | `reference` | `effective` | 🚀 A self-hosted data API for Douyin and TikTok. One docker compose up, an identity pool that maintains it (`github-ref, auto-discovered`) | `https://github.com/Evil0ctal/Douyin_TikTok_Download_API` |
| `ref-youtube-dl` · **ytdl-org/youtube-dl** | `reference` | `effective` | Command-line program to download videos from YouTube.com and other video sites. youtube-dl - download vid (`github-ref, auto-discovered`) | `https://github.com/ytdl-org/youtube-dl` |
| `ref-shadcn-admin` · **satnaing/shadcn-admin** | `reference` | `effective` | Admin Dashboard UI crafted with Shadcn and Vite. Built with responsiveness and accessibility in mind. I'v (`github-ref, auto-discovered`) | `https://github.com/satnaing/shadcn-admin` |
| `ref-ext-saladict` · **crimx/ext-saladict** | `reference` | `effective` | Chrome/Firefox WebExtension. Feature-rich inline translator with PDF support. Saladict 7 is a complete re (`github-ref, auto-discovered`) | `https://github.com/crimx/ext-saladict` |
| `eshaangulati123-perfectclone` · **eshaangulati123/perfectclone** | `tool` | `effective` | yoink any website without AI. get its real frontend files, not an AI-regenerated clone. Pull the real fro (`factory-toolchain, wd-black-tool, auto-discovered`) | `https://github.com/eshaangulati123/perfectclone` |
| `manish-tamang-dittu` · **Manish-Tamang/dittu** | `tool` | `effective` | Clone any website's frontend into Next.js or Astro with ≥95% pixel match. CLI, MCP server and agent skill (`factory-toolchain, wd-black-tool, auto-discovered`) | `https://github.com/Manish-Tamang/dittu` |
| `ref-ecdict` · **skywind3000/ECDICT** | `reference` | `effective` | Free English to Chinese Dictionary Database. 这是一份英文->中文字典的双解词典数据库，根据各类考试大纲和语料库词频收录数十万条各类单词的英文和中文释义，并按照各类考 (`github-ref, auto-discovered`) | `https://github.com/skywind3000/ECDICT` |
| `ref-easysubs` · **Nitrino/easysubs** | `reference` | `effective` | Browser extension for learning languages with watching movies and TV shows. Browser extension to learn la (`github-ref, auto-discovered`) | `https://github.com/Nitrino/easysubs` |

## 3. Architectural Blueprints (4 · Clean-Room Pattern Cards)

| Repo | Mode | Key Borrowable Pattern | KB Card |
|---|---|---|---|
| `DietrichGebert/ponytail` | `hybrid_fork_or_learn` | Biên kiến trúc Plugin / MCP / Adapter tách rời giúp cắm-rút năng lực không đụng core | `knowledge-base/patterns/github-blueprints/dietrichgebert-ponytail.md` |
| `garrytan/gstack` | `hybrid_fork_or_learn` | Cấu trúc Control Plane điều phối agent (approval gates, budget cap, heartbeat, trạng thái bền vững) | `knowledge-base/patterns/github-blueprints/garrytan-gstack.md` |
| `google-research/harness2` | `hybrid_fork_or_learn` | Luồng sự kiện realtime (SSE/WebSocket) để cập nhật tiến độ & log tức thì | `knowledge-base/patterns/github-blueprints/google-research-harness2.md` |
| `DeadInternetStudios/100x-engineer-skill` | `hybrid_fork_or_learn` | Cấu trúc Control Plane điều phối agent (approval gates, budget cap, heartbeat, trạng thái bền vững) | `knowledge-base/patterns/github-blueprints/deadinternetstudios-100x-engineer-skill.md` |

## 4. Anti-List (Tuyệt đối KHÔNG dùng / KHÔNG cài lại)

- `Supabase` → dùng `champion`
- `NousResearch/hermes-agent` (license_review)
- `n8n-io/n8n` (license_review)
- `lightpanda-io/browser` (license_review)
- `browseros-ai/BrowserOS` (license_review)
- `XCQ0607/katabump` (license_review)
- `debpalash/voicestudio` (license_review)
- `firecrawl/firecrawl` (license_review)
- `tw93/mole` (license_review)
- `harry0703/mangodisk` (license_review)
- `significant-gravitas/autogpt` (license_review)
- `triliumnext/trilium` (license_review)
- `tinyhumansai/openhuman` (license_review)
- `logseq/logseq` (license_review)
- `werwolv/imhex` (license_review)
- `chatlab/chatlab` (license_review)
- `siyuan-note/siyuan` (license_review)
- `tencentcloud/tencentdb-agent-memory` (license_review)
- `qeeqbox/social-analyzer` (license_review)
- `crytic/slither` (license_review)
- `phan/phan` (license_review)
- `anthropics/skills` (license_review)
- `sickn33/agentic-awesome-skills` (incomplete)
- `shilpgohil/brain-dmit-analysis` (license_review)
- `dyad-sh/dyad` (license_review)
- `fishjar/kiss-translator` (license_review)
- `globalwordnet/english-wordnet` (license_review)
- `rspeer/wordfreq` (license_review)
- `williamcachamwri/zalo-tg` (license_review)
- `vovanphuc/harmochrono` (license_review)
- `paperclipai/paperclip` (safety_failed)
- `lemomo-ai/lemo-opuscar` (license_review)
- `mjmirza/app-store-compliance` (license_review)
- `affaan-m/ECC` (safety_failed)
- `stablyai/orca` (safety_failed)

## 5. Idea Watchlist (Off-Track Future Ideas)

- Xem thêm: `knowledge-base/tech-radar/github-watchlist.md` (chỉ lôi ra dùng khi khớp nhu cầu dự án mới).
