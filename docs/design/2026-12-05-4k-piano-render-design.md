# Thiết kế: Tool dựng & render tự động cho kênh 4K Piano

Ngày: 2026-12-05 · Trạng thái: **ĐÃ DUYỆT** (anh Trung, 2026-12-05)

Ký hiệu: **[Anh chốt]** = anh Trung đã quyết. **[Đề xuất]** = Claude điền mặc định, anh sửa được.

---

## 1. Mục đích và lý do

Team của anh Trung làm video dài cho kênh **4K Piano**: flycam/phong cảnh 4K (Thụy Sĩ, Nhật, Mỹ, Canada…) nền nhạc piano, mỗi video **tối thiểu 3 giờ**.

Tool hiện tại (EditAutoPremiere, mua ngoài) dựng qua Premiere + Media Encoder: phần dựng trong Premiere hay lỗi, tự bấm chuột đóng popup nên dễ vỡ, và render chậm. Cần một tool **tự viết, thuộc quyền của anh**, để **nhân sự** dùng hằng ngày trên máy RTX 3060 / 5060, với mục tiêu số một là **render nhanh nhất có thể** mà vẫn đạt chất lượng và màu mà kênh cần.

## 2. Mục tiêu

1. Nhân sự chọn chủ đề → tool tự chọn clip, sắp xếp, áp màu, ghép nhạc → xuất **MP4 4K ≥ 3 giờ** không cần thao tác giữa chừng. **[Anh chốt]**
2. **Không lặp hình** trong một video. Chủ đề ít hình thì gom các thư mục cùng vùng. **[Anh chốt]**
3. **15 phút đầu** là những clip đẹp nhất và hợp chủ đề nhất: máy chấm trước, người chốt. **[Anh chốt]**
4. **Áp LUT màu** cho mỗi video, chọn LUT theo video. **[Anh chốt]**
5. Render trên GPU, mục tiêu **≤ 35 phút cho video 3 giờ trên 5060** (đã đo được khoảng 207 khung/s cho bước render thuần, xem §7).
6. Xuất kèm **file timeline XML** để mở lại trong Premiere khi cần sửa tay. **[Anh chốt: phương án C]**

## 3. Ngoài phạm vi (non-goals)

- Không dựng/xuất qua Premiere hay Media Encoder. Premiere chỉ là nơi mở file XML khi cần.
- Không tự upload YouTube, không viết tiêu đề/mô tả (có thể làm sau).
- Không sao chép code, plugin hay license của EditAutoPremiere.
- Không có hệ thống license/khoá máy (tool nội bộ). **[Đề xuất]**

## 4. Điều làm dự án thất bại dù tool vẫn chạy (anti-goals)

- Video có đoạn **lặp hình** hoặc **khung đen/giật** ở chỗ nối.
- **Màu sai** so với LUT, hoặc màu giữa các clip lệch nhau rõ.
- 15 phút đầu có clip xấu hoặc lạc chủ đề.
- Tool làm **nghẽn NAS** của cả công ty (3 team đang dùng chung).
- Nhân sự phải hiểu kỹ thuật mới dùng được.

## 5. Ràng buộc đã đo được

| Hạng mục | Thực tế |
|---|---|
| Kho nguồn | `\\172.10.10.3\Team_Trung\4K Piano` (map ổ `Y:`), khoảng 80 thư mục chủ đề, khoảng 8.800 clip, trung bình khoảng 18 giây/clip, tổng khoảng 44 giờ hình |
| Định dạng nguồn | H.264 4K (63–225 Mbps) và ProRes 422 10-bit (khoảng 434 Mbps). Có rác: `.crdownload`, `.prproj`, thư mục auto-save |
| Màu & fps (mẫu 129 clip) | **Toàn bộ SDR**: đa số Rec.709, một số thiếu nhãn màu, khoảng 3 % gắn nhãn P3. **Không thấy clip Log/HDR**. fps rất đa dạng: 23,976 / 25 / 29,97 / 30 / 59,94 |
| Độ dài clip (mẫu) | trung bình khoảng 21 s, dài nhất 50 s, không clip nào > 60 s |
| NAS | Synology 8 HDD RAID 6, **đầy 97 % (còn 3,2 TB)**, Bond 2×1 GbE dùng chung cho khoảng 93 kết nối. Mỗi máy đọc được 14–28 MB/s |
| Máy render | RTX 5060 8 GB / RTX 3060, i5-14600KF (máy đo), Windows 10/11 |
| ffmpeg | Cần bản **full** (có libplacebo). Đã thử gyan.dev 9.1 full |

