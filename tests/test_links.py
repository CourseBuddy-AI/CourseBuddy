"""貼課程相關連結出題（app/links.py）＋伺服器抓網址的 SSRF 防護（app/linkfetch.py）。

網路一律不連外：DNS 換成假的（_getaddrinfo），HTTP 不是換成假的 _open，就是連本機起的小伺服器
（這時才把 127.0.0.1 暫時當成「公開位址」，用來確認「只連檢查過的 IP」真的有效）。
"""
import socket
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

from app import linkfetch
from app.linkfetch import LinkError, check_url, is_public_ip
from tests.test_features import answer, app, as_, both_on, flags_file, fstore, wrong_choice  # noqa: F401
from tests.test_upload import make_pdf

VID = "dQw4w9WgXcQ"
VTT = "WEBVTT\n\n00:00:00.000 --> 00:00:30.000\n今天介紹作業系統的行程排程。\n\n" \
      "00:02:10.000 --> 00:02:40.000\nRound Robin 每個行程輪流用一小段時間。\n"
HTML = """<!doctype html><html><head><title>第 5 週：虛擬記憶體</title>
<style>.x{color:red}</style><script>var secret = "不要出現";</script></head>
<body><nav>首頁 | 課程 | 登入</nav><header>網站頁首</header>
<main><h1>虛擬記憶體</h1><p>分頁（paging）把記憶體切成固定大小的頁框。</p>
<p>TLB 是頁表的快取，可以減少位址轉換的時間。</p></main>
<footer>版權所有</footer></body></html>"""


# ---------------- 假 DNS ＋ 假 HTTP ----------------
def fake_dns(monkeypatch, table):
    def getaddrinfo(host, port, *a, **kw):
        if host not in table:
            raise socket.gaierror("no such host")
        ips = table[host] if isinstance(table[host], list) else [table[host]]
        return [(socket.AF_INET6 if ":" in ip else socket.AF_INET, socket.SOCK_STREAM, 6, "", (ip, port))
                for ip in ips]
    monkeypatch.setattr(linkfetch, "_getaddrinfo", getaddrinfo)


class FakeResp:
    def __init__(self, status=200, body=b"", headers=None):
        self.status, self.body, self.headers = status, body, headers or {}

    def stream(self, n):
        for i in range(0, len(self.body), n):
            yield self.body[i:i + n]

    def release_conn(self):
        pass


class FakePool:
    def close(self):
        pass


def fake_http(monkeypatch, pages):
    """pages: {完整網址: FakeResp}。回傳被連過的 (網址, IP) 清單。"""
    seen = []

    def _open(parts, ip):
        url = f"{parts.scheme}://{parts.netloc}{parts.path or '/'}" + (f"?{parts.query}" if parts.query else "")
        seen.append((url, ip))
        if url not in pages:
            return FakeResp(404), FakePool()
        return pages[url], FakePool()
    monkeypatch.setattr(linkfetch, "_open", _open)
    return seen


# ---------------- 1. 網址格式 ----------------
@pytest.mark.parametrize("url", [
    "", "ftp://example.com/a.pdf", "file:///etc/passwd", "javascript:alert(1)", "gopher://example.com/",
    "http://user:pw@example.com/", "http://user@example.com/", "https://example.com:8080/",
    "https://example.com:22/", "http://", "https://exa mple.com/", "https://example.com/\nx",
    "https://example.com/" + "a" * 600,
])
def test_check_url_rejects(url):
    with pytest.raises(LinkError) as e:
        check_url(url)
    assert e.value.reason in ("bad_link", "blocked_url")


@pytest.mark.parametrize("url", ["https://example.com/", "http://example.com:80/a", "https://example.com:443/x?y=1"])
def test_check_url_accepts(url):
    assert check_url(url).hostname == "example.com"


