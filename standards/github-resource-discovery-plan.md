# GitHub Resource Discovery & Reuse Plan

## Mục tiêu

Tự động tìm các repository GitHub có tín hiệu tốt cho từng mục đích sử dụng, xếp hạng và phân loại chúng, sau đó đưa những resource đã được kiểm chứng vào `shared/resource-registry/` để tái sử dụng giữa các project.

Phạm vi ưu tiên là các resource có đòn bẩy cao: `agent-skill`, `tool`, `framework`, `service`, `template`, `reference`. Không đưa thư viện phổ thông vào pipeline chính.

## Kết luận khả thi

### Phương án nên chọn: GitHub API + candidate inbox + trial promotion

1. Dùng GitHub REST Search API để tìm candidate theo mục đích, topic, language, stars và thời gian cập nhật.
2. Dùng GitHub REST Core API để enrich từng candidate: stars, forks, issues, license, archived, last push, contributors, releases, topics.
3. Ghi candidate vào kho riêng, chưa đưa ngay vào `registry.json`.
4. Chạy kiểm tra tĩnh và kiểm tra an toàn trước khi clone hoặc cài đặt.
5. Chạy trial tối thiểu trong sandbox không có credentials.
6. Chỉ promote candidate thành resource chính thức khi có bằng chứng sử dụng; resource chưa test giữ verdict `not_tested`.

Phương án này phù hợp với nền tảng hiện tại vì repo đã có `scripts/scan-resources.py`, `scripts/enrich-registry.py`, `shared/resource-registry/registry.json`, dashboard và scoring 2 tầng.

### Các phương án khác

| Phương án | Đánh giá | Lý do |
|---|---|---|
| GitHub Trending scraping | Không nên làm nguồn chính | Không có API ổn định, HTML thay đổi, khó lặp lại và khó giải thích kết quả |
| GitHub GraphQL Search | Có thể dùng sau | Query linh hoạt nhưng cần quản lý query cost; vẫn bị giới hạn phân trang và không thay thế được trial |
| GitHub REST Search + Core API | Khuyến nghị | Dễ triển khai, dữ liệu đủ cho MVP, phù hợp với enricher hiện tại |
| GH Archive / event stream | Giai đoạn sau | Tốt cho star velocity và phát hiện xu hướng nhưng cần thêm hạ tầng lưu trữ, xử lý và chống nhiễu |
| Chỉ dùng AI đọc README | Không đủ | Dễ tạo điểm chủ quan, bỏ qua license, maintenance, security và khả năng tái sử dụng thực tế |

## Luồng dữ liệu đề xuất

```text
Weekly scheduler / user goal / user repo
  -> normalize intent and canonical URLs
  -> GitHub Search API + Core API
  -> candidate inbox
  -> static safety checks
  -> purpose classification
  -> shortlist / dedupe / competitor groups
  -> sandbox trials in parallel
  -> score + compare + verdict
  -> retain winners, archive losers with evidence
  -> promote winners to registry
  -> recommend winners for new projects
  -> shared resource / knowledge base
```

Có ba cửa vào cùng dùng một pipeline:

1. **Weekly discovery**: tìm repo mới nổi hoặc tăng trưởng nhanh theo các purpose đã cấu hình.
2. **User goal**: user nhập mục tiêu bằng ngôn ngữ tự nhiên; hệ thống chuyển thành một hoặc nhiều query profile rồi tìm, test và so sánh.
3. **User repo**: user dán URL GitHub; hệ thống canonicalize, enrich, audit, xếp vào nhóm cạnh tranh tương ứng và chạy trial nếu có thể.

“Trending” nên được hiểu là tăng trưởng được đo qua các snapshot của chính hệ thống (`star_velocity`, fork velocity, release activity), kết hợp GitHub Search. Không phụ thuộc vào HTML của trang Trending.

### 1. Intent và query profiles

Không tìm một danh sách “repo nổi nhất” chung. Mỗi mục đích có query profile riêng, ví dụ:

- `browser-automation`: topics `browser-automation`, `playwright`, `web-testing`; language TypeScript/Python; ưu tiên repo có release gần đây.
- `agent-skill`: topics `agent-skills`, `claude-code`, `codex`, `cursor`; ưu tiên repo có cấu trúc skill rõ ràng và license hợp lệ.
- `chrome-extension`: topics `browser-extension`, `chrome-extension`, `plasmo`; ưu tiên repo có starter hoặc framework.
- `deployment`: topics `cloudflare`, `vercel`, `deploy`, `ci-cd`; ưu tiên repo có docs, release và workflow rõ.