## 6. Các phương án đã cân nhắc

| | Mô tả | Được | Mất |
|---|---|---|---|
| A | Premiere + plugin + AME (như tool cũ) | Có timeline chỉnh tay | Chậm nhất, cần license Premiere mỗi máy, tự bấm popup dễ vỡ |
| B | Chỉ ffmpeg + GPU | Nhanh, ổn định | Không có timeline để sửa |
| **C** | Lõi ffmpeg + GPU như B, **xuất thêm XML timeline** cho Premiere | Nhanh như B, vẫn sửa tay được khi cần | Phải viết thêm phần xuất XML |

**Đã chọn C** (anh Trung duyệt).

## 7. Thiết kế

### 7.1 Kho "clone nhẹ" (mezzanine)

- Mỗi clip gốc được chuyển **một lần** sang **HEVC 4K 10-bit, khoảng 60 Mbps, giữ nguyên fps gốc, không âm thanh**. Toàn kho khoảng 1,2 TB. GPU giải mã được, vẫn giữ 10-bit để LUT không vỡ màu. Bitrate cao hơn video xuất (40 Mbps) để tránh mất chất lượng qua hai lần nén. **[Đề xuất]**
- Kiểm tra chất lượng clone tự động: so PSNR với bản gốc, ngưỡng ≥ 37,5 dB. *(Điều chỉnh khi triển khai, 2026-12-05: đo trên clip ProRes 4K thật cho thấy muốn đạt 40 dB cần khoảng 146 Mbps, vượt khả năng mạng khi 15 máy cùng đọc. Clone dùng chất lượng cố định CQ 20, trần 80 Mbps, trung bình khoảng 66 Mbps, đo được ProRes 38,1 dB và H.264 43,3 dB. Video xuất 40 Mbps nên chất lượng clone cao hơn mức này không nhìn thấy được.)* *(Điều chỉnh lần hai, 2026-12-06, sau khi chạy trên thư mục thật "germany autumn": ngưỡng hạ xuống 28 dB và cách đo được sửa cho khớp từng khung hình. Cách đo cũ ghép lệch một khung nên loại oan 15/48 clip; ngoài ra cảnh nhiều chi tiết (rừng lá) cho clone 33–36 dB nhưng VMAF 97–100, tức hình rất tốt. Ngưỡng giờ chỉ để bắt bản clone hỏng, vốn đo ra 18–25 dB.)*
- **Vị trí kho clone: một "máy chủ clone" riêng.** **[Anh chốt]** Máy này luôn bật và làm 3 việc:
  1. **Đọc NAS một lần duy nhất:** quét kho gốc, tạo bản clone bằng GPU của nó. Việc đọc NAS chạy ban đêm, có giới hạn tốc độ.
  2. **Phát kho clone qua thư mục chia sẻ (SMB, chỉ đọc), mạng 10 GbE.** Các máy render **đọc bản clone trực tiếp từ máy chủ khi render**, không cần SSD riêng. **[Anh chốt]** Các máy render **không bao giờ đọc NAS** để lấy hình.
     - Tải đã tính: mỗi máy render đọc khoảng 52 MB/s. 15 máy cùng lúc cần khoảng 780 MB/s, mạng 10 GbE cho khoảng 1.100 MB/s.
     - Tuỳ chọn: máy nào có SSD trống thì tool cache các clip của video đang làm về SSD đó trước khi render, giảm tải cho máy chủ.
     - Tool tự đo tốc độ đọc từ máy chủ trước khi render. Nếu quá chậm (máy chủ quá tải hoặc mạng nghẽn), tool hiện cảnh báo và ước tính lại thời gian.
  3. **Giữ dữ liệu dùng chung:** điểm chấm, sao, cờ loại, lịch sử clip đã dùng. Thay cho thư mục `ratings/` trên NAS ở §7.2, vẫn theo kiểu mỗi máy một file.
