# Tích chọn nguồn mở đầu, số lần lặp đồng đều (0.9.0)

Ngày 2026-12-19. Bổ sung cho màn hình Duyệt timeline (`2026-12-06-man-hinh-duyet-timeline.md`)
và cách lặp footage theo lượt của bản 0.6.0.

## Công thức ghép (lời anh Trung)

Người edit chọn một thư mục nguồn, trong đó có cả nguồn đẹp và nguồn bình thường. Phần 1 của
video luôn là các nguồn đẹp ở đầu, rồi tới các nguồn bình thường còn lại. Video dài bao nhiêu
(3h, 10h, 12h) thì lặp bấy nhiêu: các phần sau trộn cả đẹp lẫn bình thường, nối lại cho vừa đủ
thời lượng. "Người edit tự chọn" nguồn đẹp bằng cách tích; "số lần lặp lại của các video phải
đồng đều nhau, tối thiểu chỉ lệch 1 lần".

Phần xếp theo lượt đã có từ 0.6.0 (phần đẹp, lượt 1 bỏ các clip của phần đẹp, các lượt sau
đủ mọi clip, lượt cuối cắt ở chỗ đủ giờ). Thiếu hai thứ: cách tích chọn, và bảo đảm đồng đều.

## Các cách đã cân nhắc cho việc tích chọn

1. Tích ngay trên timeline: không thêm màn hình, nhưng video 12 giờ hiện mỗi nguồn nhiều lần,
   rất khó chọn.
2. **Bảng riêng liệt kê mỗi nguồn một lần** (được chọn): dễ nhìn, đếm được tổng thời lượng.
3. Để nguồn đẹp trong thư mục con riêng trên NAS: không cần giao diện, nhưng bắt người edit
   sắp lại NAS; anh đã chọn tích trong app.

## Cách hoạt động

- Màn hình Duyệt có nút "Chọn nguồn mở đầu…". Bảng hiện mọi nguồn **dùng được** của các thư mục
  đã chọn (đã chấm điểm, đủ 4K, không dưới điểm tối thiểu), mỗi nguồn một ô có ảnh, tên, độ
  dài; các nguồn đang ở phần mở đầu được tích sẵn và mang số thứ tự.
- Tích theo thứ tự nào thì phần mở đầu theo thứ tự đó; mỗi nguồn một lần, dùng hết độ dài.
  Bấm "Áp dụng": phần mở đầu = các nguồn đã tích, các lượt phía sau được lập lại, nhạc được
  bù cho đủ. Hoàn tác dùng được.
- Không tích nguồn nào rồi Áp dụng: quay về bản nháp app tự chọn (tối đa 15 phút và 25%
  footage). Phần tích tay không có giới hạn; dài hơn thời lượng video thì video chỉ gồm phần
  mở đầu (màn hình nói rõ).
- Lựa chọn thuộc về video đó (nằm trong file timeline), không nhớ sang video sau.
- Xuất/nhập phần đẹp qua Premiere giữ nguyên.

## Số lần lặp đồng đều

- Bất biến của cách xếp tự động: trong một video, số lần xuất hiện của hai nguồn bất kỳ lệch
  nhau không quá 1. Có test khóa điều này cho bản nháp tự chọn, cho phần mở đầu tích tay, và
  cho mọi độ dài video.
- Màn hình Duyệt có dòng "Mỗi nguồn xuất hiện N–M lần". Lệch quá 1 (do Đổi clip khác, nhập từ
  Premiere, phần mở đầu Premiere dùng một nguồn hai lần) thì có ghi chú đỏ nêu nguồn nào
  nhiều, nguồn nào ít.
- Bấm Dựng video khi đang lệch quá 1: app hỏi lại, không chặn hẳn.
- "Nguồn" để đếm = mọi nguồn dùng được của các thư mục đã chọn, cộng mọi nguồn có trong
  timeline. Video ngắn hơn footage (không lặp) thì nguồn không được dùng tính 0 lần, vẫn đồng đều.

## Kỹ thuật

- `planner.pick_beauty(plan, clip_ids, clips, ratings, last_used, weights, now, past_pairs)`:
  phần mở đầu từ danh sách id (nguồn `beauty_source = "picked"`), rồi `rebuild_rounds`.
- `review.balance(plan, pool_ids)` → `{min, max, even, over, under}`; `review.view` nhận thêm
  `pool` và trả `balance`.
- App: action `plan_sources` (danh sách nguồn + đã tích), `plan_edit` op `beauty`
  (`clips: [id]`), `plan_render` trả `{"uneven": ...}` khi lệch và chưa có `uneven_ok`.
