#!/usr/bin/env python3
"""微信读书扫码登录 —— 直连官方接口，不经任何第三方中转。

背景：WeWe RSS 的闭源中转 weread.111965.xyz 已下线，公众号抓取改走
微信读书网页接口，只需一份有效登录 Cookie。

重要实测（2026-11-14）：
  - /web/shelf/sync?userVid=&synckey=0 是登录态的权威判据（返回 bookCount）。
  - /api/mp/cover 可稳定取回公众号最新一篇文章。
  - /web/mp/articles（列表/翻页）对该账号恒返回 -2041 配额风控，
    **与 Cookie 有效性无关**，不能拿它判断登录是否成功（旧版本误判过）。

用法：
  python3 weread_login.py gen     生成新登录二维码 PNG，保存会话 uid
  python3 weread_login.py check   长轮询一次（最长约 70s），成功后保存并验证 Cookie
  python3 weread_login.py renew   用 wr_rt 续期 wr_skey（Cookie 短效，建议每日跑）
  python3 weread_login.py status  查看当前凭据状态并实测有效性
  python3 weread_login.py set-cookie "wr_vid=...; wr_skey=...; wr_rt=..."
                                    手动导入浏览器 Cookie（扫码之外的备选）

凭据文件：data/weread_cookie.json（含 wr_vid / wr_skey / wr_rt 等）
二维码：  outputs/weread_login_qr.png
"""
import json
import os
import sys
import time

import requests

BASE = "https://weread.qq.com"
_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if _ROOT not in sys.path:
    sys.path.insert(0, _ROOT)

from data_access.paths import DATA_DIR as _DATA_DIR, OUTPUTS_DIR, PROJECT_ROOT

ROOT = str(PROJECT_ROOT)
DATA_DIR = str(_DATA_DIR)
SESSION_FILE = os.path.join(DATA_DIR, "weread_session.json")
COOKIE_FILE = os.path.join(DATA_DIR, "weread_cookie.json")
QR_PNG = str(OUTPUTS_DIR / "weread_login_qr.png")
BOOK_ID = "MP_WXS_3946513344"

HEADERS = {
    "User-Agent": "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
                  "AppleWebKit/537.36 (KHTML, like Gecko) "
                  "Chrome/120.0.0.0 Safari/537.36",
    "Accept": "application/json, text/plain, */*",
    "Accept-Language": "zh-CN,zh;q=0.9,en;q=0.8",
    "Origin": BASE,
    "Referer": BASE + "/",
}


def _load(path, default=None):
    if os.path.exists(path):
        with open(path, encoding="utf-8") as f:
            return json.load(f)
    return default if default is not None else {}


def _save(path, obj):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w", encoding="utf-8") as f:
        json.dump(obj, f, ensure_ascii=False, indent=2)


def cookie_header(cookies):
    return "; ".join(f"{k}={v}" for k, v in cookies.items() if v)


def _headers(cookies):
    return {**HEADERS, "Cookie": cookie_header(cookies)}


def verify(cookies):
    """验证 Cookie 登录态：书架接口优先，封面接口兜底。

    绝不用 /web/mp/articles 作判据 —— 该接口对部分账号恒返回 -2041 风控。
    """
    if not cookies.get("wr_vid") or not cookies.get("wr_skey"):
        return False, "缺少 wr_vid / wr_skey"
    h = _headers(cookies)
    shelf_code = "?"
    try:
        r = requests.get(BASE + "/web/shelf/sync",
                         params={"userVid": "", "synckey": 0},
                         headers=h, timeout=20)
        j = r.json()
        shelf_code = j.get("errCode", j.get("errcode", 0))
        if not shelf_code and ("books" in j or "bookCount" in j or "synckey" in j):
            return True, f"登录态有效（书架 {j.get('bookCount', '?')} 本）"
    except Exception as e:
        shelf_code = f"异常 {e}"

    try:
        r = requests.get(BASE + "/api/mp/cover",
                         params={"bookId": BOOK_ID}, headers=h, timeout=20)
        j = r.json()
        if not j.get("errCode") and j.get("title"):
            return True, f"封面接口有效（最新：{str(j['title'])[:34]}）"
        cover_code = j.get("errCode")
    except Exception as e:
        cover_code = f"异常 {e}"

    meaning = {
        -2010: "用户不存在（Cookie 无效）",
        -2012: "登录超时（需 renew 或重新扫码）",
        -2041: "接口级风控/配额，不代表凭据无效",
    }
    return False, (f"书架={shelf_code} {meaning.get(shelf_code, '')} | "
                   f"封面={cover_code} {meaning.get(cover_code, '')}")


