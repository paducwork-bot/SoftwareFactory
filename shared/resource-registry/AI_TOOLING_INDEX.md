# SoftwareFactory AI Auto-Tooling Index

> **Dành cho mọi AI Agent (Dashboard Chat, Planning, Director, Mission, Antigravity, Claude Code, Codex CLI).**
> Tự động chọn tài nguyên / pattern phù hợp với yêu cầu trước khi tự viết lại từ đầu. Mọi cài đặt/cache bắt buộc nằm trên `/Volumes/WD_BLACK`.
> Cập nhật tự động: `2026-12-21T12:20:45.597506Z` · Nguồn gốc: `shared/resource-registry/registry.json`.

Tra cứu cơ chế theo tác vụ bằng `sf resources find "khôi phục checkpoint"`. Xem cả phần nên tránh bằng `sf resources review OWNER/REPO`. Chỉ tham khảo, cần thử riêng trước khi áp dụng.

## 1. Active Capability Slot Champions (Ưu tiên dùng trước)

| Slot | Champion | Path / URL |
|---|---|---|
| `agent-skills-orchestration` | **softwarefactory/context-compiler-v3** | `dashboard/control_plane/context_compiler.py` |
| `browser-automation` | **microsoft/playwright** | `/Volumes/WD_BLACK/System/Caches/playwright` |
| `code-pruning-analysis` | **softwarefactory/kaizen-3d-scanner** | `dashboard/control_plane/kaizen_benchmark.py` |
| `testing-verification-harness` | **softwarefactory/stdlib-test-runners** | `scripts/test_autonomous_kaizen.py` |
| `visual-parity-diff` | **Manish-Tamang/dittu** | `/Volumes/WD_BLACK/System/Tools/dittu-run.sh` |
| `web-perf-benchmark` | **softwarefactory/kaizen-http-probe** | `dashboard/control_plane/kaizen_benchmark.py` |
| `web-reverse-engineering` | **morluto/rea** | `/Volumes/WD_BLACK/System/Tools/rea-run.sh` |

## 2. High-Leverage Resources (10 Gems · Auto-Select Pool)

| ID / Name | Type | Verdict | Best For / TL;DR | Quick Use / Ref |
|---|---|---|---|---|
| `addyosmani-agent-skills` · **Production Agent Skills** | `agent-skill` | `essential` | Production-grade engineering skills for AI coding agents. Skills encode the workflows, quality gates, and (`skills, cursor, codex, antigravity`) | `https://github.com/addyosmani/agent-skills` |
| `gstack` · **gstack (Garry Tan)** | `tool` | `essential` | gstack: ship agent-written code you can trust. Review that catches blocking bugs, a guard that catches de (`devtools, claude-code, browse, qa`) | `https://github.com/garrytan/gstack` |
| `cloudflare-skills` · **Cloudflare Official Agent Skills** | `agent-skill` | `essential` | A collection of Agent Skills for building on Cloudflare, Workers, the Agents SDK, and the wider Cloudflar (`agent-skills, cloudflare, workers, antigravity`) | `https://github.com/cloudflare/skills` |
| `morluto-rea` · **morluto/rea** | `tool` | `effective` | Reverse engineer anything, Reimagine everything. RE anything from app behavior down to native binaries.   (`factory-toolchain, wd-black-tool, auto-discovered`) | `https://github.com/morluto/rea` |
| `decolua-9router` · **decolua/9router** | `tool` | `effective` | Unlimited FREE AI coding. Connect Claude Code, Codex, Cursor, Cline, Copilot, Antigravity to FREE Claude/ (`factory-toolchain, wd-black-tool, auto-discovered`) | `https://github.com/decolua/9router` |
| `ref-douyin-tiktok-download-api` · **Evil0ctal/Douyin_TikTok_Download_API** | `reference` | `effective` | 🚀 A self-hosted data API for Douyin and TikTok. One docker compose up, an identity pool that maintains it (`github-ref, auto-discovered`) | `https://github.com/Evil0ctal/Douyin_TikTok_Download_API` |
| `ref-youtube-dl` · **ytdl-org/youtube-dl** | `reference` | `effective` | Command-line program to download videos from YouTube.com and other video sites. youtube-dl - download vid (`github-ref, auto-discovered`) | `https://github.com/ytdl-org/youtube-dl` |
| `ref-shadcn-admin` · **satnaing/shadcn-admin** | `reference` | `effective` | Admin Dashboard UI crafted with Shadcn and Vite. Built with responsiveness and accessibility in mind. I'v (`github-ref, auto-discovered`) | `https://github.com/satnaing/shadcn-admin` |
| `eshaangulati123-perfectclone` · **eshaangulati123/perfectclone** | `tool` | `effective` | yoink any website without AI. get its real frontend files, not an AI-regenerated clone. Pull the real fro (`factory-toolchain, wd-black-tool, auto-discovered`) | `https://github.com/eshaangulati123/perfectclone` |
| `manish-tamang-dittu` · **Manish-Tamang/dittu** | `tool` | `effective` | Clone any website's frontend into Next.js or Astro with ≥95% pixel match. CLI, MCP server and agent skill (`factory-toolchain, wd-black-tool, auto-discovered`) | `https://github.com/Manish-Tamang/dittu` |

