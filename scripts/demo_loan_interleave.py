"""借展交接实机演练：换照与签出交错（对运行中的服务执行，仅用标准库）。

先启动服务（任选其一）：
    python run.py                 # 或 docker compose up --build
然后：
    PYTHONPATH=.pydeps:. python3 scripts/demo_loan_interleave.py [BASE_URL]

演练内容：
  1. 开单→预览→签出→借出中入柜被拒→归还→放行；
  2. 慢速换照进行中签出同一单：签出成功，迟到的换照被拒且不改已签单；
  3. 慢传期间其他馆员照常移柜、签出其他已备好的单；
  4. 重报旧单不能解除后来的借出。
"""
import hashlib
import http.cookiejar
import re
import sys
import threading
import time
import urllib.parse
import urllib.request
import uuid

BASE = (sys.argv[1] if len(sys.argv) > 1 else "http://localhost:8000").rstrip("/")

# 带 Cookie 的会话（flash 消息依赖会话 cookie）
OPENER = urllib.request.build_opener(
    urllib.request.HTTPCookieProcessor(http.cookiejar.CookieJar())
)

FLASH_RE = re.compile(r'<div class="flash ([^"]*)">([^<]+)</div>')


def line(title):
    print(f"\n=== {title} ===")


def show(resp, note=""):
    html = resp.read().decode("utf-8", "replace")
    msgs = FLASH_RE.findall(html)
    for kind, msg in msgs:
        print(f"  [{kind}] {msg}")
    if note:
        print(f"  → {note}")
    return html


def multipart(fields, files):
    boundary = uuid.uuid4().hex
    parts = []
    for k, v in fields.items():
        parts.append(
            f"--{boundary}\r\nContent-Disposition: form-data; "
            f'name="{k}"\r\n\r\n{v}\r\n'.encode()
        )
    for k, (fname, data, mime) in files.items():
        parts.append(
            f"--{boundary}\r\nContent-Disposition: form-data; "
            f'name="{k}"; filename="{fname}"\r\n'
            f"Content-Type: {mime}\r\n\r\n".encode() + data + b"\r\n"
        )
    parts.append(f"--{boundary}--\r\n".encode())
    return b"".join(parts), f"multipart/form-data; boundary={boundary}"


def post(path, fields=None, files=None):
    if files:
        body, ctype = multipart(fields or {}, files)
    else:
        body = "&".join(f"{k}={urllib.parse.quote(str(v))}"
                        for k, v in (fields or {}).items()).encode()
        ctype = "application/x-www-form-urlencoded"
    req = urllib.request.Request(BASE + path, data=body,
                                 headers={"Content-Type": ctype})
    return OPENER.open(req, timeout=30)


def post_slow(path, fields, files, chunk=4096, delay=0.25, label="慢传"):
    """分块慢速上传（chunked 编码），模拟一张慢传的照片。"""
    body, ctype = multipart(fields, files)

    def trickle():
        for i in range(0, len(body), chunk):
            time.sleep(delay)
            yield body[i:i + chunk]

    req = urllib.request.Request(BASE + path, data=trickle(),
                                 headers={"Content-Type": ctype})
    try:
        resp = OPENER.open(req, timeout=120)
        show(resp, f"{label}完成")
    except Exception as exc:  # noqa: BLE001
        print(f"  {label}异常：{exc}")


def get(path):
    return OPENER.open(BASE + path, timeout=30)


def main():
    suf = uuid.uuid4().hex[:6]
    print(f"目标服务：{BASE}（本次展品名带后缀 {suf}）")

    line("建档：柜 C；展品 甲（在柜）、乙（柜外）、丙（柜外）")
    show(post("/cases", {"name": f"C-{suf}"}))
    show(post("/exhibits", {"name": f"甲-{suf}", "limit_lux_min": "100000",
                            "case_id": "1"}))
    show(post("/exhibits", {"name": f"乙-{suf}", "limit_lux_min": "100000",
                            "case_id": ""}))
    show(post("/exhibits", {"name": f"丙-{suf}", "limit_lux_min": "100000",
                            "case_id": ""}))

    line("乙：开单 → 预览 → 签出；借出中入柜被拒；归还后放行")
    show(post("/loans", {"exhibit_id": "2", "receiver": "省博物馆",
                         "condition": "纸面完好"},
              {"photo": ("old.png", b"\x89PNG" + b"OLD" * 800, "image/png")}),
         "开单（含照片）")
    show(post("/loans/1/preview"), "确认预览")
    show(post("/loans/1/sign"), "签出")
    show(post("/exhibits/2/move", {"case_id": "1"}), "借出中入柜应被拒")

    line("丙：开单并预览；随后慢速换照与签出交错")
    show(post("/loans", {"exhibit_id": "3", "receiver": "市图书馆",
                         "condition": "边角微卷"},
              {"photo": ("v1.png", b"\x89PNG" + b"V1" * 1200, "image/png")}),
         "开单")
    show(post("/loans/2/preview"), "预览 v1 照片")
    big_photo = b"\x89PNG" + b"V2" * 40000          # ~80 KiB，慢传约 20 秒
    t = threading.Thread(
        target=post_slow,
        args=("/loans/2/photo", {},
              {"photo": ("v2.png", big_photo, "image/png")}),
        kwargs={"label": "迟到换照"},
        daemon=True,
    )
    t.start()
    time.sleep(1.0)     # 让换照先开始慢传
    show(post("/exhibits/1/move", {"case_id": ""}),
         "慢传期间：甲移出展柜（应照常完成）")
    show(post("/loans/2/sign"), "慢传期间：签出丙的单（应成功，冻结 v1）")
    t.join()
    html = get("/loans/2").read().decode("utf-8", "replace")
    sha_v1 = re.search(r"SHA-256 <code>([0-9a-f]{64})</code>", html)
    expect = hashlib.sha256(b"\x89PNG" + b"V1" * 1200).hexdigest()
    print(f"  → 签出原片哈希与 v1 一致：{bool(sha_v1) and sha_v1.group(1) == expect}")

    line("下载签出原片（凭单号，流式）")
    data = get("/loans/2/signed-photo").read()
    v1_bytes = b"\x89PNG" + b"V1" * 1200
    print(f"  → 取回 {len(data)} 字节，与 v1 原片一致：{data == v1_bytes}")

    line("乙：归还 → 再借出（新单）→ 重报旧单不能解除后来的借出")
    show(post("/loans/1/return"), "乙凭单归还")
    show(post("/exhibits/2/move", {"case_id": "1"}), "归还后入柜放行")
    show(post("/exhibits/2/move", {"case_id": ""}), "再移出准备二次借出")
    show(post("/loans", {"exhibit_id": "2", "receiver": "大学图书馆",
                         "condition": "新增一处指痕"},
              {"photo": ("p2.png", b"\x89PNG" + b"P2" * 900, "image/png")}),
         "二次借展开单")
    show(post("/loans/3/preview"), "预览")
    show(post("/loans/3/sign"), "签出（新借出）")
    show(post("/loans/1/return"), "重报旧单 #1 归还应被拒")
    show(post("/exhibits/2/move", {"case_id": "1"}), "新借出仍在，入柜仍被拒")

    print("\n演练完成。")


if __name__ == "__main__":
    main()
