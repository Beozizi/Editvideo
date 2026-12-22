# Dựng từ file gốc: bỏ bản clone, chép nguồn từ NAS về máy dựng

Ngày: 18/12/2026. Người yêu cầu: anh Trung. Bản dự kiến: 0.7.0.
Thay phần "bản clone nhẹ" của `2026-12-05-4k-piano-render-design.md`.

## Ý định

Anh Trung: "Lấy thẳng nguồn từ NAS về, không cần giảm chất lượng video nữa", và chốt
cách lấy: "Chép về máy rồi dựng".

Từ trước tới nay mọi clip phải qua máy chủ nén thành bản clone nhẹ (HEVC khoảng 60 Mbps)
rồi máy dựng mới dùng được. Vì vậy video xuất ra đã qua hai lần nén, và clip mới phải chờ
máy chủ clone xong. Từ bản này app dựng từ chính file gốc: hình chỉ bị nén một lần (lúc
xuất), và clip dùng được ngay sau khi máy chủ quét.

## Mục tiêu

- Video xuất ra được dựng từ file gốc trên NAS, không qua bản clone.
- Máy dựng chép các file gốc của video về ổ của mình trước, rồi dựng từ bản chép đó. NAS
  chậm hoặc rớt mạng giữa lúc dựng không làm hỏng lượt dựng; chép dở thì chép tiếp được.
- Clip dùng được để lập timeline ngay khi đã quét, không cần bước clone.
- Mọi thứ khác giữ nguyên: lập timeline, phần đẹp và các lượt trộn, duyệt, nhạc, LUT,
  thông số xuất (4K HEVC 10-bit, 40 Mbps, tối đa 45), kiểm tra sau khi dựng.

## Không làm

- Không xóa các bản clone cũ trên đĩa. App chỉ thôi dùng chúng; anh xóa tay khi muốn.
- Không tải trước ở nền lúc đang duyệt timeline.
- Không dùng chung kho tạm giữa các video hay giữa các máy.
- Không đổi thông số xuất.

## Điều phải tránh

- Dựng từ một file chép thiếu hoặc khác file trên NAS mà không báo.
- Làm đầy ổ của máy dựng giữa chừng mà không báo trước.
- Chạm vào file trên NAS: app chỉ đọc, không ghi, không xóa, không đổi tên file gốc.

## Số đo (máy này, RTX 5060 + i5-14600KF, ngày 18/12)

Thư viện mẫu (Alps, Bavaria, Iceland: 307 clip, 1,64 giờ, 155 GB):

| Thư mục | GB cho mỗi giờ footage | Tốc độ dữ liệu trung bình |
|---|---|---|
| Alps (nhiều ProRes) | khoảng 136 | 302 Mbps |
| Bavaria | khoảng 81 | 179 Mbps |
| Iceland | khoảng 54 | 122 Mbps |

Chép 5 file gốc (5,6 GB) từ `W:` (`\\172.10.20.136\Team_Trung`) về ổ máy: 73–113 MB/s.
Với tốc độ đó, một giờ footage mất khoảng 15–30 phút để chép. (Lần đo ngày 05/12 chỉ được
14–28 MB/s mỗi máy; tốc độ thật phụ thuộc lúc NAS bận.)

Dựng thử từng loại file gốc qua đúng chuỗi của app (Vulkan, libplacebo, hevc_vulkan,
xuất 4K 29,97 fps):

| File gốc | Giải mã | Tốc độ xuất |
|---|---|---|
| H.264 8-bit (376 Mbps, 59,94 fps) | GPU | khoảng 133 fps |
| H.264 8-bit rộng 4096 | GPU | khoảng 145 fps |
| H.264 10-bit | GPU từ chối, CPU 1 luồng (như lệnh hiện nay) | 35 fps |
| H.264 10-bit | CPU đủ luồng | khoảng 68 fps |
| ProRes 422 10-bit (1,13 Gbps, 60 fps) | CPU 1 luồng (như lệnh hiện nay) | 8,8 fps |
| ProRes 422 10-bit | CPU đủ luồng | khoảng 63 fps |
| ProRes 4444 10-bit (1,24 Gbps, 60 fps) | CPU đủ luồng | khoảng 47 fps |

