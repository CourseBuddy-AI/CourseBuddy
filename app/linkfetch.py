"""
伺服器代替使用者去抓一個網址（app/links.py 的「貼課程相關連結」用）。

這裡是整個專案唯一照「使用者給的網址」去連線的地方，所以專門擋 SSRF
（有人貼 http://127.0.0.1/admin、http://169.254.169.254/ 之類的內部網址，讓伺服器替他去讀）：

  1. 只接受 http／https，不能帶帳號密碼（user@host），port 只能是預設的 80／443。
  2. 自己先做 DNS 查詢，查到的「每一個」IP 都必須是公開網路位址：
     私有網段（10.x、172.16–31.x、192.168.x）、localhost、link-local（含雲端 metadata 169.254.169.254）、
     CGNAT 100.64/10、multicast、保留位址、IPv6 的 ::1／fc00::/7／fe80::/10，以及包住這些位址的
     IPv4-mapped／6to4／Teredo 都擋。
  3. 連線時直接連「剛剛檢查過的那個 IP」（_PinnedHTTP(S)Connection），不再讓系統重新查一次 DNS，
     避免 DNS rebinding（查的時候是公開 IP、連的時候變成 127.0.0.1）。HTTPS 的憑證和 SNI 還是驗原本的網域。
  4. 不讓 urllib3 自動跟轉址；每一次轉址都回到第 1 步重新檢查，最多 MAX_REDIRECTS 次。
  5. 連線逾時、每次讀取逾時、整體時間上限都有；內容邊讀邊算大小，超過上限立刻停（不先整包讀進來）。
  6. 不走環境變數裡的 proxy（直接用 urllib3 的 ConnectionPool），也不帶任何 cookie 或使用者資料。

只用 requirements.txt 裡已經有的套件（urllib3、certifi 是 requests 帶進來的），不用付費服務。
"""
from __future__ import annotations

import ipaddress
import socket
import time
from dataclasses import dataclass
from urllib.parse import urljoin, urlsplit, urlunsplit

import certifi
from urllib3.connection import HTTPConnection, HTTPSConnection
from urllib3.connectionpool import HTTPConnectionPool, HTTPSConnectionPool
from urllib3.exceptions import ConnectTimeoutError, HTTPError, NewConnectionError
from urllib3.util import connection as _u3conn
from urllib3.util.timeout import Timeout

MAX_URL_LEN = 500
MAX_REDIRECTS = 3
CONNECT_TIMEOUT = 5.0     # 秒
READ_TIMEOUT = 10.0       # 每次讀取最多等幾秒
TOTAL_SECONDS = 20.0      # 整個抓取（含轉址）最多幾秒，防止對方很慢很慢地一點一點送
CHUNK = 64 * 1024
USER_AGENT = "CourseBuddy/1.0 (course material import)"
REDIRECT_CODES = {301, 302, 303, 307, 308}

# 方便測試替換（tests/test_links.py 會換成假的 DNS）
_getaddrinfo = socket.getaddrinfo


class LinkError(Exception):
    def __init__(self, status: int, reason: str, message: str):
        super().__init__(message)
        self.status, self.reason, self.message = status, reason, message


@dataclass
class Fetched:
    url: str              # 最後拿到內容的網址（轉址之後）
    content_type: str     # 小寫、去掉 ;charset 之後的 MIME
    charset: str | None
    data: bytes


# ---------------- 1. 網址本身 ----------------
def check_url(url: str):
    """檢查網址格式，回傳 urlsplit 結果。不合格丟 LinkError(bad_link)。"""
    url = (url or "").strip()
    if not url or len(url) > MAX_URL_LEN:
        raise LinkError(400, "bad_link", "網址是空的或太長了")
    if any(ord(c) < 0x21 or ord(c) == 0x7f for c in url):
        raise LinkError(400, "bad_link", "網址裡有不能用的字元")
    try:
        parts = urlsplit(url)
        port = parts.port
    except ValueError:
        raise LinkError(400, "bad_link", "這不是一個完整的網址")
    if parts.scheme not in ("http", "https"):
        raise LinkError(400, "bad_link", "只接受 http:// 或 https:// 開頭的網址")
    if parts.username is not None or parts.password is not None or "@" in parts.netloc:
        raise LinkError(400, "bad_link", "網址裡不能帶帳號密碼")
    if not parts.hostname:
        raise LinkError(400, "bad_link", "網址裡沒有網站名稱")
    if port not in (None, 80, 443):
        raise LinkError(400, "blocked_url", "只能連一般網站的預設連接埠（80／443）")
    return parts


def normalize(url: str) -> str:
    """存起來給人看的網址：去掉 #後面，其餘照原樣（帳號密碼在 check_url 已經擋掉）。"""
    p = check_url(url)
    return urlunsplit((p.scheme, p.netloc.lower(), p.path or "/", p.query, ""))


# ---------------- 2. IP 是不是公開網路 ----------------
def is_public_ip(ip: str) -> bool:
    try:
        addr = ipaddress.ip_address(ip.split("%", 1)[0])
    except ValueError:
        return False
    if isinstance(addr, ipaddress.IPv6Address):
        inner = addr.ipv4_mapped or addr.sixtofour or (addr.teredo[1] if addr.teredo else None)
        if inner is not None and not is_public_ip(str(inner)):
            return False
        if addr.teredo:            # Teredo 連到哪裡不好判斷，一律不連
            return False
    return addr.is_global and not (addr.is_multicast or addr.is_private or addr.is_loopback
                                   or addr.is_link_local or addr.is_reserved or addr.is_unspecified)


