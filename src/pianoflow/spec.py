"""Pinned numbers for PianoFlow. Import from here; never re-type them."""


# Output (3840x2160 H.264 High, 8-bit 4:2:0, VBR). The picture is processed in 10 bit
# (LUT, dissolves) and dithered down to 8 bit right before the encoder: NVENC and Vulkan
# encode H.264 in 8 bit only.
OUT_BITRATE = "40M"
OUT_MAXRATE = "45M"
OUT_WIDTH = 3840
OUT_HEIGHT = 2160
OUT_CODEC = "h264"            # ffprobe codec_name of what the tool writes
OUT_PROFILE = "High"          # ffprobe profile of what the tool writes
OUT_PIX_FMT = "yuv420p"       # ffprobe pix_fmt of what the tool writes

# Clip trimming / transitions
TRIM_HEAD_S = 0.5
TRIM_TAIL_S = 0.5
DISSOLVE_S = 1.0
DISSOLVE_CHOICES_S = (0.5, DISSOLVE_S, 1.5)
MIN_CLIP_S = 4.0

# Timeline
OPENING_S = 900
BEAUTY_MAX_FOOTAGE_FRACTION = 0.25  # of the footage, when the footage has to repeat
DEFAULT_DURATION_S = 10800
SEGMENT_TARGET_S = 600

# Audio
MUSIC_LUFS = -14.0
MUSIC_TRUE_PEAK = -1.0
MUSIC_XFADE_S = 3.0
# Silence at the ends of a track (below MUSIC_SILENCE_DB for MUSIC_SILENCE_MIN_S) is cut by
# default, keeping a short breath, so a join does not sound like a hole.
MUSIC_SILENCE_DB = -50.0
MUSIC_SILENCE_MIN_S = 0.3
MUSIC_KEEP_HEAD_S = 0.1
MUSIC_KEEP_TAIL_S = 0.5
JOIN_PREVIEW_S = 8.0
FADE_IN_S = 2.0
FADE_OUT_S = 5.0
AUDIO_CODEC = "aac"
AUDIO_BITRATE = "320k"
AUDIO_RATE = 48000
AUDIO_CHANNELS = 2
AUDIO_PAD_S = 0.5  # music built past the video end, so -shortest never cuts the picture

# Verification tolerances
DURATION_TOL_S = 1.0
BLACK_MAX_S = 0.5
VMAF_MIN = 95.0
COLOR_UV_TOL = 2.0  # 10-bit units: GPU colour path against the CPU reference (self-test)

# Scheduling / IO
NIGHT_START_H = 22
NIGHT_END_H = 7

# File classification
VIDEO_EXT = {".mp4", ".mov", ".mxf"}
AUDIO_EXT = {".mp3", ".wav", ".flac", ".m4a"}
JUNK_SUFFIXES = {".crdownload", ".part", ".tmp"}
JUNK_DIR_NAMES = {"Adobe Premiere Pro Auto-Save"}