Chuyển cảnh mờ giữa một clip ProRes (CPU) và một clip H.264 (GPU) trong cùng một lệnh chạy
được. Bản clone trước đây cho khoảng 200 fps, nên video nhiều ProRes sẽ dựng chậm hơn rõ
(khoảng 1,5–2 lần thời gian thực thay vì 6–7 lần).

## Các cách đã cân nhắc

1. **Chép về máy rồi dựng (anh Trung chọn).** Mỗi clip tải một lần dù video lặp footage
   3 hay 12 lượt; dựng không phụ thuộc NAS. Cần ổ trống ở máy dựng.
2. **Đọc thẳng trên NAS lúc dựng.** Không cần ổ trống, nhưng mỗi lượt trộn đọc lại toàn
   bộ footage qua mạng và rớt mạng là hỏng đoạn đang dựng.
3. **Giữ bản clone nhưng nén chất lượng cao hơn.** Vẫn là hai lần nén, vẫn phải chờ máy
   chủ. Trái với yêu cầu.

## Thiết kế

### Máy chủ

- Chỉ còn ba việc: quét thư viện, chấm điểm, gửi danh mục clip. Bước "tạo bản clone" bị
  bỏ khỏi app và khỏi nút chạy; lệnh `clone` bị bỏ khỏi dòng lệnh.
- Chấm điểm đọc file gốc trên NAS (trước đây đọc bản clone). Mỗi clip chỉ đọc vài khung
  hình nên bước này nhẹ: bỏ giới hạn tốc độ đọc NAS và tùy chọn "chỉ chạy ban đêm" (chúng
  sinh ra cho việc clone).
- Bảng tình trạng hiện: tổng số clip, đã chấm điểm, chờ chấm điểm. Các cột về clone bị bỏ.
- Thư mục dữ liệu của máy chủ giữ nguyên chỗ cũ (`shared`, `cache`); `clones` không còn
  được ghi vào. Khóa `clone_root` trong `config.toml` vẫn được đọc như cũ (hai app suy ra
  thư mục dữ liệu từ nó), để cài đặt hiện có không phải làm lại.
- Quét: clip không còn trên NAS bị bỏ khỏi danh mục, dù trước đó đã có bản clone hay chưa
  (hiện nay clip đã clone được giữ lại).

### Danh mục clip

- Clip dùng được cho timeline khi đã quét và chấm điểm (trước đây: phải có thêm bản
  clone). Điều kiện "đã chấm điểm" giữ nguyên như code hiện nay, vì điểm và số đo màu của
  clip dùng để xếp và cân màu; máy chủ chấm ngay sau khi quét trong cùng một lượt chạy.
- Hai cột `clone_rel`, `clone_failed` ở lại trong file danh mục để file cũ vẫn mở được,
  nhưng bản mới không dùng tới.
- Timeline đã lưu từ bản cũ mở được bình thường: mỗi clip đã có sẵn đường dẫn file gốc.
- Máy chủ và các máy dựng phải cùng lên bản mới. Máy dựng bản cũ đọc danh mục của máy chủ
  bản mới sẽ không lỗi nhưng không thấy clip mới (vì chúng không có bản clone).

### Máy dựng: đường dẫn

- **Thư mục footage trên NAS.** Máy chủ ghi đường dẫn theo ổ của nó (ví dụ `Y:\4K Piano`)
  còn máy dựng có thể thấy NAS ở ổ khác (`W:\4K Piano`). Phần Cài đặt của máy dựng có ô
  "Thư mục footage trên NAS". Khi ô này có giá trị, mọi đường dẫn bắt đầu bằng thư mục máy
  chủ đã gửi được đổi phần đầu sang thư mục này, kể cả đường dẫn của các kho con (ví dụ
  `Y:\4K Piano\Bavaria\...` thành `W:\4K Piano\Bavaria\...`) và đường dẫn trong timeline
  đã lưu. Đường dẫn không nằm dưới thư mục đó được giữ nguyên. Để trống thì dùng đúng
  đường dẫn máy chủ đã gửi. (Hiện nay giá trị của máy chủ thắng giá trị của máy dựng;
  bản mới đảo lại.)
- Cùng phép đổi này áp cho file XML xuất sang Premiere và cho việc nhập XML, để Premiere
  trên máy dựng mở được file gốc.