Query profile cần version hóa để kết quả có thể tái lập. Mỗi profile có `id`, `purpose`, `queries`, `min_stars`, `min_recent_push_days`, `languages`, `allowed_types` và `max_candidates`.

### 2. Candidate inbox

Tạo dữ liệu trung gian, ví dụ:

```text
shared/resource-registry/
├── candidates.json       # candidate chưa promote
├── query-profiles.json   # mục đích và truy vấn đã version hóa
├── registry.json         # resource đã được theo dõi chính thức
└── README.md
```

Candidate tối thiểu cần có:

```json
{
  "id": "owner/repo",
  "url": "https://github.com/owner/repo",
  "purpose": "browser-automation",
  "discovered_via": "github-search",
  "discovered_at": "2026-11-27T00:00:00Z",
  "query_profile": "browser-automation-v1",
  "status": "candidate",
  "metadata": {},
  "safety": {},
  "classification": {},
  "trial": null,
  "promotion": null
}
```

Tách candidate khỏi registry giúp dashboard không coi repo chỉ mới nổi là resource đã được chứng minh.

### 3. Enrichment và điểm discovery

Dùng các tín hiệu khách quan hiện đã có trong `scripts/enrich-registry.py`:

- stars và forks;
- freshness từ `pushed_at`;
- open issues tương đối với stars;
- contributors;
- releases trong 12 tháng;
- license;
- archived state;
- language và topics.

Thêm các tín hiệu discovery riêng:

- `star_velocity`: chênh lệch stars giữa các snapshot của chính hệ thống;
- `topic_fit`: mức khớp giữa query profile và topics/README;
- `purpose_fit`: candidate có đúng loại resource cần tìm hay chỉ là app demo;
- `maintenance_risk`: archived, push quá cũ, release không có, issue ratio bất thường;
- `security_risk`: install script, workflow, binary download, secret access hoặc dependency bootstrap đáng ngờ.

Discovery score chỉ dùng để shortlist. Nó không thay thế `Auto-Experience` và `Trial Protocol` hiện có.

### 4. Phân loại

Phân loại hai chiều:

1. **Resource type**: `agent-skill`, `tool`, `framework`, `service`, `template`, `reference`.
2. **Purpose**: `browser-automation`, `testing`, `deployment`, `database`, `auth`, `chrome-extension`, `ai-agent`, `observability`, v.v.

Ưu tiên rule-based từ topics, repo structure, manifest và install files. Chỉ dùng LLM để gợi ý nhãn khi rule không đủ; nhãn cuối phải lưu evidence và confidence.

### 5. Kiểm tra an toàn trước trial

Không clone hàng loạt. Với shortlist, dùng clone nông hoặc archive vào WD_BLACK:

```bash
git clone --depth=1 --filter=blob:none <url> <sandbox-path>
```

Kiểm tra read-only trước khi chạy:

- license và file `NOTICE`;
- `package.json` scripts, `Makefile`, `setup.py`, `pyproject.toml`;
- `.github/workflows`;
- tải binary hoặc gọi shell/network;
- truy cập environment variables, SSH, Docker socket;
- dependency postinstall;
- secret hoặc credential pattern.

Trial chạy trong project sandbox riêng, không nạp credential thật và không ghi vào project production.

### 6. Nhóm cạnh tranh và thử nghiệm tự động

Không so sánh tất cả repo trong một bảng chung. Hệ thống tạo các competitor group theo `purpose` và capability, ví dụ `browser-automation`, `unit-testing`, `agent-skill/code-review`. Một group có:

- 3–8 candidate sau shortlist;
- một task chuẩn giống nhau;
- cùng giới hạn CPU/RAM/thời gian;
- cùng tiêu chí pass/fail;
- kết quả, log và artifact được lưu theo run.

Trial nên chạy theo tầng để tiết kiệm tài nguyên:

1. **Static gate**: license, structure, docs, scripts, risk.
2. **Smoke test**: cài hoặc khởi động tối thiểu, kiểm tra API chính.
3. **Purpose benchmark**: task đại diện của mục đích.
4. **Integration check**: thử trong một project mẫu của Software Factory.