# ---------------- 2. 哪些 IP 不能連 ----------------
@pytest.mark.parametrize("ip", [
    "127.0.0.1", "127.8.8.8", "10.0.0.1", "172.16.5.4", "172.31.255.255", "192.168.1.1",
    "169.254.169.254", "100.64.0.1", "0.0.0.0", "224.0.0.1", "255.255.255.255", "198.18.0.1",
    "::1", "::", "fe80::1", "fe80::1%eth0", "fc00::1", "fd12:3456::1", "ff02::1",
    "::ffff:127.0.0.1", "::ffff:169.254.169.254", "::ffff:10.0.0.1",
    "2002:7f00:1::1", "2002:a9fe:a9fe::1", "2001:0:4136:e378:8000:63bf:3fff:fdd2",
    "not-an-ip",
])
def test_private_and_special_ips_are_blocked(ip):
    assert not is_public_ip(ip)


@pytest.mark.parametrize("ip", ["8.8.8.8", "1.1.1.1", "140.118.1.1", "2606:4700:4700::1111", "::ffff:8.8.8.8"])
def test_public_ips_are_allowed(ip):
    assert is_public_ip(ip)


def test_host_with_any_private_ip_is_blocked(monkeypatch):
    fake_dns(monkeypatch, {"mixed.example": ["93.184.216.34", "10.0.0.7"]})
    with pytest.raises(LinkError) as e:
        linkfetch.resolve("mixed.example", 443)
    assert e.value.reason == "blocked_url"


@pytest.mark.parametrize("url,reason", [
    ("http://127.0.0.1/admin", "blocked_url"),
    ("http://localhost:80/", "blocked_url"),
    ("http://169.254.169.254/latest/meta-data/", "blocked_url"),
    ("http://[::1]/", "blocked_url"),
    ("http://intranet.example/", "blocked_url"),
    ("https://no-such-host.example/", "fetch_failed"),
])
def test_fetch_blocks_internal_targets_before_connecting(monkeypatch, url, reason):
    fake_dns(monkeypatch, {"127.0.0.1": "127.0.0.1", "localhost": ["127.0.0.1", "::1"],
                           "169.254.169.254": "169.254.169.254", "::1": "::1", "intranet.example": "10.1.2.3"})
    seen = fake_http(monkeypatch, {})
    with pytest.raises(LinkError) as e:
        linkfetch.fetch(url, 1024)
    assert e.value.reason == reason and seen == []        # 根本沒有連線


# ---------------- 3. 轉址每一次都重新檢查 ----------------
def test_redirect_to_metadata_ip_is_blocked(monkeypatch):
    fake_dns(monkeypatch, {"course.example": "93.184.216.34", "169.254.169.254": "169.254.169.254"})
    seen = fake_http(monkeypatch, {"https://course.example/notes": FakeResp(302, headers={
        "Location": "http://169.254.169.254/latest/meta-data/iam"})})
    with pytest.raises(LinkError) as e:
        linkfetch.fetch("https://course.example/notes", 1024)
    assert e.value.reason == "blocked_url" and [u for u, _ in seen] == ["https://course.example/notes"]


def test_redirect_to_host_that_resolves_private_is_blocked(monkeypatch):
    fake_dns(monkeypatch, {"course.example": "93.184.216.34", "evil.example": "192.168.0.10"})
    fake_http(monkeypatch, {"https://course.example/a": FakeResp(301, headers={"Location": "https://evil.example/"})})
    with pytest.raises(LinkError) as e:
        linkfetch.fetch("https://course.example/a", 1024)
    assert e.value.reason == "blocked_url"


def test_redirect_to_other_scheme_or_port_is_blocked(monkeypatch):
    fake_dns(monkeypatch, {"course.example": "93.184.216.34"})
    fake_http(monkeypatch, {"https://course.example/a": FakeResp(302, headers={"Location": "file:///etc/passwd"}),
                            "https://course.example/b": FakeResp(302, headers={"Location": "http://course.example:6379/"})})
    for path in ("a", "b"):
        with pytest.raises(LinkError) as e:
            linkfetch.fetch(f"https://course.example/{path}", 1024)
        assert e.value.reason in ("bad_link", "blocked_url")


def test_too_many_redirects(monkeypatch):
    fake_dns(monkeypatch, {"course.example": "93.184.216.34"})
    loop = {f"https://course.example/{i}": FakeResp(302, headers={"Location": f"/{i + 1}"}) for i in range(10)}
    seen = fake_http(monkeypatch, loop)
    with pytest.raises(LinkError) as e:
        linkfetch.fetch("https://course.example/0", 1024)
    assert e.value.reason == "fetch_failed" and "轉址太多次" in e.value.message
    assert len(seen) == linkfetch.MAX_REDIRECTS + 1


