# -*- coding: utf-8 -*-
"""
music_download.py —— 异步下载无损 FLAC

对外只有一个入口：
    download(songs, singer=None, folder=None, workers=4, segments=8)

    songs   : 歌名(str)，或歌名列表；列表元素可以是 str 或 (歌名, 歌手)
              一首 → 返回文件路径；多首 → 返回 (成功路径列表, 失败明细列表)
    singer  : 默认歌手，可省略
    folder  : 保存目录，默认脚本旁的 music/
    workers : 同时下载几首
    segments: 每首切成几段并发下载（酷我 CDN 限单连接速度，分片更快）

取链：先走 oiapi，失败再直连酷我。
搜索：每首歌试几个搜索词，按 _score() 给结果打分（歌名匹配 + 歌手匹配 +
      翻唱/现场扣分），取分数最高的一条下载。

用法：
    import asyncio
    from music_download import download

    asyncio.run(download("晴天", "周杰伦"))
    ok, bad = asyncio.run(download(["晴天", "稻香"], "周杰伦"))
    asyncio.run(download([("晴天", "周杰伦"), ("泡沫", "G.E.M.")]))
"""

import asyncio
import http.client
import json
import os
import re
import ssl
import sys
import time
import urllib.parse
import urllib.request

API = "https://oiapi.net/api/Kuwo"
UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36")
MIN_FLAC = 8 * 1024 * 1024           # 小于 8MB 当试听片段
SEGMENT = 2 * 1024 * 1024            # 每个分片 2MB


def _app_dir():
    if getattr(sys, "frozen", False):
        return os.path.dirname(os.path.abspath(sys.executable))
    return os.path.dirname(os.path.abspath(__file__))


HERE = _app_dir()
MUSIC_DIR = os.path.join(HERE, "music")


# ---------------------------------------------------------------- 小工具

def _safe(s, limit=100):
    s = re.sub(r'[\\/:*?"<>|\r\n\t]', "_", s or "")
    return re.sub(r"\s+", " ", s).strip(" .")[:limit] or "未知曲目"


def _open(url, timeout=60, headers=None):
    h = {"User-Agent": UA, "Referer": "https://www.kuwo.cn/"}
    if headers:
        h.update(headers)
    return urllib.request.urlopen(urllib.request.Request(url, headers=h),
                                  timeout=timeout)


def _link_alive(link):
    try:
        return _open(link, 20, {"Range": "bytes=0-1023"}).status in (200, 206)
    except Exception:
        return False


def _parse_size(s):
    m = re.match(r"([\d.]+)\s*([KMGT]?)b", str(s or ""), re.I)
    if not m:
        return 0
    mult = {"": 1, "K": 1 << 10, "M": 1 << 20, "G": 1 << 30}
    return int(float(m.group(1)) * mult[m.group(2).upper()])


def _url_field(url, key):
    m = re.search(r"%s\$([^&]+)" % key, url or "")
    return m.group(1) if m else ""


# ---------------------------------------------------------------- 取链

_VARIANTS = ["", "!", "#", "。", "*"]      # 给 oiapi 换缓存 key，绕开 410 死链


def _p_oiapi(song, singer="", quality="flac", verify=True):
    """provider ①：oiapi 中转站"""
    base = ("%s %s" % (song, singer)).strip()
    last = None
    for suffix in _VARIANTS:
        api = "%s?msg=%s&n=1&br=1" % (API, urllib.parse.quote(base + suffix))
        try:
            j = json.loads(_open(api, 30).read().decode("utf-8", "ignore"))
        except Exception as e:
            last = "请求失败 %s" % e
            continue

        if j.get("code") != 1:
            raise RuntimeError(str(j.get("message") or "code=%s" % j.get("code"))[:50])

        d = j.get("data") or {}
        url = d.get("url") or ""
        if not url.startswith("http"):
            last = "没给地址"
            continue
        if verify and not _link_alive(url):
            last = "链接 410（缓存过期）"
            continue

        return {"url": url,
                "song": d.get("song") or song,
                "singer": d.get("singer") or singer,
                "fmt": _url_field(url, "format").lower(),
                "dur": int(d.get("time") or 0),
                "bytes": _parse_size(d.get("size"))}

    raise RuntimeError(last or "oiapi 没结果")