Candidate fail ở tầng trước không được chạy tầng sau. Chỉ candidate vượt qua mới cạnh tranh tiếp.

## Scoring và promotion

Giữ nguyên nguyên tắc hiện tại:

```text
Combined = Auto Metrics * 0.4 + Experience * 0.6
```

Quy tắc promotion và retention đề xuất:

- `candidate`: mới phát hiện, chưa enrich đủ;
- `shortlisted`: đạt discovery threshold và qua dedupe;
- `not_tested`: đủ metadata nhưng chưa trial;
- `trial`: đang kiểm thử trong sandbox;
- `promoted`: đã có evidence sử dụng, ghi vào `registry.json`;
- `rejected`: không phù hợp, rủi ro hoặc maintenance kém;
- `stale`: không cập nhật sau chu kỳ theo dõi.

Mỗi competitor group chỉ giữ một số lượng nhỏ winner:

- `primary`: lựa chọn mặc định cho purpose;
- `fallback`: tối đa 1–2 lựa chọn có ưu điểm khác biệt;
- `experimental`: còn giá trị nhưng chưa đủ evidence;
- `archived`: tất cả candidate còn lại, giữ metadata, điểm, log, lý do fail và thời điểm đánh giá.

Không xóa lịch sử đánh giá, nhưng không đưa `archived` vào danh sách gợi ý mặc định. Winner bị thay thế vẫn giữ trong archive với `replaced_by` và lý do.

Không tự gán `essential` hoặc `effective` chỉ từ stars. Verdict cao nhất cần Experience hoặc Trial evidence theo `standards/resource-evaluation.md`.

## Kế hoạch triển khai

### Phase 0 — Chuẩn hóa dữ liệu

- Thêm `candidates.json` và `query-profiles.json`.
- Chuẩn hóa `id` theo `owner/repo` cho repo GitHub.
- Bổ sung `purpose`, `discovery`, `safety`, `classification`, `promotion` vào schema.
- Giữ tương thích ngược với `registry.json` hiện tại.

### Phase 1 — MVP discovery

- Tạo `scripts/discover-github.py`.
- Hỗ trợ authenticated GitHub API, pagination giới hạn và retry/backoff.
- Cache raw response ở `/Volumes/WD_BLACK/System/Caches/github-resource-discovery`.
- Dedupe theo canonical URL và repo ID.
- Chạy dry-run trước, chỉ ghi candidate sau khi schema hợp lệ.

### Phase 2 — Enrichment và shortlist

- Tái sử dụng hàm fetch/score từ `scripts/enrich-registry.py`.
- Tách phần fetch thành module dùng chung để tránh copy logic.
- Thêm star snapshots và discovery score.
- Thêm rule classifier theo purpose/type.

### Phase 3 — Safety gate và trial

- Tạo `scripts/audit-resource-candidate.py` cho license, scripts, workflows và secret patterns.
- Tạo manifest trial chuẩn theo từng purpose.
- Ghi setup time, integration LOC, issues hit, docs quality, build time và would-use-again.
- Chỉ promote khi trial pass hoặc có quyết định manual rõ ràng.
- Chạy competitor groups theo purpose, giới hạn concurrency để phù hợp RAM 24GB.
- Lưu report fail gồm failure stage, error class, evidence path và recommendation.

### Phase 4 — Dashboard

- Thêm trang `Discovery Queue`.
- Bộ lọc theo purpose, type, discovery score, safety status, verdict và tuổi dữ liệu.
- Nút `Enrich`, `Audit`, `Start Trial`, `Promote`, `Reject`.
- Hiển thị evidence cho từng điểm, không chỉ hiển thị một tổng điểm.
- Thêm form `Find by goal` và `Add GitHub repo`.
- Hiển thị competitor group, winner, fallback, archived losers và lý do loại.
- Cho phép user chọn một project mới để nhận recommendation theo purpose/stack.

### Phase 5 — Theo dõi định kỳ

- Chạy weekly qua control-plane hiện có: discovery, enrich, classify, shortlist, trial, compare, retention.
- Enrich resource đã promote theo chu kỳ dài hơn candidate.
- Đánh dấu stale khi push/release/issue health suy giảm.
- Chỉ re-test group khi có candidate mới, winner suy giảm, hoặc benchmark thay đổi.
- Gửi report tóm tắt: winner mới, winner bị thay thế, candidate fail và mục đích chưa có lựa chọn tốt.
- Chỉ thêm GH Archive hoặc star velocity nâng cao khi MVP chứng minh có nhu cầu.

