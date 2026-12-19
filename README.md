# Render Video HM

Công cụ tự dựng video piano phong cảnh 4K dài (mặc định 3 giờ) từ thư viện footage trên NAS:
quét thư mục footage → chấm điểm clip → lập timeline → chép file gốc của video về máy →
dựng nhạc nền → dựng 4K bằng GPU → tự kiểm tra → xuất file XML mở lại trong Premiere.

Mỗi máy dựng tự làm tất cả các bước; không có máy chủ. Thư viện footage chỉ được đọc.

Biên tập viên dùng ứng dụng có giao diện (`python -m pianoflow.app.render_app`, đóng gói bằng
`tools/build_portable.py --role render`). Tài liệu này mô tả dòng lệnh bên dưới ứng dụng đó.

## Yêu cầu

- Windows 10/11, Python 3.13 trở lên.
- **ffmpeg bản full build** (có `libplacebo`, `xfade_vulkan`, `hevc_vulkan`, `hevc_nvenc`,
  `libvmaf`, `zscale`), ví dụ bản "full" của gyan.dev. Chép `ffmpeg.exe` và `ffprobe.exe`
  vào một thư mục (mặc định `vendor/ffmpeg`).
- **Card NVIDIA** với driver mới (hỗ trợ Vulkan Video). Nếu GPU/ffmpeg không chạy được
  Vulkan, công cụ tự chuyển sang chế độ CUDA + CPU (chậm hơn).
- Ổ đĩa trống: khoảng 2,2 lần dung lượng video cho thành phẩm (3 giờ ≈ 60 GB × 2,2), cộng
  60–140 GB cho mỗi giờ footage gốc chép về máy trong lúc dựng.

Cài đặt (trong thư mục dự án):

```
python -m venv .venv
.venv\Scripts\pip install -e .
```

Sau đó dùng lệnh `pianoflow` (hoặc `python -m pianoflow`).

## Cấu hình

Sao chép `config.example.toml` thành `config.toml` rồi sửa. Đường dẫn tương đối được tính
từ thư mục chứa file cấu hình.

| Khóa | Ý nghĩa |
|---|---|
| `ffmpeg_dir` | thư mục chứa `ffmpeg.exe`, `ffprobe.exe` |
| `library_root` | thư mục footage gốc trên NAS (chỉ đọc); mỗi thư mục con cấp 1 là một **chủ đề** |
| `cache_db` | file danh mục clip (SQLite) của máy này: file đã quét và điểm đã chấm |
| `output_root` | nơi xuất thành phẩm |
| `source_cache` | (tùy chọn) nơi chép file gốc về trước khi dựng; mặc định `output_root/_nguon-tam` |
| `history_dir` | (tùy chọn) đánh giá sao và lịch sử dùng clip của máy; mặc định `lich-su` cạnh `cache_db` |
| `machine_name` | tên máy (bỏ trống = tên máy tính) |
| `[weights]` | trọng số chọn clip; `min_tech_score` = điểm kỹ thuật tối thiểu |

Mọi lệnh đều nhận `--config ĐƯỜNG_DẪN` (mặc định `config.toml` ở thư mục hiện tại).

## Bốn lệnh

### 1. `scan` — quét thư mục footage

```
pianoflow scan --config config.toml
pianoflow scan --only "Canada" --only "Alps"
```

Đọc mọi file `.mp4/.mov/.mxf` trong `library_root` (bỏ file tải dở, thư mục Auto-Save của
Premiere), ghi vào danh mục. `--only` chỉ quét các thư mục chủ đề đã nêu. Chạy lại bất cứ
lúc nào: file không đổi kích thước và ngày sửa được bỏ qua; file đã xóa khỏi thư mục bị bỏ
khỏi danh mục.

### 2. `score` — chấm điểm kỹ thuật

```
pianoflow score --only "Canada"
```

Chấm độ nét, nhiễu, phơi sáng, rung bằng vài khung hình đọc từ file gốc (khoảng 13 giây mỗi
clip qua NAS), chỉ cho clip chưa có điểm. Clip dưới `min_tech_score` không được chọn vào
video; clip chưa có điểm không dùng được.

### 3. `plan` — lập timeline một video

```
pianoflow plan --name "Thụy Sĩ mùa đông" --topics "Zermatt,Québec" ^
    --theme "núi tuyết yên bình" --duration 3:00:00 --lut "D:\LUT\warm.cube" ^
    --music "D:\Nhac\Piano" -o "D:\KeHoach\thuysi.json"
```

- `--duration` dạng `H:MM:SS` (mặc định `3:00:00`); `--lut` tùy chọn.
- Chọn clip tốt nhất, ưu tiên clip lâu chưa dùng trên máy này. Footage ít hơn thời lượng thì
  video chiếu lại footage theo từng lượt trộn sau phần mở đầu.
- Chỉ dùng clip có độ phân giải từ 3840×2160 trở lên (không phóng to). Clip khác tỉ lệ 16:9
  được cắt giữa thành 16:9 khi dựng, không bao giờ bị kéo giãn.
- `--no-shared` bỏ qua đánh giá và lịch sử dùng clip của máy.
- Nếu footage hoặc nhạc **thiếu**: in cảnh báo và thoát với mã **2**; file kế hoạch vẫn được lưu.

### 4. `render` — dựng video

```
pianoflow render "D:\KeHoach\thuysi.json" --config config.toml
```

Các bước: chép file gốc của video từ NAS về máy (kiểm tra đủ file và đủ chỗ trước khi chép)
→ chọn chế độ GPU (`--backend auto|vulkan|cuda_cpu`) → tự kiểm tra màu GPU so với tham chiếu
CPU (sai lệch quá ngưỡng thì **dừng trước khi dựng**) → dựng nhạc nền → dựng video theo từng
đoạn → kiểm tra thành phẩm (thời lượng, số khung hình, đoạn đen, VMAF) → ghi báo cáo → xuất
XML cho Premiere → ghi lịch sử dùng clip → xóa các file gốc đã chép.

Mã thoát: `0` đạt, `1` lỗi hoặc kiểm tra KHÔNG ĐẠT, `2` thiếu footage/nhạc, `130` dừng bằng Ctrl+C.

## Thành phẩm ở đâu

Trong `output_root\<tên video>\`:

- `<tên video>.mp4` — video 3840×2160 HEVC Main10, nhạc AAC 320 kb/s.
- `<tên video>_baocao.txt` — báo cáo kiểm tra, dòng đầu `KẾT QUẢ: ĐẠT` hoặc `KẾT QUẢ: KHÔNG ĐẠT`.
- `<tên video>.xml` — timeline FCP7 XML trỏ về **file gốc** trên NAS; mở bằng Premiere
  (File → Import). Nếu xuất XML lỗi, video và báo cáo vẫn dùng được.
- `_work\` — các đoạn đang dựng; tự xóa khi kết quả ĐẠT.

## Dựng tiếp sau khi dừng (resume)

Video được dựng thành nhiều đoạn trong `_work\`. Khi bấm **Ctrl+C**, mất mạng tới NAS hay
máy tắt giữa chừng, các file gốc đã chép và các đoạn đã dựng được giữ lại. Chạy lại **đúng
lệnh render đó**: chỉ chép và dựng phần còn lại. Nếu đổi kế hoạch, LUT hoặc chế độ GPU, các
đoạn cũ tự bị bỏ và dựng lại từ đầu.

Khi kết quả KHÔNG ĐẠT, `_work\` và các file gốc đã chép được giữ lại để chạy lại nhanh; lịch
sử dùng clip chỉ được ghi khi kết quả ĐẠT.