- **Thư mục chứa nguồn tạm.** Ô mới trong Cài đặt, mặc định là `_nguon-tam` trong thư mục
  xuất video. Mỗi video có một thư mục con riêng theo tên video. Thư mục này không được
  hiện trong danh sách video của app.

### Máy dựng: bước "Tải nguồn"

Chạy khi bấm "Dựng video", trước khi dựng, sau khi timeline đã chốt.

1. Lập danh sách các file gốc khác nhau mà timeline dùng (clip lặp qua nhiều lượt chỉ
   tính một lần).
2. Kiểm tra trước khi chép: NAS truy cập được; mọi file còn đó; đủ chỗ trên đĩa. Chỗ cần
   có = phần nguồn còn phải chép + chỗ mà bước dựng vốn đòi (hiện là 2,2 lần dung lượng
   video xuất, vì các đoạn và file cuối nằm cạnh nhau) + 10 GB dự phòng, tính riêng cho
   từng ổ khi nguồn tạm và video xuất nằm ở hai ổ khác nhau. Thiếu thì dừng ngay, trước
   khi chép, và nói rõ cần bao nhiêu GB, còn bao nhiêu GB, hoặc file nào không thấy.
3. Chép từng file sang tên tạm rồi mới đổi sang tên thật khi chép xong. File được coi là
   đã có khi bản ở máy cùng kích thước với file trên NAS; file như vậy được bỏ qua, nên
   bấm dựng lại sau khi bị ngắt thì chỉ chép phần còn thiếu.
4. File trên NAS có kích thước khác với số ghi trong danh mục clip của máy dựng lúc bấm
   dựng: dừng và báo tên file, kèm lời nhắc quét lại ở máy chủ rồi lập lại timeline. Clip
   của một timeline cũ không còn trong danh mục thì bỏ qua phép so này và vẫn chép, miễn
   file còn trên NAS.
5. Màn hình hiện: đã chép bao nhiêu GB trên tổng số, tốc độ, thời gian còn lại ước tính.
   Nút hủy dừng được giữa chừng; file đang chép dở bị xóa, file đã xong được giữ.
6. NAS mất kết nối giữa chừng: dừng với thông báo rõ, giữ các file đã xong.

### Dựng

- Mọi bước đọc hình (dựng, tự kiểm tra màu, đoạn tham chiếu VMAF) đọc bản chép ở máy,
  không đọc NAS và không đọc clone.
- Chọn cách giải mã theo từng file, dựa vào thông tin đọc từ chính bản chép: chỉ H.264
  8-bit 4:2:0 và HEVC 4:2:0 (8 hoặc 10-bit) giải mã bằng GPU như hiện nay; mọi loại khác
  (ProRes, H.264 10-bit, mọi file 4:2:2 hoặc 4:4:4, codec khác) giải mã bằng CPU với đủ số
  luồng. Đường Vulkan hiện ép 1 luồng cho mọi đầu vào, nên ProRes chỉ đạt 6–9 fps; phải bỏ
  ép luồng cho các đầu vào giải mã bằng CPU.
- Một đoạn dựng lỗi vì GPU không giải mã được file nào đó (ví dụ trên card khác): dựng
  lại đoạn ấy với mọi đầu vào giải mã bằng CPU, rồi mới báo lỗi nếu vẫn hỏng.
- Cả hai đường dựng (Vulkan và đường dự phòng CUDA + CPU) đều phải nhận được đầu vào giải
  mã bằng CPU. Trên đường dự phòng, chuỗi hiện tại bắt đầu bằng khung hình CUDA và coi mọi
  nguồn là dải màu hẹp; với đầu vào CPU phải đưa khung hình vào đúng chuỗi đó và lấy dải
  màu (hẹp hay đủ) từ chính file.
- Kết quả hình phải giữ nguyên: màu, cắt khung 16:9, đổi tốc độ khung hình, LUT.
- Phép thử chọn đường dựng (thử giải mã clip đầu) phải dùng một clip thuộc loại GPU giải
  mã được; video toàn clip CPU thì chỉ thử phần lọc và nén.
- Số clip tối đa trong một đoạn (hiện 4) được đo với bản clone; phải đo lại với 4 clip
  H.264 376 Mbps và với 4 clip ProRes cùng lúc, và hạ xuống nếu hết bộ nhớ GPU hay RAM.
