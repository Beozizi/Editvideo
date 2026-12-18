# Lượt trộn lặp lại và "phần đẹp" dựng trong Premiere

Ngày 18/12/2026. Thay đổi cách PianoFlow lập timeline cho video dài. Sửa quy tắc "một video
không lặp footage" của `2026-12-05-4k-piano-render-design.md` và mở rộng màn hình duyệt của
`2026-12-06-man-hinh-duyet-timeline.md`.

## Vì sao

Footage của một chủ đề thường chỉ dài 1–2 giờ, trong khi video cần 3 giờ, có khi 12 giờ.
Hiện app không bao giờ lặp clip trong một video, nên hết footage là báo thiếu. Anh Trung
muốn video dài bao nhiêu cũng dựng được từ đúng lượng footage đã chọn, và muốn tự tay dựng
khoảng 15 phút đầu bằng những đoạn đẹp nhất.

## Mục tiêu

- Video gồm: **phần đẹp** (khoảng 15 phút đầu) rồi tới các **lượt trộn** nối liền nhau.
- **Một lượt trộn** = mọi clip của footage đã chọn, mỗi clip đúng một lần, chiếu trọn clip.
  Footage 1 giờ thì lượt dài 1 giờ; 98 phút thì lượt dài 98 phút.
- App xếp đủ số lượt để đạt thời lượng yêu cầu (3 giờ, 12 giờ, ...). Lượt cuối bị cắt cho
  vừa. Không còn báo "thiếu footage" trừ khi không có clip nào dùng được.
- Các lượt có thứ tự khác nhau: không cặp clip đứng liền nhau nào xuất hiện hai lần trong
  video, và chỗ nối giữa hai lượt không lặp lại clip vừa chiếu.
- Phần đẹp do người dựng làm trong Premiere rồi nhập vào app. Khi chưa nhập, app tự chọn
  phần đẹp như hiện nay (các clip điểm cao nhất) để video vẫn dựng được.

## Không làm

- Không thêm trình cắt clip trong app. Cắt, ghép phần đẹp là việc của Premiere.
- Không đổi cách dựng hình (GPU, LUT, chuyển cảnh 1 giây), không đổi máy chủ clone.
- Không đổi cách tính điểm clip.

## Điều phải tránh

- Hai lượt giống thứ tự nhau, hoặc một clip chiếu hai lần sát nhau ở chỗ nối lượt.
- Clip vừa chiếu trong phần đẹp lại xuất hiện ngay sau đó.
- File timeline cũ (lập trước thay đổi này) không mở được nữa.

## Các cách đã cân nhắc

**Độ dài một lượt**

1. Một lượt = dùng hết footage một lần. **Đã chọn** (anh Trung, 18/12).
2. Một lượt cố định 1 giờ. Bỏ: footage dài hơn 1 giờ thì mỗi lượt bỏ sót clip, ngắn hơn thì
   phải lặp ngay trong lượt.

**Cách dựng phần đẹp**

1. Khu "Phần đẹp" trong màn hình duyệt, có cắt điểm đầu/cuối từng clip. Bỏ: tốn công nhất.
2. Như trên nhưng chỉ chọn nguyên clip. Bỏ: không lấy được "đoạn đẹp" trong một clip.
3. Dựng trong Premiere rồi nhập XML. **Đã chọn** (anh Trung, 18/12): app đã đọc được XML
   của Premiere, và Premiere cắt ghép tự do nhất.

## Thiết kế

### Lượt trộn (planner)

- Footage của video = các clip đủ điều kiện như hiện nay (đúng chủ đề, đã clone, 4K, không
  bị loại, đủ điểm kỹ thuật).
- Thứ tự video: phần đẹp, lượt 1, lượt 2, ... cho tới khi đủ thời lượng. Lượt cuối được cắt
  bằng cách bỏ clip ở cuối và rút ngắn clip cuối cùng (dùng lại cách cắt cho vừa đang có).
- **Lượt 1 bỏ qua các clip có trong phần đẹp**, nên lượt 1 ngắn hơn các lượt sau. Từ lượt 2
  mọi clip đều có mặt.
- Thứ tự trong một lượt: đi từng bước, mỗi bước chọn clip tiếp theo theo ưu tiên
  (1) cặp (clip trước, clip này) chưa có trong video này, (2) cặp đó chưa có trong video
  trước của nhóm, (3) không giống clip trước (cùng cách so giống đang dùng), (4) ngẫu nhiên
  theo hạt giống lấy từ tên video và số lượt. Cùng tên video, cùng footage thì ra cùng
  timeline.
- Mỗi clip trong lượt chiếu trọn phần dùng được (bỏ 0,5 giây đầu và cuối như hiện nay).
- Cân màu (độ sáng, nhiệt độ màu) tính trên toàn bộ clip của video như hiện nay.

### File timeline

Thêm ba thông tin vào file `.json` của timeline:

- `beauty_count`: số clip đầu thuộc phần đẹp.
- `beauty_source`: `"auto"` (app tự chọn) hoặc `"premiere"` (đã nhập).
- `rounds`: vị trí clip bắt đầu của từng lượt.

File cũ không có các trường này vẫn mở được: coi như cả timeline là một lượt, phần đẹp là
phần mở đầu cũ.

### Phần đẹp qua Premiere

Hai nút mới trong màn hình duyệt, cạnh hai nút Premiere đang có:

- **Xuất phần đẹp cho Premiere**: ghi file XML chỉ gồm phần đẹp hiện tại (bản nháp do app
  chọn, hoặc bản đã nhập lần trước). Người dựng mở trong Premiere, thêm bớt, cắt, xếp lại;
  được kéo thêm bất kỳ clip nào thuộc footage của video.
- **Nhập phần đẹp từ Premiere**: đọc XML, kiểm tra như lúc nhập cả timeline (không khoảng
  trống, không đổi tốc độ, clip phải có trong danh mục và đã clone). Đạt thì thay phần đẹp
  và **lập lại toàn bộ các lượt trộn** phía sau cho vừa thời lượng. Hoàn tác được.

Phần đẹp dài bao nhiêu là do người dựng: app chỉ báo thời lượng, không ép 15 phút.

Nhạc trong file XML phần đẹp bị bỏ qua (có ghi chú cho người dùng): nhạc của cả video vẫn
do app xếp và sửa ở màn hình duyệt như hiện nay. *(Quyết định của em, chưa hỏi anh.)*

Hai nút cũ (xuất và nhập **cả** timeline) giữ nguyên. Khi nhập cả timeline, một clip xuất
hiện nhiều lần không còn là lỗi, chỉ còn là ghi chú, vì giờ video lặp footage có chủ đích.
Timeline nhập kiểu này được coi là một khối, không chia lượt. *(Quyết định của em.)*

### Màn hình duyệt

- Dải timeline có vạch và nhãn: "Phần đẹp", "Lượt 1", "Lượt 2", ...
- Dòng tóm tắt: thời lượng phần đẹp, số lượt, thời lượng một lượt.
- "Xáo" khi không chọn clip nào: xáo lại từng lượt riêng, không đụng phần đẹp.
- "Đổi clip": chỉ cấm clip đã có **trong cùng lượt** (trước đây cấm trong cả video).
- Kéo đổi chỗ vẫn tự do; nếu kéo clip qua ranh giới lượt thì ranh giới giữ nguyên vị trí.
  *(Quyết định của em.)*

- Cảnh báo "trùng cặp" hiện cả cặp lặp bên trong chính video này (hiện chỉ so với video
  trước).
- Vạch phần đẹp vẽ theo `beauty_count`, không còn theo mốc 15 phút; sửa timeline không
  được làm mất ranh giới phần đẹp và các lượt.

### Các trường hợp biên *(quyết định của em sau khi soát với code)*

- **Footage dài hơn video** (ví dụ footage 5 giờ, video 3 giờ): chỉ có một lượt và nó bị
  cắt. Clip được giữ lại là các clip điểm cao nhất, ít dùng gần đây nhất như hiện nay; chỉ
  thứ tự là trộn. Nhờ vậy các video khác nhau vẫn ưu tiên footage mới.
- **Phần đẹp do app tự chọn** dài tối đa 15 phút, nhưng không quá 1/4 thời lượng footage và
  không quá thời lượng video, để footage ít vẫn còn lượt trộn.
- **"Đổi clip" ở lượt đã đủ mọi clip** thì không có clip nào để đổi; app nói rõ điều đó.
  Muốn đổi trong phần đẹp thì làm trong Premiere.
- **Kiểm tra sau khi dựng**: bước dò khung hình đen đang giới hạn 4 giờ chạy, đặt cho video
  3 giờ. Giới hạn này phải tăng theo thời lượng video, nếu không video 12 giờ sẽ bị báo
  hỏng oan.

### Nhạc *(anh Trung chốt 18/12: lặp nhạc)*

Trước đây mỗi bài nhạc chỉ dùng một lần và thiếu nhạc thì app không cho dựng, tức video 12
giờ cần 12 giờ nhạc không trùng. Nay nhạc cũng lặp theo lượt như footage: hết thư mục nhạc
thì trộn lại thứ tự và phát tiếp, không để một bài phát hai lần liền nhau. "Thiếu nhạc" chỉ
còn khi thư mục nhạc không có bài nào dùng được.

Bản thiết kế này được anh Trung duyệt ngày 18/12/2026.

### Dòng lệnh

`pianoflow plan` lập timeline theo cách mới. Thông báo "thiếu footage" chỉ còn khi không có
clip nào.

## Kiểm thử

- Planner: 3 lượt trên một bộ clip nhỏ — mỗi lượt đủ mọi clip một lần, không cặp liền nhau
  nào lặp, chỗ nối lượt không lặp clip, lượt 1 không có clip của phần đẹp, tổng thời lượng
  đúng yêu cầu, cùng đầu vào ra cùng kết quả.
- Footage rất ít (2–3 clip): vẫn ra timeline, chấp nhận cặp lặp khi không còn cách khác.
- Nhập phần đẹp: thay đúng phần đầu, các lượt được lập lại, hoàn tác trả về như cũ.
- File timeline cũ mở và dựng được.
- Chạy thật một video ngắn (ví dụ 10 phút từ 3 phút footage) qua GPU để chắc bước dựng
  không vướng việc một clip xuất hiện nhiều lần.

## Để người làm tự quyết

- Tên hàm, cách chia module, cách vẽ vạch lượt trên giao diện.
- Số lần thử ngẫu nhiên khi xếp một lượt.

## Lưu ý vận hành

Video 12 giờ ở 40 Mbps nặng khoảng 216 GB và thời gian dựng tăng tương ứng. Thay đổi này
không làm việc dựng nhanh hơn.
