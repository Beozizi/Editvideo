import pytest

from pianoflow.names import validate_video_name


@pytest.mark.parametrize("bad", ["", "   ", "a/b", "a\\b", "a\b", "..", "../x", "a..b/..", "x:y",
                                 'a"b', "a<b", "a>b", "a|b", "a?b", "a*b", "a\x01b", "a\tb",
                                 "CON", "con", "PRN", "AUX", "NUL", "COM1", "com9", "LPT1",
                                 "LPT9", "NUL.txt", "con.mp4", "COM3.tar.gz", "abc.", "abc ", "x..y",
                                 "."])
def test_rejects_unsafe_names(bad):
    with pytest.raises(ValueError) as e:
        validate_video_name(bad)
    assert "Tên video" in str(e.value)


@pytest.mark.parametrize("good", ["Thụy Sĩ mùa đông", "Video Một", "COM10", "LPT0x", "a.b",
                                  "Console", "Phim 2026-12-05"])
def test_accepts_normal_names(good):
    assert validate_video_name(good) == good
