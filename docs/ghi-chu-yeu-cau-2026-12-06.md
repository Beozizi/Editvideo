# Ghi chú yêu cầu – đợt cải tiến sau khi test (2026-12-06)

Trạng thái (cập nhật cùng ngày): **đã làm bản đầu** trên nhánh `gui` — hai gói riêng
(`dist/PianoFlow-MayChu-0.2.0.zip`, `dist/PianoFlow-DungVideo-0.2.0.zip`), giao diện dạng
trang web chạy trên máy theo kiểu dashboard HM Entertainment, máy chủ tự gửi danh mục clip
cho máy render (`publish` / `sync`). Chưa làm: bước xem và đổi clip 15 phút mở đầu; ba lỗi
cũ ở cuối file. Mới thử trên một máy (RTX 5060) với thư viện thử 30 clip.

## Yêu cầu đã chốt

1. **Chia thành hai bản cài riêng**: một bản cho máy chủ clone, một bản cho máy render của
   các bạn edit.
2. **Cả hai có giao diện** (bấm nút, tiếng Việt), không phải gõ lệnh.
3. **Bạn edit tự làm hết trên máy mình**: chọn chủ đề, thư mục nhạc trên máy mình, LUT,
   thời lượng, rồi bấm "Dựng video". Máy chủ chỉ lo chuẩn bị footage.
   - Kéo theo: máy chủ phải gửi danh sách clip (danh mục) cho các máy render. Hiện danh mục
     chỉ nằm trên máy chủ nên lệnh `plan` chỉ chạy được ở đó.

## Đề xuất của Claude, anh chưa xác nhận

- Máy chủ: cửa sổ trạng thái (số clip đã quét / clone / chấm điểm, ổ còn trống), nút
  "Chạy ngay" và "Dừng", tự chạy mỗi đêm 22h–7h, tự gửi danh mục cho máy render sau mỗi lượt.
- Máy render: lần đầu khai địa chỉ máy chủ và thư mục xuất; màn hình chính gồm tên video,
  chủ đề (ô tích), mô tả, thời lượng, thư mục nhạc, LUT, nút "Dựng video", thanh tiến độ,
  kết quả ĐẠT / KHÔNG ĐẠT, nút mở thư mục và xem báo cáo.

## Câu hỏi còn mở

- Trước khi dựng, bạn edit có được xem các clip máy chọn cho 15 phút mở đầu (ảnh thu nhỏ)
  và đổi clip không ưng không? Claude đề xuất là có (đây cũng là lúc chấm sao / loại clip
  cho cả nhóm), nhưng giao diện sẽ lớn hơn khoảng gấp rưỡi. Anh chưa trả lời.

## Việc còn treo từ bản hiện tại

- Ba lỗi đã biết, chưa sửa: báo "KHÔNG ĐẠT" sai ở video 3 giờ xuất ra HDD (đếm khung hình
  hết giờ); bước ghép đoạn chậm trên HDD; clip bị đánh dấu lỗi sai khi lệnh clone bị dừng.
- Chưa thử: mở file XML trong Premiere / DaVinci Resolve; máy RTX 3060; máy chưa cài Python.
- Chờ kết quả test của anh: `kiem-tra-may.txt` từng máy và file `_baocao.txt`.
