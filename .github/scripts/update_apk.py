#!/usr/bin/env python3
"""
每日抓取 APKPure 上部落冲突（com.supercell.clashofclans）的最新安装包并同步到 R2。

流程：
  1. 调 api.pureapk.com 的 app_version 接口（需要 x-sv / x-abis / x-gp 三个设备头），
     从返回的 protobuf 里取第一条 /b/APK/ 下载链接；
  2. URL 的 _fn 参数（base64url）是文件名，如 `Clash of Clans_v19.32.21_apkpure.com.apk`，
     从中解析版本号；与 R2 上 download/latest.json 记录的版本做逐段数字比较；
  3. 只有新版本更大时才下载（可用 FORCE=1 强制），文件名空白换成下划线后写入
     R2 的 download/<fileName>，并删除 download/ 下的其它 .apk/.apkm/.xapk（只留最新的一个）；
  4. 写入 download/latest.json（version / versionCode / fileName / key / size / uploadDate / updatedAt），
     供 /apk 页面读取。

环境变量：
  CLOUDFLARE_API_TOKEN   （GitHub Actions secret）需要 Account → Workers R2 Storage: Edit 权限
  CLOUDFLARE_ACCOUNT_ID  （非机密，可写在 workflow 里或仓库 variable）
  FORCE                  可选，"1" 时忽略版本比较强制重新下载
"""
import base64
import json
import os
import re
import subprocess
import sys
import tempfile
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timezone

API_URL = (
    "https://api.pureapk.com/m/v3/cms/app_version"
    "?hl=en-US&package_name=com.supercell.clashofclans"
)
API_HEADERS = {
    "x-sv": "29",
    "x-abis": "arm64-v8a,armeabi-v7a,armeabi",
    "x-gp": "1",
    "User-Agent": "APKPure/3.20.19 (AUTO)",
}
DOWNLOAD_UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)
BUCKET = "clashpost-static"
PREFIX = "download/"
META_KEY = PREFIX + "latest.json"
APK_EXT_RE = re.compile(r"\.(apk|apkm|xapk)$", re.I)
APK_CONTENT_TYPE = "application/vnd.android.package-archive"

ACCOUNT_ID = os.environ["CLOUDFLARE_ACCOUNT_ID"]
TOKEN = os.environ["CLOUDFLARE_API_TOKEN"]
FORCE = os.environ.get("FORCE", "").strip().lower() in ("1", "true", "yes")
BUCKET_API = f"https://api.cloudflare.com/client/v4/accounts/{ACCOUNT_ID}/r2/buckets/{BUCKET}"
AUTH = {"Authorization": f"Bearer {TOKEN}"}


def log(*args):
    print(*args, flush=True)


def obj_url(key):
    return f"{BUCKET_API}/objects/{urllib.parse.quote(key, safe='/')}"


def b64url_decode(s):
    s = s.replace("-", "+").replace("_", "/")
    s += "=" * (-len(s) % 4)
    return base64.b64decode(s).decode("utf-8", "replace")


def parse_version(s):
    m = re.search(r"(\d+(?:\.\d+){1,3})", s or "")
    return m.group(1) if m else None


def version_key(v):
    return tuple(int(x or 0) for x in str(v or "0").split("."))


def cmp_version(a, b):
    ka, kb = version_key(a), version_key(b)
    n = max(len(ka), len(kb))
    ka += (0,) * (n - len(ka))
    kb += (0,) * (n - len(kb))
    return (ka > kb) - (ka < kb)


def r2_request(method, url, data=None, content_type=None):
    headers = dict(AUTH)
    if content_type:
        headers["Content-Type"] = content_type
    req = urllib.request.Request(url, data=data, method=method, headers=headers)
    try:
        with urllib.request.urlopen(req, timeout=120) as resp:
            return resp.status, resp.read()
    except urllib.error.HTTPError as e:
        body = e.read()
        if e.code == 404:
            return 404, body
        raise RuntimeError(f"R2 {method} {url} -> HTTP {e.code}: {body[:300]!r}")


def r2_get_bytes(key):
    status, body = r2_request("GET", obj_url(key))
    return body if status == 200 else None


def r2_put_bytes(key, data, content_type):
    status, body = r2_request("PUT", obj_url(key), data=data, content_type=content_type)
    if status != 200:
        raise RuntimeError(f"PUT {key} -> HTTP {status}: {body[:300]!r}")


def r2_put_file(key, path, content_type):
    """大文件上传用 wrangler（REST API 的 PUT object 会 413，不支持 1GB 对象）。
    wrangler 的 r2 object put --remote 直接复用 CLOUDFLARE_API_TOKEN / CLOUDFLARE_ACCOUNT_ID。"""
    cmd = [
        "npx", "--yes", "wrangler@4", "r2", "object", "put", f"{BUCKET}/{key}",
        "--file", path, "--content-type", content_type, "--remote",
    ]
    subprocess.run(cmd, check=True)


