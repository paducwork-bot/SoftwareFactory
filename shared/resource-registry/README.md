# Resource Intelligence

[Dashboard](http://localhost:3456) hiển thị danh mục, nhóm năng lực, lịch sử tìm kiếm, bằng chứng sử dụng và đánh giá. [AI_TOOLING_INDEX.md](AI_TOOLING_INDEX.md) là bản rút gọn cho agent. Danh mục chi tiết nằm trong `registry.json`. Số dự án được quét lấy từ `last_scan.projects_scanned`.

## Khi nào tài nguyên được cập nhật

| Luồng | Lịch mặc định | Kết quả |
|---|---|---|
| Theo dõi dự án | Kiểm tra mỗi 60 giây | Quét lại khi manifest hoặc Git thay đổi. Quét lỗi sẽ thử lại. |
| Dữ liệu GitHub, npm, PyPI | Kiểm tra mỗi 15 phút, làm mới sau 6 giờ | Cập nhật chỉ số và cảnh báo. Đợt còn lỗi giữ mốc hoàn tất gần nhất. |
| GitHub Scout và Radar | Scout hằng ngày, Radar mỗi 6 giờ | Tìm ứng viên, đồng bộ danh sách theo dõi, kiểm tra thay đổi upstream. |
| Thiếu tài nguyên khi giao việc | Đánh thức hàng đợi ngay trong cùng tiến trình. Tiến trình khác kiểm tra mỗi 10 giây khi rảnh. | Gộp theo nhóm, dùng truy vấn có sẵn và Radar, phân trang và thử lại khi gặp lỗi. Không gửi nội dung tác vụ. |
| Tìm theo lịch và sàng lọc | Mỗi 6 giờ | Xét hai nhóm có nhu cầu cao, sàng lọc tối đa 16 repo mỗi đợt. |
| Bổ sung dự phòng và thử Docker | Kiểm tra mỗi phút khi rảnh | Ưu tiên nhu cầu thật. Xếp một nhóm thiếu dự phòng và chưa có ứng viên chờ thử. Mỗi vòng thử tối đa một repo công khai, đúng SHA và giấy phép. |
| Đo lại thao tác | Mỗi ngày hoặc khi mã thay đổi | So sánh trên cùng dữ liệu. Thử lại phương án lỗi sau 30 phút. |
| Phân tích AI | Luồng riêng kiểm tra mỗi 30 giây, mặc định tối đa 16 repo mỗi đợt, cách nhau ít nhất 3 phút | Ưu tiên repo mới nhập và nhu cầu thực tế. Chỉ gợi ý đoạn mã có bằng chứng khớp đường dẫn, dòng và commit. |
| Đối soát | Sau khởi động và theo lịch 30 phút khi đến hạn | So khớp nhiệm vụ, lượt chạy và tài nguyên. Tính lại số tác vụ sử dụng trong 30 ngày. |
| Dọn dữ liệu | Hằng tuần | Giới hạn bộ nhớ đệm và giữ tối đa 50 ý tưởng đang theo dõi. |

Hạn mức mặc định là 16 lượt phân tích metadata hoặc gọi API trong ngày. AGY CLI phân tích mã nguồn theo lượt riêng, mặc định không giới hạn số lượt trong ngày. Khi người vận hành đặt hạn mức ngày, hạn mức đó áp dụng cho tổng số lượt kể cả phân tích mã nguồn. Một repo có thể cần nhiều lượt.

Lịch có thể chậm khi thiếu tài nguyên máy, tác vụ khác đang giữ quyền chạy hoặc GitHub giới hạn truy cập. Đồng bộ dữ liệu không tự thay phiên bản đã cài. Mọi tệp tải, cache và thư mục thử nghiệm phải nằm trên WD_BLACK.

## Gọi công cụ có kiểm chứng

```bash
sf resources supply
sf resources bench
printf '%s\n' '{"events":[{"id":"a"},{"id":"b"},{"id":"a"}]}' | sf resources run events
```

Ví dụ trả về `keep_indexes` bằng `[0,1]`. Agent dùng MCP `sf_resource_run` với hai trường `operation` và `data`. Xem [định dạng và cách đo](../../standards/resource-evaluation.md#thao-tác-ngoại-tuyến).

`supply` tách riêng ba kết quả. `actions` cho biết các triển khai đã đạt phép thử của từng thao tác. `reserve_gaps` đếm số công cụ còn thiếu để đạt mức một chính và hai dự phòng trong danh mục. `trials` ghi kết quả kiểm tra repo trong Docker. Một thao tác đạt không đại diện cho mọi tính năng của công cụ cùng nhóm.

## Chọn theo tác vụ

- Chat, Planning, Review, Fix, Build, Director và Mission dùng chung bộ chọn. Số gợi ý phụ thuộc nhóm phù hợp, tài nguyên được gọi đích danh và chỗ trống trong ngữ cảnh. Có thể không gợi ý gì. Chat nối phiên bỏ qua mục đã gợi ý. Director có thể tham chiếu bài kiểm thử trong kho theo tệp đích cụ thể.
- Ưu tiên công cụ đủ điều kiện, có đường dẫn và được cấu hình chạy. Dùng dự phòng khi công cụ chính mất đường dẫn, thiếu bằng chứng hoặc bị chặn. Nếu thiếu lựa chọn, ghi số lượt thiếu theo nhóm. `unclassified` dành cho truy vấn chưa phân loại, không gửi ra GitHub.
- Tài liệu, blueprint, ý tưởng và mẫu mã nguồn chỉ dùng để tham khảo. Chế độ Apply học kiến trúc bỏ hướng dẫn cài. Trial chưa chọn bên thắng lưu nháp và giữ nguyên xếp loại.
- Xem **AI đang học** để tách số lượt gợi ý, đọc, chạy, đạt và có lợi ích được xác nhận. Xem **Lịch sử** để kiểm tra các đợt có lỗi. Chi tiết ở [tiêu chuẩn đánh giá](../../standards/resource-evaluation.md).