_BR = {"flac": "2000kflac", "320k": "320kmp3", "128k": "128kmp3"}
_KUWO_UA = "Mozilla/5.0 (Linux; Android 13) AppleWebKit/537.36"
_BADGES = [
    "kwplayercar_ar_6.0.0.9_B_jiakong_vh.apk",
    "kwplayerhd_ar_4.3.0.8_tianbao_T1A_qirui.apk",
    "kwplayercar_ar_6.0.1.0_apk_keluze.apk",
    "kwplayer_ar_4.4.2.7_B_nuoweida_vh.apk",
]


def _kuwo_search(song, singer=""):
    kw = ("%s %s" % (song, singer)).strip()
    api = ("https://search.kuwo.cn/r.s?all=%s&ft=music&itemset=web_2013"
           "&client=kt&pn=0&rn=3&rformat=json&encoding=utf8&vipver=1"
           % urllib.parse.quote(kw))
    text = _open(api, 20).read().decode("utf-8", "ignore")

    def pick(key):
        m = re.search(r"'%s'\s*:\s*'([^']*)'" % key, text)
        return (m.group(1) if m else "").replace("&nbsp;", " ").strip()

    rid = re.sub(r"^MUSIC_", "", pick("MUSICRID"))
    if not rid.isdigit():
        raise RuntimeError("搜不到这首歌")
    return {"rid": rid,
            "song": pick("NAME") or song,
            "singer": pick("ARTIST") or singer,
            "dur": int(pick("DURATION") or 0)}


def _kuwo_get(path, timeout=25):
    """酷我换链接口对 urllib 回 407，必须用 http.client 保持长连接"""
    conn = http.client.HTTPSConnection("nmobi.kuwo.cn", 443, timeout=timeout,
                                       context=ssl.create_default_context())
    try:
        conn.request("GET", path, headers={"User-Agent": _KUWO_UA,
                                           "Referer": "http://www.kuwo.cn/"})
        r = conn.getresponse()
        body = r.read()
        if r.status != 200:
            raise RuntimeError("HTTP %s" % r.status)
        return body.decode("utf-8", "ignore")
    finally:
        conn.close()


def _p_kuwo_direct(song, singer="", quality="flac", verify=True):
    """provider ②：直连酷我（搜歌号 → 换签名直链）"""
    meta = _kuwo_search(song, singer)
    fails = []
    for badge in _BADGES:
        path = ("/mobi.s?f=web&type=convert_url_with_sign"
                "&br=%s&rid=%s&source=%s&user=0"
                % (_BR.get(quality, "2000kflac"), meta["rid"],
                   urllib.parse.quote(badge)))
        try:
            j = json.loads(_kuwo_get(path))
            d = j.get("data") or {}
            if str(j.get("code")) != "200":
                raise RuntimeError("code=%s" % j.get("code"))
            if str(d.get("rid")) != meta["rid"]:
                raise RuntimeError("歌号被换成 %s" % d.get("rid"))
            dur = int(d.get("duration") or 0)
            if meta["dur"] and dur and abs(dur - meta["dur"]) > 3:
                raise RuntimeError("只有 %ss" % dur)
            url = d.get("url") or ""
            if not url.startswith("http"):
                raise RuntimeError("没给地址")
            if verify and not _link_alive(url):
                raise RuntimeError("链接不可用")
            return {"url": url, "song": meta["song"], "singer": meta["singer"],
                    "fmt": (d.get("format") or "").lower(), "dur": dur, "bytes": 0}
        except Exception as e:
            fails.append(str(e)[:24])
    raise RuntimeError("工牌全败 " + " ".join(fails))


PROVIDERS = [("oiapi", _p_oiapi), ("kuwo", _p_kuwo_direct)]


def _fetch_link(song, singer="", verify=True, quality="flac"):
    """按 PROVIDERS 顺序取链，返回 (url, 歌名, 歌手)"""
    errors = []
    for name, fn in PROVIDERS:
        try:
            r = fn(song, singer, quality, verify)
            fmt = (r.get("fmt") or "").lower()
            if quality == "flac" and fmt != "flac":
                raise RuntimeError("拿到的是 %s（该曲可能没有无损版权）"
                                   % (fmt or "未知格式"))
            return r["url"], r["song"], r["singer"]
        except Exception as e:
            errors.append("%s: %s" % (name, str(e)[:70]))
    raise ValueError("全部音源失败 → " + " | ".join(errors))