def r2_list(prefix):
    url = f"{BUCKET_API}/objects?prefix={urllib.parse.quote(prefix)}&limit=1000"
    status, body = r2_request("GET", url)
    if status != 200:
        raise RuntimeError(f"LIST {prefix} -> HTTP {status}: {body[:300]!r}")
    payload = json.loads(body)
    return payload.get("result") or []


def r2_delete(key):
    status, body = r2_request("DELETE", obj_url(key))
    if status not in (200, 204):
        raise RuntimeError(f"DELETE {key} -> HTTP {status}: {body[:300]!r}")


def fetch_latest_from_apkpure():
    req = urllib.request.Request(API_URL, headers=API_HEADERS)
    with urllib.request.urlopen(req, timeout=120) as resp:
        raw = resp.read()
    log(f"[api] {len(raw)} bytes")
    text = raw.decode("latin1")
    for m in re.finditer(r"https://download\.pureapk\.com/b/APK/[A-Za-z0-9_\-=]+\?[!-~]+", text):
        url = m.group(0)
        fn_m = re.search(r"_fn=([A-Za-z0-9_\-=]+)", url)
        if not fn_m:
            continue
        try:
            file_name = b64url_decode(fn_m.group(1))
        except Exception:
            continue
        version = parse_version(file_name)
        if not version:
            continue
        size = None
        version_code = None
        c_m = re.search(r"[?&]c=([^&]+)", url)
        if c_m:
            try:
                parts = urllib.parse.unquote(c_m.group(1)).split("|")
                info = b64url_decode(parts[-1])
                s = re.search(r"(?:^|&)s=(\d+)", info)
                vc = re.search(r"(?:^|&)vc=(\d+)", info)
                if s:
                    size = int(s.group(1))
                if vc:
                    version_code = vc.group(1)
            except Exception:
                pass
        return {"url": url, "fileName": file_name, "version": version, "size": size,
                "versionCode": version_code}
    raise RuntimeError("api response 里没有找到 /b/APK/ 下载链接")


def main():
    log(f"FORCE={FORCE}")
    latest = fetch_latest_from_apkpure()
    log(f"[latest] version={latest['version']} file={latest['fileName']!r} size={latest['size']} vc={latest['versionCode']}")

    raw_meta = r2_get_bytes(META_KEY)
    prev = json.loads(raw_meta) if raw_meta else None
    prev_version = (prev or {}).get("version")
    log(f"[stored] version={prev_version}")

    if not FORCE and prev_version and cmp_version(latest["version"], prev_version) <= 0:
        log(f"[skip] 服务器版本 {latest['version']} 不新于已存版本 {prev_version}，无需更新")
        return 0

    safe_name = re.sub(r"\s+", "_", latest["fileName"]).strip()
    key = PREFIX + safe_name
    log(f"[update] {prev_version} -> {latest['version']}, key={key}")

    with tempfile.TemporaryDirectory() as tmpdir:
        tmp = os.path.join(tmpdir, safe_name)
        env = dict(os.environ)
        r = subprocess.run(
            ["curl", "-fsSL", "--retry", "3", "--retry-delay", "5", "-A", DOWNLOAD_UA,
             "-o", tmp, "-w", "%{http_code} %{size_download} %{speed_download}", latest["url"]],
            capture_output=True, text=True, env=env,
        )
        if r.returncode != 0:
            raise RuntimeError(f"下载失败: {r.stderr[:500]}")
        log(f"[download] http/size/speed: {r.stdout.strip()}")
        size = os.path.getsize(tmp)
        with open(tmp, "rb") as f:
            magic = f.read(4)
        log(f"[download] file size={size} magic={magic!r}")
        if magic != b"PK\x03\x04":
            raise RuntimeError(f"下载内容不是 zip/apk（magic={magic!r}）")
        if latest["size"] and latest["size"] != size:
            log(f"[warn] 大小与 api 给的 {latest['size']} 不一致（实际 {size}）")

        r2_put_file(key, tmp, APK_CONTENT_TYPE)
        log(f"[r2] uploaded {key} ({size} bytes)")

    # 只保留最新的一个安装包
    for obj in r2_list(PREFIX):
        k = obj["key"]
        if k == key or k == META_KEY:
            continue
        if APK_EXT_RE.search(k):
            r2_delete(k)
            log(f"[r2] deleted old {k}")

    now = datetime.now(timezone.utc)
    meta = {
        "version": latest["version"],
        "versionCode": latest["versionCode"],
        "fileName": safe_name,
        "key": key,
        "size": size,
        "uploadDate": now.strftime("%Y-%m-%d"),
        "updatedAt": now.strftime("%Y-%m-%dT%H:%M:%S.") + f"{now.microsecond // 1000:03d}Z",
    }
    r2_put_bytes(META_KEY, (json.dumps(meta, indent=2, ensure_ascii=False) + "\n").encode(),
                 "application/json; charset=utf-8")
    log(f"[meta] {META_KEY}: {json.dumps(meta, ensure_ascii=False)}")
    log("DONE")
    return 0


if __name__ == "__main__":
    sys.exit(main())
