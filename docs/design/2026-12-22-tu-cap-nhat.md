# Tự cập nhật Render Video HM (2026-12-22)

Mục tiêu: mỗi lần có bản mới, người dựng tự cập nhật trong vài giây từ trong ứng dụng,
không phải nhận file, giải nén, chép config. Trung chỉ chạy một lệnh để phát hành.

Quyết định (Trung, 2026-12-22): kênh cập nhật là **GitHub Releases** của repo
`Beozizi/Editvideo`, không phải thư mục NAS như bản nháp đầu. Máy dựng cần ra được
GitHub; máy không có internet có thể trỏ `update_url` trong config.toml tới một bản sao
`latest.json` + zip trên NAS (cùng định dạng). Đã làm trong 0.13.0: `pianoflow/update.py`,
các thao tác `update_*` của app, dải thông báo trên trang, `tools/publish_update.py`.

## Vì sao làm được gọn

- Phần thay đổi giữa các bản chỉ là package `pianoflow` (code Python + trang web nội bộ),
  nén lại khoảng 1 MB. Python, NumPy, ffmpeg (200 MB) hầu như không đổi.
- Các file `.py` không bị Windows khóa khi đang chạy: thay file xong, mở tiến trình mới là
  xong. Chỉ `.dll`/`.exe` của Python và ffmpeg mới cần gói đầy đủ.
- Ứng dụng đã có: số phiên bản (`APP_VERSION`), `/api/ping` trả phiên bản và trạng thái bận,
  và `serve()` đã xử lý "bản mới mở lên thấy bản cũ đang rảnh thì bảo nó thoát rồi chiếm
  cổng". Tức là bước "khởi động lại sang bản mới" đã có, chỉ thiếu bước "lấy bản mới về".
- Mọi máy đều đọc được NAS (`W:`), không cần internet, không cần máy chủ.

## Cách làm: GitHub Releases

### Phía phát hành (Trung)

Một lệnh: `python tools/publish_update.py --notes "Sửa ..." [--full dist/RenderVideoHM-Team-X.zip]`

1. Đóng `src/pianoflow` (bỏ `__pycache__`) thành `pianoflow-<bản>.zip` (khoảng 0,2 MB).
2. Ghi `latest.json`:

```json
{
  "version": "0.13.0",
  "package": "pianoflow-0.13.0.zip",
  "sha256": "…",
  "notes": "Tự cập nhật từ GitHub; dựng song song (thử nghiệm)",
  "published": "2026-12-22T00:08:52+00:00",
  "min_version": "",
  "needs_full": false,
  "full_package": "RenderVideoHM-Team-0.13.0.zip"
}
```

   `needs_full` (hoặc bản đang chạy cũ hơn `min_version`): ứng dụng không tự cập nhật mà
   chỉ hiện đường dẫn gói đầy đủ. Dùng khi Python, NumPy hay ffmpeg đổi.
3. Tạo release `v<bản>` trên GitHub bằng `gh release create` với hai file (và gói đầy đủ
   nếu có). Chưa có `gh` thì script in hướng dẫn tạo release bằng tay trên web.
   Ứng dụng đọc đường dẫn cố định
   `https://github.com/Beozizi/Editvideo/releases/latest/download/latest.json`, nên release
   không được là nháp hay pre-release.

### Phía máy dựng (trong ứng dụng)

1. Không cần cài đặt gì. `update_url` trong config.toml (hoặc biến `HM_UPDATE_URL`) đổi
   nguồn; giá trị `off` tắt hẳn (test dùng cách này).
2. 8 giây sau khi mở và mỗi 30 phút, ứng dụng đọc `latest.json` (lỗi mạng thì chỉ ghi vào
   mục Cài đặt). Phiên bản mới hơn thì hiện dải thông báo trên cùng:
   "Có bản 0.13.0: ghi chú. **Cập nhật** · Để sau". "Để sau" ẩn tới bản kế tiếp.
