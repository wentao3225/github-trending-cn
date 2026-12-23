#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""抓取 GitHub Trending（today / week / month），输出结构化 JSON。

纯标准库实现，无需 pip 安装任何依赖。

用法：
    python fetch_trending.py today
    python fetch_trending.py week
    python fetch_trending.py month --out trend.json
    python fetch_trending.py week --limit 5          # 可选：只要前 5 条（默认返回全部）
    python fetch_trending.py week --language python  # 可选：只看某个语言的热榜

退出码：0 成功；2 抓取失败。
失败时 stdout 仍会输出一份 JSON（ok=false），供调用方读取原因。
"""

from __future__ import annotations

import argparse
import html as html_mod
import json
import os
import re
import socket
import ssl
import sys
import time
from datetime import datetime, timezone, timedelta
from pathlib import Path
from urllib.parse import quote, unquote

SKILL_DIR = Path(__file__).resolve().parent.parent
CACHE_FILE = SKILL_DIR / ".cache" / "proxy.txt"

HOST = "github.com"
UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36"
)

SINCE_ALIASES = {
    "today": "daily", "day": "daily", "daily": "daily",
    "week": "weekly", "weekly": "weekly",
    "month": "monthly", "monthly": "monthly",
}
PERIOD_CN = {
    "daily": ("today", "今日"),
    "weekly": ("this week", "本周"),
    "monthly": ("this month", "本月"),
}

# 常见本地代理端口，按命中概率排列（Clash / V2Ray / Surge / Charles / 系统代理）
PROXY_PORTS = [7890, 7897, 10809, 10808, 1080, 8889, 8118, 7891, 20171, 33210, 4780]

CONNECT_TIMEOUT = 3.0
READ_TIMEOUT = 25.0

VERBOSE = False


def log(msg: str) -> None:
    if VERBOSE:
        print(f"[fetch_trending] {msg}", file=sys.stderr, flush=True)


# --------------------------------------------------------------------------
# 代理候选
# --------------------------------------------------------------------------

def parse_proxy(raw: str):
    """把 'http://127.0.0.1:7890' / '127.0.0.1:7890' 解析成 (host, port)。

    socks 代理不支持，返回 None（跳过）。
    """
    if not raw:
        return None
    s = raw.strip()
    scheme = "http"
    if "://" in s:
        scheme, _, s = s.partition("://")
    if scheme.lower() not in ("http", "https"):
        log(f"跳过不支持的代理协议 {scheme}://")
        return None
    s = s.rstrip("/")
    if "@" in s:                      # 去掉 user:pass@
        s = s.rsplit("@", 1)[1]
    if s.startswith("["):             # IPv6 字面量
        host, _, rest = s[1:].partition("]")
        port = rest.lstrip(":")
    elif ":" in s:
        host, _, port = s.rpartition(":")
    else:
        host, port = s, "80"
    try:
        return (host, int(port))
    except ValueError:
        log(f"无法解析代理地址：{raw}")
        return None


def read_dotenv() -> dict:
    """读取 <SKILL_DIR>/.env（简单的 KEY=VALUE）。"""
    env_path = SKILL_DIR / ".env"
    data = {}
    if not env_path.is_file():
        return data
    try:
        for line in env_path.read_text(encoding="utf-8").splitlines():
            line = line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            k, v = line.split("=", 1)
            data[k.strip()] = v.strip().strip('"').strip("'")
    except OSError as e:
        log(f"读取 .env 失败：{e}")
    return data


def build_candidates(explicit):
    """按优先级生成代理候选列表，末尾附一个 None 表示直连。"""
    cands = []
    seen = set()

    def add(value):
        p = parse_proxy(value) if isinstance(value, str) else value
        if p is None and value is not None:
            return
        key = p
        if key not in seen:
            seen.add(key)
            cands.append(p)

    if explicit:
        add(explicit)

    # 上次成功的代理优先，避免每次都全量探测
    if CACHE_FILE.is_file():
        try:
            cached = CACHE_FILE.read_text(encoding="utf-8").strip()
            if cached:
                add(cached)
                log(f"候选（来自缓存）：{cached}")
        except OSError:
            pass

    dotenv = read_dotenv()
    for var in ("GITHUB_PROXY", "HTTPS_PROXY", "https_proxy", "HTTP_PROXY",
                "http_proxy", "ALL_PROXY", "all_proxy"):
        val = os.environ.get(var) or dotenv.get(var)
        if val:
            add(val)

    for port in PROXY_PORTS:
        add(("127.0.0.1", port))

    if None not in seen:              # 直连兜底
        cands.append(None)
    return cands


def fmt_proxy(proxy) -> str:
    return "直连" if proxy is None else f"{proxy[0]}:{proxy[1]}"


# --------------------------------------------------------------------------
# HTTP
# --------------------------------------------------------------------------

def _dechunk(first: bytes, sock) -> bytes:
    out, buf = b"", first
    while True:
        while b"\r\n" not in buf:
            c = sock.recv(65536)
            if not c:
                return out
            buf += c
        line, _, buf = buf.partition(b"\r\n")
        try:
            size = int(line.split(b";")[0].strip() or b"0", 16)
        except ValueError:
            return out + buf
        if size == 0:
            return out
        while len(buf) < size + 2:
            c = sock.recv(65536)
            if not c:
                return out
            buf += c
        out += buf[:size]
        buf = buf[size + 2:]


def _read_response(sock):
    raw = b""
    while b"\r\n\r\n" not in raw:
        c = sock.recv(4096)
        if not c:
            break
        raw += c
    head, _, body = raw.partition(b"\r\n\r\n")
    lines = head.decode("latin-1").split("\r\n")
    m = re.match(r"HTTP/[\d.]+\s+(\d+)", lines[0] if lines else "")
    status = int(m.group(1)) if m else 0
    headers = {}
    for ln in lines[1:]:
        if ":" in ln:
            k, v = ln.split(":", 1)
            headers[k.strip().lower()] = v.strip()

    if headers.get("transfer-encoding", "").lower() == "chunked":
        body = _dechunk(body, sock)
    elif "content-length" in headers:
        want = int(headers["content-length"])
        while len(body) < want:
            c = sock.recv(65536)
            if not c:
                break
            body += c
    else:
        while True:
            c = sock.recv(65536)
            if not c:
                break
            body += c
    return status, body


class HttpStatusError(OSError):
    """HTTP 状态码非 200 时抛出。"""

    def __init__(self, status: int):
        super().__init__(f"HTTP {status}")
        self.status = status


def normalize_language(raw: str) -> str:
    """把语言名规范成 GitHub Trending 路径里使用的 slug。

    'Python' -> 'python'，'Jupyter Notebook' -> 'jupyter-notebook'，
    'C++' -> 'c%2B%2B'，'C#' -> 'c%23'。
    """
    s = unquote((raw or "").strip()).lower()
    s = re.sub(r"\s+", "-", s)
    return quote(s, safe="")


def fetch(host: str, path: str, proxy) -> bytes:
    """抓取 https://<host><path>。proxy 为 (host, port) 或 None（直连）。"""
    # 本地代理常见 MITM（Clash/Charles 等），且抓取的是公开页面，
    # 这里不做证书校验，避免自签证书导致的握手失败。
    ctx = ssl.create_default_context()
    ctx.check_hostname = False
    ctx.verify_mode = ssl.CERT_NONE

    sock = None
    try:
        if proxy is None:
            sock = socket.create_connection((host, 443), timeout=CONNECT_TIMEOUT)
        else:
            ph, pp = proxy
            sock = socket.create_connection((ph, pp), timeout=CONNECT_TIMEOUT)
            sock.settimeout(CONNECT_TIMEOUT)
            sock.sendall(
                f"CONNECT {host}:443 HTTP/1.1\r\n"
                f"Host: {host}:443\r\n"
                f"Proxy-Connection: keep-alive\r\n\r\n".encode()
            )
            buf = b""
            while b"\r\n\r\n" not in buf:
                c = sock.recv(4096)
                if not c:
                    raise OSError("代理在 CONNECT 阶段关闭了连接")
                buf += c
            status_line = buf.split(b"\r\n")[0].decode("latin-1")
            if " 200" not in status_line:
                raise OSError(f"代理拒绝建立隧道：{status_line}")

        tls = ctx.wrap_socket(sock, server_hostname=host)
        sock = None                      # 交给 tls 管
        tls.settimeout(READ_TIMEOUT)
        tls.sendall(
            f"GET {path} HTTP/1.1\r\n"
            f"Host: {host}\r\n"
            f"User-Agent: {UA}\r\n"
            f"Accept: text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8\r\n"
            f"Accept-Language: en-US,en;q=0.9,zh-CN;q=0.8\r\n"
            f"Connection: close\r\n\r\n".encode()
        )
        status, body = _read_response(tls)
        tls.close()
        if status != 200:
            raise HttpStatusError(status)
        return body
    finally:
        if sock is not None:
            try:
                sock.close()
            except OSError:
                pass