def test_relative_redirect_within_limit_is_followed(monkeypatch):
    fake_dns(monkeypatch, {"course.example": "93.184.216.34"})
    fake_http(monkeypatch, {"https://course.example/old": FakeResp(301, headers={"Location": "/new"}),
                            "https://course.example/new": FakeResp(200, b"hello", {"Content-Type": "text/plain"})})
    f = linkfetch.fetch("https://course.example/old", 1024)
    assert f.url == "https://course.example/new" and f.data == b"hello" and f.content_type == "text/plain"


# ---------------- 4. 大小、狀態碼 ----------------
def test_content_length_over_limit(monkeypatch):
    fake_dns(monkeypatch, {"course.example": "93.184.216.34"})
    fake_http(monkeypatch, {"https://course.example/big.pdf": FakeResp(200, b"x", {"Content-Length": "999999"})})
    with pytest.raises(LinkError) as e:
        linkfetch.fetch("https://course.example/big.pdf", 1000)
    assert e.value.reason == "too_large"


def test_streamed_body_over_limit_stops(monkeypatch):
    fake_dns(monkeypatch, {"course.example": "93.184.216.34"})
    fake_http(monkeypatch, {"https://course.example/big": FakeResp(200, b"x" * 300_000)})   # 沒給 Content-Length
    with pytest.raises(LinkError) as e:
        linkfetch.fetch("https://course.example/big", 100_000)
    assert e.value.reason == "too_large"


def test_non_200_is_fetch_failed(monkeypatch):
    fake_dns(monkeypatch, {"course.example": "93.184.216.34"})
    fake_http(monkeypatch, {"https://course.example/x": FakeResp(403)})
    with pytest.raises(LinkError) as e:
        linkfetch.fetch("https://course.example/x", 1000)
    assert e.value.reason == "fetch_failed" and "403" in e.value.message


# ---------------- 5. 真的連線：只連檢查過的 IP、逾時、邊讀邊算大小 ----------------
@pytest.fixture
def local_server(monkeypatch):
    """本機小伺服器。假 DNS 讓 course.example → 127.0.0.1，並且只在這裡把 127.0.0.1 當成可連。"""
    hits = []

    class H(BaseHTTPRequestHandler):
        def log_message(self, *a):
            pass

        def do_GET(self):
            hits.append((self.path, self.headers.get("Host")))
            if self.path == "/page":
                body = "<html><head><title>T</title></head><body><p>本機測試頁</p></body></html>".encode()
                self.send_response(200)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
            elif self.path == "/to-metadata":
                self.send_response(302)
                self.send_header("Location", "http://169.254.169.254/latest/meta-data/")
                self.end_headers()
            elif self.path == "/slow":
                time.sleep(1.5)
                self.send_response(200)
                self.end_headers()
            elif self.path == "/huge":                       # 沒有 Content-Length，一直送
                self.send_response(200)
                self.send_header("Content-Type", "text/plain")
                self.end_headers()
                try:
                    for _ in range(200):
                        self.wfile.write(b"x" * 16384)
                except OSError:
                    pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), H)
    server.daemon_threads = True
    t = threading.Thread(target=server.serve_forever, daemon=True)
    t.start()
    port = server.server_address[1]
    fake_dns(monkeypatch, {"course.example": "127.0.0.1", "169.254.169.254": "169.254.169.254"})
    real = linkfetch.is_public_ip
    monkeypatch.setattr(linkfetch, "is_public_ip", lambda ip: ip == "127.0.0.1" or real(ip))
    # 測試伺服器開在隨機 port；正式只允許 80／443，這裡讓 check_url 放行這個 port
    real_check = linkfetch.check_url

    def check(url):
        return real_check(url.replace(f":{port}", "")) and __import__("urllib.parse").parse.urlsplit(url)
    monkeypatch.setattr(linkfetch, "check_url", check)
    yield f"http://course.example:{port}", hits
    server.shutdown()
    server.server_close()


