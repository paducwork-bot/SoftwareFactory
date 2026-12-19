# Tiêu chuẩn đánh giá tài nguyên SoftwareFactory

Danh mục tập trung vào công cụ, kỹ năng, framework, dịch vụ, tài liệu và mẫu kiến trúc. Theo dõi quy trình ở [Resource Intelligence](../shared/resource-registry/README.md). Tài nguyên phổ thông thuộc nhóm `baseline` chỉ được tự chọn khi gọi đích danh.

## Đánh giá từng phần của repo

Mở **Resources** rồi chọn **AI đang học**, thẻ Blueprint hoặc chi tiết tài nguyên. `sf resources review` hiển thị tiến độ toàn kho. `sf resources review google-research/harness2` mở hồ sơ đã lưu. Thêm `--json` để đọc dữ liệu có cấu trúc. Thêm `--refresh` khi cần đánh giá lại một repo đã qua sàng lọc. Dùng `sf resources find "khôi phục checkpoint Mission"` để tìm cơ chế phù hợp trong kho mà không gọi GitHub. Lệnh `sf resources backfill --limit 10` xử lý một đợt tối đa 10 hồ sơ đang chờ.

1. Sàng lọc repo công khai, giấy phép, trạng thái lưu trữ và cây tệp. Với repo có mã phù hợp, AGY CLI chọn mẫu từ nhiều gói, ưu tiên lõi và kiểm thử. Mẫu chính có tối đa 14 tệp. Nếu còn tệp phù hợp, một lượt AGY có thể yêu cầu đối chiếu thêm tối đa 4 vị trí ở nơi gọi hoặc bài kiểm thử để tìm bằng chứng trái chiều. Tệp dài được đọc theo các đoạn phân bố dọc tệp. Số dòng và số tệp phản ánh mẫu thực đọc.
2. Đối chiếu đường dẫn, loại tệp, kích thước và mã Git blob với cây tại cùng commit. AGY đọc các nhóm tệp trong thư mục trống, không có quyền gọi công cụ. Nhận xét phải chỉ ra một đoạn khớp duy nhất trong các dòng đã đọc của tệp đó.
3. Một lượt AGY khác phản biện dựa trên mã quanh dòng được trích. Lượt này được loại nhận xét hoặc hạ mức từ `adapt` xuống `study`. Có thể không giữ mục nào. Một tệp có thể chứa cả phần nên học lẫn phần cần tránh.

| Kết luận | Cách sử dụng |
|---|---|
| Đáng áp dụng (`adapt`) | Đề xuất tham khảo theo nhiệm vụ, kèm đường dẫn cố định tới commit và dòng mã. |
| Cần nghiên cứu (`study`) | Giữ câu hỏi, ràng buộc và phép thử trong hồ sơ để đánh giá thêm. |
| Nên tránh (`avoid`) | Nêu tình huống hỏng và cách kiểm tra. Không gợi ý dùng đoạn này. |

Khi không có mục `adapt`, bộ chọn bỏ qua cả gợi ý chung từ thẻ kiến trúc và danh sách theo dõi của repo đã đọc. Chỉ kết quả còn khớp SHA, qua sàng lọc trong 7 ngày và không bị loại mới được dùng làm nguồn gợi ý. Kaizen có thể ghép thẻ kỹ thuật với một tình huống kiểm thử nội bộ đã định nghĩa trước. Phải tái hiện trên mã Factory và xác minh bản sửa riêng. Nhận xét tĩnh không chứng minh hiệu năng, không cấp quyền cài, không thay điểm Arena và không tự ghi nhận lợi ích.

## Thao tác ngoại tuyến

Truyền đối tượng JSON qua stdin cho `sf resources run <tên>` hoặc qua trường `data` của MCP `sf_resource_run`. Không truyền khóa, cookie, nội dung riêng tư hoặc đường dẫn tệp. Kích thước đầu vào tối đa 2 MB, tối đa 125.000 mục sau khi chuẩn hóa.

| Tên | Đầu vào | Kết quả |
|---|---|---|
| `events` | `events` gồm các đối tượng có `id` chuỗi | Chỉ số từ 0 của lần xuất hiện đầu tiên, giữ thứ tự |
| `har` | `log.entries` với `request.method` và `request.url` | Phương thức và đường dẫn duy nhất, bỏ tên miền và chuỗi truy vấn |
| `latency` | `times` tính theo ms hoặc `log.entries[].time` | p95 theo thứ hạng làm tròn lên |
| `pixels` | `before` và `after` là hai chuỗi hex RGBA cùng chiều dài | Số điểm ảnh khác nhau |
| `duplicates` | `source` là chuỗi mã | Dòng bắt đầu từ 1 của khối ba dòng lặp lại, bỏ khoảng trắng hai đầu từng dòng |
| `contract` | `cases` gồm các cặp `expected` và `actual` | Chỉ số từ 0 của các cặp JSON khác nhau sau khi sắp khóa |
| `browser` | HTML tĩnh trong `html`, CSS đơn giản trong `selector`, tùy chọn `width` và `click` cho checkbox | Số phần tử, trạng thái hiển thị và trạng thái chọn của phần tử đầu. Hồ sơ tạm trên WD_BLACK, tắt mạng và JavaScript của trang. |