# ---------------------------------------------------------------- 打分选歌

# 标题里带这些词的基本是翻唱/改编/片段
_JUNK = ("cover", "翻唱", "翻自", "remix", "dj", "伴奏", "片段", "说唱版",
         "钢琴版", "吉他版", "纯音乐", "铃声", "加速", "慢速", "八音盒",
         "童声", "live", "现场")


def _norm(s):
    return re.sub(r"\s+", "", (s or "")).lower()


def _score(song, singer, name, artist):
    """给一条搜索结果打分，越高越像用户要的那首原版。"""
    score = 0
    title, art = _norm(name), _norm(artist)
    want_t, want_a = _norm(song), _norm(singer)
    low = (name or "").lower()

    if any(w in low for w in _JUNK):
        score -= 8
    if re.search(r"[&/、]|feat\.?", artist or "", re.I):
        score -= 5

    if want_t:
        if title == want_t:
            score += 12
        elif title and (want_t in title or title in want_t):
            score += 6
        else:
            score -= 6

    if want_a:
        if art == want_a:
            score += 10
        elif art and (want_a in art or art in want_a):
            score += 6
        else:
            score -= 4

    return score


def _candidates(song, singer):
    """生成搜索词候选 (歌名, 歌手)，从最精确到最宽松"""
    song = (song or "").strip()
    singer = (singer or "").strip()
    out = []
    if singer:
        out.append((song, singer))
    out.append((song, ""))
    if singer:
        for alt in (singer.split(".")[-1], singer.split(" ")[0]):
            alt = alt.strip()
            pair = (song, alt)
            if alt and pair not in out:
                out.append(pair)

    seen, res = set(), []
    for x in out:
        if x[0] and x not in seen:
            seen.add(x)
            res.append(x)
    return res


async def _best_link(song, singer=""):
    """试多个搜索词，给结果打分，返回分数最高的 (link, name, artist)"""
    best = None
    for s, a in _candidates(song, singer):
        try:
            link, name, artist = await asyncio.to_thread(_fetch_link, s, a)
        except Exception:
            continue
        sc = _score(song, singer, name, artist)
        if best is None or sc > best[0]:
            best = (sc, link, name, artist)
        if sc >= (22 if (singer or "").strip() else 12):
            break

    if not best:
        raise RuntimeError("没找到：%s %s" % (song, singer or ""))
    return best[1], best[2], best[3]


# ---------------------------------------------------------------- 下载

def _remote_size(link):
    """拿文件总字节数；CDN 对 bytes=0-0 不给 Content-Range，所以取 0-1023"""
    try:
        r = _open(link, 25, {"Range": "bytes=0-1023"})
        cr = r.headers.get("Content-Range") or ""
        if "/" in cr:
            return int(cr.split("/")[-1])
        cl = r.headers.get("Content-Length")
        return int(cl) if cl else 0
    except Exception:
        return 0


def _pull_segment(link, start, end, path, retries=3):
    expect = end - start + 1
    for attempt in range(retries):
        try:
            r = _open(link, 90, {"Range": "bytes=%d-%d" % (start, end)})
            data = r.read()
            if len(data) == expect:
                with open(path, "wb") as f:
                    f.write(data)
                return len(data)
        except Exception:
            pass
        time.sleep(0.6 * (attempt + 1))
    raise RuntimeError("分片 %d-%d 下载失败" % (start, end))


def _merge(parts, dst):
    tmp = dst + ".tmp"
    with open(tmp, "wb") as out:
        for p in parts:
            with open(p, "rb") as f:
                while True:
                    c = f.read(1024 * 1024)
                    if not c:
                        break
                    out.write(c)
    os.replace(tmp, dst)
    for p in parts:
        try:
            os.remove(p)
        except OSError:
            pass


def _save_single(link, dst):
    """拿不到文件大小时的不分片兜底下载"""
    tmp = dst + ".part"
    r = _open(link, 120)
    with open(tmp, "wb") as f:
        while True:
            c = r.read(256 * 1024)
            if not c:
                break
            f.write(c)
    os.replace(tmp, dst)