def test_connects_to_checked_ip_but_keeps_hostname(local_server):
    base, hits = local_server
    f = linkfetch.fetch(f"{base}/page", 10_000)
    assert "本機測試頁" in f.data.decode() and f.content_type == "text/html" and f.charset == "utf-8"
    assert hits[0][0] == "/page" and hits[0][1].startswith("course.example")   # Host 是網域，不是 IP


def test_real_redirect_to_metadata_is_blocked(local_server):
    base, hits = local_server
    with pytest.raises(LinkError) as e:
        linkfetch.fetch(f"{base}/to-metadata", 10_000)
    assert e.value.reason == "blocked_url" and [p for p, _ in hits] == ["/to-metadata"]


def test_read_timeout(local_server, monkeypatch):
    base, _ = local_server
    monkeypatch.setattr(linkfetch, "READ_TIMEOUT", 0.3)
    with pytest.raises(LinkError) as e:
        linkfetch.fetch(f"{base}/slow", 10_000)
    assert e.value.reason == "fetch_failed"


def test_real_stream_stops_at_size_limit(local_server):
    base, _ = local_server
    with pytest.raises(LinkError) as e:
        linkfetch.fetch(f"{base}/huge", 100_000)
    assert e.value.reason == "too_large"


def test_total_time_limit(local_server, monkeypatch):
    base, _ = local_server
    monkeypatch.setattr(linkfetch, "TOTAL_SECONDS", -1)        # 一開始讀就已經超過整體時間
    with pytest.raises(LinkError) as e:
        linkfetch.fetch(f"{base}/huge", 10_000_000)
    assert e.value.reason == "fetch_failed" and "太慢" in e.value.message


def test_does_not_use_env_proxy(local_server, monkeypatch):
    base, hits = local_server
    monkeypatch.setenv("HTTP_PROXY", "http://10.0.0.1:3128")
    monkeypatch.setenv("http_proxy", "http://10.0.0.1:3128")
    assert linkfetch.fetch(f"{base}/page", 10_000).data and hits


# ---------------- 6. 整個流程：網頁、PDF、字幕檔、影片網站、YouTube ----------------
def used(app, uid="alice"):
    with app.test_request_context():
        from app.upload import today
        return app.extensions["upload_quota"].used(uid, today())


def test_web_page_becomes_material(app, as_, monkeypatch):
    fake_dns(monkeypatch, {"os.example.edu": "140.118.1.1"})
    fake_http(monkeypatch, {"https://os.example.edu/week5": FakeResp(
        200, HTML.encode("utf-8"), {"Content-Type": "text/html; charset=utf-8"})})
    alice = as_("alice")
    r = alice.api_post("/api/materials/link", json={"url": "https://os.example.edu/week5#tlb"})
    assert r.status_code == 201, r.get_data(as_text=True)
    body = r.get_json()
    assert body["kind"] == "pdf" and body["demo"] is False and body["source_url"] == "https://os.example.edu/week5"
    m = app.extensions["store"].materials[body["id"]]
    text = "\n".join(m.pages)
    assert m.title == "第 5 週：虛擬記憶體" and "TLB 是頁表的快取" in text
    for junk in ("不要出現", "color:red", "首頁 | 課程", "網站頁首", "版權所有"):
        assert junk not in text
    html = alice.get(f"/materials/{m.id}").get_data(as_text=True)
    assert "打開原始連結（os.example.edu）" in html and "示範內容" not in html
    assert used(app) == 1


def test_long_web_page_is_split_into_pages(app, as_, monkeypatch):
    paras = "".join(f"<p>第 {i} 段：" + "排程演算法比較。" * 40 + "</p>" for i in range(30))
    fake_dns(monkeypatch, {"os.example.edu": "140.118.1.1"})
    fake_http(monkeypatch, {"https://os.example.edu/long": FakeResp(
        200, f"<html><body>{paras}</body></html>".encode(), {"Content-Type": "text/html"})})
    r = as_("alice").api_post("/api/materials/link", json={"url": "https://os.example.edu/long", "title": "排程"})
    m = app.extensions["store"].materials[r.get_json()["id"]]
    assert m.title == "排程" and len(m.pages) > 3
    assert all(0 < len(p) <= 1500 for p in m.pages)
    assert len(m.pages) <= app.config["UPLOAD_MAX_PAGES"]