- Tăng số phiên bản của các đoạn đã dựng, để đoạn dựng từ bản clone không bị dùng lại.

### Sau khi dựng

- (Đến 0.13.3) Báo cáo kiểm tra ĐẠT: app xóa thư mục nguồn tạm của video đó; không đạt,
  lỗi hoặc bị hủy thì giữ nguyên.
- **Từ 0.13.4 (anh yêu cầu 2026-12-22: video kế tiếp dùng lại nguồn thì không tải lại):**
  nguồn tạm nằm trong một kho dùng chung `<thư mục nguồn tạm>/dung-chung/`, tên file là mã
  clip, và được giữ lại sau khi video ĐẠT. Trước mỗi lần tải, nếu ổ thiếu chỗ (tính cả dự
  phòng 10 GB và chỗ cho video xuất) app xóa các bản ít dùng nhất (theo thời điểm dùng gần
  nhất ghi trên biên nhận) cho đến khi đủ; clip của chính video đang dựng không bao giờ bị
  xóa; thiếu nữa mới báo lỗi như cũ. Thư mục riêng của video mà bản cũ để lại (dựng dở) được
  dời vào kho ở lần dựng kế tiếp của video đó. App vẫn chỉ xóa file có biên nhận của mình
  (và file `.hm-*.part` bỏ dở quá 1 giờ), không bao giờ xóa gì khác trong thư mục.

### Màn hình duyệt

- Ảnh nhỏ của clip và nút mở clip để xem: lấy từ bản chép ở máy nếu đã có, không thì đọc
  thẳng file gốc trên NAS (chỉ đọc một khung hình hoặc mở file bằng trình phát).
- NAS không truy cập được lúc duyệt: ảnh nhỏ để trống, phần còn lại của màn hình vẫn dùng
  được.

### Premiere

- File XML xuất ra vốn đã trỏ tới file gốc: không đổi.
- Nhập XML: bỏ điều kiện "clip phải có bản clone"; chỉ cần clip có trong danh mục.

### Chữ trong app và hướng dẫn

- Mọi chữ "clone", "máy chủ clone", "bản clone" trong màn hình, thông báo lỗi và
  `HUONG-DAN.txt` được viết lại theo cách làm mới (ví dụ "Không đọc được file nguồn").
- `HUONG-DAN.txt` của hai gói thêm mục: bước Tải nguồn, dung lượng ổ cần có, tốc độ dựng
  với ProRes.

## Phần em tự quyết (anh sửa nếu khác ý)

- ~~Xóa nguồn tạm ngay khi video ĐẠT.~~ Bỏ từ 0.13.4: giữ lại trong kho dùng chung, xóa
  bản ít dùng nhất khi ổ cần chỗ (xem "Sau khi dựng").
- Dự phòng ổ đĩa 10 GB.
- Tải nguồn khi bấm "Dựng video" chứ không phải lúc lập timeline, vì duyệt xong danh sách
  clip mới chốt.
- Giữ ứng dụng Máy chủ (quét và chấm điểm vẫn cần một máy làm cho cả nhóm).
- Clip vẫn phải được chấm điểm mới dùng được; bỏ giới hạn đọc NAS và "chỉ chạy ban đêm".
- Ô "Thư mục footage trên NAS" của máy dựng thắng đường dẫn máy chủ gửi, áp cả cho XML.
- Chỗ trống cần có tính theo yêu cầu thật của bước dựng (2,2 lần video xuất), không phải
  con số 18 GB mỗi giờ.
- GPU giải mã lỗi thì đoạn đó tự dựng lại bằng CPU.
- Mọi máy phải cùng lên bản 0.7.0; không hỗ trợ máy dựng bản cũ với máy chủ bản mới.

## Để người làm quyết

- Tên file trong thư mục nguồn tạm (nên ngắn, theo mã clip, để tránh đường dẫn quá dài).
- Cách đổi tên các trường `clone_*` trong code.
- Cách chia việc và thứ tự làm.

## Chưa kiểm chứng

- RTX 3060 và các máy dựng khác (tốc độ giải mã ProRes phụ thuộc CPU của từng máy).
- Tốc độ chép khi nhiều máy cùng tải từ NAS một lúc.
- File `.mxf` gốc (thư viện mẫu không có file nào).
