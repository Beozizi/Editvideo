"""Pinned numbers for PianoFlow. Import from here; never re-type them."""

# Clone (HEVC Main10 4K, original fps, no audio)
CLONE_BITRATE = "60M"  # nominal average (documentation); encode is constant-quality
CLONE_CQ = 20
CLONE_MAXRATE = "80M"
CLONE_BUFSIZE = "120M"
# Gate for broken encodes only (wrong / shifted / corrupt frames measure 18-25 dB).
# It was 37.5 (ruling R7) until real footage showed detailed scenes (foliage, grain)
# giving 33-36 dB clones that score VMAF 97-100: those must not be rejected.
CLONE_MIN_PSNR = 28.0

# Output (3840x2160 HEVC Main10, p010le, VBR)
OUT_BITRATE = "40M"
OUT_MAXRATE = "45M"
OUT_WIDTH = 3840
OUT_HEIGHT = 2160

# Clip trimming / transitions
TRIM_HEAD_S = 0.5
TRIM_TAIL_S = 0.5
DISSOLVE_S = 1.0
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
COLOR_UV_TOL = 2.0  # 10-bit units

# Scheduling / IO
NIGHT_START_H = 22
NIGHT_END_H = 7
READ_WARN_MBPS = 60

# Normalisation clamps
NORM_BRIGHTNESS_MAX = 0.08
NORM_TEMP_MAX_K = 600

# File classification
VIDEO_EXT = {".mp4", ".mov", ".mxf"}
AUDIO_EXT = {".mp3", ".wav", ".flac", ".m4a"}
JUNK_SUFFIXES = {".crdownload", ".part", ".tmp"}
JUNK_DIR_NAMES = {"Adobe Premiere Pro Auto-Save"}
