from datetime import date, datetime

from backend.filters import VideoFilter, normalize
from backend.trim import trim_video

from conftest import raw_video


def test_normalize_strips_vietnamese_accents_and_case():
    assert normalize("Thuốc ĐẮT Bình Dương") == "thuoc dat binh duong"


def test_all_words_must_appear_in_any_order():
    f = VideoFilter(keywords="nhân viên kho")
    assert f.keywords_match("Một ngày làm nhân viên ở KHO", [])
    assert f.keywords_match("kho cần nhân viên", [])
    assert not f.keywords_match("nhân viên văn phòng", [])


def test_accentless_filter_matches_accented_caption_and_back():
    assert VideoFilter(keywords="thuoc").keywords_match("Kho thuốc", [])
    assert VideoFilter(keywords="thuốc").keywords_match("kho thuoc", [])


def test_caption_matches_whole_words_only():
    assert not VideoFilter(keywords="an").keywords_match("bán hàng", [])


def test_hashtags_match_inside_glued_names():
    f = VideoFilter(keywords="binh duong")
    assert f.keywords_match("", ["vieclambinhduong"])


def test_toggles():
    caption_only = VideoFilter(keywords="kho", match_hashtags=False)
    assert not caption_only.keywords_match("", ["khovan"])
    hashtags_only = VideoFilter(keywords="kho", match_caption=False)
    assert not hashtags_only.keywords_match("kho", [])
    assert hashtags_only.keywords_match("", ["khovan"])
    both_off = VideoFilter(keywords="kho", match_caption=False, match_hashtags=False)
    assert both_off.keywords_match("nothing", [])


def test_words_can_come_from_caption_and_hashtags_together():
    assert VideoFilter(keywords="kho tuyen dung").keywords_match("Kho hàng", ["tuyendung"])


def test_min_views_and_dates():
    day = datetime(2026, 8, 1, 12).timestamp()
    v = trim_video(raw_video("1", desc="x", views=500, created=int(day)))
    assert VideoFilter().matches(v)
    assert VideoFilter(min_views=None).matches(v)
    assert not VideoFilter(min_views=501).matches(v)
    assert VideoFilter(min_views=500).matches(v)
    assert VideoFilter(date_from=date(2026, 8, 1), date_to=date(2026, 8, 1)).matches(v)
    assert not VideoFilter(date_from=date(2026, 8, 2)).matches(v)
    assert not VideoFilter(date_to=date(2026, 7, 31)).matches(v)


def test_trim_drops_media_and_builds_link():
    v = trim_video(raw_video("42", desc="hi", tags=["a", "b"], author="shop"))
    assert "video" not in v
    assert v["hashtags"] == ["a", "b"]
    assert v["link"] == "https://www.tiktok.com/@shop/video/42"


def test_hashtag_job_needs_the_hashtag_or_the_brand_account():
    f = VideoFilter(required_hashtag="buymed")

    def v(tags, uid="someone", nick="Someone"):
        return {"hashtags": tags, "author": {"uniqueId": uid, "nickname": nick}, "stats": {"playCount": 1}}

    assert f.matches(v(["Buymed", "noel"]))
    assert not f.matches(v(["caythongbuymed2026"]))  # contains it, but is a different tag
    assert not f.matches(v(["fyp", "chipotle"]))
    assert f.matches(v([], uid="buymed.com"))  # brand's own account
    assert f.matches(v([], nick="BuyMed Việt Nam"))
    assert VideoFilter().matches(v(["fyp"]))  # keyword jobs: no hashtag check
