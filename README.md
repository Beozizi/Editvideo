# PianoFlow

Công cụ tự dựng video piano phong cảnh 4K dài (mặc định 3 giờ) từ thư viện footage:
quét thư viện → tạo bản clone HEVC nhẹ → chấm điểm clip → lập kế hoạch video không lặp
clip → dựng nhạc nền → dựng 4K bằng GPU → tự kiểm tra → xuất file XML mở lại trong Premiere.

## Yêu cầu

- Windows 10/11, Python 3.13 trở lên.
- **ffmpeg bản full build** (có `libplacebo`, `xfade_vulkan`, `hevc_vulkan`, `hevc_nvenc`,
  `libvmaf`, `zscale`), ví dụ bản "full" của gyan.dev. Chép `ffmpeg.exe` và `ffprobe.exe`
  vào một thư mục (mặc định `vendor/ffmpeg`).
- **Card NVIDIA** với driver mới (hỗ trợ Vulkan Video). Nếu GPU/ffmpeg không chạy được
  Vulkan, công cụ tự chuyển sang chế độ CUDA + CPU (chậm hơn).
- Ổ đĩa trống cho thành phẩm: khoảng 2,2 lần dung lượng video (3 giờ ≈ 60 GB × 2,2).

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
| `library_root` | thư viện footage gốc (NAS); mỗi thư mục con cấp 1 là một **chủ đề** |
| `clone_root` | nơi lưu bản clone; máy render chỉ đọc từ đây |
| `shared_dir` | thư mục chia sẻ giữa các máy (đánh giá sao, lịch sử dùng clip) |
| `cache_db` | file danh mục clip (SQLite) của máy này |
| `output_root` | nơi xuất thành phẩm |
| `machine_name` | tên máy (bỏ trống = tên máy tính) |
| `nas_read_limit_mbps` | giới hạn tốc độ đọc NAS trung bình khi clone, đơn vị **MB/s** (megabyte/giây, không phải megabit — dù tên khóa có "mbps"); mặc định 20 |
| `[weights]` | trọng số chọn clip; `min_tech_score` = điểm kỹ thuật tối thiểu |

Mọi lệnh đều nhận `--config ĐƯỜNG_DẪN` (mặc định `config.toml` ở thư mục hiện tại).

## Năm lệnh

### 1. `scan` — quét thư viện

```
pianoflow scan --config config.toml
```

Đọc mọi file `.mp4/.mov/.mxf` trong `library_root` (bỏ file tải dở, thư mục Auto-Save của
Premiere), ghi vào danh mục. Chạy lại bất cứ lúc nào: file không đổi được bỏ qua.

### 2. `clone` — tạo bản clone nhẹ

```
pianoflow clone --config config.toml
pianoflow clone --config config.toml --night-only --limit 200
```

Mã hóa mỗi clip mới sang HEVC Main10 4K (GPU), kiểm tra chất lượng (PSNR), giữ tốc độ đọc
NAS dưới giới hạn. `--night-only` chỉ chạy trong khung giờ đêm (22h–7h), `--limit N` dừng
sau N clip. Clip lỗi được ghi lại và bỏ qua, không làm dừng cả lô.

### 3. `score` — chấm điểm kỹ thuật

```
pianoflow score --config config.toml
```

Chấm độ nét, nhiễu, phơi sáng, rung trên bản clone. Clip dưới `min_tech_score` không được
chọn vào video.

### 4. `plan` — lập kế hoạch một video

```
pianoflow plan --config config.toml --name "Thụy Sĩ mùa đông" --topics "Zermatt,Québec" ^
    --theme "núi tuyết yên bình" --duration 3:00:00 --lut "D:\LUT\warm.cube" ^
    --music "D:\Nhac\Piano" -o "D:\KeHoach\thuysi.json"
```

- `--duration` dạng `H:MM:SS` (mặc định `3:00:00`); `--lut` tùy chọn.
- Chọn clip tốt nhất, **không lặp clip** trong một video, ưu tiên clip lâu chưa dùng.
- In số clip, số clip phần mở đầu, tổng thời lượng, fps.
- Cần truy cập được `shared_dir` (đánh giá và lịch sử dùng clip của cả nhóm); nếu không,
  lệnh dừng với mã **1**. `--no-shared` vẫn lập kế hoạch nhưng **bỏ qua** đánh giá/loại clip
  và lịch sử dùng — chỉ dùng khi chắc chắn.
- Nếu footage hoặc nhạc **thiếu** so với thời lượng yêu cầu: in cảnh báo có chữ "thiếu" và
  thoát với mã **2**; file kế hoạch vẫn được lưu để xem. Thêm footage/chủ đề/nhạc hoặc giảm
  thời lượng rồi chạy lại.

### 5. `render` — dựng video

```
pianoflow render "D:\KeHoach\thuysi.json" --config config.toml
```

Các bước: chọn chế độ GPU (`--backend auto|vulkan|cuda_cpu`, mặc định tự chọn) → tự kiểm tra
màu GPU so với tham chiếu CPU (sai lệch quá ngưỡng thì **dừng trước khi dựng**) → dựng nhạc
nền → dựng video theo từng đoạn → kiểm tra thành phẩm (thời lượng, số khung hình, đoạn đen,
VMAF) → ghi báo cáo → xuất XML cho Premiere → ghi lịch sử dùng clip.

Kế hoạch thiếu footage sẽ bị từ chối; thêm `--allow-short` để vẫn dựng bản ngắn hơn
(footage không bao giờ bị lặp).

Mã thoát: `0` đạt, `1` lỗi hoặc kiểm tra KHÔNG ĐẠT, `2` thiếu footage/nhạc, `130` dừng bằng Ctrl+C.

## Thành phẩm ở đâu

Trong `output_root\<tên video>\`:

- `<tên video>.mp4` — video 3840×2160 HEVC Main10, nhạc AAC 320 kb/s.
- `<tên video>_baocao.txt` — báo cáo kiểm tra, dòng đầu `KẾT QUẢ: ĐẠT` hoặc `KẾT QUẢ: KHÔNG ĐẠT`.
- `<tên video>.xml` — timeline FCP7 XML trỏ về **file gốc** trên NAS; mở bằng Premiere
  (File → Import). Nếu xuất XML lỗi, video và báo cáo vẫn dùng được.
- `_work\` — các đoạn đang dựng; tự xóa khi kết quả ĐẠT.

## Dựng tiếp sau khi dừng (resume)

Video được dựng thành nhiều đoạn trong `_work\`. Khi bấm **Ctrl+C**, mất mạng tới máy chủ
clone hay máy tắt giữa chừng, các đoạn đã xong được giữ lại. Chạy lại **đúng lệnh render
đó**: các đoạn đã xong được bỏ qua ("Bỏ qua đoạn … (đã dựng xong)"), chỉ dựng phần còn lại.
Nếu đổi kế hoạch, LUT hoặc chế độ GPU, các đoạn cũ tự bị bỏ và dựng lại từ đầu.

Khi kết quả KHÔNG ĐẠT, `_work\` được giữ lại để chạy lại nhanh; lịch sử dùng clip chỉ được
ghi khi kết quả ĐẠT.

## Đo tốc độ

```
python tools\bench_render.py --config config.toml --clips 30
```

Dựng N clip đầu tiên đã clone thành một video (nhạc im lặng) và in tốc độ khung hình/giây.
