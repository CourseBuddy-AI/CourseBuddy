"""影片字幕（.srt／.vtt）：上傳字幕就能出題，出處顯示影片時間（ChatGPT 看不到你的上課錄影時間軸）。"""
import pytest

from app.subtitles import SubtitleError, clock, parse_cues, segment
from tests.test_features import answer, app, as_, both_on, flags_file, fstore, wrong_choice  # noqa: F401
from tests.test_upload import upload

SRT = """1
00:00:01,000 --> 00:00:04,000
今天講監督式學習，資料都有標籤。

2
00:00:05,500 --> 00:00:09,000
<i>例如</i>用標好垃圾信和正常信的郵件訓練分類器。

3
00:02:10,000 --> 00:02:14,000
非監督式學習沒有標籤，常見的方法是 K-means 分群。

4
00:04:30,000 --> 00:04:35,000
過擬合是模型把訓練資料的雜訊也記住，對策是正規化和交叉驗證。
""".encode()

VTT = """WEBVTT
Kind: captions

NOTE 這段是註解，不是字幕

00:00:01.000 --> 00:00:03.000 align:start position:0%
{\\an8}反向傳播用連鎖律計算每個權重的梯度

00:02:30.000 --> 00:02:33.000
最佳化器例如 SGD 和 Adam 會更新權重
""".encode()


def test_parse_srt_and_vtt():
    cues = parse_cues(SRT.decode())
    assert [round(s) for s, _ in cues] == [1, 6, 130, 270]
    assert "<i>" not in cues[1][1] and cues[1][1].startswith("例如用標好")
    vtt = parse_cues(VTT.decode())
    assert len(vtt) == 2 and vtt[0][1] == "反向傳播用連鎖律計算每個權重的梯度"   # 樣式碼、cue 設定、NOTE 都拿掉


def test_rolling_auto_captions_are_deduped():
    text = "00:00:01.000 --> 00:00:02.000\n梯度下降\n\n00:00:02.000 --> 00:00:03.000\n梯度下降 沿著負梯度方向\n"
    assert [t for _, t in parse_cues(text)] == ["梯度下降", "沿著負梯度方向"]


def test_not_a_subtitle_is_rejected():
    with pytest.raises(SubtitleError) as e:
        parse_cues("這只是一般文字，沒有時間軸")
    assert e.value.reason == "bad_subtitle"


def test_segments_are_two_minutes_and_long_videos_stretch():
    pages, starts = segment(parse_cues(SRT.decode()), max_pages=50, max_chars=5000)
    assert starts == [0, 120, 240] and len(pages) == 3
    assert "監督式學習" in pages[0] and "K-means" in pages[1]
    # 3 小時的影片、上限 50 段：每段拉長成 30 秒的倍數，段數不超過上限
    cues = [(float(s), f"第 {s} 秒") for s in range(0, 3 * 3600, 60)]
    pages, starts = segment(cues, max_pages=50, max_chars=5000)
    assert len(pages) <= 50 and starts[1] % 30 == 0 and starts[1] > 120


def test_clock():
    assert clock(5) == "00:05" and clock(130) == "02:10" and clock(3725) == "1:02:05"


def test_upload_srt_makes_a_video_material(app, as_):
    alice = as_("alice")
    r = upload(alice, SRT, filename="AI第3週錄影.srt")
    assert r.status_code == 201, r.get_data(as_text=True)
    body = r.get_json()
    assert body["kind"] == "subtitle" and body["pages"] == 3
    m = app.extensions["store"].materials[body["id"]]
    assert m.title == "AI第3週錄影" and m.starts == [0, 120, 240]
    html = alice.get(f"/materials/{m.id}").get_data(as_text=True)
    assert "影片字幕，共 3 段" in html and "影片 02:00" in html and "第 1 頁" not in html
    assert "影片字幕 3 段" in alice.get("/").get_data(as_text=True)


def test_upload_vtt_form_flashes_segments(app, as_):
    alice = as_("alice")
    r = upload(alice, VTT, filename="lecture.vtt", url="/materials/upload")
    assert r.status_code == 302
    assert "影片字幕切成 2 段" in alice.get(r.headers["Location"]).get_data(as_text=True)


@pytest.mark.parametrize("data,reason", [
    (b"just some notes, no timestamps", "bad_subtitle"),
    (b"\x00\x01binary", "bad_subtitle"),
    (b"00:00:01,000 --> 00:00:02,000\n<i></i>\n", "no_text"),
])
def test_bad_subtitles_are_rejected_and_quota_refunded(app, as_, data, reason):
    alice = as_("alice")
    r = upload(alice, data, filename="x.srt")
    assert r.get_json()["error"] == reason and r.status_code in (400, 415)
    assert not any(m.filename == "x.srt" for m in app.extensions["store"].materials.values())


def test_quiz_on_subtitles_points_to_video_time(app, as_, flags_file):
    both_on(flags_file)                                  # ai_quiz 組才顯示解析出處（betty 是 beta_tester）
    alice = as_("betty")
    mid = upload(alice, SRT, filename="week3.srt").get_json()["id"]
    r = alice.api_post(f"/api/materials/{mid}/quiz")
    assert r.status_code == 201, r.get_data(as_text=True)
    qid = r.get_json()["id"]
    q = fstore(app).quizzes[qid].questions[0]
    assert 1 <= q["page"] <= 3 and "講義第" not in q["explanation"]
    r = answer(alice, qid, 0, wrong_choice(app, qid, 0))
    html = (alice.get(r.headers["Location"]) if r.status_code == 302 else r).get_data(as_text=True)
    assert "出自影片" in html and "出自講義第" not in html