## 3. Architectural Blueprints (2 · Clean-Room Pattern Cards)

| Repo | Mode | Key Borrowable Pattern | KB Card |
|---|---|---|---|
| `garrytan/gstack` | `hybrid_fork_or_learn` | Cấu trúc Control Plane điều phối agent (approval gates, budget cap, heartbeat, trạng thái bền vững) | `knowledge-base/patterns/github-blueprints/garrytan-gstack.md` |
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
- `web-platform-tests/wpt` (license_review)
- `developit/karmatic` (license_review)
- `marathonlabs/marathon` (license_review)
- `weavejester/eftest` (license_review)
- `webpack/webpack` (incomplete)
- `mksglu/context-mode` (license_review)
- `skyvern-ai/skyvern` (license_review)
- `getmaxun/maxun` (license_review)
- `repowise-dev/repowise` (license_review)
- `mozilla/mozjpeg` (license_review)
- `webpack/webpack.js.org` (license_review)
- `happo/happo` (license_review)
- `sliminality/ply` (license_review)
- `arguseyes/argus-eyes` (license_review)
- `pixeleye-io/pixeleye` (license_review)
- `renaudjenny/swift-package-manager-static-dynamic-xcode-bug` (license_review)
- `nike-inc/burnside` (license_review)
- `xmlrunner/unittest-xml-reporting` (license_review)
- `katat/vbot` (license_review)
- `donutbrowser/donutbrowser` (license_review)
- `ardia-browser/ardia` (license_review)
- `browser-use/workflow-use` (license_review)
- `oss-invisible/playwright` (license_review)
- `agentes-chat/agentes-chat` (license_review)
- `tw93/pake` (license_review)
- `tldr-pages/tldr` (license_review)
- `clickhouse/clickhouse` (incomplete)
- `gitroomhq/postiz-app` (license_review)
- `tempesta-tech/tempesta` (license_review)
- `mgechev/guess-next` (license_review)
- `axemclion/perfjankie` (license_review)
- `kdzwinel/progress-bar-animation` (license_review)
- `cherryhq/cherry-studio` (license_review)
- `joakim-brannstrom/dextool` (license_review)
- `wabarc/wayback` (license_review)
- `qd-today/templates` (license_review)
- `myshov/awesome-mobile-web-development` (license_review)
- `wallabyjs/public` (license_review)
- `mike-works/pwa-fundamentals` (license_review)
- `mgechev/ngx-hover-preload` (license_review)
- `httparchive/wappalyzer` (license_review)
- `siiptuo/pio` (license_review)
- `supercheck-io/supercheck` (license_review)
- `saifyxpro/headlessx` (license_review)
- `vmoranv/jshookmcp` (license_review)
- `a9t9/rpa` (license_review)
- `webbrain-one/webbrain` (license_review)
- `cdpdriver/zendriver` (license_review)
- `davila7/claude-code-templates` (safety_failed)
- `germondai/trawl` (license_review)
- `intoli/user-agents` (license_review)
- `mgdaaslab/wharttest` (license_review)
- `cloakhq/cloakbrowser-manager` (license_review)
- `titanwings/distilly` (safety_failed)
- `eclipse-theia/theia` (license_review)
- `kubesphere/kubesphere` (license_review)
- `vostride/agent-qa` (license_review)
- `tiliondev/fortress` (license_review)
- `ctoldigital/axuse` (license_review)
- `figranium/browsers` (license_review)
- `anbeime/skill` (license_review)
- `hacker-valley-media/interceptor` (license_review)
- `omdsh-dev/dsh-ego-browser` (license_review)
- `sleepinginsummer/agent-browser-cli` (license_review)
- `trailofbits/skills` (license_review)
- `yaoapp/yao` (license_review)
- `xixu-me/xget` (license_review)
- `gee-fox/geefox` (license_review)
- `akwin1234/damru` (license_review)
- `refly-ai/refly` (license_review)
- `devin-axis/ipollowork` (license_review)
- `popostai/popost` (license_review)
- `internet-court/internet-court-skill` (license_review)
- `larashero3-dotcom/lieflat-charts` (license_review)
- `tech-engine/goscrapy` (license_review)
- `justrach/kuri` (license_review)
- `y13sint/freeqwenapi` (license_review)
- `d3-vin/turnstile-solver-new` (license_review)
- `browser-use/browser-use` (safety_failed)
- `Skyvern-AI/rustwright` (safety_failed)
- `clearcotelabs/clearcote-browser` (safety_failed)
- `BorisSun0424-boop/zaoba` (safety_failed)
- `Tthanh2k6/turbo-browser-mcp` (safety_failed)
- `portyu9/qa-automation-visual-and-accessibility-playwright-axe` (safety_failed)
- `feder-cr/Jobs_Applier_AI_Agent` (safety_failed)
- `jo-inc/camofox-browser` (safety_failed)
- `Graphify-Labs/graphify` (safety_failed)
- `rtk-ai/rtk` (safety_failed)
- `affaan-m/ECC` (safety_failed)
- `stablyai/orca` (safety_failed)
- `gotestyourself/gotestsum` (safety_failed)
- `microsoft/testfx` (safety_failed)
- `microsoft/vstest` (safety_failed)
- `fwouts/react-screenshot-test` (safety_failed)
- `creevey/creevey` (safety_failed)
- `Zizzamia/perfume.js` (safety_failed)
- `CloakHQ/CloakBrowser` (safety_failed)
- `mvanhorn/last30days-skill` (safety_failed)
- `pinchtab/pinchtab` (safety_failed)
- `MontFerret/ferret` (safety_failed)
- `tstyche/tstyche` (safety_failed)
- `coreyhaines31/marketingskills` (safety_failed)
- `virgiliojr94/book-to-skill` (safety_failed)
- `NVIDIA/SkillSpector` (safety_failed)
- `omdsh-dev/dsh-browser` (safety_failed)
- `LvcidPsyche/auto-browser` (safety_failed)
- `only-cli/oc` (safety_failed)
- `oss-invisible/playwright_mcp` (safety_failed)
- `gosom/google-maps-scraper` (safety_failed)
- `tigerless-labs/autoharness` (safety_failed)
- `dietrichgebert/ponytail` (needs_benchmark)

## 5. Idea Watchlist (Off-Track Future Ideas)

- Xem thêm: `knowledge-base/tech-radar/github-watchlist.md` (chỉ lôi ra dùng khi khớp nhu cầu dự án mới).