async def _download(link, dst, segments=8):
    """探大小 → 切 2MB 段 → 并发拉 → 按序合并"""
    size = await asyncio.to_thread(_remote_size, link)
    if not size:
        await asyncio.to_thread(_save_single, link, dst)
        return
    if size < MIN_FLAC:
        raise RuntimeError("只有 %.2fMB 片段，不是完整音频" % (size / 1048576.0))

    segs = []
    pos = 0
    while pos < size:
        end = min(pos + SEGMENT - 1, size - 1)
        segs.append((pos, end, "%s.%03d.part" % (dst, len(segs))))
        pos = end + 1

    await asyncio.gather(*[
        asyncio.to_thread(_pull_segment, link, s, e, p)
        for s, e, p in segs
    ])
    await asyncio.to_thread(_merge, [p for _, _, p in segs], dst)


async def _download_one(song, singer, folder, segments):
    save_dir = folder or MUSIC_DIR
    os.makedirs(save_dir, exist_ok=True)
    singer = (singer or "").strip()

    # 本地已有就直接复用，不联网
    guess = os.path.join(
        save_dir, _safe("%s - %s" % (song, singer) if singer else song) + ".flac")
    if os.path.exists(guess) and os.path.getsize(guess) > 102400:
        return guess

    link, name, artist = await _best_link(song, singer)

    dst = os.path.join(
        save_dir, _safe("%s - %s" % (name, artist) if artist else name) + ".flac")
    if os.path.exists(dst) and os.path.getsize(dst) > 102400:
        return dst

    await _download(link, dst, segments)
    return dst


# ---------------------------------------------------------------- 对外接口

async def download(songs, singer=None, folder=None, workers=4, segments=8):
    """
    下载一首或多首歌的无损 FLAC。

    songs   : 歌名(str)，或歌名列表；元素可以是 str 或 (歌名, 歌手)
    singer  : 默认歌手，可省略
    folder  : 保存目录，默认脚本旁的 music/
    workers : 同时下载几首
    segments: 每首切成几段并发

    返回：一首 → 文件路径
          多首 → (成功路径列表, [(歌名, 失败原因), ...])
    """
    items = [songs] if isinstance(songs, str) else list(songs)
    if not items:
        return [], []

    sem = asyncio.Semaphore(max(1, workers))

    async def one(item):
        if isinstance(item, (list, tuple)):
            song = item[0]
            art = item[1] if len(item) > 1 else singer
        else:
            song, art = item, singer
        async with sem:
            return await _download_one(song, art or "", folder, segments)

    if len(items) == 1:
        return await one(items[0])

    results = await asyncio.gather(*(one(x) for x in items),
                                   return_exceptions=True)
    ok, bad = [], []
    for item, res in zip(items, results):
        if isinstance(res, BaseException):
            name = item[0] if isinstance(item, (list, tuple)) else item
            bad.append((name, str(res)[:70]))
        else:
            ok.append(res)
    return ok, bad


# ---------------------------------------------------------------- 命令行

def main():
    argv = sys.argv[1:]
    if not argv:
        print("用法: python music_download.py 晴天 周杰伦")
        print("      python music_download.py 晴天 稻香 --singer 周杰伦")
        return 2

    folder = singer = None
    songs = []
    i = 0
    while i < len(argv):
        a = argv[i]
        if a in ("-s", "--singer") and i + 1 < len(argv):
            singer = argv[i + 1]
            i += 2
            continue
        if a in ("-o", "--out") and i + 1 < len(argv):
            folder = argv[i + 1]
            i += 2
            continue
        songs.append(a)
        i += 1

    # 只给两个词又没写 --singer 时，按「歌名 歌手」理解
    if len(songs) == 2 and not singer:
        songs, singer = [songs[0]], songs[1]

    t0 = time.time()
    try:
        res = asyncio.run(download(songs, singer, folder))
    except Exception as e:
        print("❌ %s" % e)
        return 1

    print()
    if isinstance(res, str):
        print("✅ %-40s %6.2f MB  用时 %.1f 秒"
              % (os.path.basename(res), os.path.getsize(res) / 1048576,
                 time.time() - t0))
        return 0

    ok, bad = res
    for p in ok:
        print("✅ %-40s %6.2f MB"
              % (os.path.basename(p), os.path.getsize(p) / 1048576))
    for n, e in bad:
        print("❌ %-20s %s" % (n, e))
    print("\n成功 %d / %d，用时 %.1f 秒" % (len(ok), len(songs), time.time() - t0))
    return 0 if not bad else 1


if __name__ == "__main__":
    sys.exit(main())