# --------------------------------------------------------------------------
# 解析
# --------------------------------------------------------------------------

def _text(fragment: str) -> str:
    return html_mod.unescape(re.sub(r"<[^>]+>", "", fragment)).strip()


def _first_number(fragment: str) -> str:
    m = re.search(r"([\d,]+)", fragment or "")
    return m.group(1) if m else ""


def parse_repos(page: str):
    """从 trending 页面 HTML 中解析出仓库列表。"""
    blocks = page.split('<article class="Box-row">')[1:]
    repos = []
    for raw in blocks:
        block = raw.split("</article>")[0]

        m = re.search(r'<h2[^>]*>[\s\S]{0,800}?href="/([^"]+)"', block)
        if not m:
            continue
        full_name = m.group(1).strip()
        if full_name.count("/") != 1 or full_name.startswith("login"):
            continue

        m = re.search(r'<p class="col-9[^"]*"[^>]*>([\s\S]*?)</p>', block)
        description = _text(m.group(1)) if m else ""

        m = re.search(r'itemprop="programmingLanguage">([^<]+)<', block)
        language = html_mod.unescape(m.group(1).strip()) if m else ""

        m = re.search(r'href="/[^"]+/stargazers"[^>]*>([\s\S]*?)</a>', block)
        stars = _first_number(_text(m.group(1))) if m else ""

        m = re.search(r'href="/[^"]+/forks"[^>]*>([\s\S]*?)</a>', block)
        forks = _first_number(_text(m.group(1))) if m else ""

        m = re.search(r"([\d,]+)\s*stars?\s+(today|this week|this month)", block)
        period_stars = m.group(1) if m else ""
        period_raw = m.group(2) if m else ""

        repos.append({
            "rank": len(repos) + 1,
            "repo": full_name,
            "url": f"https://github.com/{full_name}",
            "description": description,
            "language": language,
            "stars": stars,
            "forks": forks,
            "period_stars": period_stars,
            "period_raw": period_raw,
        })
    return repos


