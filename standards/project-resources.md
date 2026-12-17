# Dùng AI và kiểm tra tài nguyên SoftwareFactory

## Bắt đầu trên máy Factory

Dùng terminal tại thư mục SoftwareFactory trên WD_BLACK. Chỉ chạy mã backend tin cậy. Lệnh thử gửi một phép tính tổng hợp qua nhà cung cấp AI đang cấu hình và có thể tốn phí.

```sh
source /Volumes/WD_BLACK/System/Scripts/wd_black_env.sh
source /Volumes/WD_BLACK/Documents/SoftwareFactory/scripts/factory-cli.sh
sf resources
sf ai test app-clone
sf ai run app-clone -- npm run dev -- --hostname 127.0.0.1
```

Thay `app-clone` bằng slug của dự án đang hoạt động trong `projects/` và dùng lệnh khởi động phù hợp. Ví dụ trên minh họa cách cấp phiên. Backend cần triển khai lời gọi bên dưới thì tính năng mới sử dụng AI. Với dự án có thư mục con, lệnh bắt đầu từ đường dẫn dự án đã đăng ký. Không chạy máy chủ dev công khai. Dừng tiến trình để đóng phiên.

## Giao diện phía server

Factory kiểm tra adapter `custom_api_9router` đã xác minh và được bật, dùng cấu hình riêng ở máy Factory. Backend nhận ba biến tạm thời gồm `SF_AI_BASE_URL` kết thúc bằng `/v1`, `SF_AI_API_KEY` là token của phiên và `SF_AI_MODEL` là tên `factory-chat`. Không thêm các giá trị này vào Git, biến công khai của frontend, bản build, nhật ký hay nội dung gửi mô hình. Một số biến xác thực từ shell, `DATABASE_URL` và `REDIS_URL` được lọc khi tạo tiến trình. Chọn dữ liệu thử riêng và kiểm tra các tệp môi trường mà framework tự nạp.

Ví dụ cho module chỉ chạy trong Node.js 20 trở lên. Trước khi gọi hàm, xác thực người dùng và lấy lịch sử thuộc đúng tài khoản, đúng phiên. Chỉ gửi dữ liệu được phép chuyển đến nhà cung cấp. Lưu câu trả lời sau khi nhận kết quả hợp lệ.

```js
export async function factoryChat(messages) {
  const { SF_AI_BASE_URL: base, SF_AI_API_KEY: key, SF_AI_MODEL: model } = process.env
  if (!base || !key || !model) throw new Error('AI chưa cấu hình')
  const response = await fetch(base + '/chat/completions', {
    method: 'POST',
    redirect: 'error',
    headers: { 'Content-Type': 'application/json', Authorization: 'Bearer ' + key },
    body: JSON.stringify({ model, messages, stream: false, max_tokens: 512 }),
    signal: AbortSignal.timeout(55000)
  })
  if (!response.ok) throw new Error('AI tạm ngừng, HTTP ' + response.status)
  const answer = (await response.json()).choices?.[0]?.message?.content
  if (!answer?.trim()) throw new Error('AI trả về nội dung trống')
  return answer
}
```

- Chỉ hỗ trợ `POST /v1/chat/completions`, JSON tối đa 32 KiB, 1–32 tin nhắn văn bản gồm `role` và `content`. Vai trò hợp lệ là `system`, `user`, `assistant`. Gửi lại lịch sử cho lượt tiếp theo. Chưa hỗ trợ streaming, tệp, gọi công cụ hay embeddings.
- Một yêu cầu tại một thời điểm trong mỗi phiên. `max_tokens` từ 1 đến 1.024. `sf ai run` cấp 50 yêu cầu trong tối đa một giờ. Mission cấp 4 yêu cầu trong tối đa 15 phút mỗi lần xác minh. Lỗi từ nhà cung cấp vẫn tiêu hao lượt. Phiên mới có hạn mức mới. Chưa có trần chi phí tổng theo dự án.
- HTTP 400 khi dữ liệu không hợp lệ, 401 khi token sai hoặc hết hạn, 403 khi sai đường dẫn, Host hoặc có Origin, 429 khi bận hoặc hết lượt, 502 khi nhà cung cấp lỗi. Khi đóng phiên, cổng ngừng lắng nghe. Đừng tự chuyển sang câu trả lời mẫu rồi báo thành công.
- Gateway chỉ lắng nghe trên loopback của máy Mac. Tiến trình con có thể thừa hưởng token. Không dùng với mã chưa tin cậy hoặc coi token là hàng rào cách ly các tiến trình cùng người dùng. Container thử Docker có mạng riêng. Không mở cổng ra LAN hay chia sẻ socket Docker để nối AI.
- Gateway không ghi prompt và câu trả lời vào báo cáo. 9Router và mô hình phía sau có chính sách xử lý riêng. Để triển khai cho khách hàng, cần quyền sử dụng phù hợp, khóa dịch vụ riêng theo môi trường, hạn mức và theo dõi chi phí theo tài khoản, chính sách dữ liệu và cơ chế thu hồi. Không bàn giao khóa cá nhân, cookie, hồ sơ Chrome hoặc tài khoản nhà cung cấp.