def test_scheme_less_link_and_big5_page(app, as_, monkeypatch):
    fake_dns(monkeypatch, {"old.example.edu": "140.118.1.2"})
    fake_http(monkeypatch, {"https://old.example.edu/n.htm": FakeResp(
        200, "<html><body><p>死結的四個必要條件</p></body></html>".encode("big5"),
        {"Content-Type": "text/html; charset=big5"})})
    r = as_("alice").api_post("/api/materials/link", json={"url": "old.example.edu/n.htm"})
    assert r.status_code == 201
    assert "死結的四個必要條件" in app.extensions["store"].materials[r.get_json()["id"]].pages[0]


def test_pdf_link_uses_upload_parser(app, as_, monkeypatch):
    pdf = make_pdf(["Page one: processes and threads", "Page two: synchronization and mutual exclusion"])
    fake_dns(monkeypatch, {"cdn.example.edu": "140.118.1.3"})
    fake_http(monkeypatch, {"https://cdn.example.edu/files/os-ch3.pdf": FakeResp(
        200, pdf, {"Content-Type": "application/octet-stream"})})
    r = as_("alice").api_post("/api/materials/link", json={"url": "https://cdn.example.edu/files/os-ch3.pdf"})
    assert r.status_code == 201, r.get_data(as_text=True)
    m = app.extensions["store"].materials[r.get_json()["id"]]
    assert m.kind == "pdf" and m.title == "os-ch3.pdf" and len(m.pages) == 2 and "mutual exclusion" in m.pages[1]


def test_fake_pdf_link_is_rejected(app, as_, monkeypatch):
    fake_dns(monkeypatch, {"cdn.example.edu": "140.118.1.3"})
    fake_http(monkeypatch, {"https://cdn.example.edu/a.pdf": FakeResp(
        200, b"<html>not a pdf</html>", {"Content-Type": "application/pdf"})})
    r = as_("alice").api_post("/api/materials/link", json={"url": "https://cdn.example.edu/a.pdf"})
    assert r.status_code == 415 and r.get_json()["error"] == "unsupported_link" and used(app) == 0


def test_subtitle_link(app, as_, monkeypatch):
    fake_dns(monkeypatch, {"cdn.example.edu": "140.118.1.3"})
    fake_http(monkeypatch, {"https://cdn.example.edu/w3.vtt": FakeResp(200, VTT.encode(), {"Content-Type": "text/plain"})})
    r = as_("alice").api_post("/api/materials/link", json={"url": "https://cdn.example.edu/w3.vtt"})
    assert r.status_code == 201
    m = app.extensions["store"].materials[r.get_json()["id"]]
    assert m.kind == "subtitle" and m.starts == [0, 120] and "Round Robin" in m.pages[1] and not m.demo


def test_video_page_with_caption_track(app, as_, monkeypatch):
    page = b"""<html><head><title>Lecture 3</title></head><body>
      <video src="/v/l3.mp4"><track kind="captions" srclang="zh" src="/v/l3.zh.vtt"></video></body></html>"""
    fake_dns(monkeypatch, {"video.example.edu": "140.118.1.6"})
    fake_http(monkeypatch, {
        "https://video.example.edu/watch/3": FakeResp(200, page, {"Content-Type": "text/html"}),
        "https://video.example.edu/v/l3.zh.vtt": FakeResp(200, VTT.encode(), {"Content-Type": "text/vtt"})})
    alice = as_("alice")
    r = alice.api_post("/api/materials/link", json={"url": "https://video.example.edu/watch/3"})
    assert r.status_code == 201, r.get_data(as_text=True)
    m = app.extensions["store"].materials[r.get_json()["id"]]
    assert m.kind == "subtitle" and not m.demo and m.title == "Lecture 3" and m.starts == [0, 120]
    assert "Round Robin" in m.pages[1]