Mỗi thao tác có ba triển khai. Sáu thao tác dữ liệu dùng Python, SQLite trong RAM và Node. Thao tác trình duyệt dùng hai bản Chromium và WebKit. Các triển khai dùng chung bước chuẩn hóa nên phép đối chứng không phát hiện mọi lỗi ở bước này. Bộ thử ngoại tuyến dùng hai mẫu có đáp án cố định cho mỗi thao tác. Lệnh `sf resources bench` đo lại cả bộ khi đủ tài nguyên. Thời gian trong bảng A/B là tổng thời gian chạy mẫu, token là ước tính cho đầu ra. Đây chưa phải số token tiết kiệm trên tác vụ.

Chỉ chọn triển khai đã đạt trên cùng phiên bản trong 7 ngày. Sắp theo tỷ lệ lỗi, sau đó theo thời gian thực tế khi có ít nhất ba lượt, nếu thiếu dùng thời gian đo mẫu. Lỗi lúc chạy tạm loại triển khai 15 phút và thử dự phòng. Nếu hai kết quả dữ liệu khác nhau, dùng phương án thứ ba để phân xử khi có thể. Không chọn kết quả khi chưa giải quyết được bất đồng. Chỉ lưu số liệu thực thi, không lưu đầu vào và đầu ra. Lịch sử dùng và đối chứng giữ 30 ngày.

## Tìm và thử ứng viên

Nhu cầu chưa đáp ứng được gộp theo nhóm. Hàng đợi ưu tiên nhóm có lượt thiếu gần đây, dùng câu tìm kiếm công khai có sẵn, không đưa câu hỏi hay tên dự án lên GitHub. Nếu chưa có ứng viên phù hợp, đọc tiếp từng trang khi API cho phép. Lỗi tạm thời được thử lại sau 1–60 phút. Mỗi nhóm còn thiếu dự phòng được xét chủ động sau 6 giờ nếu không có ứng viên đang chờ thử.

Cấu hình `policy.docker_trials` bật kiểm thử độc lập. Đặt `SF_DISABLE_SCOUT_EXEC=1` để chặn thực thi repo. Chỉ thử mã công khai thuộc `direct_code`, qua sàng lọc trong 7 ngày và có giấy phép được chấp nhận. Bộ lọc trước trong `resource_trials.py` loại sớm repo có cây tệp bị cắt ngắn, dung lượng trên 64 MiB, quá 20.000 tệp hoặc không có kiểm thử hỗ trợ trước khi tải ZIP. Tải ZIP theo SHA, giới hạn 32 MiB tải xuống và 128 MiB giải nén. Từ chối liên kết, đường dẫn không hợp lệ và nội dung không qua kiểm tra tĩnh.

Chỉ dùng Docker sau khi xác minh ổ đĩa trên WD_BLACK, image ghim sẵn, không tải thêm gói. Container không có mạng hay thông tin đăng nhập, mã chỉ đọc, không chạy quyền root, tối đa 1 CPU, 256 MiB RAM, 64 tiến trình và 30 giây chạy. Chỉ dùng unittest hoặc Node test với tệp được nhận diện. Thiếu bộ chạy phù hợp được ghi `needs_adapter`. Kết quả `tests_passed` chỉ phản ánh kiểm thử của repo. Muốn thay công cụ chính vẫn cần phép thử độc lập và điều kiện Arena.

## Điểm danh mục trên thang 10

Nguồn trọng số, phân loại provenance và kiểm tra benchmark dùng chung là [resource_scoring.py](../scripts/resource_scoring.py). Chỉ số thiếu được bỏ khỏi mẫu số khi tính trung bình có trọng số.

Hệ thống tách bạch ba lớp bằng chứng để tránh nhầm độ phổ biến hoặc fit suy luận thành kết quả kiểm thử thực tế:

- **Bằng chứng sử dụng (`usage_status`)**: `observed` (dấu vết scanner trong `auto_experience.projects_list`, bao gồm `skills-lock.json` đã xác minh có `SKILL.md` trên đĩa), `recorded_evidence` (bản ghi `usage` hoặc đánh giá thủ công, không có dấu vết scanner hiện tại), `inferred_fit` (suy luận từ README/metadata qua `applicable_projects`, chưa phải bằng chứng đã dùng) và `catalog_only` (chỉ có trong danh mục).
- **Cơ sở điểm (`score_basis`)**: `combined_evidence` (có cả lớp hệ sinh thái và lớp trải nghiệm), `experience_evidence` (chỉ có lớp trải nghiệm), `ecosystem_only` (chỉ có chỉ số GitHub/npm/PyPI — không có `combined_score`) và `unscored`.
- **Task benchmark (`benchmark.status`)**: `winner` / `compared` chỉ được tính cho trial có từ 2 đối thủ khác nhau trở lên, `winner_id` hợp lệ và `duration_ms` hữu hạn dương cho mọi đối thủ; trial thiếu thời gian chạy được đánh dấu `recorded_unverified` thay vì tính là benchmark hợp lệ.

