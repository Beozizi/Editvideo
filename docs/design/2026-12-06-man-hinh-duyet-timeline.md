# Màn hình duyệt timeline và nhạc (app Dựng video)

Ngày 2026-12-06. Người yêu cầu: anh Trung. Trạng thái: đã chọn cách A, đang triển khai.

## Vì sao làm

Người edit cần quyết định hai thứ mà tool đang tự làm một mạch:

1. Thứ tự xuất hiện của các clip: theo ý đồ riêng và không ra giống các video đã làm.
2. Thứ tự các bài nhạc và chỗ nối giữa hai bài liên tiếp, sao cho nghe liền mạch.

Thời lượng video không cố định 3 giờ. 3 giờ là phần lớn, nhưng có nhiều trường hợp khác,
nên màn hình phải dùng tốt từ vài chục clip tới hơn 600 clip.

## Mục tiêu

- Sau khi tool xếp xong và trước khi render, người edit xem được và sửa được thứ tự clip, thứ tự
  bài nhạc, và từng chỗ nối nhạc (nghe thử được).
- Tool tự tránh lặp lại trình tự của các video cũ của cả nhóm, và cho thấy clip nào đã dùng ở đâu.
- Render vẫn bằng GPU như cũ; kế hoạch đã sửa dựng ra đúng như đã duyệt.

## Không làm trong đợt này

- Cắt đầu/đuôi từng clip hình, đổi kiểu chuyển cảnh, chỉnh màu riêng từng clip.
- Đọc ngược XML từ Premiere về để render (cách B) — để sau nếu cách A thiếu.
- Xem video chạy thử trong app (chỉ có ảnh thu nhỏ; muốn xem clip thì mở bằng trình phát của máy).

## Các cách đã cân nhắc

- **A. Màn hình duyệt trong app** (đã chọn): giữ tốc độ render GPU, không phụ thuộc Premiere.
- B. Chỉnh trong Premiere rồi tool đọc XML: quen tay nhưng phụ thuộc XML hai chiều (chiều đi đang
  lỗi), timeline 3 giờ 4K nặng, phải từ chối mọi thứ tool không dựng được.
- C. Chỉnh và xuất trong Premiere: mất tốc độ render, tức mất lý do làm tool.

## Thiết kế

### Luồng

Điền form → **Lập timeline** (lấy danh sách clip, xếp clip, đo nhạc) → màn hình **Duyệt** →
**Dựng video**. Kế hoạch nằm ở `<thư mục xuất>/_kehoach/<tên>.json`; mọi chỉnh sửa ghi ngay vào
file này, nên đóng app mở lại vẫn còn. Video đang chờ duyệt hiện trong danh sách video với nút
"Duyệt tiếp".

### Phần hình

- Lưới ảnh thu nhỏ theo thứ tự, mỗi ô có số thứ tự, thời điểm bắt đầu, độ dài, chủ đề.
- Chọn một hay nhiều ô (Ctrl, Shift), kéo thả tới vị trí mới, hoặc gõ "chuyển tới vị trí số N".
- "Xáo lại" (các ô đang chọn, hoặc tất cả trừ phần mở đầu), "Đổi clip" (thay bằng một clip
  chưa dùng trong video này), "Hoàn tác".
- Dấu hiệu: clip đã dùng ở video nào; cặp clip liền nhau trùng với một video cũ; vạch hết 15
  phút mở đầu.
- Ảnh thu nhỏ lấy từ bản clone, tạo khi cần và lưu trong thư mục app.

### Tránh trùng video cũ

Lịch sử đã có sẵn: mỗi video ĐẠT ghi danh sách clip theo đúng thứ tự vào thư mục chung của máy
chủ. Bộ xếp clip đọc lịch sử đó và tránh đặt hai clip liền nhau theo đúng cặp đã có ở video cũ
(điểm ưu tiên clip ít dùng gần đây vẫn giữ như trước). Màn hình duyệt đếm số cặp còn trùng.

### Phần nhạc