def test_vimeo_captions_from_player_config(app, as_, monkeypatch):
    fake_dns(monkeypatch, {"vimeo.com": "151.101.0.217", "player.vimeo.com": "151.101.0.217"})
    seen = fake_http(monkeypatch, {
        "https://vimeo.com/123456789": FakeResp(200, b"<html><head><title>OS Week 3</title></head><body>x</body></html>",
                                                 {"Content-Type": "text/html"}),
        "https://player.vimeo.com/video/123456789/config": FakeResp(200, b'{"request":{"text_tracks":['
            b'{"lang":"en","url":"/texttrack/1.vtt?token=a"},{"lang":"zh-TW","url":"/texttrack/2.vtt?token=b"}]}}',
            {"Content-Type": "application/json"}),
        "https://player.vimeo.com/texttrack/2.vtt?token=b": FakeResp(200, VTT.encode(), {"Content-Type": "text/vtt"})})
    alice = as_("alice")
    r = alice.api_post("/api/materials/link", json={"url": "https://vimeo.com/123456789"})
    assert r.status_code == 201, r.get_data(as_text=True)
    body = r.get_json()
    assert body["demo"] is False and body["kind"] == "subtitle"
    assert "https://player.vimeo.com/texttrack/2.vtt?token=b" in [u for u, _ in seen]     # 先選中文
    m = app.extensions["store"].materials[body["id"]]
    assert m.title == "OS Week 3" and "Round Robin" in m.pages[1]
    assert "在 Vimeo 看影片" in alice.get(f"/materials/{m.id}").get_data(as_text=True)


def test_video_page_without_captions_uses_page_text(app, as_, monkeypatch):
    fake_dns(monkeypatch, {"www.bilibili.com": "140.118.1.7"})
    fake_http(monkeypatch, {"https://www.bilibili.com/video/BV1xx": FakeResp(200,
        "<html><head><title>資料庫正規化</title></head><body><p>第一正規化要求每個欄位都是不可再分的值。</p></body></html>".encode(),
        {"Content-Type": "text/html; charset=utf-8"})})
    alice = as_("alice")
    r = alice.api_post("/api/materials/link", json={"url": "https://www.bilibili.com/video/BV1xx"})
    assert r.status_code == 201
    m = app.extensions["store"].materials[r.get_json()["id"]]
    assert m.kind == "pdf" and not m.demo and "第一正規化" in m.pages[0]
    html = alice.get(f"/materials/{m.id}").get_data(as_text=True)
    assert "沒有找到字幕" in html and "示範內容" not in html


def test_caption_track_on_private_ip_is_skipped(app, as_, monkeypatch):
    page = b'<html><body><p>course text here</p><video><track src="http://10.0.0.8/secret.vtt"></video></body></html>'
    fake_dns(monkeypatch, {"video.example.edu": "140.118.1.6", "10.0.0.8": "10.0.0.8"})
    seen = fake_http(monkeypatch, {"https://video.example.edu/p": FakeResp(200, page, {"Content-Type": "text/html"})})
    r = as_("alice").api_post("/api/materials/link", json={"url": "https://video.example.edu/p"})
    assert r.status_code == 201 and r.get_json()["kind"] == "pdf"
    assert all("10.0.0.8" not in u for u, _ in seen)


def test_media_file_link_goes_to_transcribe(app, as_, monkeypatch):
    mp3 = b"ID3" + b"\x00" * 500
    fake_dns(monkeypatch, {"cdn.example.edu": "140.118.1.3"})
    fake_http(monkeypatch, {"https://cdn.example.edu/rec/w4.mp3": FakeResp(200, mp3, {"Content-Type": "audio/mpeg"})})
    alice = as_("alice")
    r = alice.api_post("/api/materials/link", json={"url": "https://cdn.example.edu/rec/w4.mp3"})
    assert r.status_code == 201, r.get_data(as_text=True)
    body = r.get_json()
    assert body["kind"] == "subtitle" and body["demo"] is True      # 預設語音轉文字是示範模式，會標出來
    assert "示範內容" in alice.get(f"/materials/{body['id']}").get_data(as_text=True)