- **Nếu máy chủ clone tắt, mọi máy render dừng** (trừ video đã cache sẵn). Để giảm rủi ro:
  - Giữ một bản sao kho clone trên ổ thứ hai.
  - Tool báo lỗi rõ "không kết nối được máy chủ clone".
  - Video đang render dở sẽ tiếp tục từ đoạn đang làm khi máy chủ có lại.
  - Kho clone luôn tạo lại được từ kho gốc trên NAS.
- Clip mới thêm vào NAS được máy chủ phát hiện ở lần quét kế tiếp (mặc định mỗi đêm), rồi clone và phát cho các máy.

### 7.2 Quét và chấm điểm clip (chạy một lần cho mỗi clip, lưu lại)

Với mỗi clip:
1. **Thông số:** độ dài, fps, độ phân giải, codec, bitrate.
2. **Chất lượng kỹ thuật:** lấy khoảng 8 khung mẫu, đo độ nét, nhiễu, phơi sáng (quá tối/cháy sáng), độ rung giữa các khung, khung đen/trắng. Gộp thành **điểm kỹ thuật 0–100**.
3. **Độ đẹp và nội dung:** mô hình CLIP (open_clip, chạy local trên GPU) cho mỗi khung mẫu một vector. Từ đó tính **điểm thẩm mỹ** và lưu vector để so với mô tả chủ đề lúc lập kế hoạch.
4. **Tên file** (vd `aerial-journey-toward-the-iconic-the-matterhorn…`) được tách thành từ khoá.
5. **Đánh giá của người:** sao 1–5 và cờ "loại bỏ", lưu chung cho cả team.

Lưu trữ: mỗi máy một file SQLite local cho cache. Dữ liệu **dùng chung** (điểm, sao, cờ loại, lịch sử dùng) nằm trên **máy chủ clone**, **mỗi máy ghi một file riêng** (`shared/<tên-máy>.jsonl`), tool gộp lại khi đọc, nên không bao giờ hai máy ghi trùng một file. Điểm kỹ thuật và vector CLIP do máy chủ clone tính một lần rồi phát kèm kho clone, các máy render không phải tính lại. **[Đề xuất]**

### 7.3 Lập kế hoạch một video

Đầu vào nhân sự nhập:
- Tên video.
- **Chủ đề:** chọn thư mục chính, kèm câu mô tả ngắn (vd "Thụy Sĩ mùa thu, hồ, núi tuyết, bình yên").
- Thời lượng (mặc định 3:00:00).
- LUT.
- Thư mục nhạc.

Tool tự làm:
1. **Gom nguồn:** thư mục chính, cộng các thư mục cùng vùng nếu không đủ hình. Tool gợi ý dựa trên độ giống CLIP giữa các thư mục, nhân sự tick chọn. **[Đề xuất]**
2. Loại clip bị cờ loại, clip quá ngắn (< 4 s), và clip điểm kỹ thuật dưới ngưỡng.
3. **Điểm tổng** = kỹ thuật × thẩm mỹ × độ khớp chủ đề × hệ số sao × **hệ số "lâu chưa dùng"**. Trọng số mặc định ghi trong file cấu hình, chỉnh được.
   - **Dùng lại giữa các video:** một clip **được phép** xuất hiện ở nhiều video khác nhau, nhưng **trong một video thì không bao giờ lặp**. **[Anh chốt]**
   - Clip vừa dùng trong các video gần đây (theo lịch sử chung của cả team) bị giảm điểm, giảm dần theo thời gian. Như vậy các video liên tiếp trông khác nhau. **[Đề xuất]**