### Phase 6 — Recommendation cho project mới

- Khi tạo project, đọc category, tech stack, platform và goal từ `factory.yaml` hoặc project brief.
- Truy vấn chỉ các resource `primary`, `fallback` và `experimental` phù hợp.
- Xếp hạng theo purpose fit, compatibility, combined score, freshness và evidence gần nhất.
- Hiển thị tối đa 3 gợi ý mỗi capability, kèm lý do và link tới trial report.
- Không gợi ý resource `archived`, `rejected` hoặc stale nếu user không yêu cầu xem thêm.

## Ngưỡng MVP đề xuất

- 5 query profiles đầu tiên.
- Tối đa 100 candidate/profile/run.
- Shortlist tối đa 20 candidate/profile.
- Không clone trước shortlist.
- Không chạy code candidate ngoài sandbox.
- Một run có thể chạy lại và cho kết quả ổn định từ cùng snapshot/profile.
- Dashboard hiện rõ lý do một candidate được shortlist, reject hoặc promote.
- Weekly run giữ tối đa 1 primary và 2 fallback cho mỗi competitor group.
- Mỗi candidate fail có failure stage và evidence tối thiểu.
- User goal và URL thủ công dùng chung một schema run với weekly discovery.
- Project mới nhận được recommendation có giải thích, không chỉ danh sách tên repo.

## Rủi ro và cách giảm

| Rủi ro | Cách giảm |
|---|---|
| GitHub Search bị rate limit | Dùng token, giới hạn query, cache, retry/backoff và không search lại nếu snapshot còn mới |
| Stars tạo bias | Tách discovery score khỏi experience score; thêm freshness, maintenance, fit và trial |
| Repo nổi nhưng không tái sử dụng được | Phân loại purpose, kiểm tra structure/docs và bắt buộc trial trước promotion |
| Candidate độc hại | Safety gate, sandbox không credential, không chạy postinstall/workflow tự động |
| Registry bị nhiễu | Candidate inbox riêng, chỉ promote có evidence |
| Kết quả thay đổi khó giải thích | Lưu query profile, timestamp, raw metadata hash và scoring breakdown |
| Mạng hoặc token không sẵn sàng | Chạy offline từ cache; hiển thị trạng thái `stale` thay vì đoán dữ liệu mới |

## Acceptance criteria

1. Có thể chạy một profile và nhận danh sách candidate theo purpose mà không sửa tay `registry.json`.
2. Mỗi candidate có URL canonical, metadata nguồn, timestamp, lý do shortlist và trạng thái safety.
3. Candidate chưa test không nhận Experience Score giả.
4. Một candidate được promote phải liên kết được với trial hoặc usage evidence.
5. Chạy lại cùng profile và cache không tạo bản ghi trùng.
6. Toàn bộ cache, clone và artifact nằm trên `/Volumes/WD_BLACK`.
7. Khi GitHub API không dùng được, pipeline báo lỗi rõ và giữ nguyên dữ liệu cũ.
8. Mỗi weekly run có report về winner, replacement, fail và coverage theo purpose.
9. Candidate fail được archive, không bị đưa vào recommendation mặc định.

## Trạng thái khả thi trên máy hiện tại

Nền tảng cục bộ đã sẵn sàng: mount `/Volumes/WD_BLACK`, cache path được cấu hình đúng, registry/dashboard/enricher đang tồn tại. Kiểm thử kết nối hiện tại cho thấy GitHub token trong `gh` đã hết hạn và DNS tới `api.github.com` không phân giải được, vì vậy Phase 1 cần có bước kiểm tra preflight và không được coi lỗi mạng là dữ liệu rỗng.

## Thứ tự nên làm tiếp

1. Triển khai Phase 0 và Phase 1 ở chế độ `--dry-run`.
2. Chọn 2 purpose thực tế đầu tiên: `browser-automation` và `agent-skill`.
3. Thêm schema competitor group, retention và weekly run report.
4. Chạy một vòng shortlist nhỏ, kiểm tra bằng tay 10 candidate.
5. Triển khai safety gate trước khi cho phép clone/trial tự động.
6. Sau khi có 3–5 trial thật, chốt ngưỡng promotion và winner retention.
7. Thêm user goal/repo input rồi mới bật recommendation cho project mới.