def renew_cookies(cookies):
    """用 wr_rt 调用 /web/login/renewal 换新的短效 wr_skey。

    返回 (updated_cookies, note)；失败时返回 (None, note)。
    关键：Cookie 必须注入 Session 的 cookie jar（domain=weread.qq.com），
    否则服务端按游客处理，永不补发完整 Cookie。
    """
    s = requests.Session()
    s.headers.update({**HEADERS, "Content-Type": "application/json"})
    for k, v in cookies.items():
        s.cookies.set(k, v, domain="weread.qq.com", path="/")
    try:
        resp = s.post(
            BASE + "/web/login/renewal",
            data=json.dumps({"rq": "%2Fweb%2Fbook%2Fread", "ql": True},
                            separators=(",", ":")),
            timeout=20,
        )
    except Exception as e:
        return None, f"renewal 异常: {e}"

    updated = dict(cookies)
    new_skey = ""
    for c in s.cookies:
        if c.name in ("wr_vid", "wr_skey", "wr_rt") and c.value:
            updated[c.name] = c.value
            if c.name == "wr_skey":
                new_skey = c.value
    if not new_skey:
        try:
            j = resp.json()
            if isinstance(j, dict):
                for f in ("wr_skey", "skey", "token"):
                    if isinstance(j.get(f), str) and j[f]:
                        updated["wr_skey"] = new_skey = j[f]
                        break
        except Exception:
            pass
    if not new_skey:
        return None, f"renewal 未下发新 wr_skey (HTTP {resp.status_code})"
    return updated, f"HTTP {resp.status_code}，新 wr_skey len={len(new_skey)}"


def _write_cookie(cookies, ok, detail, source):
    _save(COOKIE_FILE, {
        "cookies": cookies,
        "vid": str(cookies.get("wr_vid", "")),
        "verified": ok,
        "verify_detail": detail,
        "updated_at": time.strftime("%Y-%m-%d %H:%M:%S"),
        "source": source,
    })


def gen():
    """生成新的登录二维码。"""
    try:
        import qrcode
    except ImportError:
        print("[error] 缺少 qrcode 库：python3 -m pip install qrcode")
        return 1
    s = requests.Session()
    try:
        r = s.get(BASE + "/api/auth/getLoginUid", headers=HEADERS, timeout=20)
        j = r.json()
        uid = j.get("uid") or j.get("data", {}).get("uid")
    except Exception as e:
        print(f"[error] getLoginUid 失败: {e}")
        return 1
    if not uid:
        print("[error] 未取到 uid")
        return 1
    confirm_url = f"{BASE}/web/confirm?uid={uid}"
    img = qrcode.make(confirm_url)
    os.makedirs(os.path.dirname(QR_PNG), exist_ok=True)
    img.save(QR_PNG)
    _save(SESSION_FILE, {
        "uid": str(uid),
        "created_at": time.time(),
        "cookies": dict(s.cookies),
        "qr_png": os.path.relpath(QR_PNG, ROOT),
    })
    print(f"✅ 二维码已生成: {QR_PNG}")
    print(f"   uid={uid}  有效期约 5 分钟，请用微信扫码并确认登录")
    print("   扫码后运行: python3 scripts/weread_login.py check")
    return 0