4. **15 phút đầu:** lấy các clip điểm cao nhất, xếp sao cho cảnh liền nhau không quá giống nhau (tránh hai clip cùng góc máy đứng cạnh nhau).
5. **Phần còn lại:** chọn tiếp các clip điểm cao nhất cho tới khi **đủ đúng thời lượng yêu cầu**. Nếu kho dư hình thì video vẫn chỉ dài đúng thời lượng, không kéo dài ra. Mỗi clip dùng **đúng một lần, nguyên clip** (clip dài nhất khoảng 50 s nên không cần chia nhỏ). Thứ tự xen kẽ đa dạng theo độ giống CLIP, không xếp theo tên file. **[Đề xuất]**
6. Nếu tổng hình vẫn < thời lượng yêu cầu: **báo cho nhân sự trước khi render**, kèm số phút còn thiếu và gợi ý thêm thư mục. **Không tự lặp.**
7. Mỗi clip cắt bỏ 0,5 s đầu và 0,5 s cuối (thường bị rung khi bắt đầu/dừng quay). Chuyển cảnh **dissolve 1 s**. **[Đề xuất]**
8. **FPS xuất:** chọn theo fps chiếm đa số trong các clip đã chọn. Clip khác fps được đổi về fps đó (59,94 → 29,97 bỏ bớt khung; các tỉ lệ lẻ như 25 → 29,97 dùng nội suy khung). Ưu tiên chọn clip cùng fps với video khi điểm ngang nhau. **[Đề xuất]**

**Lưu trạng thái:** dự án và hàng đợi lưu **trên từng máy**. Riêng **lịch sử clip đã dùng trong video nào** được ghi lên NAS theo kiểu mỗi máy một file như §7.2, để cả team cùng thấy. **[Đề xuất]**

**Màn duyệt kế hoạch:** dải ảnh thu nhỏ của 15 phút đầu. Nhân sự kéo thả đổi thứ tự, bấm đổi clip (tool gợi ý clip thay thế), chấm sao. Phần còn lại chỉ hiện tóm tắt. Bấm **Render** để xếp vào hàng đợi.

### 7.4 Âm nhạc

- Nhạc nằm **trong thư mục riêng trên máy của mỗi nhân sự**. Nhân sự chọn thư mục đó khi tạo video, và tool nhớ thư mục lần trước. **[Anh chốt]**
- Định dạng: mp3/wav/flac/m4a. Các mục dưới đây là **[Đề xuất]**:
- Tool xếp bài cho đủ thời lượng video, **không lặp bài** nếu đủ bài. Thiếu bài thì báo.
- Mỗi bài được đo độ lớn, cân về **−14 LUFS**, true peak ≤ −1 dBTP. Nối bài bằng **crossfade 3 s**. Fade in 2 s ở đầu video, fade out 5 s ở cuối.
- Âm thanh xuất: AAC 320 kbps, 48 kHz, stereo.
- Hình không cắt theo nhịp nhạc.

### 7.5 Pipeline render (đã đo trên 5060)

```
clip clone (HEVC 10-bit, đọc từ máy chủ clone qua 10 GbE, hoặc từ cache SSD nếu có)
  → giải mã Vulkan (GPU)
  → libplacebo: chuẩn hoá màu từng clip + LUT (lut_type=normalized) + đổi fps nếu cần + dissolve
  → mã hoá hevc_vulkan, Main10, 4K, VBR khoảng 40 Mbps (tối đa 45)
  → ghép nhạc → MP4
```

- **"Chuẩn hoá màu từng clip"** gồm hai bước. **[Đề xuất]**
  1. Đưa mọi clip về Rec.709 (clip thiếu nhãn coi là Rec.709, clip P3 được chuyển gam màu sang 709).
  2. Cân nhẹ độ sáng và cân bằng trắng của từng clip về mức trung bình của video, có giới hạn biên độ, để các clip không lệch nhau rõ.
  
  LUT áp **sau** bước này, với giả định LUT của kênh nhận đầu vào Rec.709 và xuất Rec.709 SDR trong file 10-bit.
