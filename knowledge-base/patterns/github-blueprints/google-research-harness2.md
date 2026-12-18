# Architectural Blueprint: google-research/harness2

- **Repo**: [google-research/harness2](https://github.com/google-research/harness2) · ⭐ 29,265 · `Python` · License: `Apache-2.0`
- **Reuse Mode**: `extract_pattern_blueprint` · **Zero-Trust Pre-Audit**: `PASS`
- **Distilled**: `2026-12-18` · **Files indexed**: `140`

## Tóm tắt giá trị cốt lõi
Tối ưu prompt, công cụ và cách điều phối của agent trên cùng tác vụ rồi lưu kinh nghiệm cho tác vụ sau. Trọng số mô hình giữ nguyên.

## Tầng kiến trúc phát hiện được
- Recursive Agent Harnessing
- CLI-First & Local-First Harness

## Pattern & Cơ chế hay có thể học / áp dụng lại
- Propose–Probe–Compose · So sánh cùng tác vụ, lưu bài học có bằng chứng cho lần sau
- Tách vòng thử trên từng tác vụ khỏi bộ nhớ theo miền và theo dõi ngân sách riêng.
- Giao diện CLI-first chạy local, có thể gọi tự động từ script/agent và xuất JSON

## Khi nào lôi ra dùng cho tính năng tương lai (`future_feature_hooks`)
`kaizen`, `self-improvement`, `agent-harness`, `regression-testing`, `reflection`, `cli`, `local-first`, `automation`

## Lưu ý tránh bloat / Clean-room guardrails
- Giữ sandbox và giới hạn mạng của Factory. Chỉ tham khảo thuật toán và kiểm tra riêng executor.

## Đối chiếu với Kaizen

[Mã nguồn đã rà soát](https://github.com/google-research/harness2/tree/6868817518876de8fd170c6a8354daca273b6191) dùng đệ quy để thử các biến thể trên cùng tác vụ. Với `k=1`, có 4 lượt thực thi và 3 phiên cải tiến, chưa tính lựa chọn và tổng kết. Cần theo dõi chi phí toàn bộ các lượt khi so sánh chất lượng.

[Bộ chạy Codex](https://github.com/google-research/harness2/blob/6868817518876de8fd170c6a8354daca273b6191/harness2/substrate/codex.py) bỏ qua cơ chế phê duyệt và sandbox. Kết quả sàng lọc cây tệp chỉ dùng để chọn tài liệu tham khảo. Không dùng bộ chạy này trên máy Factory.

Kaizen áp dụng hai phần trong [quy trình rà soát](../../../standards/zero-human-autonomous-kaizen.md#proactive-workflow-reviews). Cùng một bài kiểm thử được chạy trên bản gốc và bản sửa. Lần rà soát sau nhận lại lịch sử theo tệp và ký hiệu, chỉ ghi nhận thành công khi đã gộp và qua H1. Chưa thực hiện tìm kiếm đệ quy trên nhiều biến thể.

## Phần nên thử và phần cần tránh

AGY CLI đã đọc mẫu 14 trong 57 tệp đủ điều kiện, tổng cộng 4.271 dòng. Sau 8 lượt, 10 trong 24 nhận xét qua phản biện. Đây là phân tích tĩnh tại commit `68688175`. Xem chi tiết bằng `sf resources review google-research/harness2`.

| Vị trí | Kết luận | Phép kiểm tra trong Factory |
|---|---|---|
| [selection.py dòng 73](https://github.com/google-research/harness2/blob/6868817518876de8fd170c6a8354daca273b6191/harness2/core/selection.py#L73) | Thử ẩn danh khi chấm phương án | Đảo thứ tự và giấu tên tác giả, kiểm tra ảnh hưởng đến lựa chọn. |
| [ledger.py dòng 99](https://github.com/google-research/harness2/blob/6868817518876de8fd170c6a8354daca273b6191/harness2/core/ledger.py#L99) | Thử kiểm tra từng ID | Bỏ một lượt, lặp một lượt khác. Tổng vẫn đúng nhưng kiểm tra phải báo sai. |
| [schedule.py dòng 453](https://github.com/google-research/harness2/blob/6868817518876de8fd170c6a8354daca273b6191/harness2/core/schedule.py#L453) | Thử đối chiếu đầu vào khi khôi phục | Đổi một đầu vào, xác minh Mission từ chối checkpoint cũ. |
| [codex.py dòng 290](https://github.com/google-research/harness2/blob/6868817518876de8fd170c6a8354daca273b6191/harness2/substrate/codex.py#L290) | Thử gộp sự kiện trùng | Phát lại một đoạn sự kiện CDP. Kiểm tra đủ sự kiện khác nhau theo đúng thứ tự. |
| [library.py dòng 170](https://github.com/google-research/harness2/blob/6868817518876de8fd170c6a8354daca273b6191/harness2/core/library.py#L170) | Cần nghiên cứu | Đo chi phí quét lại thư viện và kiểm tra đọc ghi đồng thời. |
| [codex.py dòng 166](https://github.com/google-research/harness2/blob/6868817518876de8fd170c6a8354daca273b6191/harness2/substrate/codex.py#L166) | Tránh cấu hình bỏ sandbox | Kiểm tra trình chạy vẫn giữ cách ly và giới hạn quyền. |

## Bản đồ thư mục & File trọng yếu
- `third_party/ (48 files)`
- `harness2/ (39 files)`
- `scripts/ (8 files)`
- `dependencies/ (3 files)`

- File quan trọng: `harness2/core/ledger.py`
- File quan trọng: `harness2/core/library.py`
- File quan trọng: `harness2/core/recursion.py`
- File quan trọng: `harness2/core/selection.py`
- File quan trọng: `harness2/substrate/codex.py`
- File quan trọng: `pyproject.toml`
- File quan trọng: `README.md`
- File quan trọng: `dependencies/README.md`