def resolve(host: str, port: int) -> str:
    """查 DNS；查到的每一個 IP 都要是公開位址，回傳要連的那一個。"""
    try:
        infos = _getaddrinfo(host, port, type=socket.SOCK_STREAM)
    except (socket.gaierror, UnicodeError, OSError):
        raise LinkError(502, "fetch_failed", "找不到這個網站，請確認網址有沒有打錯")
    ips = []
    for info in infos:
        ip = str(info[4][0])
        if ip not in ips:
            ips.append(ip)
    if not ips:
        raise LinkError(502, "fetch_failed", "找不到這個網站，請確認網址有沒有打錯")
    if not all(is_public_ip(ip) for ip in ips):
        raise LinkError(400, "blocked_url", "這個網址指向內部網路或本機，基於安全不能抓取")
    return ips[0]


# ---------------- 3. 只連檢查過的 IP ----------------
class _PinnedMixin:
    def __init__(self, *args, pinned_ip: str, **kwargs):
        self._pinned_ip = pinned_ip
        super().__init__(*args, **kwargs)

    def _new_conn(self):
        # 和 urllib3 的 HTTPConnection._new_conn 一樣，只是連線目標換成已檢查的 IP（不再查 DNS）。
        try:
            sock = _u3conn.create_connection((self._pinned_ip, self.port), self.timeout,
                                             source_address=self.source_address,
                                             socket_options=self.socket_options)
        except socket.timeout as e:
            raise ConnectTimeoutError(self, f"Connection to {self.host} timed out") from e
        except OSError as e:
            raise NewConnectionError(self, f"Failed to establish a new connection: {e}") from e
        return sock


class _PinnedHTTPConnection(_PinnedMixin, HTTPConnection):
    pass


class _PinnedHTTPSConnection(_PinnedMixin, HTTPSConnection):
    pass


def _pool(parts, ip: str):
    timeout = Timeout(connect=CONNECT_TIMEOUT, read=READ_TIMEOUT)
    if parts.scheme == "https":
        pool = HTTPSConnectionPool(parts.hostname, parts.port or 443, timeout=timeout, maxsize=1,
                                   retries=False, cert_reqs="CERT_REQUIRED", ca_certs=certifi.where(),
                                   pinned_ip=ip)
        pool.ConnectionCls = _PinnedHTTPSConnection
    else:
        pool = HTTPConnectionPool(parts.hostname, parts.port or 80, timeout=timeout, maxsize=1,
                                  retries=False, pinned_ip=ip)
        pool.ConnectionCls = _PinnedHTTPConnection
    return pool


def _open(parts, ip: str):
    """送出 GET，回傳還沒讀內容的 response 和 pool（呼叫的人負責關）。測試可以換掉這個函式。"""
    pool = _pool(parts, ip)
    path = parts.path or "/"
    if parts.query:
        path += "?" + parts.query
    resp = pool.urlopen("GET", path, redirect=False, retries=False, preload_content=False,
                        headers={"User-Agent": USER_AGENT,
                                 "Accept": "text/html,application/xhtml+xml,application/pdf,text/vtt,"
                                           "text/plain;q=0.9,*/*;q=0.5",
                                 "Accept-Encoding": "identity"})
    return resp, pool


# ---------------- 4＋5. 抓內容 ----------------
def fetch(url: str, max_bytes: int) -> Fetched:
    deadline = time.monotonic() + TOTAL_SECONDS
    for _ in range(MAX_REDIRECTS + 1):
        parts = check_url(url)
        ip = resolve(parts.hostname, parts.port or (443 if parts.scheme == "https" else 80))
        try:
            resp, pool = _open(parts, ip)
        except HTTPError:
            raise LinkError(502, "fetch_failed", "連不上這個網站，等一下再試，或改下載檔案後上傳")
        try:
            if resp.status in REDIRECT_CODES:
                loc = resp.headers.get("Location")
                if not loc:
                    raise LinkError(502, "fetch_failed", "這個網站回了轉址但沒有說要去哪裡")
                url = urljoin(url, loc.strip())
                continue                                   # 回到迴圈開頭：新網址重新檢查、重新查 DNS
            if resp.status != 200:
                raise LinkError(502, "fetch_failed", f"這個網址打不開（網站回應 {resp.status}）")
            length = resp.headers.get("Content-Length")
            if length and length.isdigit() and int(length) > max_bytes:
                raise LinkError(413, "too_large", f"內容超過 {max_bytes // (1024 * 1024) or 1} MB 上限")
            buf = bytearray()
            try:
                for chunk in resp.stream(CHUNK):
                    buf += chunk
                    if len(buf) > max_bytes:
                        raise LinkError(413, "too_large", f"內容超過 {max_bytes // (1024 * 1024) or 1} MB 上限")
                    if time.monotonic() > deadline:
                        raise LinkError(504, "fetch_failed", "這個網站回應太慢，請改下載檔案後上傳")
            except HTTPError:
                raise LinkError(502, "fetch_failed", "讀取這個網址的內容時中斷了，等一下再試")
            ctype = (resp.headers.get("Content-Type") or "").lower()
            mime, _, params = ctype.partition(";")
            charset = None
            for p in params.split(";"):
                k, _, v = p.strip().partition("=")
                if k == "charset" and v:
                    charset = v.strip().strip('"\'')
            return Fetched(url=url, content_type=mime.strip(), charset=charset, data=bytes(buf))
        finally:
            resp.release_conn()
            pool.close()
    raise LinkError(400, "fetch_failed", f"轉址太多次（超過 {MAX_REDIRECTS} 次），請直接貼最後的網址")
