# -*- coding: utf-8 -*-
"""
flac2mp3.py —— FLAC 转 MP3

用法：
    from flac2mp3 import flac_to_mp3

    flac_to_mp3("music", "D:/out")                 # 整个目录（递归）
    flac_to_mp3("晴天 - 周杰伦.flac", "D:/out")     # 单个文件
    flac_to_mp3("music", "D:/out", 320)           # 指定码率

    输出目录 mp3_folder 为必填参数；不存在会自动创建。
    返回生成的 mp3 路径列表。

命令行：
    python flac2mp3.py music -o D:/out
    python flac2mp3.py 晴天.flac -o D:/mp3 -b 320

依赖：soundfile + lameenc（缺失时自动下载到脚本旁 _libs）
"""

import io
import json
import os
import re
import sys
import urllib.request
import zipfile


def _app_dir():
    if getattr(sys, "frozen", False):
        return os.path.dirname(os.path.abspath(sys.executable))
    return os.path.dirname(os.path.abspath(__file__))


HERE = _app_dir()

_LIB_CANDIDATES = [os.path.join(HERE, "_libs")]
if getattr(sys, "_MEIPASS", ""):
    _LIB_CANDIDATES.append(os.path.join(sys._MEIPASS, "_libs"))
_LIB_DIR = next((p for p in _LIB_CANDIDATES if os.path.isdir(p)),
                _LIB_CANDIDATES[0])
if os.path.isdir(_LIB_DIR) and _LIB_DIR not in sys.path:
    sys.path.insert(0, _LIB_DIR)

_PY_TAG = "cp%d%d" % sys.version_info[:2]


# ---------------------------------------------------------------- 依赖自举

def _missing():
    miss = []
    for mod in ("soundfile", "lameenc"):
        try:
            __import__(mod)
        except ImportError:
            miss.append(mod)
    return miss


def ensure_libs(quiet=True):
    """缺库时自动从 PyPI 下载 wheel 解压到 _libs（不依赖 pip）"""
    if not _missing():
        return True

    os.makedirs(_LIB_DIR, exist_ok=True)
    if _LIB_DIR not in sys.path:
        sys.path.insert(0, _LIB_DIR)

    targets = {
        "soundfile": ["py2.py3-none-win_amd64"],
        "lameenc": ["%s-%s-win_amd64" % (_PY_TAG, _PY_TAG)],
        "cffi": ["%s-%s-win_amd64" % (_PY_TAG, _PY_TAG)],
    }
    for pkg, keys in targets.items():
        try:
            meta = json.loads(urllib.request.urlopen(
                "https://pypi.org/pypi/%s/json" % pkg, timeout=30).read())
            ver = meta["info"]["version"]
            picked = None
            for key in keys:
                for f in meta["releases"][ver]:
                    name = f["filename"]
                    if (key in name and name.endswith(".whl")
                            and ("%st-" % _PY_TAG) not in name):
                        picked = f
                        break
                if picked:
                    break
            if not picked:
                continue
            if not quiet:
                print("    下载 %s" % picked["filename"])
            blob = urllib.request.urlopen(picked["url"], timeout=120).read()
            z = zipfile.ZipFile(io.BytesIO(blob))
            for item in z.namelist():
                if item.endswith("/"):
                    continue
                dst = os.path.join(_LIB_DIR, item)
                os.makedirs(os.path.dirname(dst), exist_ok=True)
                with open(dst, "wb") as f:
                    f.write(z.read(item))
        except Exception as e:
            if not quiet:
                print("    [!] %s 安装失败：%r" % (pkg, e))
    return not _missing()


# ---------------------------------------------------------------- 工具

def _safe(s):
    s = re.sub(r'[\\/:*?"<>|\r\n\t]', "_", s or "")
    return re.sub(r"\s+", " ", s).strip(" .")[:100] or "未知曲目"


def _split_name(filename):
    """从「歌名 - 歌手.flac」拆出歌名和歌手"""
    stem = os.path.splitext(os.path.basename(filename))[0]
    if " - " in stem:
        title, _, artist = stem.partition(" - ")
        return title.strip(), artist.strip()
    return stem.strip(), ""


def _find_flacs(root, skip_dir=None):
    skip = os.path.normcase(os.path.abspath(skip_dir)) if skip_dir else None
    found = []
    for dirpath, dirnames, filenames in os.walk(root):
        if skip and os.path.normcase(os.path.abspath(dirpath)) == skip:
            dirnames[:] = []
            continue
        for fn in filenames:
            if fn.lower().endswith(".flac"):
                found.append(os.path.join(dirpath, fn))
    return sorted(found)


# ---------------------------------------------------------------- ID3

