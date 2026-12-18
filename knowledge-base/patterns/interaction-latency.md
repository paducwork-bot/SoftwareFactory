# Đo tốc độ tương tác khi mạng chậm

Dùng `sf pattern interaction-latency` cho tìm kiếm, gợi ý, dịch chat, tra từ, cuộn feed, đổi ảnh hoặc phát video. Từ khóa tra cứu gồm **performance**, **latency**, **benchmark**, **slow network**, **mạng lag**, **tối ưu tốc độ**.

Câu hỏi chính là người dùng phải chờ bao lâu để thấy **đúng kết quả của thao tác hiện tại**, bao nhiêu lần kịp trước thao tác sau và phải gửi bao nhiêu yêu cầu. Điểm HTTP của [Kaizen](../../dashboard/control_plane/kaizen_benchmark.py) giúp khoanh vùng máy chủ. Phép đo giao diện dưới đây tính thêm thời gian chờ nhập, chuỗi yêu cầu, xử lý và hiển thị.

## 1. Chốt cách đo trước khi sửa

| Luồng | Bắt đầu | Kết thúc |
|---|---|---|
| Tìm kiếm, dịch nháp, tra từ | Ký tự cuối, thao tác dán hoặc Enter, tách riêng từng loại | Khung hình đầu thấy đúng kết quả, đúng ID, đúng ngôn ngữ |
| Chat trả lời theo luồng | Nhấn gửi | Ghi riêng lúc thấy chữ đầu tiên, lúc đổi sang bản dịch được và lúc hoàn tất |
| Feed, ảnh, video | Đổi mục đang xem | Đúng ảnh đã giải mã hoặc đúng video có khung hình mới. Dùng `requestVideoFrameCallback` khi hỗ trợ |
| Mở màn hình | Bắt đầu điều hướng hoặc gắn thành phần vào trang, ghi rõ mốc | Nội dung chính dùng được. Đo riêng thời gian tải phần bổ sung |

- Ghi mã phiên bản trước và sau, thiết bị, bản build, trình duyệt, dữ liệu, nhà cung cấp, trạng thái bộ nhớ đệm và tác vụ nền. Giữ nguyên kịch bản, luân phiên hai bản nếu có thể.
- Dùng đầu vào tổng hợp và ID riêng từng lượt. Đo đúng vùng kết quả đang thấy. Không tính khung chờ, nội dung cũ, chữ lặp lại từ ô nhập hay dữ liệu ẩn.
- Với giao diện web, dùng `performance.now()` trong cùng trang và kiểm tra tại `requestAnimationFrame`. Đây là mốc DOM sẵn sàng để vẽ, có sai số theo khung hình. Giữ tab ở tiền cảnh. Với ứng dụng gốc, dùng đồng hồ đơn điệu và mốc hiển thị trên thiết bị.
- Tách rõ dữ liệu giả lập, phép đo với dịch vụ thật và số liệu production. Dùng [profile Chrome được dự án cho phép](../../standards/chrome-profile-standard.md), chỉ thao tác trên trang thử riêng. Không xuất bản nội dung nhập thật, cookie, khóa hay thông tin tài khoản.

## 2. Chạy cùng ma trận cho hai phiên bản

Các mức dưới đây tái hiện cách thử cuộn TikTok của FeedControlBot và thử nhập của OnlyDict. Điều chỉnh theo nhịp sử dụng của dự án, giữ cùng cấu hình khi so sánh.

| Kịch bản | Cách chạy | Điều cần xem |
|---|---|---|
| Lượt độc lập | Giả lập trễ **65, 210, 350 ms cho mỗi yêu cầu**. Đợi kết quả trước lượt kế. Thử tối thiểu 5 mẫu khác nhau mỗi ô để khảo sát | Trung vị và từng mẫu. Hai lượt mạng nối tiếp 350 ms có thể tốn khoảng 700 ms |
| Thao tác liên tục | 9 thao tác cách nhau 400 ms, thay nội dung hoặc cuộn dù yêu cầu cũ chưa xong. Cho lượt cuối chờ thêm, vẫn chấm theo 400 ms | Số lượt đúng hạn trên 9, lượt bị thay, độ trễ lượt cuối, kết quả cũ ghi đè |
| Gõ thật từng phím | 100 và 200 ms/phím. Thêm nhịp không đều, dấu cách, bộ gõ IME, xóa, đổi ngôn ngữ, có và chưa có dấu cuối câu | Từ phím cuối đến kết quả, số yêu cầu chính và phụ, lượt hủy. Thử dán, chọn gợi ý và Enter riêng |
| Bộ nhớ đệm | Mở mới chưa có dữ liệu, đã có cấu hình, đọc lại cùng khóa, hết hạn, đổi tài khoản hoặc cặp ngôn ngữ | Lượt mạng tránh được, kết quả đúng phạm vi và không lưu lỗi rỗng kéo dài |
| Lỗi và đảo thứ tự | A chậm hơn B, mất mạng rồi phục hồi, HTTP 429, trả tiêu đề rồi treo phần thân, hủy giữa chừng | Lượt cũ không ghi đè B, không gọi nguồn dự phòng sau hủy, phục hồi đúng và không ghi lịch sử hai lần |

Đặt độ trễ ngay tại hàm giả lập mạng, giữ nguyên logic sản phẩm, cache và hủy. Mỗi lời gọi có đồng hồ riêng. Cố định độ trễ giúp phát hiện luồng chờ nối tiếp. Khi cần đánh giá video hoặc tệp lớn, chạy thêm thử nghiệm giới hạn băng thông, độ trễ biến thiên và mất kết nối. Ghi cấu hình riêng để tránh cộng hai lần độ trễ.

