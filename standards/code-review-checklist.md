# Code Review Checklist — Software Factory

## Dùng khi nào

Trước khi merge PR, deploy, hoặc ship feature. Có thể dùng cho agent review hoặc human review.

## Checklist

### 1. Correctness
- [ ] Logic đúng theo requirements/spec
- [ ] Edge cases đã xử lý
- [ ] Error handling đầy đủ
- [ ] Không có regression trên features hiện tại

### 2. Security
- [ ] Input validation trên tất cả user input
- [ ] Không có secrets hardcoded
- [ ] Auth/authorization checks đúng chỗ
- [ ] SQL injection/XSS/CSRF protection
- [ ] Rate limiting cho public endpoints

### 3. Testing
- [ ] Tests mới cho logic mới
- [ ] Tests cũ vẫn pass
- [ ] Edge cases có test coverage
- [ ] Không depend vào external services trong tests

### 4. Code Quality
- [ ] Naming rõ ràng, nhất quán
- [ ] Không có dead code / commented-out code
- [ ] Không có magic numbers
- [ ] DRY — không duplicate logic
- [ ] Functions ngắn, single responsibility

### 5. Architecture
- [ ] Đúng module boundaries
- [ ] Không import cross-app internals
- [ ] Shared code ở đúng chỗ (libs, packages/shared)
- [ ] Dependencies mới được document

### 6. Documentation
- [ ] `current-state.md` updated (nếu major change)
- [ ] API changes reflected trong docs
- [ ] Breaking changes documented
- [ ] Comments cho logic phức tạp

### 7. Performance
- [ ] Khi tối ưu tương tác, so sánh [độ trễ khi mạng chậm](../knowledge-base/patterns/interaction-latency.md), lượt đúng hạn, số yêu cầu và độ chính xác trước/sau.
- [ ] Không có N+1 queries
- [ ] Không có unnecessary re-renders (React)
- [ ] Database indexes cho queries mới
- [ ] File sizes hợp lý (không bundle unnecessarily)

### 8. Factory Standards
- [ ] Naming convention đúng
- [ ] Shared resources đã check (`sf learn`, `sf pattern`)
- [ ] Lessons learned ghi nhận (nếu có insight mới)
