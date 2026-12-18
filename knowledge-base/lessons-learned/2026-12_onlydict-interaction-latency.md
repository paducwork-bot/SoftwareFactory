# OnlyDict · Khi giảm thời gian chờ khiến ứng dụng gửi quá nhiều yêu cầu

Ngày 18/12/2026, so sánh mã gốc `6399700` với bản sửa cục bộ. [Quy trình đo tốc độ khi mạng chậm](../patterns/interaction-latency.md) áp dụng lại cách giả lập của FeedControlBot khi cuộn TikTok. Phiên thử này đo phần nhập và hiển thị của OnlyDict.

## Kết quả đáng giữ

Playwright chạy thành phần tra cứu và logic dịch nháp thật trên Chromium. Từng API chính có trễ giả lập 350 ms. Từ điển trả mục đã xác minh. Thời gian dưới đây là trung vị 5 lượt từ thao tác đến khung hình quan sát được kết quả đúng.

| Kịch bản | Trước | Sau | Thời gian giảm |
|---|---:|---:|---:|
| Dịch nháp chat có dấu cuối câu | 687 ms | 387 ms | 44% |
| Translate có dấu cuối câu | 720 ms | 386 ms | 46% |
| Dịch nháp chat chưa có dấu cuối câu | 687 ms | 537 ms | 22% |
| Translate chưa có dấu cuối câu | 720 ms | 570 ms | 21% |
| Mở từ điển có sẵn từ, chưa tải cấu hình | 720 ms | 371 ms | 48% |
| Nhập trọn từ, không Enter | 537 ms | 503 ms | 6% |

Khi thay nội dung 9 lần cách nhau 400 ms ở mức trễ 350 ms, chat và Translate với câu hoàn chỉnh đều tăng từ 0/9 lên 9/9 lượt đúng hạn. Tra từ tự động vẫn 0/9, lượt cuối mất 513 ms. Ở mức trễ 210 ms, cả ba luồng mới đều đạt 9/9. Số liệu chat đo gợi ý dịch khi soạn. Thời gian sinh câu trả lời AI là phép đo riêng.

## Vì sao phải thử từng phím

Bản trung gian giảm khoảng chờ cố định, khiến một câu chat 16 ký tự ở nhịp 200 ms/phím phát ra 11 yêu cầu chính. Sau khi điều chỉnh theo nhịp gõ, cùng mẫu còn 1. Bảng dưới so sánh bản gốc với bản cuối, một chuỗi thử mỗi hàng. Số yêu cầu bao gồm lượt đã khởi động rồi hủy, không tính gợi ý và lịch sử phụ.

| Nhịp 200 ms/phím | Yêu cầu trước | Yêu cầu sau | Từ phím cuối trước | Từ phím cuối sau |
|---|---:|---:|---:|---:|
| Chat, 16 ký tự | 1 | 1 | 689 ms | 590 ms |
| Translate, 16 ký tự | 7 | 1 | 711 ms | 614 ms |
| Tra từ, 10 ký tự | 10 | 1 | 543 ms | 608 ms |

**Tra từ chậm thêm 65 ms** sau phím cuối để tránh 9 yêu cầu thừa. Nhấn Enter vẫn mất 364 ms ở cả hai bản. Chỉ đo dán từ hoặc chỉ đo một lần thay trọn nội dung sẽ bỏ sót vấn đề này.

## Cách áp dụng ở dự án khác

- Khi mở màn hình phải tải cấu hình rồi mới lấy dữ liệu, xác định phần đọc nội bộ có thể bắt đầu sớm. Giữ kiểm tra quyền và cặp ngôn ngữ trước khi hiển thị hoặc gửi truy vấn ra ngoài.
- Đo riêng nội dung chính và phần bổ sung. OnlyDict có thể hiện nghĩa trước khi có ảnh, nét chữ hoặc thông tin bổ sung, và cho đổi bản dịch chat trước khi ảnh về.
- Theo dõi số yêu cầu từ phím đầu tiên. Gom lần nhập liên tiếp, giữ thao tác xác nhận tức thì, bỏ qua lúc IME ghép chữ. Mốc 24 ms ở cuối câu là lựa chọn của OnlyDict. Mỗi dự án cần thử lại theo nhịp người dùng.
- Giữ bộ thử mất mạng và trả kết quả đảo thứ tự. Hủy khi không còn người đọc, áp dụng thời hạn đến hết phần thân HTTP, tránh lưu kết quả rỗng lâu. Đếm số lần đọc thật ở DB để kiểm chứng việc gộp truy vấn.
- Thử nội dung có dấu tách rời, số, giờ, liên kết, khối mã và đoạn trống bên cạnh phép đo tốc độ. Năm mẫu Google thật đạt kiểm tra giới hạn về từ khóa và định dạng. Chưa đo tỷ lệ chính xác chung, production hoặc ứng dụng trên thiết bị thật.

Báo cáo và JSON từng lượt trên máy SoftwareFactory nằm trong `assessments/interaction-latency/2026-12-18-onlydict/`. Xem thêm [kinh nghiệm giảm độ trễ chat Next.js](2026-11_nextjs-chat-performance.md).

### Tính lại từ dữ liệu gốc

Chạy tại thư mục gốc SoftwareFactory trên máy có bản lưu. Lệnh đọc dữ liệu cục bộ, không gọi nhà cung cấp.

```bash
node --input-type=module <<'JS'
import { readFileSync } from "node:fs";
import { summarize } from "./shared/libs/test-helpers/interaction-latency.mjs";
const file = "assessments/interaction-latency/2026-12-18-onlydict/onlydict-measurements.json";
const data = JSON.parse(readFileSync(file, "utf8"));
for (const key of ["single_350ms", "burst_400ms"]) {
  for (const version of ["before", "after"]) {
    console.log(key, version);
    console.table(data[key][version].map(r => ({
      mode: r.mode, lag: r.lag ?? 350, ...summarize(r, 400)
    })));
  }
}
for (const version of ["before", "after"]) {
  console.log("typing_350ms", version);
  console.table(data.typing_350ms[version]);
}
JS
```