| Chỉ số hệ sinh thái | Trọng số |
|---|---:|
| Sao GitHub | 22% |
| Độ mới | 22% |
| Lượt tải hằng tuần | 14% |
| Tình trạng issue | 12% |
| Người đóng góp | 12% |
| Tần suất phát hành | 7% |
| Hỗ trợ kiểu dữ liệu | 6% |
| Giấy phép | 5% |

Điểm tổng hợp gồm 40% điểm hệ sinh thái và 60% điểm trải nghiệm. Khi thiếu điểm hệ sinh thái, dùng riêng điểm trải nghiệm. Khi thiếu trải nghiệm, không có điểm tổng hợp. Nếu có cả hai nguồn trải nghiệm, phần thủ công chiếm 55% và phần tự động chiếm 45%.

| Tín hiệu trải nghiệm tự động | Công cụ | Tài liệu tham khảo |
|---|---:|---:|
| Số dự án sử dụng | 25% | 40% |
| Mức độ tích hợp | 25% | 35% |
| Thời gian tồn tại | 15% | 25% |
| Độ ổn định | 15% | — |
| Dấu hiệu môi trường build | 10% | — |
| Vai trò khi vận hành | 10% | — |

Chỉ số môi trường build dựa trên dấu vết tệp và thư mục. Kết quả kiểm thử thực tế được lưu riêng.

## Xếp loại và áp dụng

- `essential` cần trải nghiệm tự động từ 7,8 và ít nhất hai dự án. Kỹ năng agent được miễn điều kiện số dự án. Tài liệu tham khảo không tự lên mức này.
- `effective` từ 5,8, `partial` từ 4,0, `ineffective` dưới 4,0. Mục đã gỡ hết có thể thành `replaced`. Khi mất dấu vết sử dụng trong lần quét đầy đủ, kết luận tốt tự động về `not_tested` và giữ hạng cũ ở `prior_verdict`. Kết luận thủ công và Trial được bảo toàn.
- Đánh giá thủ công ở mức `effective` hoặc `essential` cần số đo và ghi chú. Trial so sánh 2–12 nguồn khác nhau trên cùng tác vụ. Chọn bên thắng cần ghi chú và thời gian dương hữu hạn cho từng bên. Bên thắng nhận `essential`, các bên còn lại nhận `replaced`. Chưa có bên thắng thì lưu nháp.
- GitHub cần sàng lọc trong 7 ngày và đúng SHA để tích hợp hoặc xác nhận đánh giá. Khi SHA đổi, kết quả đánh giá thủ công gắn với phiên bản cũ cần xác nhận lại. Mục bị chặn, thiếu dữ liệu, chờ xét giấy phép hoặc đã lưu trữ không được đưa vào luồng cài đặt.
- Arena chấm riêng trên thang 100. Điều kiện thắng tự động gồm đúng nhóm, giấy phép phù hợp, phép thử đạt mức `unit_tests` hoặc `slot_benchmark`, thời gian dương và hơn công cụ chính ít nhất 5 điểm. Điểm cấu hình ban đầu và Trial thủ công không chứng minh công cụ đã qua Arena. Không tự bật thực thi repo bên ngoài.

## Đối soát và học từ kết quả

Khóa đối soát là `task_id`, `run_id` và `resource_id`. Backend Mission dùng thêm mã commit. Chỉ ghi nhận chạy khi có sự kiện công cụ hoàn tất, lệnh xác minh có kết quả hoặc bằng chứng backend. Đọc tệp và lời trả lời của agent không được tính là đã chạy. Lượt thử lại không nhận công cho công cụ của lượt trước.

Dashboard phân biệt dùng đúng gợi ý, chủ động chọn, kiểm chứng đạt, tự động đạt và hoàn tác. Lệnh kiểm tra bắt buộc của Director không được thưởng hay phạt theo kết quả sửa mã. Mission chỉ ghi công cho lượt xây dựng có đối soát đạt và hoàn tất nghĩa vụ. Một lượt có người duyệt hoặc chưa rõ can thiệp không được tính là tự động đạt.

Trọng số thô từ −3 đến +2 được theo dõi ở chế độ quan sát mặc định. Trong cùng dự án và luồng, ít nhất ba nhiệm vụ riêng biệt chủ động dùng đúng gợi ý và tự động đạt trong 30 ngày mới được cộng 0,15 điểm mỗi nhiệm vụ, tối đa 1 điểm. Thất bại, dự phòng thất bại, từ chối hoặc hoàn tác liên quan sẽ ngừng cộng. Có thể tắt bằng `SF_RESOURCE_VERIFIED_FIT=0`. Điểm này chỉ xếp thứ tự mục đã phù hợp. Không thay đổi quyền sử dụng hay tự động nâng hạng.

Chạy `python3 -B scripts/sf_kaizen_cli.py feedback` để xem thống kê. Dùng lệnh `evaluate` của cùng CLI để ghi nhận có lý do theo đúng bộ ba khóa. Lợi ích trực tiếp cần bằng chứng thực thi và xác minh thành công. Không suy ra tiết kiệm thời gian hay token chỉ từ việc kiểm thử đạt.