# ---------------- 7. YouTube 真的讀字幕（YOUTUBE_CAPTIONS_PROVIDER = "web"） ----------------
def watch_page(tracks, title="作業系統 第 4 週", desc=""):
    import json
    pr = {"captions": {"playerCaptionsTracklistRenderer": {"captionTracks": tracks}},
          "videoDetails": {"videoId": VID, "title": title, "shortDescription": desc}}
    return f"<html><script>var ytInitialPlayerResponse = {json.dumps(pr)};</script></html>".encode()


TT = "https://www.youtube.com/api/timedtext?v=" + VID


@pytest.fixture
def real_youtube(app, monkeypatch):
    app.config["YOUTUBE_CAPTIONS_PROVIDER"] = "web"
    fake_dns(monkeypatch, {"www.youtube.com": "142.250.66.78"})


def test_youtube_reads_real_captions_prefers_chinese(app, as_, monkeypatch, real_youtube):
    tracks = [{"baseUrl": TT + "&lang=en&fmt=srv3", "languageCode": "en"},
              {"baseUrl": TT + "&lang=zh-TW&kind=asr", "languageCode": "zh-TW", "kind": "asr"},
              {"baseUrl": TT + "&lang=zh-TW", "languageCode": "zh-TW"},
              {"baseUrl": "https://evil.example/api/timedtext?lang=zh", "languageCode": "zh-Hant"}]
    seen = fake_http(monkeypatch, {
        f"https://www.youtube.com/watch?v={VID}&hl=zh-TW": FakeResp(200, watch_page(tracks), {"Content-Type": "text/html"}),
        TT + "&lang=zh-TW&fmt=vtt": FakeResp(200, VTT.encode(), {"Content-Type": "text/vtt"})})
    alice = as_("alice")
    r = alice.api_post("/api/materials/link", json={"url": f"https://youtu.be/{VID}?si=x"})
    assert r.status_code == 201, r.get_data(as_text=True)
    body = r.get_json()
    assert body["demo"] is False and body["kind"] == "subtitle" and body["source_url"] == f"https://www.youtube.com/watch?v={VID}"
    assert all("evil.example" not in u for u, _ in seen)
    m = app.extensions["store"].materials[body["id"]]
    assert m.title == "作業系統 第 4 週" and "Round Robin" in m.pages[1]
    html = alice.get(f"/materials/{m.id}").get_data(as_text=True)
    assert "示範內容" not in html and f"watch?v={VID}&amp;t=120s" in html


def test_youtube_route_also_uses_real_captions(app, as_, monkeypatch, real_youtube):
    tracks = [{"baseUrl": TT + "&lang=en", "languageCode": "en"}]
    fake_http(monkeypatch, {
        f"https://www.youtube.com/watch?v={VID}&hl=zh-TW": FakeResp(200, watch_page(tracks), {"Content-Type": "text/html"}),
        TT + "&lang=en&fmt=vtt": FakeResp(200, VTT.encode(), {"Content-Type": "text/vtt"})})
    r = as_("alice").api_post("/api/materials/youtube", json={"url": f"https://youtu.be/{VID}"})
    assert r.status_code == 201 and r.get_json()["demo"] is False


def test_youtube_without_captions_uses_description(app, as_, monkeypatch, real_youtube):
    desc = "本週內容：分頁、分段、TLB、頁面置換演算法（FIFO、LRU、Clock），以及 thrashing 的成因與解法。"
    fake_http(monkeypatch, {f"https://www.youtube.com/watch?v={VID}&hl=zh-TW": FakeResp(
        200, watch_page([], desc=desc), {"Content-Type": "text/html"})})
    alice = as_("alice")
    r = alice.api_post("/api/materials/link", json={"url": f"https://www.youtube.com/watch?v={VID}"})
    assert r.status_code == 201, r.get_data(as_text=True)
    m = app.extensions["store"].materials[r.get_json()["id"]]
    assert m.kind == "pdf" and not m.demo and "頁面置換演算法" in m.pages[0]
    html = alice.get(f"/materials/{m.id}").get_data(as_text=True)
    assert "這部影片沒有字幕" in html and "在 YouTube 看影片" in html