## Mission mới

Khi backend đã nạp mã mới, chọn **Kiểm thử AI qua Factory** trong tùy chọn nâng cao hoặc gửi `config.project_ai=true`. Chế độ mặc định là tắt. Mission truyền phiên vào máy chủ kiểm thử Node cục bộ được hỗ trợ. Smoke test chỉ nhận cổng ứng dụng. Bản phát hành không chứa khóa. Chỉ bật cho dự án có backend chạy được trên máy chủ kiểm thử, ví dụ API của Next.js. Một frontend Vite thuần cần backend riêng.

G5 đòi số phản hồi thành công do Factory ghi nhận trong lượt kiểm thử. Điểm do critic tự báo không thay thế được số này. Một phản hồi cũng có thể do tác vụ khởi động tạo ra. Bổ sung smoke test hai lượt phụ thuộc nhau, kiểm tra nội dung hiển thị, lịch sử sau tải lại, cách ly tài khoản và lỗi khi mất kết nối. Phiên AI chỉ cấp cho lượt xác minh. Mission cũ giữ nguyên cấu hình.

## Kiểm kê và phân phối

`sf resources` tổng hợp danh mục và tình trạng cục bộ. `sf resources --probe` kiểm tra thêm danh tính các kết nối được hỗ trợ đang bật, có thể liên hệ nhà cung cấp. Không gửi tin nhắn, đăng bài hay triển khai. `--json` trả về chi tiết. Giữ báo cáo nội bộ.

Kiểm tra từng loại quyền riêng biệt trước khi cấp cho dự án.

1. Đối chiếu Anti-List, hồ sơ đánh giá, phạm vi dự án, trạng thái cài đặt và xác thực. Kiểm tra thao tác cụ thể trên dữ liệu thử được phép.
2. Đối với mã nguồn, xác định chính xác phiên bản hoặc SHA, giấy phép, NOTICE, phụ thuộc bắc cầu, tài sản, phông chữ và nghĩa vụ khi sửa đổi hoặc phát hành. Nhãn `verify_notices` chỉ là kết quả sàng lọc.
3. Đối với dịch vụ, xác minh hợp đồng và quyền phục vụ người dùng cuối. Tách tài khoản thử và thật. Yêu cầu quyền tối thiểu theo dự án và ghi lại thời hạn.
4. Chỉ đưa thành phần có đủ bằng chứng vào gói bàn giao. Không coi trạng thái `connected`, `screened`, `verified` hoặc kết quả kiểm thử là giấy phép phân phối.

## Kiểm tra trước khi cấp cho một dự án

```sh
sf resources --project app-clone --probe
sf ai test app-clone
sf repos app-clone --ai --save
```

Lệnh đầu đối chiếu phạm vi hồ sơ và adapter đã xác minh với slug đang hoạt động. `managed_verify` biểu thị quyền thử qua Docker Manager. `identity_only` xác nhận danh tính của công cụ tại máy chủ. `outside_project_scope` cho biết dự án không thuộc phạm vi đã cấu hình. Các trạng thái này không cấp quyền ghi. Lệnh cuối sử dụng dữ liệu khảo sát đã lưu và có thể tính phí một lượt AI nếu phát hiện module xử lý khoảng thời gian. [Cơ chế nghiệm thu và giới hạn](long-horizon-mission-control.md#backend-discovery-and-evidence-after-a-website-scan).