## 3. Mẫu đo dùng lại với Playwright

[Mã đo](../../shared/libs/test-helpers/interaction-latency.mjs) không yêu cầu cài thêm gói. Từ thư mục gốc SoftwareFactory có thể tự kiểm tra bằng `node --test shared/libs/test-helpers/interaction-latency.test.mjs`.

Ví dụ chạy trong mã kiểm thử Node ESM của dự án, sau khi nạp `scripts/factory-cli.sh` và mở một `page` Playwright riêng. Trang thử cung cấp `window.qa` với hàm đặt trễ, đếm yêu cầu và điều khiển giao diện. Thay các hàm này theo dự án. Đặt ID ở vùng kết quả khi đúng nội dung đã sẵn sàng.

```js
const { measureSeries, summarize } = await import(
  process.env.SF_ROOT + "/shared/libs/test-helpers/interaction-latency.mjs"
);

for (const lag of [65, 210, 350]) {
  await page.evaluate(ms => {
    const qa = window.qa;
    qa.setDelay(ms);
    const id = i => "sample-" + ms + "-" + i;
    window.sfLatencyProbe = {
      start(i) { qa.changeItem(id(i)); },
      ready(i) {
        const el = document.querySelector("[data-result-id]");
        return el?.dataset.resultId === id(i) &&
          el.checkVisibility({ opacityProperty: true, visibilityProperty: true }) &&
          el.innerText.trim() === qa.expected(id(i));
      },
      requests() { return qa.requestCount; },
    };
  }, lag);
  const row = await page.evaluate(measureSeries, { count: 9, intervalMs: 400, timeoutMs: 2000 });
  console.log({ lag, ...row, ...summarize(row, 400) });
}
```

- `start(i)` phát thao tác đồng bộ. `ready(i)` trả boolean ngay trong trang. `requests()` là bộ đếm tích lũy tùy chọn, gồm cả yêu cầu đã bắt đầu rồi hủy. Tách bộ đếm nếu cần biết chi phí từng nguồn.
- `intervalMs: 0` chạy từng lượt đến khi có kết quả hoặc hết thời gian. Đổi bộ ID hoặc đặt lại trạng thái khi chuyển nhóm, ngoại trừ phép thử cache. Khi thử gõ, chạy chuỗi phím trước và đặt mốc ở phím cuối. Đếm yêu cầu suốt cả chuỗi.
- Kiểm tra `offsetsMs` để phát hiện nhịp bị lệch. Gắn thêm kiểm tra trong suốt phiên để bắt trường hợp kết quả đúng xuất hiện rồi bị bản cũ ghi đè. Hàm đo chỉ ghi nhận lần đầu đúng.
- Với video, thay điều kiện chữ bằng cờ khung hình mới có đúng ID. Đo thêm thời gian dừng hình, số khung bỏ và lượng tải cho mục người dùng đã bỏ qua.

## 4. Đọc kết quả và chọn thay đổi

1. Đếm đúng hạn bằng số lượt có kết quả đúng trong ngân sách chia cho **tất cả** thao tác. Giữ `null` cho lượt bị thay hoặc hết hạn. Ghi riêng kết quả muộn và độ trễ lượt cuối. So sánh trước khi làm tròn.
2. Báo trung vị cho loạt đầy đủ. Bộ đo chỉ tính p95 khi có ít nhất 20 mẫu đầy đủ, dùng hạng làm tròn lên. Lặp nhiều loạt trước kết luận về đuôi chậm. Không suy diễn mức cải thiện từ chênh lệch nhỏ hơn dao động giữa các lần chạy.
3. Tính phần trăm giảm bằng `100 × (trước − sau) / trước` khi mốc trước lớn hơn 0. Nếu thời gian tăng, ghi rõ số ms tăng và lợi ích đổi lại. Tách lượt có cache và chưa cache.
4. Nếu trễ tăng gần gấp đôi mỗi khi tăng độ trễ mạng, kiểm tra các yêu cầu chờ nhau. Chạy song song phần độc lập, hiển thị kết quả chính trước ảnh hoặc dữ liệu phụ. Nếu số yêu cầu tăng khi gõ, thử điều chỉnh khoảng chờ theo nhịp gõ, gộp yêu cầu trùng và hủy phần không còn dùng.
5. Chạy lại ca đúng sai, kiểm tra quyền truy cập, mức tiêu thụ mạng, chi phí và giới hạn nhà cung cấp. Từ chối thay đổi làm sai kết quả hoặc để lộ dữ liệu. Đo chất lượng nội dung bằng bộ mẫu có đáp án và kiểm tra riêng với dịch vụ thật khi được phép.

## 5. Lưu bằng chứng

Trong `assessments/interaction-latency/<ngày>-<dự-án>/` lưu dữ liệu từng lượt, cấu hình và báo cáo đã loại thông tin nhạy cảm. Thư mục này chỉ lưu cục bộ. Đưa bài học có thể dùng lại vào `knowledge-base/lessons-learned/` và liên kết từ [mục lục](../index.md).

| Phiên bản | Luồng và trạng thái cache | Trễ, nhịp | Số mẫu | Trung vị, p95 | Đúng hạn | Muộn, mất | Yêu cầu, hủy | Sai nội dung | Đánh đổi |
|---|---|---|---:|---|---|---|---|---|---|
| Trước / sau | … | … | … | … | … | … | … | … | … |

Xem [số liệu và bài học OnlyDict](../lessons-learned/2026-12_onlydict-interaction-latency.md).