def check():
    """长轮询一次扫码结果；成功则保存 Cookie。"""
    sess = _load(SESSION_FILE)
    if not sess.get("uid"):
        print("[error] 无会话，请先运行 gen")
        return 1
    s = requests.Session()
    s.cookies.update(sess.get("cookies", {}))
    try:
        r = s.get(BASE + "/api/auth/getLoginInfo",
                  params={"uid": sess["uid"], "otp": ""},
                  headers=HEADERS, timeout=75)
        data = r.json()
    except Exception as e:
        print(f"[warn] 轮询未返回结果（{e}），可稍后重试 check")
        return 2
    inner = data.get("data") or {}
    succeed = data.get("succeed") or inner.get("succeed")
    if not succeed:
        logic = data.get("logicCode", inner.get("logicCode", ""))
        msg = data.get("msg") or inner.get("msg") or ""
        stage = {
            0: "尚未扫码",
            1: "已扫码，等待手机端点「确认登录」",
            "WAITING": "尚未扫码",
            "LOGIN_TIMEOUT": "二维码已超时，需重新 gen",
            "NEED_OTP": "需要验证码（otp）",
        }.get(logic, "")
        print(f"⏳ 等待扫码: logicCode={logic!r} {stage} {msg}".rstrip())
        return 2

    raw = dict(s.cookies)
    vid = (data.get("vid") or data.get("webLoginVid") or inner.get("vid")
           or inner.get("webLoginVid") or "")
    if vid and not raw.get("wr_vid"):
        raw["wr_vid"] = str(vid)

    # 先验证原始 Set-Cookie；失败再续期后验证（对齐 we-mp-rss 的多候选策略）
    ok, detail = verify(raw)
    cookies, source = raw, "qr_login"
    if not ok and raw.get("wr_rt"):
        renewed, note = renew_cookies(raw)
        print(f"   续期尝试: {note}")
        if renewed:
            ok2, detail2 = verify(renewed)
            if ok2:
                cookies, ok, detail, source = renewed, True, detail2 + "（续期后）", "qr_login+renewal"

    _write_cookie(cookies, ok, detail, source)
    _save(SESSION_FILE, {**sess, "raw_cookies": raw})
    if ok:
        print(f"✅ 登录成功，Cookie 有效（{detail}）")
        print(f"   文件: {COOKIE_FILE}")
        return 0
    print(f"⚠️ 扫码成功但登录态验证未通过：{detail}")
    print("   Cookie 已保存供排查；可 renew / 重新 gen 再扫 / set-cookie 导入")
    return 3


def renew():
    """主动续期（供自动化每日保活）。"""
    d = _load(COOKIE_FILE)
    cookies = d.get("cookies", {})
    if not cookies:
        print("[error] 无凭据文件，请先扫码登录")
        return 1
    ok, detail = verify(cookies)
    updated, note = renew_cookies(cookies)
    print(f"   续期: {note}")
    if updated:
        ok2, detail2 = verify(updated)
        if ok2:
            _write_cookie(updated, True, detail2, "renewal")
            print(f"✅ 续期成功，Cookie 有效（{detail2}）")
            return 0
    _write_cookie(cookies, ok, detail, d.get("source", "unknown"))
    print(f"{'✅ 原 Cookie 仍有效' if ok else '❌ 需重新扫码'}：{detail}")
    return 0 if ok else 3


def set_cookie(raw):
    cookies = {}
    for part in raw.split(";"):
        if "=" in part:
            k, v = part.strip().split("=", 1)
            cookies[k] = v
    ok, detail = verify(cookies)
    _write_cookie(cookies, ok, detail, "manual")
    print(("✅ Cookie 有效" if ok else "⚠️ Cookie 无效") + f"：{detail}")
    return 0 if ok else 3


def status():
    d = _load(COOKIE_FILE)
    if not d.get("cookies"):
        print("无凭据文件。请先运行 gen 扫码，或 set-cookie 导入。")
        return 1
    c = d["cookies"]
    ok, detail = verify(c)
    print(f"凭据来源: {d.get('source')} | 保存时间: {d.get('updated_at')}")
    print(f"字段: {', '.join(sorted(c.keys()))}")
    print(f"wr_vid: {c.get('wr_vid', '(缺)')}")
    print(f"实测: {'✅ ' if ok else '❌ '}{detail}")
    return 0 if ok else 3


def main():
    cmd = sys.argv[1] if len(sys.argv) > 1 else "status"
    if cmd == "gen":
        return gen()
    if cmd == "check":
        return check()
    if cmd == "renew":
        return renew()
    if cmd == "status":
        return status()
    if cmd == "set-cookie":
        if len(sys.argv) < 3:
            print("用法: weread_login.py set-cookie 'wr_vid=...; wr_skey=...; wr_rt=...'")
            return 1
        return set_cookie(sys.argv[2])
    print(__doc__)
    return 1


if __name__ == "__main__":
    sys.exit(main())