# --------------------------------------------------------------------------
# 主流程
# --------------------------------------------------------------------------

def emit(payload: dict, out_path) -> None:
    text = json.dumps(payload, ensure_ascii=False, indent=2)
    if out_path:
        Path(out_path).write_text(text + "\n", encoding="utf-8")
        log(f"已写入 {out_path}")
    else:
        print(text)


def main() -> int:
    global VERBOSE
    ap = argparse.ArgumentParser(
        description="抓取 GitHub Trending（today/week/month）并输出 JSON"
    )
    ap.add_argument("since", nargs="?", default="today",
                    help="today | week | month（默认 today）")
    ap.add_argument("--limit", type=int, default=0,
                    help="只保留前 N 个仓库；默认 0 表示不限制，返回该周期全部条目")
    ap.add_argument("--language", help="只看某个语言的热榜，如 python / rust / typescript；默认全语言")
    ap.add_argument("--proxy", help="手动指定代理，如 http://127.0.0.1:7890")
    ap.add_argument("--out", help="把 JSON 写入文件（默认打印到 stdout）")
    ap.add_argument("-v", "--verbose", action="store_true", help="打印探测过程")
    args = ap.parse_args()

    VERBOSE = args.verbose
    if hasattr(sys.stdout, "reconfigure"):
        try:
            sys.stdout.reconfigure(encoding="utf-8")
        except (ValueError, OSError):
            pass

    key = SINCE_ALIASES.get((args.since or "").strip().lower())
    if not key:
        emit({"ok": False,
              "error": f"不支持的参数 '{args.since}'，可选：today / week / month"}, None)
        return 2

    period_raw, period_cn = PERIOD_CN[key]
    lang_raw = (args.language or "").strip()
    lang_slug = normalize_language(lang_raw) if lang_raw else ""
    if lang_slug:
        path = f"/trending/{lang_slug}?since={key}"
    else:
        path = f"/trending?since={key}"
    tried = []
    repos = []
    used_proxy_label = ""
    started = time.time()

    for proxy in build_candidates(args.proxy):
        label = fmt_proxy(proxy)
        try:
            log(f"尝试 {label} ...")
            body = fetch(HOST, path, proxy)
            page = body.decode("utf-8", "replace")
            if '<article class="Box-row"' not in page:
                if lang_slug:
                    emit({
                        "ok": False,
                        "error": f"语言 '{lang_raw}' 在{period_cn}榜单中没有条目，请确认语言名是否正确（如 python / rust / c++ / jupyter-notebook）",
                        "language": lang_raw,
                        "language_slug": lang_slug,
                        "source_url": f"https://{HOST}{path}",
                    }, args.out)
                    return 2
                raise OSError("返回内容不是有效的 trending 页面")
            parsed = parse_repos(page)
            if not parsed:
                raise OSError("页面中未解析出任何仓库（结构可能已变更）")
            repos, used_proxy_label = parsed, label
            log(f"成功：{label}，{len(parsed)} 个仓库，用时 {time.time() - started:.1f}s")
            break
        except HttpStatusError as e:
            if lang_slug and e.status == 404:
                emit({
                    "ok": False,
                    "error": f"未找到语言 '{lang_raw}' 的 trending 榜单（HTTP 404），请确认语言名是否正确（如 python / rust / c++ / jupyter-notebook）",
                    "language": lang_raw,
                    "language_slug": lang_slug,
                    "source_url": f"https://{HOST}{path}",
                }, args.out)
                return 2
            tried.append({"proxy": label, "error": f"{type(e).__name__}: {e}"})
            log(f"失败 {label} -> {type(e).__name__}: {e}")
        except Exception as e:                                   # noqa: BLE001
            tried.append({"proxy": label, "error": f"{type(e).__name__}: {e}"})
            log(f"失败 {label} -> {type(e).__name__}: {e}")

    if not repos:
        emit({
            "ok": False,
            "error": "所有通道都无法访问 github.com/trending",
            "hint": "检查代理是否已开启；或在 <SKILL_DIR>/.env 里写 GITHUB_PROXY=http://127.0.0.1:端口",
            "tried": tried,
        }, args.out)
        return 2

    if args.limit and args.limit > 0:
        repos = repos[:args.limit]
        for i, r in enumerate(repos, 1):
            r["rank"] = i

    if used_proxy_label != "直连":
        try:
            CACHE_FILE.parent.mkdir(parents=True, exist_ok=True)
            CACHE_FILE.write_text(used_proxy_label, encoding="utf-8")
        except OSError:
            pass

    now = datetime.now(timezone(timedelta(hours=8)))
    emit({
        "ok": True,
        "since": key,
        "period_raw": period_raw,
        "period_cn": period_cn,
        "language": lang_raw,
        "language_slug": lang_slug,
        "source_url": f"https://{HOST}{path}",
        "fetched_at": now.strftime("%Y-%m-%d %H:%M:%S %z"),
        "proxy": used_proxy_label,
        "count": len(repos),
        "repos": repos,
    }, args.out)
    return 0


if __name__ == "__main__":
    sys.exit(main())