- **Video xuất: 4K (3840×2160), HEVC 10-bit, VBR mục tiêu 40 Mbps, tối đa 45 Mbps (khoảng 35–45).** **[Anh chốt]** Video 3 giờ nặng khoảng 54 GB.
  - Chất lượng được kiểm tra bằng VMAF trên đoạn mẫu, mục tiêu ≥ 95 so với bản clone.
- **Bắt buộc mọi khung hình đi qua libplacebo.** Đã phát hiện màu bị ngả nhẹ nếu chuyển thẳng từ giải mã sang mã hoá Vulkan mà không qua bộ lọc.
- **Chia video thành đoạn khoảng 10 phút**, render từng đoạn rồi nối bằng stream copy. Lợi ích:
  - Lỗi giữa chừng chỉ phải render lại một đoạn (tiếp tục được).
  - Có tiến độ rõ ràng.
  - Mỗi lệnh ffmpeg ngắn, dễ kiểm soát.
  - Chỗ nối giữa các đoạn được đặt tại điểm cắt cứng (không phải giữa một dissolve), để nối không lộ.
- **Dự phòng:** máy không chạy được Vulkan (driver cũ, 3060 lỗi) tự chuyển sang giải mã CUDA → LUT bằng CPU (`lut3d`) → NVENC. Chậm hơn khoảng 4 lần nhưng vẫn ra kết quả đúng. Tool cảnh báo nhân sự.
- **Kiểm tra cuối (bắt buộc):**
  - Thời lượng đúng (±1 s).
  - Không có khung đen > 0,5 s.
  - Số khung khớp kế hoạch.
  - Chỉ số màu (U/V trung bình) của 5 khung mẫu khớp với ảnh tham chiếu render bằng CPU.
  - Ghi báo cáo đạt/không đạt cạnh file video.
- Một máy chạy **một video tại một thời điểm**, vì bộ mã hoá GPU là nút thắt. Các video khác chờ trong hàng đợi.

### 7.6 Xuất timeline cho Premiere

Mỗi video kèm một file **FCP7 XML (xmeml)**:
- Timeline 4K đúng fps, trỏ tới **file gốc trên NAS** (không phải bản clone), đúng điểm in/out, có dissolve và track nhạc.
- LUT **không** nằm trong XML. Ghi tên LUT vào ghi chú để người sửa tự áp Lumetri.

Premiere import qua File → Import. Kiểm thử với Premiere Pro bản hiện hành.

### 7.7 Ứng dụng cho nhân sự

Ứng dụng desktop Windows (**Python + PySide6**, đóng gói thành một thư mục chạy được, kèm ffmpeg full), tiếng Việt, gồm 4 màn hình: **[Đề xuất]**

1. **Dự án:** danh sách video đang làm và đã xong, nút tạo mới.
2. **Tạo / duyệt kế hoạch:** nhập thông số theo §7.3, xem 15 phút đầu.
3. **Hàng đợi render:** tiến độ theo đoạn, thời gian còn lại, dừng/tiếp tục, mở thư mục kết quả.
4. **Kho nguồn:** trạng thái quét, clone, đồng bộ; xem clip theo thư mục; chấm sao, loại clip.

