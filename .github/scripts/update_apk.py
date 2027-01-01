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

存储读写走 R2 的 S3 兼容接口（boto3）：1 GB 的 apk 必须 multipart 上传——
CF API Token 的 REST 对象接口 PUT 会 413，wrangler 的 r2 object put 封顶 300 MiB，
只有 S3 接口能传。

环境变量：
  R2_ACCESS_KEY_ID       （GitHub Actions secret）R2 API Token 的 Access Key ID（Object Read & Write，限桶 clashpost-static）
  R2_SECRET_ACCESS_KEY   （GitHub Actions secret）对应的 Secret Access Key
  CLOUDFLARE_ACCOUNT_ID  （非机密，仓库 variable 或 workflow 里写死）
  FORCE                  可选，"1" 时忽略版本比较强制重新下载
"""
import base64
import json
import os
import re
import subprocess
import sys
import tempfile
import urllib.parse
import urllib.request
from datetime import datetime, timezone

import boto3
from boto3.s3.transfer import TransferConfig
from botocore.config import Config
from botocore.exceptions import ClientError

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

ACCOUNT_ID = os.environ.get("CLOUDFLARE_ACCOUNT_ID") or "38664fd33642526326448aca6fc91ce9"
FORCE = os.environ.get("FORCE", "").strip().lower() in ("1", "true", "yes")

s3 = boto3.client(
    "s3",
    endpoint_url=f"https://{ACCOUNT_ID}.r2.cloudflarestorage.com",
    aws_access_key_id=os.environ["R2_ACCESS_KEY_ID"],
    aws_secret_access_key=os.environ["R2_SECRET_ACCESS_KEY"],
    region_name="auto",
    config=Config(retries={"max_attempts": 5, "mode": "standard"}, signature_version="s3v4"),
)
# 1 GB 文件用 64 MiB 分片 × 4 并发上传
TRANSFER_CONFIG = TransferConfig(
    multipart_threshold=64 * 1024 * 1024,
    multipart_chunksize=64 * 1024 * 1024,
    max_concurrency=4,
)


def log(*args):
    print(*args, flush=True)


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


def s3_get_bytes(key):
    try:
        obj = s3.get_object(Bucket=BUCKET, Key=key)
        return obj["Body"].read()
    except ClientError as exc:
        code = exc.response.get("Error", {}).get("Code", "")
        if code in ("NoSuchKey", "404", "NotFound"):
            return None
        raise


def s3_put_bytes(key, data, content_type):
    s3.put_object(Bucket=BUCKET, Key=key, Body=data, ContentType=content_type)


def s3_upload_file(key, path, content_type):
    s3.upload_file(path, BUCKET, key, ExtraArgs={"ContentType": content_type}, Config=TRANSFER_CONFIG)


def s3_list(prefix):
    keys = []
    paginator = s3.get_paginator("list_objects_v2")
    for page in paginator.paginate(Bucket=BUCKET, Prefix=prefix):
        for obj in page.get("Contents", []):
            keys.append(obj["Key"])
    return keys


def s3_delete(key):
    s3.delete_object(Bucket=BUCKET, Key=key)


def format_size(n):
    """和 docs/apk.md 页面里的 formatFileSize 保持同一格式。"""
    if not n:
        return None
    if n >= 1024 ** 3:
        return f"{n / 1024 ** 3:.2f} GB"
    return f"{n / 1024 ** 2:.1f} MB"


DOC_PATH = "docs/apk.md"


def update_doc_defaults(meta):
    """把 docs/apk.md 里页面兜底的 4 个默认值改成刚写入 R2 的版本信息。
    返回是否真的改了文件。"""
    if not os.path.exists(DOC_PATH):
        log(f"[docs] {DOC_PATH} 不存在，跳过")
        return False
    text = open(DOC_PATH, encoding="utf-8").read()
    replacements = {
        "apkVersion": meta["version"],
        "apkUploadDate": meta["uploadDate"],
        "apkFileSize": format_size(meta["size"]),
        "apkFileName": meta["fileName"],
    }
    new = text
    for var, value in replacements.items():
        if not value:
            continue
        pattern = r'(const ' + var + r' = ref\(")[^"]*("\);)'
        new, n = re.subn(pattern, lambda m, v=value: m.group(1) + v + m.group(2), new, count=1)
        if n != 1:
            log(f"[docs] 没找到 {var} 的定义，跳过该项")
    if new == text:
        log("[docs] docs/apk.md 默认值已是最新，无需修改")
        return False
    with open(DOC_PATH, "w", encoding="utf-8", newline="\n") as f:
        f.write(new)
    log(f"[docs] 已更新 {DOC_PATH} 默认值: {replacements}")
    return True


def commit_and_push_docs(meta):
    """把 docs/apk.md 的改动提交并推到 main。只在 main 分支的 workflow 里执行。"""
    branch = os.environ.get("GITHUB_REF_NAME", "")
    if branch != "main":
        log(f"[git] 当前分支是 {branch!r}（不是 main），跳过提交/推送")
        return
    msg = f"apk: 更新页面兜底版本信息至 {meta['version']}（由 apk-updater 自动提交）"
    for cmd in (
        ["git", "config", "user.name", "github-actions[bot]"],
        ["git", "config", "user.email", "41898282+github-actions[bot]@users.noreply.github.com"],
        ["git", "add", DOC_PATH],
        ["git", "commit", "-m", msg],
        ["git", "push", "origin", "HEAD:main"],
    ):
        r = subprocess.run(cmd, capture_output=True, text=True)
        if r.returncode != 0:
            raise RuntimeError(f"命令失败 {cmd[:2]}: {r.stderr[:500]}")
        log(f"[git] {' '.join(cmd[:2])} ok")
    log(f"[git] 已提交并推送到 main: {msg}")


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
    log(f"[latest] version={latest['version']} file={latest['fileName']!r} "
        f"size={latest['size']} vc={latest['versionCode']}")

    raw_meta = s3_get_bytes(META_KEY)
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
        r = subprocess.run(
            ["curl", "-fsSL", "--retry", "3", "--retry-delay", "5", "-A", DOWNLOAD_UA,
             "-o", tmp, "-w", "%{http_code} %{size_download} %{speed_download}", latest["url"]],
            capture_output=True, text=True,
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

        s3_upload_file(key, tmp, APK_CONTENT_TYPE)
        log(f"[r2] uploaded {key} ({size} bytes)")

    # 只保留最新的一个安装包
    for k in s3_list(PREFIX):
        if k == key or k == META_KEY:
            continue
        if APK_EXT_RE.search(k):
            s3_delete(k)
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
    s3_put_bytes(META_KEY, (json.dumps(meta, indent=2, ensure_ascii=False) + "\n").encode(),
                 "application/json; charset=utf-8")
    log(f"[meta] {META_KEY}: {json.dumps(meta, ensure_ascii=False)}")

    # 同步仓库里 apk 页面的兜底默认值到 docs/apk.md，并在 main 上提交/推送（触发 Pages 重新部署）
    if update_doc_defaults(meta):
        commit_and_push_docs(meta)

    log("DONE")
    return 0


if __name__ == "__main__":
    sys.exit(main())