- Danh sách bài theo thứ tự; kéo thả hoặc nút lên/xuống, bỏ bài, thêm bài từ các bài còn lại
  trong thư mục nhạc.
- Mỗi chỗ nối có hai số: **cắt đuôi bài trước** (giây) và **hòa tiếng** (giây, 0 = nối thẳng), cùng nút
  **Nghe thử chỗ nối** (phát khoảng 8 giây trước và sau điểm nối, đúng âm lượng thành phẩm).
- Mặc định tool tự đo khoảng lặng ở đầu và cuối mỗi bài và cắt bớt (giữ lại 0,5 giây ở cuối), vì
  khoảng lặng dài cuối bài là nguyên nhân chính làm chỗ nối nghe bị hẫng.
- Hiện tổng thời lượng nhạc so với video; thiếu nhạc thì không cho dựng.

### Dữ liệu

File kế hoạch thêm: mỗi bài nhạc có `cut_head`, `cut_tail`, `xfade`; `music.pool` là các bài đã đo
nhưng chưa dùng. Kế hoạch cũ (không có các trường này) vẫn dựng được như trước.

## Quyết định của người làm (anh chưa nói, có thể sửa)

- Luôn qua màn hình duyệt (thêm một lần bấm), không có chế độ "dựng thẳng".
- Thiếu footage: hiện cảnh báo ở màn hình duyệt, bấm Dựng là đồng ý dựng bản ngắn hơn.
- Ngưỡng coi là lặng: −50 dB trong ít nhất 0,3 giây.

## Kiểm tra

Test tự động cho phần lõi (thứ tự, nối nhạc, lịch sử, các thao tác sửa) và chạy thật trên máy anh
Trung: lập timeline, đổi thứ tự clip và nhạc, nghe thử chỗ nối, dựng, đối chiếu thành phẩm.

## Bổ sung cùng ngày: làm cách B (chỉnh trong Premiere)

Anh Trung dùng thử bản 0.3.0 và thấy lưới ảnh không ổn cho video 3 giờ (khoảng 600 clip), yêu
cầu làm cách B. Màn hình duyệt giữ lại làm chỗ xác nhận và cho video ngắn.

Luồng: Lập timeline → "Xuất XML cho Premiere" → chỉnh trong Premiere → File > Export > Final Cut
Pro XML → "Nhập file từ Premiere" → màn hình duyệt hiện lại đúng timeline đó → Dựng video.

Cách Premiere ghi file (đọc từ file thật anh Trung xuất, `tu-premiere.xml`): clip nằm cạnh
chuyển cảnh có start/end = -1, phạm vi thật kéo tới mép xa của chuyển cảnh, in/out phủ đúng
phạm vi đó; mọi thời gian tính theo tốc độ khung của sequence; nhạc stereo là cặp clip liên kết
trên hai track. File XML kiểu mới của tool import vào Premiere đúng: 37 clip, 36 chuyển cảnh,
3 bài nhạc, đúng 15.000 khung hình.

Quy tắc khi đọc lại (module `premiere.py`):
- Một track hình, các clip nối tiếp không hở; mọi điểm cắt thành chuyển cảnh mờ 1 giây (lấy nửa
  giây hình ở mỗi bên điểm cắt), kể cả chỗ người edit để cắt thẳng.
- Một hàng nhạc nối tiếp; phần chồng nhau giữa hai bài là độ dài hòa tiếng, không chồng là nối
  thẳng; điểm vào/ra của bài thành phần cắt đầu/đuôi.
- Báo lỗi và không dựng: đổi tốc độ, khoảng trống, clip bị tắt, track hình thứ hai, nhạc trên
  nhiều track, file lạ, clip ngắn hơn 2,5 giây, cùng một đoạn hình dùng hai lần.
- Không dùng: âm lượng chỉnh trong Premiere, tiếng gốc của footage, hiệu ứng và chỉnh màu.

Chưa làm: bản xem nhẹ (proxy 1080p) do máy chủ tạo để Premiere không phải đọc file gốc trên
NAS. Hiện XML trỏ vào file gốc.