Thư mục xuất mặc định: `D:\Video Done\<tên video>\` gồm MP4, XML và báo cáo. **[Đề xuất]**

Cài đặt máy (đường dẫn kho, SSD, giờ đồng bộ, GPU) có màn hình riêng, nhân sự thường không cần đụng tới.

## 8. Ước tính thời gian

| Việc | 5060 | 3060 |
|---|---|---|
| Render video 3 giờ | khoảng 25–35 phút (đã đo bước chính, cộng ước tính dissolve/nhạc) | chưa đo (dự đoán 40–70 phút) |
| Tạo kho clone lần đầu (trên máy chủ clone) | 1–2 đêm (giới hạn bởi tốc độ đọc NAS) | — |
| Thêm một máy render mới | Không cần đồng bộ, cài tool là chạy | — |
| Chấm điểm toàn kho lần đầu | ước tính vài giờ (CLIP trên GPU) | — |

## 9. Yêu cầu phần cứng

- **Máy render:** không cần SSD riêng. Cần mạng 1 GbE và một ổ còn trống ≥ 150 GB cho file xuất và file tạm (ghi khoảng 35 MB/s, HDD cũng đủ). SSD là tuỳ chọn để cache. **[Anh chốt]**
- **Máy chủ clone:** **[Anh chốt: 10 GbE]**
  - PC luôn bật, GPU NVIDIA (3060 là đủ) để tạo clone và chấm điểm.
  - **SSD NVMe PCIe 4.0 4 TB** chứa kho clone (khoảng 1,2 TB, còn chỗ cho kho lớn dần), cộng **một ổ thứ hai ≥ 2 TB** (HDD được) giữ bản sao dự phòng.
  - **Card mạng 10 GbE**, cắm vào **cổng 10G của switch**.
  - **Mạng hiện có (ảnh anh Trung gửi 2026-12-05):**
    - Switch lõi 8 cổng SFP+ 10G, 7 cổng đang chạy 10G, **còn trống 1 cổng**.
    - Cáp quang multimode đi qua hộp phối quang tới các switch 8 cổng của các khu máy, mỗi switch có uplink 10G.
    - Đánh giá: mỗi switch khu máy tối đa 8 máy × 52 MB/s ≈ 3,3 Gbps, dưới mức 10G của uplink, nên **đủ**.
  - **Cách nối máy chủ clone:** đặt cạnh switch lõi, cắm vào **cổng SFP+ trống** bằng cáp DAC ngắn (hoặc module SFP+ SR 850 nm + dây quang LC). Card mạng cần là loại **SFP+ 10G** (vd Intel X520/X710-DA, Mellanox ConnectX-3/4).
  - Windows 10/11, chia sẻ SMB: kho clone chỉ đọc, và một thư mục ghi được cho dữ liệu dùng chung.
- **NAS (khuyến nghị, ngoài tool):**
  - Cắm thêm LAN 3 và LAN 4 vào Bond.
  - Gắn card 10 GbE nếu dòng NAS có khe PCIe.
  - Dọn ổ xuống dưới 90 %.
- Driver NVIDIA mới (đã thử 617.14).

## 10. Câu hỏi còn mở

Đã được anh Trung trả lời ngày 2026-12-05 và đưa vào các mục tương ứng:
- Dùng lại clip giữa các video: được; trong một video thì không lặp (§7.3).
- Nhiều nhân sự render, khoảng 15 máy cùng lúc (§7.1, §9).
- Kho clone đặt trên một máy chủ clone riêng, mạng 10 GbE. Máy render đọc trực tiếp, không cần SSD (§7.1, §9).
- Nhạc nằm trong thư mục riêng trên máy mỗi người (§7.4).
- Video xuất 4K, khoảng 35–45 Mbps (§7.5).

Còn lại: **không có câu hỏi chặn**. Các mục **[Đề xuất]** anh có thể sửa khi duyệt.

## 11. Để builder tự quyết

- Cấu trúc code, thư viện con, cách đóng gói.
- Công thức cụ thể của điểm kỹ thuật, ngưỡng loại clip, trọng số mặc định (đưa vào file cấu hình).
- Thuật toán xếp thứ tự đa dạng.
- Chi tiết tham số ffmpeg và libplacebo (giữ nguyên các ràng buộc đã nêu ở §7.5).
- Cách hiển thị tiến độ, log.
- Chiến lược kiểm thử (phải có kiểm thử tự động cho lập kế hoạch, xuất XML, và một video ngắn render đầu-cuối).