def test_youtube_without_captions_or_description(app, as_, monkeypatch, real_youtube):
    fake_http(monkeypatch, {f"https://www.youtube.com/watch?v={VID}&hl=zh-TW": FakeResp(
        200, watch_page([], desc="短"), {"Content-Type": "text/html"})})
    r = as_("alice").api_post("/api/materials/link", json={"url": f"https://youtu.be/{VID}"})
    assert r.status_code == 404 and r.get_json()["error"] == "no_captions" and used(app) == 0


def test_youtube_link_in_demo_mode_keeps_old_behaviour(app, as_, monkeypatch):
    seen = fake_http(monkeypatch, {})
    alice = as_("alice")
    r = alice.api_post("/api/materials/link", json={"url": f"youtu.be/{VID}"})
    assert r.status_code == 201
    body = r.get_json()
    assert body["source_url"] == f"https://www.youtube.com/watch?v={VID}" and body["demo"] is True and seen == []
    html = alice.get(f"/materials/{body['id']}").get_data(as_text=True)
    assert "在 YouTube 看影片" in html and "看這段" in html
    bad = alice.api_post("/api/materials/link", json={"url": "https://www.youtube.com/channel/UC123"})
    assert bad.status_code == 400 and bad.get_json()["error"] == "bad_url"


def test_unsupported_content_type(app, as_, monkeypatch):
    fake_dns(monkeypatch, {"img.example.edu": "140.118.1.4"})
    fake_http(monkeypatch, {"https://img.example.edu/a.png": FakeResp(200, b"\x89PNG....", {"Content-Type": "image/png"})})
    r = as_("alice").api_post("/api/materials/link", json={"url": "https://img.example.edu/a.png"})
    assert r.status_code == 415 and r.get_json()["error"] == "unsupported_link" and used(app) == 0


def test_page_without_text(app, as_, monkeypatch):
    fake_dns(monkeypatch, {"spa.example.edu": "140.118.1.5"})
    fake_http(monkeypatch, {"https://spa.example.edu/": FakeResp(
        200, b"<html><body><div id=app></div><script>render()</script></body></html>", {"Content-Type": "text/html"})})
    r = as_("alice").api_post("/api/materials/link", json={"url": "https://spa.example.edu/"})
    assert r.status_code == 400 and r.get_json()["error"] == "no_text"


def test_form_blocked_link_shows_friendly_error_and_refunds_quota(app, as_, monkeypatch):
    fake_dns(monkeypatch, {"169.254.169.254": "169.254.169.254"})
    seen = fake_http(monkeypatch, {})
    alice = as_("alice")
    before = len(app.extensions["store"].materials)
    r = alice.post("/materials/link", data={"url": "http://169.254.169.254/latest/meta-data/"})
    assert r.status_code == 302 and seen == []
    html = alice.get("/").get_data(as_text=True)
    assert 'data-reason="blocked_url"' in html and "這個連結不能抓取" in html
    assert len(app.extensions["store"].materials) == before and used(app) == 0


def test_form_success_redirects_to_material(app, as_, monkeypatch):
    fake_dns(monkeypatch, {"os.example.edu": "140.118.1.1"})
    fake_http(monkeypatch, {"https://os.example.edu/week5": FakeResp(200, HTML.encode(), {"Content-Type": "text/html"})})
    r = as_("alice").post("/materials/link", data={"url": "https://os.example.edu/week5"})
    assert r.status_code == 302 and "/materials/" in r.headers["Location"]


def test_link_requires_login_and_csrf(app, as_):
    c = app.test_client()
    assert c.post("/api/materials/link", json={"url": "https://example.com/"}).status_code in (400, 401, 403)
    assert as_("alice").c.post("/api/materials/link", json={"url": "https://example.com/"}).status_code == 400


def test_daily_limit_applies_to_links(app, as_, monkeypatch):
    app.config["UPLOAD_DAILY_LIMIT"] = 1
    fake_dns(monkeypatch, {"os.example.edu": "140.118.1.1"})
    fake_http(monkeypatch, {"https://os.example.edu/week5": FakeResp(200, HTML.encode(), {"Content-Type": "text/html"})})
    alice = as_("alice")
    assert alice.api_post("/api/materials/link", json={"url": "https://os.example.edu/week5"}).status_code == 201
    r = alice.api_post("/api/materials/link", json={"url": "https://os.example.edu/week5"})
    assert r.status_code == 429