def _synchsafe(n):
    return bytes([(n >> 21) & 0x7F, (n >> 14) & 0x7F,
                  (n >> 7) & 0x7F, n & 0x7F])


def _frame(fid, payload):
    return fid + len(payload).to_bytes(4, "big") + b"\x00\x00" + payload


def _text_frame(fid, text):
    return _frame(fid, b"\x01\xff\xfe" + text.encode("utf-16-le", "ignore"))


def _write_id3(path, title="", artist=""):
    """给 MP3 写入 ID3v2.3 标题/歌手标签"""
    if not (title or artist):
        return False
    frames = b""
    if title:
        frames += _text_frame(b"TIT2", title)
    if artist:
        frames += _text_frame(b"TPE1", artist)
    try:
        body = open(path, "rb").read()
        if body[:3] == b"ID3":
            return False
        tmp = path + ".tagtmp"
        with open(tmp, "wb") as f:
            f.write(b"ID3\x03\x00\x00" + _synchsafe(len(frames)) + frames + body)
        os.replace(tmp, path)
        return True
    except Exception:
        return False


# ---------------------------------------------------------------- 转码

def _convert_one(src, dst, bitrate):
    import lameenc
    import soundfile as sf

    data, rate = sf.read(src, dtype="int16", always_2d=True)
    enc = lameenc.Encoder()
    enc.set_bit_rate(int(bitrate))
    enc.set_in_sample_rate(int(rate))
    enc.set_channels(int(data.shape[1]))
    enc.set_quality(2)
    with open(dst, "wb") as out:
        out.write(enc.encode(data.tobytes()))
        out.write(enc.flush())

    title, artist = _split_name(src)
    _write_id3(dst, title, artist)


def flac_to_mp3(source, mp3_folder, bitrate=320):
    """
    把 FLAC 转成 MP3，返回生成的 mp3 路径列表。

    source     : .flac 文件，或装着 flac 的文件夹（递归）
    mp3_folder : 输出目录（必填）；不存在会自动创建
    bitrate    : 码率 kbps，默认 320
    """
    if not source:
        raise ValueError("source 不能为空")
    if not mp3_folder:
        raise ValueError("mp3_folder 不能为空")

    src = os.path.abspath(os.path.expanduser(str(source)))
    dst_dir = os.path.abspath(os.path.expanduser(str(mp3_folder)))
    os.makedirs(dst_dir, exist_ok=True)

    if os.path.isdir(src):
        flacs = _find_flacs(src, dst_dir)
    elif os.path.isfile(src):
        if not src.lower().endswith(".flac"):
            raise ValueError("不是 .flac 文件：%s" % os.path.basename(src))
        flacs = [src]
    else:
        raise FileNotFoundError("路径不存在：%s" % src)

    if not flacs:
        raise ValueError("没有找到 .flac 文件：%s" % src)

    if not ensure_libs():
        raise RuntimeError("缺少依赖 soundfile / lameenc，自动安装失败。"
                           "请手动执行：python -m pip install soundfile lameenc")

    results = []
    for idx, f in enumerate(flacs, 1):
        title, _ = _split_name(f)
        dst = os.path.join(dst_dir, _safe(title) + ".mp3")
        print("[%d/%d] %s" % (idx, len(flacs), os.path.basename(f)))
        if os.path.exists(dst) and os.path.getsize(dst) > 102400:
            print("        已存在，跳过")
            results.append(dst)
            continue
        try:
            _convert_one(f, dst, bitrate)
            print("        -> %s  (%.2f MB)"
                  % (os.path.basename(dst), os.path.getsize(dst) / 1048576))
            results.append(dst)
        except Exception as e:
            print("        [!] 失败：%r" % (e,))

    print("\n完成：%d / %d 首，输出 %s" % (len(results), len(flacs), dst_dir))
    return results


# ---------------------------------------------------------------- 命令行

def main():
    argv = sys.argv[1:]
    if not argv:
        print("用法: python flac2mp3.py <flac文件或目录> -o <输出目录> [-b 320]")
        return 2

    folder = None
    bitrate = 320
    sources = []
    i = 0
    while i < len(argv):
        a = argv[i]
        if a in ("-o", "--out") and i + 1 < len(argv):
            folder = argv[i + 1]
            i += 2
            continue
        if a in ("-b", "--bitrate") and i + 1 < len(argv):
            bitrate = int(argv[i + 1])
            i += 2
            continue
        sources.append(a)
        i += 1

    if not sources or not folder:
        print("用法: python flac2mp3.py <flac文件或目录> -o <输出目录> [-b 320]")
        return 2

    for src in sources:
        flac_to_mp3(src, folder, bitrate)
    return 0


if __name__ == "__main__":
    sys.exit(main())