3. Bấm **Cập nhật**:
   - Từ chối nếu đang dựng, đang lập timeline, hàng chờ còn việc, hoặc Join Video HM đang
     ghép (hỏi `/api/ping` của app kia). Nút đổi thành "Cập nhật khi xong việc": ứng dụng
     tự làm khi rảnh.
   - Chép zip về `cache/capnhat/`, kiểm sha256 và nội dung zip (chỉ chấp nhận các file
     dưới `pianoflow/`, không đường dẫn lạ). Sai thì dừng, báo lỗi, không đụng gì.
   - Giải nén vào `python/Lib/site-packages/pianoflow.new`, đổi tên `pianoflow` thành
     `pianoflow.prev`, `pianoflow.new` thành `pianoflow`. Hai lệnh đổi tên, không chép đè
     từng file, nên không có trạng thái nửa vời.
   - Chạy đúng dòng kiểm tra của file `.bat` (`python -I -c "from pianoflow.app import
     render_app"`) bằng package mới. Lỗi thì đổi tên ngược lại và báo "bản mới không chạy
     được trên máy này, vẫn dùng bản cũ".
   - Mở tiến trình mới (`launch_app`). Tiến trình mới thấy bản cũ khác phiên bản và đang
     rảnh, bảo nó thoát, chiếm cổng, mở cửa sổ. Người dùng thấy cửa sổ mở lại với số
     phiên bản mới; config, catalog, timeline, hàng chờ giữ nguyên vì chúng nằm ngoài
     package.
4. **Khôi phục bản trước** trong Cài đặt: đổi tên ngược `pianoflow.prev`, khởi động lại.
   Dùng khi bản mới có lỗi mà chưa kịp phát hành bản sửa.
5. Join Video HM dùng chung package nên không cần cập nhật riêng; lần mở sau nó đã là
   bản mới. Nếu nó đang chạy lúc cập nhật, ứng dụng dựng nhắc đóng nó.

### Cùng phiên bản trên mọi máy

Quy ước từ 0.7.0 là mọi máy chạy cùng bản. Dải thông báo luôn hiện khi lệch bản, và
`latest.json` có thể ghi `"force_after": "2026-12-25"`: qua ngày đó, máy còn bản cũ chỉ
cho dựng tiếp video đang dở, còn "Lập timeline" bị khóa cho tới khi cập nhật.

## Các phương án khác đã cân nhắc

| Phương án | Ưu | Nhược | Kết luận |
|---|---|---|---|
| Chạy thẳng ứng dụng từ NAS, một bản cho cả team | Không cần cập nhật | Python và ffmpeg nạp qua SMB chậm, NAS đã 93 kết nối và 14–28 MB/s mỗi máy; một máy treo khóa file là cả team kẹt | Loại |
| Thư mục cập nhật trên NAS | Không cần internet | Trung phải chép tay lên NAS, máy ngoài văn phòng không thấy | Vẫn dùng được qua `update_url`, không phải mặc định |
| Chỉ hiện thông báo "có bản mới, lấy ở W:\…" | Rất ít code | Vẫn phải giải nén tay, vẫn quên chép config | Là bước 1 nếu muốn ra nhanh, nhưng khác bước trên chỉ một ngày công |
| Gói cập nhật nhỏ kèm file `.bat` chạy tay (như 0.12.1) | Đã từng có | Vẫn phải gửi file, vẫn phải đóng app đúng lúc | Thay bằng phương án trên |

## Đưa vào dùng

- Gói đầy đủ 0.13.0 là lần phát hành thủ công cuối: từ đó các máy tự thấy bản mới. Mỗi
  release sau chỉ cần `publish_update.py`; đính kèm gói đầy đủ (`--full`) khi runtime đổi.
- Test: `tests/test_update.py` (manifest, hash, đổi package, khôi phục, zip lạ) và một
  lần chạy thật trên bản portable: 0.12.7 tự lên 0.13.0 từ máy chủ HTTP cục bộ rồi khôi
  phục lại, cửa sổ giữ nguyên.

## Rủi ro và cách chặn

- Máy không ghi được vào thư mục ứng dụng: đã là điều kiện từ trước (config.toml nằm đó),
  ứng dụng báo rõ nếu không đổi tên được.
- Hai người cùng cập nhật một máy: khóa file `cache/capnhat/.lock`.
- Bản mới đổi định dạng timeline hoặc catalog: như hiện nay, code mới đọc được file cũ;
  `latest.json` có `min_version` để chặn nhảy cóc quá xa (ví dụ từ 0.11 phải qua gói đầy đủ).
- Virus scanner chặn: chỉ là file `.py` và `.js`, không có `.exe` mới trong gói nhỏ.
