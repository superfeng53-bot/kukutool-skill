#!/usr/bin/env python3
"""KuKuTool (dy.kukutool.com) pure-HTTP parse + local download.

Usage:
  python3 download.py "https://weixin.qq.com/sph/..."
  python3 download.py "URL" --out ~/Downloads/kukutool --audio
  python3 download.py "URL" --json-only
"""

from __future__ import annotations

import argparse
import base64
import hashlib
import json
import os
import random
import re
import subprocess
import sys
import string
import tempfile
import time
import urllib.parse
from pathlib import Path

try:
    from cryptography.hazmat.primitives.ciphers.aead import AESGCM
    from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes
    from cryptography.hazmat.primitives import padding
except ImportError:
    print("缺少 cryptography，请执行: pip3 install cryptography", file=sys.stderr)
    sys.exit(1)

BASE = "https://dy.kukutool.com"
UA = (
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
    "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)

# ---- 本地直连模式（绕过 Clash/GGDD fake-ip 与代理）----
# 背景：macOS 上 Clash/GGDD 开 TUN + DNS 劫持后，国内域名（dy.kukutool.com、
# *.douyinvod.com 等）会被解析成 fake-ip 198.18.x.x 并送进代理节点。若代理节点
# 失效/未列出国规则，解析与 CDN 下载都会失败。--direct 用 DoH 直接查国内 DNS
# 拿真实 IP，并让 curl 忽略系统 HTTP(S)_PROXY，全程走本地流量。
# 做法：--noproxy '*' 关代理；--resolve 固定 DoH 服务器 IP；--doh-url 走阿里 DoH。
DOH_HOST = "dns.alidns.com"
DOH_IP = "223.5.5.5"
DOH_ARGS = [
    "--noproxy", "*",
    "--resolve", f"{DOH_HOST}:443:{DOH_IP}",
    "--doh-url", f"https://{DOH_HOST}/dns-query",
]
_DIRECT = False  # main() 里按 --direct 设置；下面两个 curl 封装统一读取
_PROXY = ""  # main() 里按 --proxy / KUKU_PROXY 设置；非空时 curl 走 -x 指定代理
# 本机 Clash/GGDD 的 TUN/fake-ip 会让 curl 偶发 SSL_ERROR_SYSCALL（exit 35）等
# 连接层失败（实测约 1/3 概率）；这里统一自动退避重试，避免一次抖动就整单失败。
CONN_RETRIES = 8


def _conn_error_message(what: str, detail: str = "") -> str:
    msg = (
        f"{what}连接失败（已自动重试 {CONN_RETRIES} 次）：可能被本机 Clash/GGDD 的 TUN/fake-ip 劫持或代理节点抖动。\n"
        "可尝试：① --proxy http://127.0.0.1:9674 显式走本机 Clash 代理；"
        "② --direct 本地直连（阿里 DoH 解析真实 IP、忽略代理）；"
        "③ 检查当前 shell 的 HTTP(S)_PROXY 环境变量是否指向不可用代理。"
    )
    if detail:
        msg += f"\n{detail}"
    return msg

DECRYPT_KEY = "12345678901234567890123456789013"
FALLBACK_PROFILE = {
    "id": "20260907",
    "authRoute": "auth-970b03",
    "authResponseFields": {"key": "k_970b03", "seed": "s_970b03"},
    "parseRequestFields": {
        "key": "k_970b03",
        "payload": "p_970b03",
        "iv": "i_970b03",
        "version": "r_970b03",
    },
}
UWX_ID_RE = re.compile(r"^uwx(?:s)?_[A-Za-z0-9_-]{1,250}$")



def uwx_id_path() -> Path:
    return Path(__file__).resolve().parent / ".state" / "uwx_id"


def valid_uwx_id(value: str) -> bool:
    return bool(value) and len(value) <= 255 and bool(UWX_ID_RE.fullmatch(value))


def generate_uwx_id() -> str:
    # Official UwxIdProvider: "uwx_" + last 6 digits of Date.now() + 4 base36 + 2 uppercase.
    ts = str(int(time.time() * 1000))[-6:]
    mid = "".join(random.choice("0123456789abcdefghijklmnopqrstuvwxyz") for _ in range(4))
    tail = "".join(random.choice(string.ascii_uppercase) for _ in range(2))
    return f"uwx_{ts}{mid}{tail}"


def load_or_create_uwx_id() -> str:
    env = (os.environ.get("KUKU_UWX_ID") or "").strip()
    if valid_uwx_id(env):
        return env
    path = uwx_id_path()
    if path.exists():
        stored = path.read_text(encoding="utf-8").strip()
        if valid_uwx_id(stored):
            return stored
    uid = generate_uwx_id()
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(uid + "\n", encoding="utf-8")
    return uid


WAF_MARK = b'<script src="/_guard/auto.js"'


def is_waf_body(raw: bytes) -> bool:
    return bool(raw) and WAF_MARK in raw[:200]


def _cookie_lines(jar: str) -> list[str]:
    path = Path(jar)
    if not path.exists():
        return []
    return path.read_text(encoding="utf-8", errors="ignore").splitlines()


def read_cookie(jar: str, name: str) -> str | None:
    last = None
    for line in _cookie_lines(jar):
        raw = line[len("#HttpOnly_"):] if line.startswith("#HttpOnly_") else line
        if not raw or raw.startswith("#"):
            continue
        parts = raw.split("\t")
        if len(parts) >= 7 and parts[5] == name:
            last = parts[6]
    return last


def write_cookie(jar: str, name: str, value: str, domain: str = "dy.kukutool.com", path: str = "/") -> None:
    kept: list[str] = []
    for line in _cookie_lines(jar):
        raw = line[len("#HttpOnly_"):] if line.startswith("#HttpOnly_") else line
        parts = raw.split("\t")
        if len(parts) >= 7 and parts[5] == name:
            continue
        kept.append(line)
    if not any(l.startswith("# Netscape") for l in kept):
        kept = ["# Netscape HTTP Cookie File", ""] + kept
    kept.append(f"{domain}\tFALSE\t{path}\tFALSE\t0\t{name}\t{value}")
    Path(jar).write_text("\n".join(kept) + "\n", encoding="utf-8")


def js_parse_int(s: str) -> int:
    m = re.match(r"[0-9]+", s or "")
    if not m:
        raise ValueError(f"无法从 guard 解析数字: {s!r}")
    return int(m.group(0), 10)


def rc4_bytes(text: str, key: str) -> bytes:
    s = list(range(256))
    j = 0
    for i in range(256):
        j = (j + s[i] + ord(key[i % len(key)])) % 256
        s[i], s[j] = s[j], s[i]
    i = j = 0
    out = bytearray()
    for ch in text:
        i = (i + 1) % 256
        j = (j + s[i]) % 256
        s[i], s[j] = s[j], s[i]
        out.append(ord(ch) ^ s[(s[i] + s[j]) % 256])
    return bytes(out)


def guardret_from_guard(guard: str) -> str:
    # Official /_guard/auto.js: RC4(str(parseInt(guard[12:])*2+16), guard[:8]) then btoa.
    key = guard[:8]
    guard_arg = js_parse_int(guard[12:]) * 2 + 18 - 2
    return base64.b64encode(rc4_bytes(str(guard_arg), key)).decode()


def apply_guardret(cookie_jar: str) -> bool:
    guard = read_cookie(cookie_jar, "guard")
    if not guard:
        return False
    write_cookie(cookie_jar, "guardret", guardret_from_guard(guard))
    return True


def curl(
    method: str,
    url: str,
    data: dict | None = None,
    cookie_jar: str | None = None,
    out_file: str | None = None,
    extra_headers: list[str] | None = None,
    max_waf_retries: int = 2,
) -> tuple[int, bytes]:
    cmd = [
        "curl",
        "-sS",
        "-L",
        "-X",
        method,
        "-A",
        UA,
        "-H",
        "Accept: application/json, text/plain, */*",
        "-H",
        f"Origin: {BASE}",
        "-H",
        f"Referer: {BASE}/",
        "-H",
        "Accept-Language: zh-CN,zh;q=0.9",
        "-w",
        "\n__HTTP_STATUS__:%{http_code}",
    ]
    if _DIRECT:
        # --noproxy/DOH 参数要放在 URL 之前；插在固定 header 之后即可。
        cmd[1:1] = DOH_ARGS
    elif _PROXY:
        # 显式 -x 会覆盖环境变量里的 HTTP(S)_PROXY；也要放在 URL 之前。
        cmd[1:1] = ["-x", _PROXY]
    if cookie_jar:
        cmd += ["-c", cookie_jar, "-b", cookie_jar]
    if extra_headers:
        for h in extra_headers:
            cmd += ["-H", h]
    body_file = None
    if data is not None:
        body_file = tempfile.NamedTemporaryFile(delete=False, suffix=".json")
        body_file.write(json.dumps(data, ensure_ascii=False).encode())
        body_file.close()
        cmd += ["-H", "Content-Type: application/json", "--data-binary", f"@{body_file.name}"]
    if out_file:
        # write body to file; status still on stdout via -w after body... use -o + -w on stderr-ish.
        # Simpler: download separately without status in body.
        pass
    cmd.append(url)
    try:
        st, body = 0, b""
        attempts = 1 + max(0, max_waf_retries)
        for attempt in range(attempts):
            out = None
            last_err: subprocess.CalledProcessError | None = None
            for conn_try in range(CONN_RETRIES):
                try:
                    out = subprocess.check_output(cmd, stderr=subprocess.PIPE)
                    break
                except subprocess.CalledProcessError as e:
                    last_err = e
                    if conn_try + 1 < CONN_RETRIES:
                        time.sleep(min(2.0, 0.8 + 0.4 * conn_try))
            if out is None:
                detail = ""
                if last_err is not None:
                    err = (last_err.stderr or b"").decode("utf-8", "ignore").strip()
                    if err:
                        detail = f"curl: {err}"
                raise RuntimeError(_conn_error_message("解析请求 ", detail))
            if b"__HTTP_STATUS__:" not in out:
                st, body = 0, out
            else:
                body, st_raw = out.rsplit(b"__HTTP_STATUS__:", 1)
                st = int(st_raw.strip())
            if not (
                cookie_jar
                and is_waf_body(body)
                and attempt + 1 < attempts
                and apply_guardret(cookie_jar)
            ):
                break
    finally:
        if body_file is not None:
            os.unlink(body_file.name)
    return st, body


def download_referer(url: str) -> str | None:
    """CDN hosts often reject kukutool Referer (XHS returns 403)."""
    host = urllib.parse.urlparse(url).netloc.lower()
    if "xhscdn.com" in host or "xiaohongshu.com" in host or "rednote.com" in host:
        return "https://www.xiaohongshu.com/"
    if "douyin" in host or "byteimg" in host or "tiktokcdn" in host:
        return "https://www.douyin.com/"
    return f"{BASE}/"


def curl_download(url: str, dest: Path) -> None:
    dest.parent.mkdir(parents=True, exist_ok=True)
    cmd = [
        "curl",
        "-sSL",
        "-A",
        UA,
        "--fail",
        "--max-time",
        "300",
        "-o",
        str(dest),
        url,
    ]
    ref = download_referer(url)
    if ref:
        # Insert after UA args: curl -sSL -A UA -H Referer ...
        cmd[4:4] = ["-H", f"Referer: {ref}"]
    if _DIRECT:
        cmd[1:1] = DOH_ARGS
    elif _PROXY:
        cmd[1:1] = ["-x", _PROXY]
    last_err: subprocess.CalledProcessError | None = None
    for conn_try in range(CONN_RETRIES):
        try:
            subprocess.check_call(cmd)
            return
        except subprocess.CalledProcessError as e:
            last_err = e
            # 重试前清掉半截文件，避免失败后残留残片被当成成品
            try:
                if dest.exists():
                    dest.unlink()
            except OSError:
                pass
            if conn_try + 1 < CONN_RETRIES:
                time.sleep(min(2.0, 0.8 + 0.4 * conn_try))
    raise RuntimeError(_conn_error_message(f"下载媒体 {url} ", str(last_err or "")))


def discover_profile(cookie_jar: str) -> dict:
    """Load active auth profile from frontend chunk; fall back to known profile."""
    st, html = curl("GET", f"{BASE}/", cookie_jar=cookie_jar)
    if st != 200:
        return FALLBACK_PROFILE
    text = html.decode("utf-8", "ignore")
    chunks = re.findall(r"/_next/static/chunks/([0-9]+-[a-f0-9]+\.js)", text)
    # Prefer the chunk that historically embeds the profile JSON.
    candidates = [c for c in chunks if c.startswith("9802-")] + chunks
    for name in candidates[:12]:
        st, js = curl(
            "GET",
            f"{BASE}/_next/static/chunks/{name}",
            cookie_jar=cookie_jar,
            max_waf_retries=0,
        )
        if st != 200:
            continue
        m = re.search(
            r"JSON\.parse\('(\{\"activeProfileId\":.*?\})'\)",
            js.decode("utf-8", "ignore"),
        )
        if not m:
            continue
        try:
            cfg = json.loads(m.group(1))
            active = cfg.get("activeProfileId")
            for p in cfg.get("profiles") or []:
                if p.get("id") == active:
                    return p
            if cfg.get("profiles"):
                return cfg["profiles"][0]
        except json.JSONDecodeError:
            continue
    return FALLBACK_PROFILE


def remap_b64(s: str) -> str:
    src = "ZYXABCDEFGHIJKLMNOPQRSTUVWzyxabcdefghijklmnopqrstuvw9876543210-_"
    dst = "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789+/"
    return "".join(dst[src.index(ch)] if ch in src else ch for ch in s)


def rev8(s: str, n: int = 8) -> str:
    return "".join(s[i : i + n][::-1] for i in range(0, len(s), n))


def xor90(s: str, t: int = 90) -> str:
    return "".join(chr(ord(c) ^ t) for c in s)


def kukudemethod(data: str, iv: str, key: str = DECRYPT_KEY) -> dict:
    d = remap_b64(rev8(xor90(data)))
    p = remap_b64(rev8(xor90(iv)))
    ct = base64.b64decode(d)
    ivb = base64.b64decode(p)
    keyb = hashlib.sha256(key.encode()).digest()
    cipher = Cipher(algorithms.AES(keyb), modes.CBC(ivb))
    dec = cipher.decryptor()
    pt = dec.update(ct) + dec.finalize()
    unpad = padding.PKCS7(128).unpadder()
    pt = unpad.update(pt) + unpad.finalize()
    return json.loads(pt.decode())


def encrypt_params(params: dict, auth_key: str, auth_seed: str, profile: dict) -> dict:
    key = hashlib.sha256(f"{auth_key}:{auth_seed}".encode()).digest()
    iv = os.urandom(12)
    ct = AESGCM(key).encrypt(iv, json.dumps(params, ensure_ascii=False).encode(), None)
    pf = profile["parseRequestFields"]
    return {
        "version": 3,
        pf["key"]: auth_key,
        pf["payload"]: base64.b64encode(ct).decode(),
        pf["version"]: 1,
        pf["iv"]: base64.b64encode(iv).decode(),
    }


def extract_first_url(text: str) -> str:
    m = re.search(r"https?://[^\s\"'<>]+", text)
    if not m:
        raise ValueError("未找到有效链接")
    return m.group(0).rstrip(")。,.，")


def parse_media(share_url: str) -> dict:
    with tempfile.TemporaryDirectory() as td:
        jar = str(Path(td) / "cookies.txt")
        Path(jar).write_text("")
        curl("GET", f"{BASE}/", cookie_jar=jar)
        profile = discover_profile(jar)
        uwx_id = load_or_create_uwx_id()
        # Official page checks entitlement first and sends uwx_id in clear JSON.
        st, raw = curl(
            "POST",
            f"{BASE}/api/parse-entitlement-status",
            data={
                "uwx_id": uwx_id,
                "page_path": "/",
                "request_url": share_url,
                "totalSuccessCount": "0",
            },
            cookie_jar=jar,
        )
        if st == 429 or (raw and b"securityDialog" in raw):
            raise RuntimeError(f"entitlement 失败 HTTP {st}: {raw[:300]!r}")
        auth_body = {"requestURL": share_url, "pagePath": "/", "mode": "single"}
        st, raw = curl(
            "POST",
            f"{BASE}/api/{profile['authRoute']}",
            data=auth_body,
            cookie_jar=jar,
        )
        if st != 200 or is_waf_body(raw):
            raise RuntimeError(f"auth 失败 HTTP {st}: {raw[:300]!r}")
        try:
            auth = json.loads(raw.decode())
        except json.JSONDecodeError as e:
            raise RuntimeError(f"auth 响应不是 JSON: {raw[:300]!r}") from e
        af = profile["authResponseFields"]
        auth_key = auth.get(af["key"]) or auth.get("authKey")
        auth_seed = auth.get(af["seed"]) or auth.get("authSeed")
        if not auth_key or not auth_seed:
            raise RuntimeError(f"auth 响应缺少密钥字段: {list(auth.keys())}")

        params = {
            "requestURL": share_url,
            "captchaKey": "",
            "captchaInput": "",
            "totalSuccessCount": "0",
            "successCount": "0",
            "firstSuccessDate": "",
            "pagePath": "/",
            "uwx_id": uwx_id,
            "isMobile": "false",
            "geoipIp": "",
            "confirmPurchased": "",
            "qualityTier": "",
            "quoteToken": "",
        }
        body = encrypt_params(params, auth_key, auth_seed, profile)
        st, raw = curl("POST", f"{BASE}/api/parse", data=body, cookie_jar=jar)
        if st != 200 or is_waf_body(raw):
            raise RuntimeError(f"parse 失败 HTTP {st}: {raw[:400]!r}")
        try:
            resp = json.loads(raw.decode("utf-8", "surrogateescape"))
        except json.JSONDecodeError as e:
            raise RuntimeError(f"parse 响应不是 JSON: {raw[:400]!r}") from e
        if resp.get("status") != 0:
            raise RuntimeError(f"parse 业务失败: {json.dumps(resp, ensure_ascii=False)[:800]}")
        data = resp.get("data")
        if resp.get("encrypt"):
            data = kukudemethod(resp["data"], resp["iv"])
        if not isinstance(data, dict):
            raise RuntimeError(f"无法解析媒体数据: {type(data)}")
        return data


def sanitize_filename(name: str, fallback: str = "media") -> str:
    name = re.sub(r"[\\/:*?\"<>|\n\r\t]+", "_", name).strip(" ._")
    return (name[:80] or fallback)


def _quality_score(info: dict) -> tuple[int, int]:
    """Prefer 超高清/原画, then larger size. `url`/`videos[].url` is often 正常档."""
    t = str(info.get("type") or "")
    try:
        size = int(info.get("size") or 0)
    except (TypeError, ValueError):
        size = 0
    rank = 0
    if any(k in t for k in ("超高清", "原画", "4K", "4k")):
        rank = 3
    elif "高清" in t or "1080" in t:
        rank = 2
    elif t:
        rank = 1
    return (rank, size)


def pick_video_url(data: dict) -> str | None:
    cands: list[dict] = []
    for v in data.get("videos") or []:
        if isinstance(v, dict):
            infos = v.get("video_fullinfo") or []
            if infos:
                for info in infos:
                    if isinstance(info, dict) and info.get("url"):
                        cands.append(info)
            elif v.get("url"):
                cands.append(v)
        elif isinstance(v, str) and v:
            cands.append({"url": v, "type": "", "size": 0})
    if cands:
        best = max(cands, key=_quality_score)
        return best.get("url")
    return data.get("url") or None


def extract_audio(video_path: Path, audio_path: Path) -> Path:
    audio_path.parent.mkdir(parents=True, exist_ok=True)
    # Prefer stream copy for AAC; fall back to re-encode.
    try:
        subprocess.check_call(
            [
                "ffmpeg",
                "-y",
                "-i",
                str(video_path),
                "-vn",
                "-acodec",
                "copy",
                str(audio_path),
            ],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
    except subprocess.CalledProcessError:
        audio_path = audio_path.with_suffix(".m4a")
        subprocess.check_call(
            [
                "ffmpeg",
                "-y",
                "-i",
                str(video_path),
                "-vn",
                "-acodec",
                "aac",
                str(audio_path),
            ],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
    return audio_path


def main() -> int:
    ap = argparse.ArgumentParser(description="KuKuTool 纯请求解析并本地下载")
    ap.add_argument("url", help="分享链接或含链接的文本")
    ap.add_argument("--out", default=str(Path.home() / "Downloads" / "kukutool"), help="输出目录")
    ap.add_argument("--audio", action="store_true", help="额外用 ffmpeg 从视频抽出音频")
    ap.add_argument("--video-only", action="store_true", help="只下载视频")
    ap.add_argument("--audio-only", action="store_true", help="下载视频后只保留音频")
    ap.add_argument("--json-only", action="store_true", help="只打印解析 JSON，不下载")
    ap.add_argument(
        "--direct", action="store_true",
        help="本地直连：忽略系统代理并用国内 DoH 解析，绕过 Clash/GGDD 的 fake-ip 劫持",
    )
    ap.add_argument(
        "--proxy", default=os.environ.get("KUKU_PROXY", ""),
        help="显式 HTTP 代理（如 http://127.0.0.1:9674），-x 传给 curl；也可设环境变量 KUKU_PROXY。与 --direct 互斥",
    )
    args = ap.parse_args()
    if args.direct and args.proxy:
        ap.error("--direct 与 --proxy 互斥，只能二选一")

    global _DIRECT, _PROXY
    _DIRECT = args.direct
    _PROXY = (args.proxy or "").strip()

    share = extract_first_url(args.url)
    data = parse_media(share)
    if args.json_only:
        print(json.dumps(data, ensure_ascii=False, indent=2))
        return 0

    out_dir = Path(args.out).expanduser()
    out_dir.mkdir(parents=True, exist_ok=True)
    title = sanitize_filename(data.get("title") or "media")
    meta_path = out_dir / f"{title}.json"
    meta_path.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")

    video_url = pick_video_url(data)
    results = {"title": data.get("title"), "type": data.get("type"), "meta": str(meta_path)}

    if not video_url:
        # image-only posts
        pics = data.get("pics") or []
        for i, pic in enumerate(pics):
            ext = ".jpg"
            dest = out_dir / f"{title}_{i}{ext}"
            curl_download(pic, dest)
            results.setdefault("pics", []).append(str(dest))
        print(json.dumps(results, ensure_ascii=False, indent=2))
        return 0

    video_path = out_dir / f"{title}.mp4"
    curl_download(video_url, video_path)
    results["video"] = str(video_path)

    need_audio = args.audio or args.audio_only
    if need_audio:
        audio_path = out_dir / f"{title}.m4a"
        audio_path = extract_audio(video_path, audio_path)
        results["audio"] = str(audio_path)
        if args.audio_only and video_path.exists():
            video_path.unlink()
            results.pop("video", None)

    print(json.dumps(results, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except Exception as e:
        print(f"错误: {e}", file=sys.stderr)
        raise SystemExit(1)
