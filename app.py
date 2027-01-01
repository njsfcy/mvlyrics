# -*- coding: utf-8 -*-
"""
MV 歌词字幕自动下载 —— Web 版（给 Docker / 极空间用）
=================================================================
复用桌面版 core.pyw 的全部逻辑（网易云搜索、歌词校验、SRT 生成），
只把 tkinter 界面换成浏览器界面，端口默认 20213。

用法：
  python app.py                 # 默认 0.0.0.0:20213
  MVS_PORT=20213 MVS_ROOT=/mv python app.py
"""
import os
import sys
import csv
import io
import html
import json
import time
import re
import hashlib
import unicodedata
import mimetypes
import tempfile
import subprocess
import queue
import threading
import importlib.util
import xml.etree.ElementTree as ET
from importlib.machinery import SourceFileLoader
from http.server import ThreadingHTTPServer, BaseHTTPRequestHandler
from urllib.parse import urlparse, urlunparse, parse_qs, unquote, quote
from concurrent.futures import ThreadPoolExecutor

HERE = os.path.dirname(os.path.abspath(__file__))
# 极空间这类增量部署（只传 /app 下的文件）时，SMB 依赖可以放在 /app/vendor；正式镜像已装进 site-packages
_VENDOR = os.path.join(HERE, 'vendor')
_vpaths = []
if os.path.isdir(_VENDOR):
    _vpaths.append(_VENDOR)
    # 解压工具可能多套一层目录（vendor/<压缩包名>/smbclient/...），也认
    for _d in sorted(os.listdir(_VENDOR)):
        _p = os.path.join(_VENDOR, _d)
        if os.path.isdir(_p) and os.path.isdir(os.path.join(_p, 'smbclient')):
            _vpaths.append(_p)
for _p in reversed(_vpaths):
    if _p not in sys.path:
        sys.path.insert(0, _p)
CORE_PATH = os.environ.get('MVS_CORE') or os.path.join(HERE, 'core.pyw')
PORT = int(os.environ.get('MVS_PORT', '20213'))
ROOT = os.path.normpath(os.environ.get('MVS_ROOT', '/mv'))   # 容器里挂载 MV 的目录
WORKERS = int(os.environ.get('MVS_WORKERS', '3'))

_loader = SourceFileLoader('mvs_core', CORE_PATH)
_spec = importlib.util.spec_from_loader('mvs_core', _loader)
core = importlib.util.module_from_spec(_spec)
_loader.exec_module(core)

VERSION = '4.11'
DESKTOP = bool(os.environ.get('MVS_DESKTOP'))    # 桌面版：只绑本机；按真实编码决定是否走本机 ffmpeg

# ---------------- 配置（网页端可改） ----------------
CFG_PATH = os.environ.get('MVS_CONFIG') or os.path.join(HERE, 'settings.json')


def load_cfg():
    try:
        with open(CFG_PATH, 'r', encoding='utf-8') as f:
            d = json.load(f)
        return d if isinstance(d, dict) else {}
    except Exception:
        return {}


def save_cfg(cfg):
    tmp = CFG_PATH + '.tmp'
    with open(tmp, 'w', encoding='utf-8') as f:
        json.dump(cfg, f, ensure_ascii=False, indent=2)
    os.replace(tmp, CFG_PATH)


CFG = load_cfg()
if CFG.get('proxy'):
    core.set_proxy(CFG['proxy'])


def probe(px, urls=None):
    """按给定代理探测各站点连通性，返回 {名字: {ok, code/err, ms}}。

    urls 传 [(名字, 地址)] 可自定义目标（诊断 YouTube 走没走代理用）。
    """
    import requests
    tests = (('netease', 'https://music.163.com/api/cloudsearch/pc?s=a&type=1&limit=1'),
             ('youtube', 'https://www.gstatic.com/generate_204'))
    if urls:
        tests = tuple(urls)
    out = {}
    for name, url in tests:
        t0 = time.time()
        try:
            r = requests.get(url, proxies=px or None, timeout=8,
                             headers={'User-Agent': core.UA})
            out[name] = {'ok': r.status_code in (200, 204), 'code': r.status_code,
                         'ms': int((time.time() - t0) * 1000)}
        except Exception as e:
            out[name] = {'ok': False, 'err': str(e)[:140],
                         'ms': int((time.time() - t0) * 1000)}
    return out


# ---------------- 任务状态 ----------------
class Job:
    def __init__(self):
        self.lock = threading.Lock()
        self.running = False
        self.stop = threading.Event()
        self.thread = None
        self.folder = ''
        self.total = 0
        self.done = 0
        self.counts = {'ok': 0, 'maybe': 0, 'skip': 0, 'fail': 0}
        self.rows = []
        self.by_file = {}
        self.index = {}          # file -> 在 rows 里的下标
        self.append = False      # 本次是否接着已有表格跑（重新下载）
        self.active = set()      # 正在处理的文件（本批）
        self.queue = set()       # 本批还没跑完的文件（含正在处理的）
        self.seq = 0
        self.events = []
        self.started = 0.0

    def snapshot(self):
        with self.lock:
            return {'running': self.running, 'folder': self.folder, 'total': self.total,
                    'done': self.done, 'counts': dict(self.counts),
                    'rows': [dict(r) for r in self.rows], 'seq': self.seq,
                    'append': self.append,
                    'recent': [e for e in self.events if e['seq'] > self.seq - 200],
                    'elapsed': round(time.time() - self.started) if self.started else 0}

    def emit(self, kind, **data):
        with self.lock:
            self.seq += 1
            self.events.append({'seq': self.seq, 'type': kind, 'data': data})
            if len(self.events) > 3000:
                del self.events[:1000]

    def since(self, seq):
        with self.lock:
            return [e for e in self.events if e['seq'] > seq]


JOB = Job()
LOCAL_OFF = {}          # 本地已有字幕：预览里校准过的累计偏移（按 srt 路径）


def make_pool(sel=''):
    """按「歌词源」构建歌词池。

    ''   双源（网易云 + QQ，批量默认，快）
    'qq' 只 QQ 音乐；'ne' 只网易云
    'yt' 只 YouTube 字幕（要 yt-dlp + 能连 YouTube 的代理）
    'all' 三源，含 YouTube（慢，手动选词用）
    也接受候选条目的显示名（QQ音乐 / 网易云 / YouTube字幕），供「用这个词条重下」复用。
    """
    sel = (sel or '').strip().lower()
    if sel in ('qq', 'qq音乐'):
        return core.LyricsPool([('QQ音乐', core.QQMusic())])
    if sel in ('ne', '网易云', 'netease'):
        return core.LyricsPool([('网易云', core.NetEase())])
    if sel in ('yt', 'youtube', 'youtube字幕'):
        return core.LyricsPool([('YouTube字幕', core.YouTubeSubs())])
    if sel in ('all', '全部', '三源'):
        return core.LyricsPool([('网易云', core.NetEase()),
                                ('QQ音乐', core.QQMusic()),
                                ('YouTube字幕', core.YouTubeSubs())])
    return core.LyricsPool()


# ---------------- 预览（流式，不落任何文件） ----------------
# 浏览器放不了 AVI/MKV/TS 这些封装：让 ffmpeg 边读边转成 fMP4 直接推给浏览器，
# 全程走管道，容器里和 MV 库里都不产生任何文件。
INLINE_EXT = ('.mp4', '.m4v', '.webm', '.mov')     # 浏览器一般能直接解码
STREAM_SEM = threading.Semaphore(3)                # 同时最多 3 路预览
PROBE = {}                                         # (path,size,mtime) -> 探测结果
PROBE_LOCK = threading.Lock()

# ---------------- 在线转码（外网低速预览用，默认关闭） ----------------
# 默认所有播放都走原片/解封装，不转码；只有用户在前端手动选了档位，请求里带
# q=360/480/720/1080、br=low/mid/high 才重新编码并按档位限分辨率、限码率。
# 编码优先用核显（Intel QSV / VAAPI、NVIDIA NVENC），探测不到可用硬件时退回 CPU(libx264)。
TC_RES = {
    '360':  {'w': 640,  'low': 350,  'mid': 600,  'high': 1000},
    '480':  {'w': 854,  'low': 550,  'mid': 900,  'high': 1500},
    '720':  {'w': 1280, 'low': 1000, 'mid': 1800, 'high': 3000},
    '1080': {'w': 1920, 'low': 1800, 'mid': 3500, 'high': 5500},
}
TC_BRS = ('low', 'mid', 'high')
TC_SEM = threading.Semaphore(2)                    # 转码单独限流，不被卡住的预览/解封装占满
TC_LOCK = threading.Lock()


def _tc_sel(q_res, q_br=''):
    """解析在线转码档位 (res, br)；不是合法档位返回 None。br 缺省 mid。"""
    res = (q_res or '').strip()
    if res not in TC_RES:
        return None
    br = (q_br or '').strip().lower()
    if br not in TC_BRS:
        br = 'mid'
    return res, br


def _tc_parse(spec):
    """解析 '720:low' 这种档位串（stream_cmd 的 quality 参数）。"""
    res, _, br = (spec or '').partition(':')
    return _tc_sel(res, br)


def _tc_opts(res, br):
    """返回 (宽度上限, 视频码率 kbps, 音频码率 kbps)。"""
    p = TC_RES[res]
    return p['w'], p[br], (96 if br == 'low' else 128)
TC_INFO = {'done': False, 'enc': 'x264', 'gpu': False, 'ffmpeg': '',
           'tests': {}, 'encoders': [], 'hwaccels': [], 'dri': []}


def tc_ffmpeg_exe():
    """转码用的 ffmpeg：优先 /app/ffmpeg（带 VAAPI/QSV 的完整版），其次系统 ffmpeg，最后自带的。"""
    for p in (os.environ.get('MVS_FFMPEG') or '', os.path.join(HERE, 'ffmpeg'),
              '/usr/bin/ffmpeg', '/usr/local/bin/ffmpeg'):
        if p and os.path.isfile(p):
            try:
                if not os.access(p, os.X_OK):
                    os.chmod(p, 0o755)
                return p
            except OSError:
                pass
    return core.ffmpeg_exe()


def _tc_gpu_env():
    """给转码子进程准备驱动/库搜索路径：/app/gpu 下放了 iHD 驱动及其依赖时用。"""
    env = dict(os.environ)
    gpu = os.path.join(HERE, 'gpu')
    if os.path.isdir(gpu):
        libdirs = [gpu] + [os.path.join(gpu, d) for d in ('lib', 'lib64')]
        libdirs = [d for d in libdirs if os.path.isdir(d)]
        if libdirs:
            old = env.get('LD_LIBRARY_PATH') or ''
            env['LD_LIBRARY_PATH'] = ':'.join(libdirs + ([old] if old else []))
        dri = os.path.join(gpu, 'dri')
        if os.path.isdir(dri):
            env.setdefault('LIBVA_DRIVERS_PATH', dri)
        env.setdefault('LIBVA_DRIVER_NAME', 'iHD')
    return env


def _tc_run_test(exe, kind):
    """真编 0.4 秒黑帧：能跑通才认为这种硬件编码可用。"""
    base = [exe, '-hide_banner', '-v', 'error', '-nostdin',
            '-f', 'lavfi', '-i', 'color=c=black:s=256x144:r=25:d=0.4']
    dri = '/dev/dri/renderD128'
    if kind == 'qsv':
        if not os.path.exists(dri):
            return False, '没有 /dev/dri/renderD128（容器没映射核显）'
        cmd = base + ['-vf', 'format=nv12', '-c:v', 'h264_qsv', '-f', 'null', '-']
    elif kind == 'vaapi':
        if not os.path.exists(dri):
            return False, '没有 /dev/dri/renderD128（容器没映射核显）'
        cmd = base + ['-vaapi_device', dri, '-vf', 'format=nv12,hwupload',
                      '-c:v', 'h264_vaapi', '-f', 'null', '-']
    elif kind == 'nvenc':
        cmd = base + ['-vf', 'format=nv12', '-c:v', 'h264_nvenc', '-f', 'null', '-']
    else:
        return False, 'unknown'
    try:
        p = subprocess.run(cmd, capture_output=True, timeout=25, env=_tc_gpu_env(),
                           creationflags=getattr(core, 'NO_WINDOW', 0))
    except Exception as e:
        return False, f'{type(e).__name__}: {e}'
    if p.returncode == 0:
        return True, ''
    lines = (p.stderr or b'').decode('utf-8', 'ignore').strip().splitlines()
    return False, (lines[-1][:240] if lines else f'ffmpeg 退出码 {p.returncode}')


def tc_info(force=False):
    """探测一次可用的转码编码器并缓存（给 /api/state 和 /api/tc_probe 用）。"""
    with TC_LOCK:
        if TC_INFO.get('done') and not force:
            return dict(TC_INFO)
        exe = tc_ffmpeg_exe()
        info = {'done': True, 'enc': 'x264', 'gpu': False, 'ffmpeg': exe or '',
                'tests': {}, 'encoders': [], 'hwaccels': [], 'dri': []}
        try:
            info['dri'] = sorted(os.listdir('/dev/dri')) if os.path.isdir('/dev/dri') else []
        except OSError:
            pass
        if exe:
            try:
                r = subprocess.run([exe, '-hide_banner', '-nostdin', '-encoders'],
                                   capture_output=True, timeout=15,
                                   creationflags=getattr(core, 'NO_WINDOW', 0))
                s = ((r.stdout or b'') + (r.stderr or b'')).decode('utf-8', 'ignore')
                info['encoders'] = sorted(k for k in ('h264_qsv', 'h264_vaapi', 'h264_nvenc', 'libx264')
                                          if re.search(r'\b' + k + r'\b', s))
            except Exception:
                pass
            try:
                r = subprocess.run([exe, '-hide_banner', '-nostdin', '-hwaccels'],
                                   capture_output=True, timeout=15,
                                   creationflags=getattr(core, 'NO_WINDOW', 0))
                s = (r.stdout or b'').decode('utf-8', 'ignore')
                info['hwaccels'] = [x.strip() for x in s.splitlines()[1:] if x.strip()]
            except Exception:
                pass
            if os.environ.get('MVS_TC_GPU', '1') != '0':
                for kind in ('qsv', 'vaapi', 'nvenc'):
                    if 'h264_' + kind not in info['encoders']:
                        continue
                    ok, err = _tc_run_test(exe, kind)
                    info['tests'][kind] = 'ok' if ok else err
                    if ok and info['enc'] == 'x264':
                        info['enc'] = kind
                        info['gpu'] = True
        TC_INFO.update(info)
        return dict(TC_INFO)


def _tc_warm():
    try:
        tc_info()
    except Exception:
        pass


def _probe_media(exe, path):
    """一次 `ffmpeg -i` 读出时长 / 编码 / 像素格式 / 分辨率。

    只扫文件头，不读全片，几百 MB 的 TS 也是毫秒级。
    """
    info = {'dur': 0.0, 'vcodec': '', 'acodec': '', 'pix': '', 'h': 0}
    try:
        p = subprocess.run([exe, '-hide_banner', '-nostdin', '-i', path],
                           capture_output=True, timeout=60,
                           creationflags=getattr(core, 'NO_WINDOW', 0))
        s = (p.stderr or b'').decode('utf-8', 'ignore')
        m = re.search(r'Duration:\s*(\d+):(\d+):(\d+(?:\.\d+)?)', s)
        if m:
            info['dur'] = int(m.group(1)) * 3600 + int(m.group(2)) * 60 + float(m.group(3))
        line = next((x for x in s.splitlines() if ' Video: ' in x), '')
        m = re.search(r'Video:\s*([a-zA-Z0-9_\-]+)', line)
        if m:
            info['vcodec'] = m.group(1).lower()
        m = re.search(r'(\d{2,5})x(\d{2,5})', line)
        if m:
            info['h'] = int(m.group(2))
        m = re.search(r',\s*(yuv[a-z0-9]*|nv12|nv16|p0?10[a-z0-9]*|p0?12[a-z0-9]*|rgb[a-z0-9]*)', line)
        if m:
            info['pix'] = m.group(1).lower()
        m = re.search(r'Audio:\s*([a-zA-Z0-9_\-]+)', s)
        if m:
            info['acodec'] = m.group(1).lower()
    except Exception:
        pass
    return info


# 浏览器能直接解的视频编码 / 音频编码
VC_COPY = {'h264', 'vp9', 'av1'}
AC_COPY = {'aac', 'mp3'}


def _inline_ok(info):
    """浏览器（Edge / WebView）能直接解码的组合：H.264 8bit 4:2:0 + AAC/MP3 音轨。"""
    v = (info.get('vcodec') or '').lower()
    pix = info.get('pix') or ''
    ac = (info.get('acodec') or '').lower()
    if v != 'h264':
        return False
    if any(k in pix for k in ('422', '444', '10', '12')):
        return False
    return (not ac) or ac in AC_COPY


def _pick_mode(info, tag=''):
    """copy = 只换外壳（解封装）；encode = 必须重新编码。"""
    if tag == 'enc':
        return 'encode'
    v = info.get('vcodec') or ''
    pix = info.get('pix') or ''
    if v in ('hevc', 'h265'):
        # 装了 HEVC 扩展的 Edge / 支持硬解的机器能直接播；桌面版不赌解码器，统一本机转码
        return 'encode' if DESKTOP else 'copy'
    if v in VC_COPY:
        if v == 'h264' and any(k in pix for k in ('422', '444', '10', '12')):
            return 'encode'          # 10bit / 4:2:2 这类浏览器解不了
        return 'copy'
    return 'encode'


def _cleanup_legacy_cache():
    """v2.8 及以前会在临时目录缓存预览 MP4；v2.9 起不落盘，启动时顺手清掉旧缓存。"""
    d = os.environ.get('MVS_PREVIEW_DIR') or os.path.join(tempfile.gettempdir(), 'mvpreview')
    try:
        for name in os.listdir(d):
            if name.endswith(('.mp4', '.json', '.part')):
                try:
                    os.remove(os.path.join(d, name))
                except OSError:
                    pass
        os.rmdir(d)
    except OSError:
        pass


_cleanup_legacy_cache()


def probe_media(path):
    """带内存缓存的文件头探测（不落地任何东西）。"""
    try:
        st = os.stat(path)
        key = (path, st.st_size, int(st.st_mtime))
    except OSError:
        key = (path, 0, 0)
    with PROBE_LOCK:
        hit = PROBE.get(key)
    if hit:
        return hit
    exe = core.ffmpeg_exe()
    info = _probe_media(exe, path) if exe else {'dur': 0.0, 'vcodec': '',
                                               'acodec': '', 'pix': '', 'h': 0}
    with PROBE_LOCK:
        if len(PROBE) > 800:
            PROBE.clear()
        PROBE[key] = info
    return info


def stream_cmd(exe, path, info, mode, start=0.0, input_seek=False, quality=None, tc=None):
    """拼「直接推流」的 ffmpeg 命令：fMP4 碎片化输出到 stdout。

    input_seek=True 时把 -ss 放在 -i 前面（输入侧 seek），网络挂载的 MKV/TS
    可以直接按 Range 跳到目标位置，不用从头把整段读一遍。
    quality 非空 = 用户手动选了在线转码档位（'720:low' 这种 分辨率:码率）：限分辨率、
    限码率，优先用 tc 里探测到的核显编码器（qsv/vaapi/nvenc），否则 CPU libx264。
    """
    cmd = [exe, '-hide_banner', '-nostdin', '-v', 'error']
    if input_seek and start and start > 0.05:
        cmd += ['-ss', f'{start:.3f}']
    cmd += ['-i', path]
    if not input_seek and start and start > 0.05:
        # 输出侧 seek：从指定时间精确开流，时间戳重新从 0 算
        cmd += ['-ss', f'{start:.3f}']
    cmd += ['-map', '0:v:0?', '-map', '0:a:0?']
    if mode == 'copy':
        cmd += ['-c:v', 'copy']
        if info['acodec'] and info['acodec'] not in AC_COPY:
            cmd += ['-c:a', 'aac', '-b:a', '160k', '-ac', '2']
        if info['vcodec'] in ('hevc', 'h265'):
            cmd += ['-tag:v', 'hvc1']
    else:
        h = info['h'] or 0
        sel = _tc_parse(quality) if (quality and not DESKTOP) else None
        if sel:
            # 在线转码档位（外网低速预览）：按档位限分辨率 + 限码率，优先核显
            w, vbr, abr = _tc_opts(sel[0], sel[1])
            enc = (tc or {}).get('enc') or 'x264'
            rate = ['-b:v', f"{vbr}k", '-maxrate', f"{vbr}k",
                    '-bufsize', f"{vbr * 2}k"]
            vf = f"scale='min({w},iw)':-2"
            if enc == 'qsv':
                cmd += ['-vf', vf + ',format=nv12', '-c:v', 'h264_qsv',
                        '-preset', 'veryfast', '-g', '50'] + rate
            elif enc == 'vaapi':
                cmd += ['-vaapi_device', '/dev/dri/renderD128',
                        '-vf', vf + ',format=nv12,hwupload',
                        '-c:v', 'h264_vaapi', '-g', '50'] + rate
            elif enc == 'nvenc':
                cmd += ['-vf', vf + ',format=nv12', '-c:v', 'h264_nvenc',
                        '-preset', 'p4', '-g', '50'] + rate
            else:
                cmd += ['-c:v', 'libx264', '-preset', 'veryfast', '-profile:v', 'high',
                        '-g', '50', '-vf', vf + ',format=yuv420p'] + rate
            cmd += ['-c:a', 'aac', '-b:a', f"{abr}k", '-ac', '2']
        else:
            if DESKTOP:
                # 桌面版本机转码：保留 1080p，画质比网页版更高（本机 CPU 余量更大）
                preset = 'ultrafast' if h >= 1600 else 'veryfast'
                w = 1920 if h > 800 else 1280
                crf = '23' if preset == 'ultrafast' else '22'
            else:
                preset = 'ultrafast' if h >= 1440 else 'veryfast'
                w = 960 if h > 800 else 1280
                crf = '24'
            cmd += ['-c:v', 'libx264', '-preset', preset, '-crf', crf,
                    '-vf', f"scale='min({w},iw)':-2",
                    '-c:a', 'aac', '-b:a', '160k', '-ac', '2']
    cmd += ['-movflags', 'frag_keyframe+empty_moov+default_base_moof',
            '-f', 'mp4', 'pipe:1']
    return cmd


def blank_row(path):
    """重新下载时先占个位，让表格里能看到「排队中」。"""
    base = os.path.splitext(path)[0]
    return {'file': path, 'srt': base + '.srt', 'artist': '', 'title': '', 'song': '',
            'score': 0, 'status': 'run', 'msg': '排队中…', 'offset': 0.0, 'basis': '',
            'has_trans': False, 'song_dur': 0, 'video_dur': 0, 'src': '',
            'lang': '', 'mt': False}


def _recount():
    """按 rows 重算四类计数（重新下载会原地替换行，增减都要跟着变）。"""
    c = {'ok': 0, 'maybe': 0, 'skip': 0, 'fail': 0}
    for r in JOB.rows:
        st = r.get('status')
        if st in c:
            c[st] += 1
    JOB.counts = c


def add_row(res):
    with JOB.lock:
        JOB.done += 1
        old = JOB.by_file.get(res['file'])
        if JOB.append and old is not None and res['file'] in JOB.index:
            JOB.rows[JOB.index[res['file']]] = res          # 原地替换，不打乱顺序
        else:
            JOB.index[res['file']] = len(JOB.rows)
            JOB.rows.append(res)
        JOB.by_file[res['file']] = res
        _recount()
    JOB.emit('result', row=res,
             done=JOB.done, total=JOB.total, counts=dict(JOB.counts))


def patch_row(res):
    """手动选词重下后原地更新一行（不算进度，只推 update）。"""
    with JOB.lock:
        if JOB.by_file.get(res['file']) is not None and res['file'] in JOB.index:
            JOB.rows[JOB.index[res['file']]] = res
        else:
            JOB.index[res['file']] = len(JOB.rows)
            JOB.rows.append(res)
        JOB.by_file[res['file']] = res
        _recount()
    JOB.emit('update', row=res, counts=dict(JOB.counts))


def run_job(folder, files, opt, remote=None):
    ne = make_pool(getattr(opt, 'source', ''))
    if hasattr(core, 'reset_mt'):
        core.reset_mt()
    prev_fs = getattr(core, 'REMOTE_FS', None)
    if remote is not None:
        core.REMOTE_FS = remote

    def work(path):
        if JOB.stop.is_set():
            with JOB.lock:
                JOB.queue.discard(path)
            return None
        with JOB.lock:
            JOB.active.add(path)
        try:
            r = core.process_one(
                path, ne, opt, dry=opt.dry,
                report=lambda stage, info, p=path: JOB.emit(
                    'stage', file=p, stage=stage, info=info))
        except Exception as e:
            r = {'file': path, 'srt': '', 'artist': '', 'title': '', 'song': '',
                 'score': 0, 'status': 'fail', 'msg': f'异常：{e}',
                 'offset': 0, 'basis': ''}
        finally:
            with JOB.lock:
                JOB.active.discard(path)
                JOB.queue.discard(path)
        return r

    try:
        with ThreadPoolExecutor(max_workers=max(1, WORKERS)) as ex:
            for r in ex.map(work, files):
                if r is None:
                    break
                add_row(r)
    finally:
        leftovers = []
        with JOB.lock:
            for row in JOB.rows:                       # 停掉后还挂着的「排队中」收尾
                if row.get('status') == 'run':
                    row['status'] = 'skip'
                    row['msg'] = '本次未处理'
                    leftovers.append(dict(row))
            _recount()
            JOB.running = False
        for row in leftovers:
            JOB.emit('update', row=row)
        if remote is not None:
            core.REMOTE_FS = prev_fs
        JOB.emit('done', stopped=JOB.stop.is_set(), done=JOB.done, total=JOB.total,
                 counts=dict(JOB.counts))


# ---------------- 工具 ----------------
def safe_path(raw):
    """只允许访问挂载根目录（Windows 下调试时放开）。"""
    p = os.path.abspath(raw)
    if os.name != 'nt':
        root = os.path.abspath(ROOT)
        if not (p == root or p.startswith(root + os.sep)):
            return None
    return p


def srt_seconds(t):
    t = (t or '').strip().replace(',', '.')
    m = re.match(r'(\d+):(\d{1,2}):(\d{1,2}(?:\.\d+)?)', t)
    if not m:
        return 0.0
    return int(m.group(1)) * 3600 + int(m.group(2)) * 60 + float(m.group(3))


def local_srt(f):
    """视频旁边已有的字幕文件（优先双语 .zh.srt），没有就返回空串。"""
    base = os.path.splitext(f)[0]
    for ext in ('.zh.srt', '.srt'):
        p = base + ext
        try:
            if os.path.exists(p) and os.path.getsize(p) > 0:
                return p
        except OSError:
            pass
    return ''


def srt_cues(text):
    """SRT → [{s, e, t}]，给网页预览渲染字幕用。"""
    out = []
    for block in re.split(r'\r?\n\s*\r?\n', (text or '').strip()):
        lines = [l for l in block.splitlines() if l.strip()]
        if len(lines) < 2 or '-->' not in lines[1]:
            continue
        a, _, b = lines[1].partition('-->')
        body = '\n'.join(lines[2:]).strip()
        if not body:
            continue
        out.append({'s': round(srt_seconds(a), 3), 'e': round(srt_seconds(b), 3),
                    't': body})
    return out


def lyric_pairs(lrc, tl='', limit=400):
    """原文 + 译文按时间轴配对，给网页里选词时预览用。"""
    main = core.parse_lrc(lrc or '')
    tr = core.parse_lrc(tl or '') if tl else []
    used = set()
    out = []
    for t, s in main[:limit]:
        z = ''
        if tr:
            best, bi = 9.9, -1
            for k, (tt, _ss) in enumerate(tr):
                if k in used:
                    continue
                d = abs(tt - t)
                if d < best:
                    best, bi = d, k
            if bi >= 0 and best <= 0.9:
                used.add(bi)
                z = tr[bi][1]
        out.append({'t': round(t, 2), 'o': s, 'z': z})
    return out


def dir_listing(path):
    items = []
    try:
        for name in sorted(os.listdir(path), key=lambda x: x.lower()):
            if name.startswith('.'):
                continue
            full = os.path.join(path, name)
            if os.path.isdir(full):
                try:
                    nvid = sum(1 for f in os.listdir(full)
                               if f.lower().endswith(core.VIDEO_EXT))
                except OSError:
                    nvid = 0
                items.append({'name': name, 'path': full, 'type': 'dir', 'videos': nvid})
            elif name.lower().endswith(core.VIDEO_EXT):
                items.append({'name': name, 'path': full, 'type': 'file',
                               'size': os.path.getsize(full)})
    except OSError as e:
        return {'error': str(e), 'items': []}
    return {'path': path, 'parent': os.path.dirname(path), 'items': items}


# ---------------- 媒体库 ----------------
# libraries.json: 用户把某些目录设成「媒体库」，里面的每个子目录当作一位歌手/乐队。
LIB_PATH = os.environ.get('MVS_LIBS') or os.path.join(HERE, 'libraries.json')
PHOTO_DIR = os.environ.get('MVS_PHOTOS') or os.path.join(HERE, 'photo_cache')
PHOTO_INDEX = os.path.join(PHOTO_DIR, 'index.json')
PHOTO_CACHE_VER = 2          # 2: 加 QQ 音乐兜底 + 歌手简介缓存（旧的 miss 记录会自动重试）
QQ_SINGER_SEARCH = 'https://shc.y.qq.com/soso/fcgi-bin/search_for_qq_cp'
QQ_SINGER_PAGE = 'https://y.qq.com/n/ryqq/singer/'
QQ_PIC_TMPL = 'https://y.gtimg.cn/music/photo_new/T001R300x300M000{}.jpg'
PHOTO_UA = ('Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 '
            '(KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36')
_photo_glock = threading.RLock()
_photo_nlocks = {}
_photo_sem = threading.Semaphore(4)
_photo_idx = None

# ---- 歌手热度：QQ 音乐歌手页的「关注数」（concernNum）----
POP_FILE = os.path.join(PHOTO_DIR, 'popularity.json')
POP_TTL = 14 * 86400
POP_MISS_TTL = 3 * 86400
POP_SOFT_TTL = 600           # 页面抓取失败（非查无此人）只等 10 分钟就重试
POP_VER = 2                  # 2: 记录里加中文名 cn
_pop_lock = threading.RLock()
_pop_nlocks = {}
_pop_sem = threading.Semaphore(6)
_pop_cache = None
_pop_warming = set()
_pop_warm_last = {}


def load_libs():
    try:
        with open(LIB_PATH, 'r', encoding='utf-8') as f:
            d = json.load(f)
        libs = d.get('libs') if isinstance(d, dict) else None
        return [x for x in (libs or []) if isinstance(x, dict)
                and (x.get('path') or x.get('kind') in REMOTE_KINDS)]
    except Exception:
        return []


def save_libs(libs):
    tmp = LIB_PATH + '.tmp'
    with open(tmp, 'w', encoding='utf-8') as f:
        json.dump({'libs': libs}, f, ensure_ascii=False, indent=2)
    try:
        if os.name != 'nt':
            os.chmod(tmp, 0o600)          # 里面存着远程账号密码，只给属主读写
    except Exception:
        pass
    os.replace(tmp, LIB_PATH)


# 下发到网页前统一清洗：密码字段一律丢掉；文本里出现已保存的密码就替换成 ***
_SECRET_KEYS = ('pass', 'password', 'passwd', 'pwd')
_urlmask_re = re.compile(r'(://[^:/@\s]*):([^@/\s]*)@')


def _mask_url_auth(u):
    """把 URL 里可能带的 user:pass@ 遮成 user:***@，避免回显给网页。"""
    if not isinstance(u, str) or '://' not in u:
        return u
    return _urlmask_re.sub(r'\1:***@', u)


def _scrub_obj(o, secrets=()):
    if isinstance(o, dict):
        return {k: _scrub_obj(v, secrets) for k, v in o.items()
                if not (str(k).lower() in _SECRET_KEYS and v)}
    if isinstance(o, (list, tuple)):
        return [_scrub_obj(x, secrets) for x in o]
    if isinstance(o, str):
        s2 = _mask_url_auth(o)          # 任何 URL 里的 user:pass@ 一律遮掉
        for sec in (secrets or ()):
            if sec and len(sec) >= 4 and sec in s2:
                s2 = s2.replace(sec, '***')
        return s2
    return o


def lib_id(path):
    return hashlib.md5(os.path.normpath(path).encode('utf-8')).hexdigest()[:8]


def find_lib(lid):
    return next((x for x in load_libs() if x.get('id') == lid), None)

# ================= 网络挂载（WebDAV / SMB） =================
# 目标：不依赖容器特权（不能 mount.cifs/davfs2），用纯用户态协议访问远程目录。
# 效率要点：
#   - 目录列表带内存 + 磁盘缓存（TTL 5 分钟，过期先返回旧值再后台刷新，单飞去重）
#   - 统计歌手视频数放后台线程池逐目录预热，接口不等全部扫完（pending 计数，前端轮询）
#   - 视频播放不整文件下载：HTTP Range / SMB seek 按需读 256KB 块直接转发
#   - 缩略图后台生成 + 限并发 + 磁盘缓存，接口只短暂等待，没生成好就返回空，前端隔一会儿重试
REMOTE_KINDS = ('webdav', 'smb')
REMOTE_CACHE_DIR = os.path.join(PHOTO_DIR, 'remote_cache')
REMOTE_CONNECT_TIMEOUT = float(os.environ.get('MVS_REMOTE_CONNECT_TIMEOUT') or 6)
REMOTE_READ_TIMEOUT = float(os.environ.get('MVS_REMOTE_READ_TIMEOUT') or 30)
REMOTE_LIST_TTL = float(os.environ.get('MVS_REMOTE_TTL') or 300)
REMOTE_CHUNK = 262144
os.environ.setdefault('SMB_EXPERIMENTAL_TRANSPORT_RECEIVE_TIMEOUT', '35')


class RemoteError(Exception):
    pass


_r_gust = threading.RLock()
_r_mem = {}            # (libid, endpoint, rel) -> {'ts': float, 'entries': [...]}
_r_inflight = {}       # same key -> Event
_r_last_err = {}       # same key -> (ts, msg)
_r_adapters = {}
_r_sem = {}
_r_exec = ThreadPoolExecutor(max_workers=8, thread_name_prefix='rfs')
_r_thumb_exec = ThreadPoolExecutor(max_workers=2, thread_name_prefix='rthumb')
_r_thumb_pending = {}  # key -> Event
_r_thumb_lock = threading.RLock()
_smb_locks = {}


def lib_kind(lib):
    k = (lib or {}).get('kind') or 'local'
    return k if k in REMOTE_KINDS else 'local'


def is_remote_lib(lib):
    return lib_kind(lib) != 'local'


def _norm_rel(s):
    s = (s or '').replace('\\', '/')
    parts = []
    for seg in s.split('/'):
        if seg in ('', '.'):
            continue
        if seg == '..' or '\x00' in seg:
            raise RemoteError('路径不合法')
        parts.append(seg)
    return '/'.join(parts)


def _remote_scheme(kind):
    return 'dav' if kind == 'webdav' else 'smb'


def lib_display(lib):
    k = lib_kind(lib)
    if k == 'local':
        return lib.get('path') or ''
    if k == 'webdav':
        base = (lib.get('url') or '').strip().rstrip('/')
        sub = (lib.get('subpath') or '').strip('/')
        return base + ('/' + sub if sub else '')
    port = int(lib.get('port') or 445)
    hp = lib.get('host') or ''
    if port and port != 445:
        hp += ':' + str(port)
    sub = (lib.get('subpath') or '').strip('/')
    return f"smb://{hp}/{lib.get('share') or ''}" + ('/' + sub if sub else '')


def _remote_endpoint(lib):
    k = lib_kind(lib)
    if k == 'webdav':
        return (lib.get('url') or '').strip().rstrip('/') + '|' + (lib.get('subpath') or '').strip('/')
    return (f"{lib.get('host') or ''}:{int(lib.get('port') or 445)}\\{lib.get('share') or ''}"
            + '|' + (lib.get('subpath') or '').strip('/'))


def vpath(lib, rel=''):
    rel = _norm_rel(rel) if rel else ''
    return f"{_remote_scheme(lib_kind(lib))}://{lib.get('id')}/" + rel


def is_remote_path(p):
    return isinstance(p, str) and (p.startswith('dav://') or p.startswith('smb://'))


def parse_vpath(raw):
    """dav://<libid>/<rel> → (lib, rel)；非法或媒体库不存在返回 (None, None)。"""
    if not isinstance(raw, str):
        return None, None
    m = re.match(r'^(dav|smb)://([0-9a-fA-F]{4,32})(?:/(.*))?$', raw.strip(), re.S)
    if not m:
        return None, None
    kind = 'webdav' if m.group(1) == 'dav' else 'smb'
    lib = find_lib(m.group(2))
    if not lib or lib_kind(lib) != kind:
        return None, None
    try:
        rel = _norm_rel(m.group(3) or '')
    except RemoteError:
        return None, None
    return lib, rel


def _r_cache_file(lib, rel):
    key = hashlib.sha1(f"{lib.get('id')}|{lib_kind(lib)}|{_remote_endpoint(lib)}|{rel}".encode('utf-8')).hexdigest()
    return os.path.join(REMOTE_CACHE_DIR, key + '.json')


def _r_mem_key(lib, rel):
    return (lib.get('id'), _remote_endpoint(lib), rel)


def _r_norm_entries(entries):
    out = []
    for e in entries or []:
        if not isinstance(e, dict):
            continue
        name = str(e.get('name') or '')
        if not name or name in ('.', '..') or '/' in name or '\\' in name or '\x00' in name:
            continue
        out.append({'name': name, 'is_dir': bool(e.get('is_dir')),
                    'size': int(e.get('size') or 0), 'mtime': float(e.get('mtime') or 0)})
    out.sort(key=lambda x: x['name'].lower())
    return out


def _r_get_cache(lib, rel):
    key = _r_mem_key(lib, rel)
    with _r_gust:
        rec = _r_mem.get(key)
    if rec is not None:
        return rec
    try:
        fp = _r_cache_file(lib, rel)
        if os.path.isfile(fp):
            with open(fp, 'r', encoding='utf-8') as f:
                d = json.load(f)
            if isinstance(d, dict) and isinstance(d.get('entries'), list):
                rec = {'ts': float(d.get('ts') or 0), 'entries': _r_norm_entries(d.get('entries'))}
                with _r_gust:
                    _r_mem[key] = rec
                return rec
    except Exception:
        pass
    return None


def _r_put_cache(lib, rel, rec):
    key = _r_mem_key(lib, rel)
    with _r_gust:
        _r_mem[key] = rec
    try:
        os.makedirs(REMOTE_CACHE_DIR, exist_ok=True)
        fp = _r_cache_file(lib, rel)
        tmp = fp + f'.tmp{threading.get_ident()}'
        with open(tmp, 'w', encoding='utf-8') as f:
            json.dump({'ts': rec['ts'], 'entries': rec['entries']}, f, ensure_ascii=False)
        os.replace(tmp, fp)
    except Exception:
        pass


def _r_fresh(rec):
    return bool(rec) and (time.time() - float(rec.get('ts') or 0) < REMOTE_LIST_TTL)


def _r_sem_for(lib):
    with _r_gust:
        s = _r_sem.get(lib.get('id'))
        if s is None:
            s = threading.BoundedSemaphore(3 if lib_kind(lib) == 'smb' else 6)
            _r_sem[lib.get('id')] = s
        return s


def _r_fetch(lib, rel, join=True):
    """同步拉一次目录列表，更新缓存。同一目录同时只有一个请求，其它调用等结果。"""
    key = _r_mem_key(lib, rel)
    with _r_gust:
        ev = _r_inflight.get(key)
        owner = ev is None
        if owner:
            ev = threading.Event()
            _r_inflight[key] = ev
    if not owner:
        if not join:
            return None
        ev.wait(REMOTE_CONNECT_TIMEOUT + REMOTE_READ_TIMEOUT + 6)
        rec = _r_get_cache(lib, rel)
        if rec is not None:
            return rec
        with _r_gust:
            err = _r_last_err.get(key)
        raise RemoteError(err[1] if err else '读取远程目录超时')
    try:
        sem = _r_sem_for(lib)
        if not sem.acquire(timeout=REMOTE_CONNECT_TIMEOUT + REMOTE_READ_TIMEOUT + 10):
            raise RemoteError('远程挂载正忙，请稍后再试')
        try:
            entries = _remote_adapter(lib).listdir(rel)
        finally:
            sem.release()
        rec = {'ts': time.time(), 'entries': _r_norm_entries(entries)}
        _r_put_cache(lib, rel, rec)
        with _r_gust:
            _r_last_err.pop(key, None)
        return rec
    except RemoteError as e:
        with _r_gust:
            _r_last_err[key] = (time.time(), str(e)[:200])
        raise
    except Exception as e:
        msg = f'读取远程目录失败：{type(e).__name__}: {str(e)[:120]}'
        with _r_gust:
            _r_last_err[key] = (time.time(), msg)
        raise RemoteError(msg) from e
    finally:
        with _r_gust:
            _r_inflight.pop(key, None)
        ev.set()


def _r_schedule(lib, rel):
    key = _r_mem_key(lib, rel)
    with _r_gust:
        if key in _r_inflight:
            return

    def job():
        try:
            _r_fetch(lib, rel, join=False)
        except Exception:
            pass
    try:
        _r_exec.submit(job)
    except Exception:
        pass


def r_entries(lib, rel='', refresh=False, wait=True):
    """返回 (entries, stale)。refresh=True 强制同步刷新（失败时退回旧缓存）。"""
    rel = _norm_rel(rel) if rel else ''
    rec = _r_get_cache(lib, rel)
    if refresh:
        try:
            rec2 = _r_fetch(lib, rel)
            return rec2['entries'], False
        except RemoteError:
            if rec is not None:
                return rec['entries'], True
            raise
    if rec is not None:
        if _r_fresh(rec):
            return rec['entries'], False
        _r_schedule(lib, rel)
        return rec['entries'], True
    if not wait:
        _r_schedule(lib, rel)
        return None, False
    rec2 = _r_fetch(lib, rel)
    return rec2['entries'], False


def r_peek_entry(lib, rel, fetch=True):
    """从父目录缓存里找文件条目（避免为取大小/时间再发一次请求）。"""
    rel = _norm_rel(rel) if rel else ''
    if not rel:
        return {'name': '', 'is_dir': True, 'size': 0, 'mtime': 0.0}
    parent, _, name = rel.rpartition('/')
    rec = _r_get_cache(lib, parent)
    if rec is not None:
        for e in rec['entries']:
            if e.get('name') == name:
                return e
    if not fetch:
        return None
    try:
        rec2 = _r_fetch(lib, parent)
        for e in rec2['entries']:
            if e.get('name') == name:
                return e
    except RemoteError:
        pass
    try:
        return _remote_adapter(lib).stat(rel)
    except Exception:
        return None


def _http_date_ts(s):
    try:
        from email.utils import parsedate_to_datetime
        dt = parsedate_to_datetime((s or '').strip())
        if dt is None:
            return 0.0
        if dt.tzinfo is None:
            import calendar
            return float(calendar.timegm(dt.timetuple()))
        return float(dt.timestamp())
    except Exception:
        return 0.0


def _dt_ts(dt):
    try:
        if dt is None:
            return 0.0
        if getattr(dt, 'tzinfo', None) is None:
            import calendar
            return float(calendar.timegm(dt.timetuple()))
        return float(dt.timestamp())
    except Exception:
        return 0.0


def _local_tag(el):
    t = getattr(el, 'tag', '') or ''
    return t.rsplit('}', 1)[-1].lower()


def _dav_http_err(resp):
    code = resp.status_code
    if code == 401:
        return RemoteError('认证失败：用户名或密码不对（有些 NAS 的 WebDAV 需要单独开启或使用应用密码）')
    if code == 403:
        return RemoteError('没有权限访问这个 WebDAV 目录')
    if code == 404:
        return RemoteError('路径不存在（检查 WebDAV 地址和子目录）')
    if code == 405:
        return RemoteError('服务器不接受 WebDAV 请求（确认 WebDAV 服务已开启）')
    if code == 507:
        return RemoteError('WebDAV 服务器存储空间不足')
    return RemoteError(f'WebDAV 返回 HTTP {code}')


def _dav_net_err(exc):
    try:
        import requests
    except Exception:
        requests = None
    if requests is not None:
        if isinstance(exc, requests.exceptions.ConnectTimeout):
            return '连接超时（检查地址、端口和防火墙）'
        if isinstance(exc, requests.exceptions.ReadTimeout):
            return '读取超时（服务器响应太慢）'
        if isinstance(exc, requests.exceptions.SSLError):
            return 'SSL 证书校验失败'
        if isinstance(exc, requests.exceptions.ConnectionError):
            return '无法连接（地址/端口不对，或 WebDAV 服务未开启）'
    return f'{type(exc).__name__}: {str(exc)[:120]}'


class _DavFS:
    _PROPFIND_BODY = ('<?xml version="1.0" encoding="utf-8"?>'
                      '<d:propfind xmlns:d="DAV:"><d:prop><d:resourcetype/>'
                      '<d:getcontentlength/><d:getlastmodified/></d:prop></d:propfind>')

    def __init__(self, lib):
        self.lib = lib
        self.url = (lib.get('url') or '').strip().rstrip('/')
        self.sub = _norm_rel(lib.get('subpath'))
        self.user = (lib.get('user') or '').strip()
        self.pw = lib.get('pass') or ''
        self.key = f"{lib.get('id')}|{self.url}|{self.sub}|{self.user}"
        self._tl = threading.local()
        self._amode = 'auto'
        self._verify = True
        self._vlock = threading.Lock()

    def _session(self):
        import requests
        tl = self._tl
        s = getattr(tl, 's', None)
        if s is None or getattr(tl, 'k', None) != self.key:
            s = requests.Session()
            s.trust_env = False          # 局域网直连，不走容器里的 YouTube 代理
            ad = requests.adapters.HTTPAdapter(pool_connections=2, pool_maxsize=4)
            s.mount('http://', ad)
            s.mount('https://', ad)
            tl.s = s
            tl.k = self.key
        return s

    def _url(self, rel=''):
        parts = []
        if self.sub:
            parts += [quote(x, safe='') for x in self.sub.split('/')]
        if rel:
            parts += [quote(x, safe='') for x in rel.split('/')]
        return self.url + ('/' + '/'.join(parts) if parts else '')

    def _auth(self):
        import requests
        if not self.user:
            return None
        if self._amode == 'digest':
            return requests.auth.HTTPDigestAuth(self.user, self.pw)
        return (self.user, self.pw)

    def _req(self, method, rel, headers=None, data=None, stream=False, timeout=None):
        s = self._session()
        url = self._url(rel)
        hdr = dict(headers or {})
        for _ in range(3):
            with self._vlock:
                verify = self._verify
                amode = self._amode
            try:
                r = s.request(method, url, headers=hdr, data=data, stream=stream,
                              timeout=timeout or (REMOTE_CONNECT_TIMEOUT, REMOTE_READ_TIMEOUT),
                              auth=self._auth(), verify=verify)
            except Exception as e:
                import requests
                if isinstance(e, requests.exceptions.SSLError) and verify:
                    with self._vlock:
                        self._verify = False
                    try:
                        import urllib3
                        urllib3.disable_warnings(urllib3.exceptions.InsecureRequestWarning)
                    except Exception:
                        pass
                    continue
                raise RemoteError(_dav_net_err(e)) from e
            if r.status_code == 401 and self.user and amode != 'digest':
                wa = (r.headers.get('WWW-Authenticate') or '').lower()
                if 'digest' in wa:
                    r.close()
                    with self._vlock:
                        self._amode = 'digest'
                    continue
            return r
        raise RemoteError('认证失败')

    def _parse(self, root, rel, include_self=False):
        req_path = unquote(urlparse(self._url(rel)).path or '/')
        req_norm = req_path.rstrip('/')
        out = []
        for el in root.iter():
            if _local_tag(el) != 'response':
                continue
            href = ''
            prop = None
            for ch in list(el):
                n = _local_tag(ch)
                if n == 'href':
                    href = (ch.text or '').strip()
                elif n == 'propstat':
                    p = None
                    ok = False
                    for sub in list(ch):
                        sn = _local_tag(sub)
                        if sn == 'prop':
                            p = sub
                        elif sn == 'status' and ' 200 ' in f' {(sub.text or "").strip()} ':
                            ok = True
                    if p is not None and (ok or prop is None):
                        prop = p
            if not href or prop is None:
                continue
            hp = unquote(urlparse(href).path or '/')
            hp_norm = hp.rstrip('/')
            if hp_norm == req_norm:
                if not include_self:
                    continue
                name = ''
            else:
                name = ''
                if req_norm:
                    if hp_norm.startswith(req_norm + '/'):
                        name = hp_norm[len(req_norm) + 1:]
                elif hp_norm.startswith('/'):
                    name = hp_norm[1:]
                if not name:
                    name = hp_norm.rsplit('/', 1)[-1]
                if not name or '/' in name or name in ('.', '..'):
                    continue
            is_dir = False
            size = 0
            mtime = 0.0
            for sub in prop.iter():
                sn = _local_tag(sub)
                if sn == 'resourcetype':
                    for x in sub.iter():
                        if _local_tag(x) == 'collection':
                            is_dir = True
                elif sn == 'getcontentlength':
                    try:
                        size = int((sub.text or '0').strip() or 0)
                    except Exception:
                        size = 0
                elif sn == 'getlastmodified':
                    mtime = _http_date_ts(sub.text)
            if include_self:
                return {'name': '', 'is_dir': is_dir, 'size': size, 'mtime': mtime}
            out.append({'name': name, 'is_dir': is_dir, 'size': size, 'mtime': mtime})
        if include_self:
            raise RemoteError('远程文件不存在')
        return out

    def listdir(self, rel=''):
        try:
            resp = self._req('PROPFIND', rel,
                             headers={'Depth': '1', 'Content-Type': 'application/xml; charset=utf-8'},
                             data=self._PROPFIND_BODY)
        except RemoteError:
            raise
        try:
            if resp.status_code not in (200, 207):
                raise _dav_http_err(resp)
            content = resp.content
        finally:
            resp.close()
        try:
            root = ET.fromstring(content)
        except Exception as e:
            raise RemoteError('WebDAV 返回的目录信息无法解析') from e
        return self._parse(root, rel, include_self=False)

    def stat(self, rel):
        resp = self._req('PROPFIND', rel,
                         headers={'Depth': '0', 'Content-Type': 'application/xml; charset=utf-8'},
                         data=self._PROPFIND_BODY)
        try:
            if resp.status_code not in (200, 207):
                raise _dav_http_err(resp)
            content = resp.content
        finally:
            resp.close()
        root = ET.fromstring(content)
        return self._parse(root, rel, include_self=True)

    def iter_range(self, rel, start=0, end=None):
        headers = {}
        if start is not None and end is not None:
            headers['Range'] = f'bytes={start}-{end}'
        elif start:
            headers['Range'] = f'bytes={start}-'
        resp = self._req('GET', rel, headers=headers, stream=True,
                         timeout=(REMOTE_CONNECT_TIMEOUT, REMOTE_READ_TIMEOUT))
        try:
            code = resp.status_code
            if code == 416:
                raise RemoteError('请求的范围无效')
            if code not in (200, 206):
                raise _dav_http_err(resp)
            skip = 0
            if code == 200 and start:
                skip = start          # 服务器忽略 Range：丢弃前面字节，保证内容正确
            need = None if end is None else (end - (start or 0) + 1)
            got = 0
            for chunk in resp.iter_content(131072):
                if not chunk:
                    continue
                if skip:
                    if len(chunk) <= skip:
                        skip -= len(chunk)
                        continue
                    chunk = chunk[skip:]
                    skip = 0
                if need is not None:
                    if got >= need:
                        break
                    if got + len(chunk) > need:
                        chunk = chunk[:need - got]
                if chunk:
                    yield chunk
                    got += len(chunk)
                if need is not None and got >= need:
                    break
        finally:
            try:
                resp.close()
            except Exception:
                pass

    def read_bytes(self, rel, limit=4 * 1024 * 1024):
        resp = self._req('GET', rel, stream=True)
        try:
            if resp.status_code not in (200, 206):
                raise _dav_http_err(resp)
            buf = bytearray()
            for chunk in resp.iter_content(65536):
                if not chunk:
                    continue
                buf += chunk
                if len(buf) >= limit:
                    break
            return bytes(buf[:limit])
        finally:
            try:
                resp.close()
            except Exception:
                pass

    def write_bytes(self, rel, data):
        resp = self._req('PUT', rel, data=data,
                         headers={'Content-Type': 'application/octet-stream',
                                  'Content-Length': str(len(data))})
        try:
            if resp.status_code not in (200, 201, 204, 207):
                raise _dav_http_err(resp)
        finally:
            try:
                resp.close()
            except Exception:
                pass


def _smb_host_lock(host, port):
    k = f'{str(host).lower()}:{int(port or 445)}'
    with _r_gust:
        lk = _smb_locks.get(k)
        if lk is None:
            lk = threading.RLock()
            _smb_locks[k] = lk
        return lk


def _smb_err(ex):
    s = f'{type(ex).__name__}: {ex}'
    low = s.lower()
    if 'no module named' in low and ('smbclient' in low or 'smbprotocol' in low or 'spnego' in low):
        return 'SMB 组件没装好（请升级到 4.8 及以上镜像，或把 SMB 依赖放到 /app/vendor）'
    if 'logon' in low or 'auth' in low or 'password' in low or 'access_denied' in low:
        return 'SMB 登录失败（检查用户名、密码、域名）'
    if 'guest' in low and ('signing' in low or 'encrypt' in low):
        return 'SMB 不允许匿名 / Guest 访问（请填写用户名和密码）'
    if 'bad_network_name' in low or 'network name' in low:
        return 'SMB 共享不存在或无法访问（检查主机和共享名）'
    if ('no such file' in low or 'no_such_file' in low or 'object_name_not_found' in low
            or 'object_path_not_found' in low or '0xc000003a' in low or '0xc0000034' in low
            or '0xc000000f' in low):
        return 'SMB 共享或子目录不存在（检查共享名和子目录）'
    if 'timed out' in low or 'timeout' in low or 'timedout' in low:
        return 'SMB 操作超时（检查网络或 NAS 状态）'
    if ('refused' in low or 'failed to connect' in low or 'winerror 10061' in low
            or 'econnrefused' in low or 'getaddrinfo' in low or 'no route' in low
            or 'connection' in low or 'socket' in low or 'disconnected' in low):
        return '无法连接 SMB 服务（检查主机、端口和网络）'
    return 'SMB 错误：' + str(ex)[:120]


def _smb_fatal(ex):
    """错误是否严重到需要丢弃 SMB 会话（连接断了 / 认证失败 / 超时）；路径不存在之类不用。"""
    low = f'{type(ex).__name__}: {ex}'.lower()
    for k in ('timed out', 'timeout', 'disconnected', 'connection', 'socket', 'broken pipe',
              'logon', 'auth', 'password', 'access_denied', 'spnego', 'security package',
              'no_credential', 'no credential', 'aborted', 'eof', 'signing', 'encrypt'):
        if k in low:
            return True
    return False


class _SmbFS:
    def __init__(self, lib):
        self.lib = lib
        self.host = (lib.get('host') or '').strip().strip('\\/')
        self.port = int(lib.get('port') or 445)
        self.share = (lib.get('share') or '').strip().strip('\\/')
        self.sub = _norm_rel(lib.get('subpath'))
        user = (lib.get('user') or '').strip()
        dom = (lib.get('domain') or '').strip()
        if dom and user and '\\' not in user:
            user = dom + '\\' + user
        self.user = user
        self.pw = lib.get('pass') or ''
        self.key = f"{lib.get('id')}|{self.host}:{self.port}\\{self.share}|{self.sub}|{self.user}"
        self.lock = _smb_host_lock(self.host, self.port)
        self._ready = False
        self.no_sign = False          # 匿名 / Guest 会话不支持签名，失败后自动降级

    def _unc(self, rel=''):
        parts = []
        if self.sub:
            parts += self.sub.split('/')
        if rel:
            parts += rel.split('/')
        return '\\\\' + self.host + '\\' + self.share + (('\\' + '\\'.join(parts)) if parts else '')

    def _kw(self):
        """每次调 smbclient 都要带上会话参数，否则它会按默认 445 端口 / 要求签名另开连接。"""
        return {'port': self.port, 'username': self.user or 'Guest', 'password': self.pw or '',
                'connection_timeout': REMOTE_CONNECT_TIMEOUT, 'auth_protocol': 'negotiate',
                'require_signing': not self.no_sign}

    def _ensure_locked(self):
        import smbclient
        if self._ready:
            return
        try:
            smbclient.register_session(self.host, username=self.user or 'Guest', password=self.pw or '',
                                       port=self.port, connection_timeout=REMOTE_CONNECT_TIMEOUT,
                                       auth_protocol='negotiate', require_signing=not self.no_sign)
        except Exception as ex:
            msg = f'{type(ex).__name__}: {ex}'.lower()
            if self.no_sign or 'guest' not in msg or ('signing' not in msg and 'encrypt' not in msg):
                raise
            # 匿名 / Guest 会话没有会话密钥、不能签名：去掉签名要求再注册一次（NAS 开了访客共享时用）
            try:
                smbclient.delete_session(self.host, port=self.port, timeout=3)
            except Exception:
                pass
            self.no_sign = True
            try:
                # Guest 会话没有签名密钥，连接共享时的协商校验也做不了，必须关掉
                smbclient.ClientConfig().require_secure_negotiate = False
            except Exception:
                pass
            smbclient.register_session(self.host, username=self.user or 'Guest', password=self.pw or '',
                                       port=self.port, connection_timeout=REMOTE_CONNECT_TIMEOUT,
                                       auth_protocol='negotiate', require_signing=False)
        self._ready = True

    def _reset_locked(self):
        try:
            import smbclient
            smbclient.delete_session(self.host, port=self.port, timeout=3)
        except Exception:
            pass
        self._ready = False

    def _connect(self):
        with self.lock:
            try:
                self._ensure_locked()
            except Exception as ex:
                if _smb_fatal(ex):
                    self._reset_locked()
                raise RemoteError(_smb_err(ex)) from ex

    def listdir(self, rel=''):
        import smbclient
        path = self._unc(rel)
        with self.lock:
            self._connect()
            try:
                out = []
                with smbclient.scandir(path, **self._kw()) as it:
                    for e in it:
                        info = e.smb_info
                        attrs = int(info.file_attributes or 0)
                        is_dir = bool(attrs & 0x10)
                        if not is_dir and e.is_symlink():
                            try:
                                is_dir = e.is_dir()
                            except Exception:
                                pass
                        out.append({'name': e.name, 'is_dir': is_dir,
                                    'size': 0 if is_dir else int(info.end_of_file or 0),
                                    'mtime': _dt_ts(info.last_write_time)})
                return out
            except Exception as ex:
                if _smb_fatal(ex):
                    self._reset_locked()
                raise RemoteError(_smb_err(ex)) from ex

    def stat(self, rel):
        import smbclient
        with self.lock:
            self._connect()
            try:
                st = smbclient.stat(self._unc(rel), **self._kw())
                import stat as _stat
                return {'name': rel.rsplit('/', 1)[-1], 'is_dir': _stat.S_ISDIR(st.st_mode),
                        'size': int(getattr(st, 'st_size', 0) or 0),
                        'mtime': float(getattr(st, 'st_mtime', 0) or 0)}
            except Exception as ex:
                if _smb_fatal(ex):
                    self._reset_locked()
                raise RemoteError(_smb_err(ex)) from ex

    def iter_range(self, rel, start=0, end=None):
        import smbclient
        path = self._unc(rel)
        with self.lock:
            self._connect()
            try:
                fh = smbclient.open_file(path, mode='rb', buffering=0, share_access='r', **self._kw())
            except Exception as ex:
                if _smb_fatal(ex):
                    self._reset_locked()
                raise RemoteError(_smb_err(ex)) from ex
        try:
            fh.seek(start or 0)
            left = None if end is None else max(0, end - (start or 0) + 1)
            while left is None or left > 0:
                n = REMOTE_CHUNK if left is None else min(REMOTE_CHUNK, left)
                with self.lock:
                    try:
                        data = fh.read(n)
                    except Exception as ex:
                        if _smb_fatal(ex):
                            self._reset_locked()
                        raise RemoteError(_smb_err(ex)) from ex
                if not data:
                    break
                if left is not None:
                    if len(data) > left:
                        data = data[:left]
                    left -= len(data)
                yield data
        finally:
            try:
                with self.lock:
                    fh.close()
            except Exception:
                pass

    def read_bytes(self, rel, limit=4 * 1024 * 1024):
        import smbclient
        with self.lock:
            self._connect()
            try:
                with smbclient.open_file(self._unc(rel), mode='rb', share_access='r', **self._kw()) as fh:
                    data = fh.read(limit)
                return data if isinstance(data, bytes) else bytes(data)
            except Exception as ex:
                if _smb_fatal(ex):
                    self._reset_locked()
                raise RemoteError(_smb_err(ex)) from ex

    def write_bytes(self, rel, data):
        import smbclient
        with self.lock:
            self._connect()
            path = self._unc(rel)
            try:
                # 已存在就先按「打开已有文件」写（r+b），写完再截断：别一上来覆盖把原字幕清空，断网就没了
                trunc = True
                try:
                    fh = smbclient.open_file(path, mode='r+b', **self._kw())
                except Exception as ex:
                    low = f'{type(ex).__name__}: {ex}'.lower()
                    if not ('not_found' in low or 'not found' in low or 'no such' in low
                            or 'no_such_file' in low or 'object_name_not_found' in low
                            or '0xc0000034' in low or '0xc000000f' in low):
                        raise
                    # 新文件：优先 xb（CreateNew）；wb（FILE_OVERWRITE_IF）在部分 SMB 实现
                    # （如 impacket）上不兼容还会留 0 字节文件，只作最后兜底
                    trunc = False
                    try:
                        fh = smbclient.open_file(path, mode='xb', **self._kw())
                    except Exception as ex2:
                        low2 = f'{type(ex2).__name__}: {ex2}'.lower()
                        if ('exists' in low2 or 'exist' in low2 or 'collision' in low2
                                or '0xc0000035' in low2):
                            fh = smbclient.open_file(path, mode='r+b', **self._kw())
                            trunc = True
                        else:
                            fh = smbclient.open_file(path, mode='wb', **self._kw())
                with fh:
                    fh.seek(0)
                    fh.write(data)
                    if trunc:
                        fh.truncate(len(data))
                    fh.flush()
            except Exception as ex:
                if _smb_fatal(ex):
                    self._reset_locked()
                raise RemoteError(_smb_err(ex)) from ex


def _remote_adapter(lib):
    k = lib_kind(lib)
    if k == 'webdav':
        key = (lib.get('id'), k, (lib.get('url') or '').strip().rstrip('/'),
               (lib.get('subpath') or '').strip('/'), (lib.get('user') or '').strip())
    else:
        key = (lib.get('id'), k, lib.get('host'), int(lib.get('port') or 445),
               lib.get('share'), (lib.get('subpath') or '').strip('/'),
               (lib.get('user') or '').strip(), (lib.get('domain') or '').strip())
    with _r_gust:
        a = _r_adapters.get(key)
        if a is None:
            a = _DavFS(lib) if k == 'webdav' else _SmbFS(lib)
            _r_adapters[key] = a
        return a


def _remote_dir_stats(lib, rel, entries, depth=0):
    """根据（缓存的）目录列表算视频数量与最新时间。未缓存的子目录只排后台，不阻塞。"""
    videos = 0
    latest = 0.0
    subdirs = []
    unknown = False
    for e in entries or []:
        name = e.get('name') or ''
        if not name or name.startswith('.'):
            continue
        if e.get('is_dir'):
            if depth < 2:
                subdirs.append(name)
            continue
        if name.lower().endswith(core.VIDEO_EXT):
            videos += 1
            latest = max(latest, float(e.get('mtime') or 0))
    if videos == 0 and subdirs:
        for sub in subdirs[:30]:
            srel = (rel + '/' + sub) if rel else sub
            rec = _r_get_cache(lib, srel)
            if rec is not None:
                v, l = _remote_dir_stats(lib, srel, rec['entries'], depth + 1)
                if v is None:
                    unknown = True
                else:
                    videos += v
                latest = max(latest, l)
            else:
                _r_schedule(lib, srel)
                unknown = True
    if videos == 0 and unknown:
        return None, latest
    return videos, latest


def _remote_library_artists(lib):
    entries, stale = r_entries(lib, '', wait=True)
    dirs = []
    for e in entries:
        name = e.get('name') or ''
        if not name or name.startswith('.') or name.startswith('@'):
            continue
        if e.get('is_dir'):
            dirs.append(name)
    dirs.sort(key=lambda s: s.lower())
    out = []
    pending = 0
    for name in dirs:
        rec = _r_get_cache(lib, name)
        if rec is not None:
            vids, latest = _remote_dir_stats(lib, name, rec['entries'])
            if not _r_fresh(rec):
                _r_schedule(lib, name)
        else:
            vids = None
            latest = 0.0
            pending += 1
            _r_schedule(lib, name)
        out.append({'name': name, 'videos': vids, 'latest': latest,
                    'photo': '/api/photo?name=' + quote(name), 'cn': _cached_cn(name)})
    return out, pending


def _remote_artist_videos(lib, name):
    rel = _norm_rel(name)
    entries, stale = r_entries(lib, rel, wait=True)

    def build(base_rel, ents):
        names = {e.get('name') for e in ents if not e.get('is_dir')}
        rows = []
        for e in ents:
            nm = e.get('name') or ''
            if not nm or nm.startswith('.') or e.get('is_dir'):
                continue
            if not nm.lower().endswith(core.VIDEO_EXT):
                continue
            stem = nm[:-len(os.path.splitext(nm)[1])] if '.' in nm else nm
            has_srt = (stem + '.zh.srt') in names or (stem + '.srt') in names
            full_rel = (base_rel + '/' + nm) if base_rel else nm
            vp = vpath(lib, full_rel)
            artist, title = core.parse_media_name(nm)
            job = JOB.by_file.get(vp) or {}
            rows.append({'file': vp, 'name': nm, 'artist': artist, 'title': title,
                         'srt': bool(has_srt), 'status': job.get('status') or '',
                         'offset': job.get('offset'), 'off_conf': job.get('off_conf'),
                         'src': job.get('src') or ''})
        return rows

    rows = build(rel, entries)
    if not rows:
        # 有些库是「歌手/专辑/视频」三层，往下一层找
        subs = [e.get('name') for e in entries
                if e.get('is_dir') and not (e.get('name') or '').startswith('.')][:12]
        for sub in subs:
            try:
                srel = rel + '/' + sub
                e2, _ = r_entries(lib, srel, wait=True)
                rows += build(srel, e2)
            except RemoteError:
                pass
    rows.sort(key=lambda r: (r.get('name') or '').lower())
    return rows


def _remote_sibling_srt(lib, rel):
    parent, _, name = rel.rpartition('/')
    stem = name[:-len(os.path.splitext(name)[1])] if '.' in name else name
    rec = _r_get_cache(lib, parent)
    if rec is None:
        try:
            rec = _r_fetch(lib, parent)
        except RemoteError:
            return ''
    files = [e.get('name') for e in rec['entries'] if not e.get('is_dir')]
    lowmap = {}
    for nm in files:
        if nm:
            lowmap.setdefault(nm.lower(), nm)
    for cand in (stem + '.zh.srt', stem + '.srt'):
        hit = lowmap.get(cand.lower())
        if hit:
            return (parent + '/' + hit) if parent else hit
    return ''


def _remote_file_entry(lib, rel):
    """从父目录缓存里找一个文件条目（缓存没有该目录时拉一次）；找不到返回 None。"""
    try:
        rel = _norm_rel(rel)
    except RemoteError:
        return None
    if not rel:
        return None
    parent, _, name = rel.rpartition('/')
    rec = _r_get_cache(lib, parent)
    if rec is None:
        try:
            rec = _r_fetch(lib, parent)
        except RemoteError:
            return None
    for e in rec['entries']:
        if e.get('name') == name:
            return e
    return None


def _remote_exists_vp(vp):
    lib, rel = parse_vpath(vp)
    if not lib or not rel:
        return False
    e = _remote_file_entry(lib, rel)
    return bool(e and not e.get('is_dir'))


def _remote_note_file(lib, rel, size=0):
    """写回远程文件后同步父目录缓存：列表/预览马上能认出新字幕，不用重读网络。"""
    rel = _norm_rel(rel)
    parent, _, name = rel.rpartition('/')
    rec = _r_get_cache(lib, parent)
    if rec is None:
        return
    ents = [e for e in rec['entries']
            if not (not e.get('is_dir') and e.get('name') == name)]
    ents.append({'name': name, 'is_dir': False, 'size': int(size or 0),
                 'mtime': time.time()})
    _r_put_cache(lib, parent, {'ts': rec.get('ts') or time.time(),
                               'entries': _r_norm_entries(ents)})


def _remote_video_ok(raw):
    """虚拟路径 → (lib, rel)，要求是已挂载库里的视频文件；不合法返回 (None, None)。"""
    lib, rel = parse_vpath(raw)
    if not lib or not rel or not rel.lower().endswith(core.VIDEO_EXT):
        return None, None
    e = _remote_file_entry(lib, rel)
    if not e or e.get('is_dir'):
        return None, None
    return lib, rel


def _vp_or_local_exists(p):
    if is_remote_path(p):
        return _remote_exists_vp(p)
    return os.path.exists(p)


def _remote_videos(lib, rel, max_files=3000, workers=6, depth=8):
    """广度优先列出远程目录下的视频（读目录缓存、同层并发，受每库信号量限制）。

    返回 [(relpath, has_srt)]，按路径排序。根目录读不了会抛 RemoteError。
    """
    rel = _norm_rel(rel) if rel else ''
    root_ents, _ = r_entries(lib, rel, wait=True)
    out = []
    layer = [(rel, root_ents)]
    seen = {rel}
    lvl = 0
    while layer and lvl <= depth and len(out) < max_files:
        nxt = []
        for d, ents in layer:
            by_low = {}
            for e in ents:
                nm = e.get('name') or ''
                if nm and not e.get('is_dir'):
                    by_low.setdefault(nm.lower(), e)
            for e in ents:
                nm = e.get('name') or ''
                if not nm or nm.startswith('.'):
                    continue
                if e.get('is_dir'):
                    if lvl < depth:
                        nxt.append((d + '/' + nm) if d else nm)
                    continue
                if not nm.lower().endswith(core.VIDEO_EXT):
                    continue
                stem = os.path.splitext(nm)[0]
                has_srt = False
                for cand in (stem + '.zh.srt', stem + '.srt'):
                    se = by_low.get(cand.lower())
                    if se and int(se.get('size') or 0) > 0:
                        has_srt = True
                        break
                out.append(((d + '/' + nm) if d else nm, has_srt))
                if len(out) >= max_files:
                    break
            if len(out) >= max_files:
                break
        if len(out) >= max_files or lvl >= depth:
            break
        nxt = [x for x in nxt if x not in seen][:200]
        if not nxt:
            break
        seen.update(nxt)

        def _ls(d):
            try:
                ents, _st = r_entries(lib, d, wait=True)
                return d, ents
            except Exception:
                return d, None

        try:
            with ThreadPoolExecutor(max_workers=max(1, min(workers, len(nxt)))) as ex:
                got = list(ex.map(_ls, nxt))
        except Exception:
            got = []
        layer = [(d, ents) for d, ents in got if ents is not None]
        lvl += 1
    out.sort(key=lambda x: x[0].lower())
    return out


def remote_listing(vp):
    """远程目录浏览：vp 为 'remote:' 时列出全部已挂载的远程库；否则列该目录的子目录。"""
    if vp == 'remote:':
        items = []
        for x in load_libs():
            if is_remote_lib(x):
                items.append({'name': x.get('name') or '', 'path': vpath(x, ''),
                              'type': 'dir', 'kind': lib_kind(x), 'videos': 0})
        items.sort(key=lambda x: (x.get('kind') or '', (x.get('name') or '').lower()))
        return {'path': 'remote:', 'parent': '', 'items': items, 'remote_root': True}
    lib, rel = parse_vpath(vp)
    if not lib:
        return {'error': '远程挂载不存在或已移除', 'items': []}
    try:
        ents, _stale = r_entries(lib, rel, wait=True)
    except RemoteError as e:
        return {'error': str(e), 'items': []}
    items = []
    for e in ents:
        nm = e.get('name') or ''
        if not nm or nm.startswith('.'):
            continue
        full = (rel + '/' + nm) if rel else nm
        if e.get('is_dir'):
            items.append({'name': nm, 'path': vpath(lib, full), 'type': 'dir', 'videos': 0})
        elif nm.lower().endswith(core.VIDEO_EXT):
            items.append({'name': nm, 'path': vpath(lib, full), 'type': 'file',
                          'size': int(e.get('size') or 0)})
    items.sort(key=lambda x: (x['type'] != 'dir', x['name'].lower()))
    parent = vpath(lib, rel.rpartition('/')[0]) if rel else 'remote:'
    return {'path': vpath(lib, rel), 'parent': parent, 'items': items,
            'lib': lib.get('id'), 'lib_name': lib.get('name') or '',
            'kind': lib_kind(lib), 'rel': rel}


def _remote_read_small(lib, rel, limit=4 * 1024 * 1024):
    sem = _r_sem_for(lib)
    if not sem.acquire(timeout=REMOTE_CONNECT_TIMEOUT + REMOTE_READ_TIMEOUT + 5):
        raise RemoteError('远程挂载正忙，请稍后再试')
    try:
        return _remote_adapter(lib).read_bytes(rel, limit)
    except RemoteError:
        raise
    except Exception as ex:
        raise RemoteError(str(ex)[:140]) from ex
    finally:
        sem.release()


def _remote_write_small(lib, rel, data):
    sem = _r_sem_for(lib)
    if not sem.acquire(timeout=REMOTE_CONNECT_TIMEOUT + REMOTE_READ_TIMEOUT + 5):
        raise RemoteError('远程挂载正忙，请稍后再试')
    try:
        _remote_adapter(lib).write_bytes(rel, data)
    except RemoteError:
        raise
    except Exception as ex:
        raise RemoteError(str(ex)[:140]) from ex
    finally:
        sem.release()


class _RemoteJobFS:
    """core.process_one 的远程路径适配器（WebDAV / SMB）。

    core 只认本地路径：exists / getsize / 写文件 / 读时长这几处通过它改成远程操作。
    读时长/前奏时把回环 /api/video 地址交给 ffmpeg，按 Range 只取需要的片段，不整片下载。
    """

    def _split(self, vp):
        lib, rel = parse_vpath(vp)
        if not lib:
            raise OSError('远程挂载不存在或已移除')
        return lib, rel

    def exists(self, vp):
        lib, rel = self._split(vp)
        e = _remote_file_entry(lib, rel)
        return bool(e and not e.get('is_dir'))

    def size(self, vp):
        lib, rel = self._split(vp)
        e = _remote_file_entry(lib, rel)
        if not e:
            return None
        return int(e.get('size') or 0)

    def write(self, vp, text):
        lib, rel = self._split(vp)
        data = text.encode('utf-8-sig')
        _remote_write_small(lib, rel, data)
        _remote_note_file(lib, rel, len(data))

    def analyze_audio(self, vp):
        try:
            a = core.analyze_audio(_loopback_url(vp))
            if isinstance(a, dict):
                return a
        except Exception:
            pass
        return {'dur': None, 'onset': None, 'tail': None}


def _loopback_url(vp):
    return f'http://127.0.0.1:{PORT}/api/video?file=' + quote(vp, safe='')


def probe_media_remote(lib, rel, vp):
    entry = r_peek_entry(lib, rel)
    if not entry or entry.get('is_dir'):
        raise RemoteError('视频不存在')
    key = ('remote', vp, int(entry.get('size') or 0), int(entry.get('mtime') or 0))
    with PROBE_LOCK:
        hit = PROBE.get(key)
    if hit:
        return hit
    exe = core.ffmpeg_exe()
    info = _probe_media(exe, _loopback_url(vp)) if exe else {
        'dur': 0.0, 'vcodec': '', 'acodec': '', 'pix': '', 'h': 0}
    with PROBE_LOCK:
        if len(PROBE) > 800:
            PROBE.clear()
        PROBE[key] = info
    return info


def _remote_thumb_job(lib, rel, vp, fp, key, ev):
    tmp = fp + f'.tmp{threading.get_ident()}.jpg'
    try:
        exe = core.ffmpeg_exe()
        if not exe:
            return
        os.makedirs(THUMB_DIR, exist_ok=True)
        url = _loopback_url(vp)
        for ts in (4.0, 1.0, 0.0):
            try:
                cmd = [exe, '-hide_banner', '-loglevel', 'error', '-nostdin',
                       '-ss', f'{ts:.2f}', '-i', url, '-frames:v', '1',
                       '-vf', "scale='min(480,iw)':-2", '-q:v', '5', '-y', tmp]
                subprocess.run(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                               timeout=45, creationflags=getattr(core, 'NO_WINDOW', 0))
            except Exception:
                continue
            if os.path.isfile(tmp) and os.path.getsize(tmp) > 300:
                os.replace(tmp, fp)
                return
            try:
                os.remove(tmp)
            except OSError:
                pass
    except Exception:
        pass
    finally:
        try:
            os.remove(tmp)
        except OSError:
            pass
        with _r_thumb_lock:
            _r_thumb_pending.pop(key, None)
        ev.set()


def remote_video_thumb(vp):
    lib, rel = parse_vpath(vp)
    if not lib or not rel:
        return None
    entry = r_peek_entry(lib, rel)
    if not entry or entry.get('is_dir') or not entry.get('name', '').lower().endswith(core.VIDEO_EXT):
        return None
    size = int(entry.get('size') or 0)
    mtime = int(entry.get('mtime') or 0)
    key = hashlib.sha1(f"remote|{lib.get('id')}|{_remote_endpoint(lib)}|{rel}|{size}|{mtime}".encode('utf-8')).hexdigest()[:24]
    fp = os.path.join(THUMB_DIR, 'r_' + key + '.jpg')
    try:
        if os.path.isfile(fp) and os.path.getsize(fp) > 300:
            with open(fp, 'rb') as f:
                return f.read()
    except OSError:
        pass
    with _r_thumb_lock:
        ev = _r_thumb_pending.get(key)
        is_new = ev is None
        if is_new:
            ev = threading.Event()
            _r_thumb_pending[key] = ev
    if is_new:
        try:
            _r_thumb_exec.submit(_remote_thumb_job, lib, rel, vp, fp, key, ev)
        except Exception:
            with _r_thumb_lock:
                _r_thumb_pending.pop(key, None)
            ev.set()
    ev.wait(1.3)
    try:
        if os.path.isfile(fp) and os.path.getsize(fp) > 130:
            with open(fp, 'rb') as f:
                return f.read()
    except OSError:
        pass
    return None


def remote_test_config(body):
    """测试远程连接（不入库、不占媒体库 id），返回 (ok, msg 或 data)。"""
    k = (body.get('kind') or '').strip().lower()
    if k not in REMOTE_KINDS:
        return False, '不支持的挂载类型'
    try:
        lib = _build_remote_lib(body, lib_id='test0000')
    except RemoteError as e:
        return False, str(e)
    try:
        entries = _remote_adapter(lib).listdir('')
    except RemoteError as e:
        return False, str(e)
    except Exception as e:
        return False, f'连接失败：{type(e).__name__}: {str(e)[:120]}'
    dirs = sorted([e['name'] for e in entries if e.get('is_dir') and not (e.get('name') or '').startswith('.')],
                  key=lambda s: s.lower())
    vids = sum(1 for e in entries if (not e.get('is_dir')) and (e.get('name') or '').lower().endswith(core.VIDEO_EXT))
    return True, {'dirs': dirs[:40], 'dir_count': len(dirs), 'root_videos': vids,
                  'total_entries': len(entries)}


def _build_remote_lib(body, lib_id=None):
    k = (body.get('kind') or '').strip().lower()
    if k == 'webdav':
        url = (body.get('url') or '').strip().rstrip('/')
        if not url:
            raise RemoteError('请填写 WebDAV 地址（例如 http://192.168.1.10:5005/dav）')
        if re.match(r'^[a-z][a-z0-9+.-]*://', url, re.I):
            if not re.match(r'^https?://', url, re.I):
                raise RemoteError('WebDAV 地址要以 http:// 或 https:// 开头')
        else:
            url = 'http://' + url
        pu = urlparse(url)
        if not pu.hostname:
            raise RemoteError('WebDAV 地址格式不对')
        user = (body.get('user') or '').strip()
        pwd = body.get('pass') or ''
        if pu.username is not None or pu.password is not None:
            # 地址里写成 http://user:pass@host/dav 的：拆出来当账号密码，保存和显示的地址都不带凭据
            if not user:
                user = unquote(pu.username or '')
            if not pwd:
                pwd = unquote(pu.password or '')
            netloc = pu.hostname + (f':{pu.port}' if pu.port else '')
            url = urlunparse((pu.scheme, netloc, pu.path or '', '', pu.query or '', '')).rstrip('/')
        try:
            sub = _norm_rel(body.get('subpath') or '')
        except RemoteError:
            raise RemoteError('子目录不合法')
        lib = {'kind': 'webdav', 'url': url, 'subpath': sub, 'user': user, 'pass': pwd}
    else:
        host = (body.get('host') or '').strip()
        if not host:
            raise RemoteError('请填写 SMB 主机地址（IP 或域名）')
        if '\\' in host or '/' in host:
            raise RemoteError('SMB 主机只填 IP 或域名，不要带路径')
        share = (body.get('share') or '').strip().strip('\\/')
        if not share:
            raise RemoteError('请填写 SMB 共享名（例如 video）')
        try:
            port = int(body.get('port') or 445)
        except (TypeError, ValueError):
            raise RemoteError('端口必须是数字')
        if not (1 <= port <= 65535):
            raise RemoteError('端口超出范围')
        try:
            sub = _norm_rel(body.get('subpath') or '')
        except RemoteError:
            raise RemoteError('子目录不合法')
        lib = {'kind': 'smb', 'host': host, 'port': port, 'share': share, 'subpath': sub,
               'user': (body.get('user') or '').strip(), 'pass': body.get('pass') or '',
               'domain': (body.get('domain') or '').strip()}
    fp = f"{lib['kind']}|{_remote_endpoint(lib)}"
    lib['id'] = lib_id or hashlib.md5(('remote|' + fp).encode('utf-8')).hexdigest()[:8]
    return lib


def _remote_public_lib(lib):
    out = {k: v for k, v in lib.items() if str(k).lower() not in _SECRET_KEYS}
    out['path'] = lib_display(lib)
    out['remote'] = 'WebDAV' if lib_kind(lib) == 'webdav' else 'SMB'
    return out


def count_videos(folder):
    """目录下的视频数：先只数直属文件，没有再往里走一层（省得每次都深度遍历）。"""
    n = sub = 0
    try:
        with os.scandir(folder) as it:
            for e in it:
                if e.name.startswith('.'):
                    continue
                try:
                    if e.is_dir():
                        sub += 1
                    elif e.is_file() and e.name.lower().endswith(core.VIDEO_EXT):
                        n += 1
                except OSError:
                    pass
    except OSError:
        return 0
    if n == 0 and sub:
        try:
            for root, dirs, files in os.walk(folder):
                dirs[:] = [d for d in dirs if not d.startswith('.')]
                n += sum(1 for f in files if f.lower().endswith(core.VIDEO_EXT))
        except OSError:
            pass
    return n


def latest_video_mtime(folder):
    """目录里最新一个视频文件的修改时间（没有视频返回 0）。"""
    newest = 0.0
    videos = 0
    try:
        with os.scandir(folder) as it:
            for e in it:
                if e.name.startswith('.'):
                    continue
                try:
                    if e.is_file() and e.name.lower().endswith(core.VIDEO_EXT):
                        videos += 1
                        newest = max(newest, e.stat().st_mtime)
                except OSError:
                    pass
    except OSError:
        return 0.0
    if videos == 0:
        try:
            for root, dirs, files in os.walk(folder):
                dirs[:] = [d for d in dirs if not d.startswith('.')]
                for f in files:
                    if f.lower().endswith(core.VIDEO_EXT):
                        try:
                            newest = max(newest, os.path.getmtime(os.path.join(root, f)))
                        except OSError:
                            pass
        except OSError:
            pass
    return newest


def _local_library_artists(lib):
    out = []
    base = lib['path']
    try:
        names = sorted(os.listdir(base), key=lambda s: s.lower())
    except OSError:
        return out
    for name in names:
        if name.startswith('.') or name.startswith('@'):
            continue
        full = os.path.join(base, name)
        if not os.path.isdir(full):
            continue
        out.append({'name': name, 'videos': count_videos(full),
                    'photo': '/api/photo?name=' + quote(name), 'cn': _cached_cn(name)})
    return out


def library_artists_ex(lib):
    """返回 (歌手列表, 还在后台统计视频数的歌手个数)。远程库不阻塞等全扫完。"""
    if is_remote_lib(lib):
        return _remote_library_artists(lib)
    return _local_library_artists(lib), 0


def library_artists(lib):
    """媒体库根目录下的每个子目录 = 一位歌手/乐队（按名字排序）。"""
    return library_artists_ex(lib)[0]


# ---- 歌手照片：按文件夹名搜网易云，命中后缓存到 photo_cache/ ----

def _norm_artist(x):
    x = unicodedata.normalize('NFKC', x or '').lower()
    return re.sub(r"[\s\(\)\[\]\.\-_&,，、·'\"~!?？]+", '', x)


def _artist_variants(name):
    """目录名常被文件系统改过（括号、下划线、空格），多试几种写法。"""
    out = []

    def add(s):
        s = (s or '').strip()
        if s and s not in out:
            out.append(s)

    add(name)
    nob = re.sub(r'[\(（\[【].*?[\)）\]】]', '', name).strip()
    add(nob)
    add(re.sub(r'[\(（\)）\[\]【】]', '', name))
    add(name.replace(' ', ''))
    if '_' in nob:
        for rep in (' ', '', '*'):
            add(nob.replace('_', rep))
    return out[:6]


def _pick_artist(name, artists):
    """按名字/别名匹配，返回 (歌手条目, 分数)。100=同名，80=包含，55=前缀近似。"""
    n = _norm_artist(name)
    best, best_sc = None, 0
    for a in artists or []:
        cands = [a.get('name') or ''] + list(a.get('alias') or [])
        sc = 0
        for c in cands:
            k = _norm_artist(c)
            if not k:
                continue
            if k == n:
                sc = max(sc, 100)
            elif len(k) >= 2 and (k in n or n in k):
                sc = max(sc, 80)
            elif len(k) >= 3 and len(n) >= 3 and k[:4] == n[:4]:
                sc = max(sc, 55)
        if sc > best_sc:
            best, best_sc = a, sc
    return best, best_sc


def _artist_session():
    import requests
    s = requests.Session()
    s.headers.update({'User-Agent': PHOTO_UA})
    px = core.proxies() if hasattr(core, 'proxies') else None
    if px:
        s.proxies.update(px)
    return s


def _clean_html_text(s):
    """QQ/网易云简介：去 HTML 标签，<p> 换行，清理空白。"""
    s = str(s or '')
    s = re.sub(r'(?is)</p\s*>\s*<p[^>]*>', '\n', s)
    s = re.sub(r'(?i)<br\s*/?>', '\n', s)
    s = re.sub(r'<[^>]+>', '', s)
    s = html.unescape(s)
    s = s.replace('\r\n', '\n').replace('\r', '\n')
    s = re.sub(r'[ \t\f\v\u3000]+', ' ', s)
    s = re.sub(r'\n\s*\n+', '\n', s)
    return s.strip()[:6000]


def _ne_pic_url(pic):
    pic = pic or ''
    if not pic:
        return ''
    return pic + ('&' if '?' in pic else '?') + 'param=420y420'


def _download_pic(s, url, referer=None, timeout=12):
    if not url:
        return None
    if url.startswith('http://'):
        url = 'https://' + url[7:]
    try:
        hdr = {'Referer': referer} if referer else None
        r = s.get(url, headers=hdr, timeout=timeout)
        if (r.status_code == 200 and len(r.content) > 1500 and
                (r.headers.get('content-type') or '').startswith('image')):
            return r.content
    except Exception:
        pass
    return None


def _netease_resolve(s, name):
    """搜网易云歌手，返回匹配到的歌手条目（含 id/name/picUrl）或 None。"""
    chosen, best = None, 0
    for q in _artist_variants(name):
        try:
            r = s.get('https://music.163.com/api/cloudsearch/pc',
                      params={'s': q, 'type': 100, 'limit': 8, 'offset': 0},
                      headers={'Referer': 'https://music.163.com/'}, timeout=8)
            arts = ((r.json().get('result') or {}).get('artists') or [])
        except Exception:
            arts = []
        a, sc = _pick_artist(name, arts)
        if sc > best:
            chosen, best = a, sc
        if best >= 80:
            break
    if not chosen or best < 55:
        return None
    return chosen


def _netease_bio(s, artist_id):
    if not artist_id:
        return ''
    try:
        r = s.get('https://music.163.com/api/artist/head/info/get',
                  params={'id': artist_id}, headers={'Referer': 'https://music.163.com/'}, timeout=8)
        a = ((r.json().get('data') or {}).get('artist') or {})
        return _clean_html_text(a.get('briefDesc') or '')
    except Exception:
        return ''


def _parse_cn_name(bio):
    """从 QQ 歌手资料里抠中文名：优先「中文名：」，没有就取别名里的中文（如 BLACKPINK -> 粉墨）。"""
    txt = bio or ''
    m = re.search(r'中文名\s*[:：]\s*([^\n，,；;、/（(]{1,24})', txt)
    if m:
        cn = m.group(1).strip()
        if cn:
            return cn
    m = re.search(r'别名\s*[:：]\s*([^\n/]{1,80})', txt)
    if m:
        for part in re.split(r'[、，,；;]', m.group(1)):
            p = part.strip()
            if (2 <= len(p) <= 12 and re.search(r'[\u4e00-\u9fff]', p) and
                    not re.search(r'[A-Za-z0-9]', p)):
                return p
    return ''


QQ_SINGER_DESC = 'https://c.y.qq.com/splcloud/fcgi-bin/fcg_get_singer_desc.fcg'
QQ_MUSICU = 'https://u.y.qq.com/cgi-bin/musicu.fcg'


def _qq_singer_page(s, mid, tries=3):
    """抓 QQ 歌手页内嵌的 window.__INITIAL_DATA__ 里的 singerDetail。

    QQ 偶尔（实测约 1/6）会返回不含任何歌手数据的 SPA 空壳页（十几 KB、没有
    __INITIAL_DATA__），这时重试一两次通常就能拿到完整页；都拿不到返回 None。
    """
    for _ in range(max(1, tries)):
        try:
            r = s.get(QQ_SINGER_PAGE + mid, headers={'Referer': 'https://y.qq.com/'}, timeout=12)
            t = r.text or ''
            i = t.find('window.__INITIAL_DATA__')
            if r.status_code != 200 or i < 0:
                continue
            j = t.find('{', i)
            raw = re.sub(r'(:|,)\s*undefined', lambda m: m.group(1) + 'null', t[j:])
            d, _ = json.JSONDecoder().raw_decode(raw)
            sd = d.get('singerDetail') or {}
            if (sd.get('basic_info') or {}).get('name'):
                return sd
        except Exception:
            pass
    return None


def _qq_singer_fallback(s, mid):
    """歌手页拿不到数据时的兜底：主页头部接口（名字/头像/关注数）+ 简介 XML。"""
    out = {}
    try:
        body = {'comm': {'ct': 11, 'cv': 0},
                'req': {'module': 'music.UnifiedHomepage.UnifiedHomepageSvr',
                        'method': 'GetHomepageHeader', 'param': {'SingerMid': mid}}}
        r = s.post(QQ_MUSICU, data=json.dumps(body),
                   headers={'Referer': 'https://y.qq.com/'}, timeout=10)
        d = (r.json() or {})
        d = ((d.get('req') or {}).get('data') or {}) if isinstance(d, dict) else {}
        info = (d.get('Info') or {}) if isinstance(d, dict) else {}
        sg = info.get('Singer') or {}
        if sg.get('Name'):
            out['name'] = sg.get('Name') or ''
            out['pmid'] = sg.get('SingerPMid') or ''
            out['pic'] = QQ_PIC_TMPL.format(sg.get('SingerPMid') or mid)
            try:
                out['concern'] = int((info.get('FansNum') or {}).get('Num') or 0)
            except Exception:
                pass
    except Exception:
        pass
    try:
        r = s.get(QQ_SINGER_DESC,
                  params={'singermid': mid, 'format': 'xml', 'outCharset': 'utf-8', 'utf8': 1},
                  headers={'Referer': 'https://y.qq.com/'}, timeout=10)
        t = r.text or ''
        m = re.search(r'<desc>\s*<!\[CDATA\[(.*?)\]\]>\s*</desc>', t, re.S)
        if not m:
            m = re.search(r'<desc>(.*?)</desc>', t, re.S)
        if m:
            bio = _clean_html_text(m.group(1))
            if bio:
                out['bio'] = bio
    except Exception:
        pass
    return out


def qq_probe(mid):
    """诊断 QQ 歌手资料抓取：分步返回歌手页 / 头部接口 / 简介 XML / 头像 的结果。"""
    out = {}
    try:
        s = _artist_session()
    except Exception as e:
        return {'error': f'会话创建失败：{e}'}
    # 1) 歌手页（逐次记录）
    tries = []
    for i in range(3):
        try:
            r = s.get(QQ_SINGER_PAGE + mid, headers={'Referer': 'https://y.qq.com/'}, timeout=12)
            t = r.text or ''
            tries.append({'status': r.status_code, 'len': len(t),
                          'initial': 'window.__INITIAL_DATA__' in t})
        except Exception as e:
            tries.append({'err': f'{type(e).__name__}: {str(e)[:100]}'})
    out['page_tries'] = tries
    # 2) 头部接口
    try:
        body = {'comm': {'ct': 11, 'cv': 0},
                'req': {'module': 'music.UnifiedHomepage.UnifiedHomepageSvr',
                        'method': 'GetHomepageHeader', 'param': {'SingerMid': mid}}}
        r = s.post(QQ_MUSICU, data=json.dumps(body),
                   headers={'Referer': 'https://y.qq.com/'}, timeout=10)
        d = r.json()
        req = (d.get('req') or {}) if isinstance(d, dict) else {}
        out['header'] = {'status': r.status_code, 'code': req.get('code'),
                         'has_info': bool((req.get('data') or {}).get('Info'))}
    except Exception as e:
        out['header'] = {'err': f'{type(e).__name__}: {str(e)[:100]}'}
    # 3) 简介 XML
    try:
        r = s.get(QQ_SINGER_DESC,
                  params={'singermid': mid, 'format': 'xml', 'outCharset': 'utf-8', 'utf8': 1},
                  headers={'Referer': 'https://y.qq.com/'}, timeout=10)
        t = r.text or ''
        m = re.search(r'<desc>\s*<!\[CDATA\[(.*?)\]\]>\s*</desc>', t, re.S)
        out['desc'] = {'status': r.status_code, 'len': len(t), 'matched': bool(m),
                       'bio_len': len(m.group(1)) if m else 0, 'head': t[:60]}
    except Exception as e:
        out['desc'] = {'err': f'{type(e).__name__}: {str(e)[:100]}'}
    # 4) 头像
    try:
        u = QQ_PIC_TMPL.format(mid)
        r = s.get(u, headers={'Referer': 'https://y.qq.com/'}, timeout=10)
        out['pic'] = {'status': r.status_code, 'len': len(r.content or b''),
                      'ct': r.headers.get('content-type')}
    except Exception as e:
        out['pic'] = {'err': f'{type(e).__name__}: {str(e)[:100]}'}
    info = _qq_singer_detail(s, mid)
    out['detail'] = {k: (v[:40] if isinstance(v, str) else v) for k, v in info.items()}
    return out


def _qq_singer_detail(s, mid):
    """抓 QQ 音乐歌手资料（简介 + 头像 + 关注数）。

    优先解析歌手页内嵌数据（空壳页自动重试），缺简介/头像或彻底拿不到时用
    主页头部接口 + 歌手简介 XML 兜底，避免「能搜到歌手却抓不到资料」。
    """
    info = {'name': '', 'bio': '', 'pic': '', 'pmid': mid, 'ok': False, 'cn': '',
            'concern': 0, 'songs': 0, 'albums': 0, 'mvs': 0}
    sd = _qq_singer_page(s, mid)
    if sd:
        try:
            bi = sd.get('basic_info') or {}
            ex = sd.get('ex_info') or {}
            info['ok'] = True
            info['name'] = bi.get('name') or ''
            info['pic'] = (sd.get('pic') or {}).get('pic') or ''
            info['pmid'] = bi.get('singer_pmid') or mid
            info['bio'] = (_clean_html_text(sd.get('descstr')) or
                           _clean_html_text(ex.get('desc')) or
                           _clean_html_text(sd.get('shortdesc')))
            info['cn'] = _parse_cn_name(info['bio'])
            for k, src in (('concern', 'concernNum'), ('songs', 'songTotalNum'),
                           ('albums', 'albumTotalNum'), ('mvs', 'mvTotalNum')):
                try:
                    info[k] = int(sd.get(src) or 0)
                except Exception:
                    info[k] = 0
        except Exception:
            info['ok'] = False
    need_fb = (not info['ok']) or (not info['bio']) or (not info['pic']) or (not info['name'])
    if need_fb:
        fb = _qq_singer_fallback(s, mid)
        if fb and (fb.get('name') or fb.get('bio') or fb.get('pic')):
            info['ok'] = True
            info['name'] = info['name'] or fb.get('name') or ''
            info['bio'] = info['bio'] or fb.get('bio') or ''
            info['pic'] = info['pic'] or fb.get('pic') or ''
            info['pmid'] = fb.get('pmid') or info['pmid'] or mid
            info['concern'] = info['concern'] or fb.get('concern') or 0
            if info['bio'] and not info.get('cn'):
                info['cn'] = _parse_cn_name(info['bio'])
    return info


def _qq_search_cands(s, name):
    """QQ 音乐按歌搜歌手候选（用于匹配 mid）。"""
    cands, seen = [], set()
    for q in _artist_variants(name)[:3]:
        try:
            r = s.get(QQ_SINGER_SEARCH,
                      params={'w': q, 'format': 'json', 'n': 10, 'p': 1, 't': 0,
                              'remoteplace': 'txt.yqq.song', 'cr': 1, 'new_json': 1,
                              'g_tk': 5381},
                      headers={'Referer': 'https://y.qq.com/portal/player.html'}, timeout=10)
            songs = (((r.json().get('data') or {}).get('song') or {}).get('list') or [])
        except Exception:
            songs = []
        for x in songs:
            for a in x.get('singer') or []:
                mid, nm = a.get('mid'), a.get('name')
                if not mid or not nm or mid in seen:
                    continue
                seen.add(mid)
                cands.append({'name': nm, 'mid': mid, 'id': a.get('id')})
        if not cands:
            continue
        a0, sc0 = _pick_artist(name, cands)
        if a0 and sc0 >= 80:
            break
    return cands


def _qq_resolve(s, name):
    """QQ 音乐兜底：先按歌搜出歌手（拿 mid），再抓歌手页拿头像和简介。"""
    cands = _qq_search_cands(s, name)
    if not cands:
        return None
    a, sc = _pick_artist(name, cands)
    if not a or sc < 80:
        return None
    mid = a['mid']
    info = _qq_singer_detail(s, mid)
    data = _download_pic(s, info.get('pic') or '', referer='https://y.qq.com/')
    if not data:
        for m in (info.get('pmid'), mid):
            if m:
                data = _download_pic(s, QQ_PIC_TMPL.format(m), referer='https://y.qq.com/')
                if data:
                    break
    return {'data': data, 'name': info.get('name') or a.get('name') or '',
            'bio': info.get('bio') or '', 'mid': mid, 'id': a.get('id') or 0}


def _fetch_artist_photo(name):
    """网易云优先；匹配不到（或无图）用 QQ 音乐兜底。
    返回 dict(data, artist, source, ne_id, bio) 或 None。"""
    try:
        s = _artist_session()
        ne = _netease_resolve(s, name)
        if ne:
            data = _download_pic(s, _ne_pic_url(ne.get('picUrl')))
            if data:
                return {'data': data, 'artist': ne.get('name') or '', 'source': 'ne',
                        'ne_id': ne.get('id') or 0, 'bio': ''}
            q = _qq_resolve(s, name)
            if q and q.get('data'):
                return {'data': q['data'], 'artist': q.get('name') or ne.get('name') or '',
                        'source': 'qq', 'ne_id': ne.get('id') or 0, 'bio': q.get('bio') or ''}
            return {'data': None, 'artist': ne.get('name') or '', 'source': 'ne',
                    'ne_id': ne.get('id') or 0, 'bio': ''}
        q = _qq_resolve(s, name)
        if q and q.get('data'):
            return {'data': q['data'], 'artist': q.get('name') or '', 'source': 'qq',
                    'ne_id': 0, 'bio': q.get('bio') or ''}
    except Exception:
        pass
    return None


def _photo_index():
    global _photo_idx
    with _photo_glock:
        if _photo_idx is None:
            try:
                with open(PHOTO_INDEX, 'r', encoding='utf-8') as f:
                    d = json.load(f)
                _photo_idx = d if isinstance(d, dict) else {}
            except Exception:
                _photo_idx = {}
        return _photo_idx


def _photo_save_index():
    with _photo_glock:
        try:
            os.makedirs(PHOTO_DIR, exist_ok=True)
            tmp = PHOTO_INDEX + '.tmp'
            with open(tmp, 'w', encoding='utf-8') as f:
                json.dump(_photo_idx or {}, f, ensure_ascii=False, indent=1)
            os.replace(tmp, PHOTO_INDEX)
        except Exception:
            pass


def _rec_photo_bytes(rec):
    if not rec or rec.get('miss') or not rec.get('file'):
        return None
    fp = os.path.join(PHOTO_DIR, rec['file'])
    try:
        if os.path.isfile(fp) and os.path.getsize(fp) > 500:
            with open(fp, 'rb') as f:
                return f.read()
    except Exception:
        pass
    return None


def artist_photo(name, refresh=False):
    """返回头像字节；网易云匹配不到会自动试 QQ 音乐。没有就返回 None（记 3 天 miss）。"""
    if not name:
        return None
    idx = _photo_index()
    if not refresh:
        got = _rec_photo_bytes(idx.get(name))
        if got:
            return got
        rec = idx.get(name)
        if (rec and rec.get('miss') and rec.get('v') == PHOTO_CACHE_VER and
                time.time() - float(rec.get('ts') or 0) < 3 * 86400):
            return None

    with _photo_glock:
        nl = _photo_nlocks.setdefault(name, threading.Lock())
    with nl:
        idx = _photo_index()
        rec = None if refresh else idx.get(name)
        got = _rec_photo_bytes(rec)
        if got:
            return got
        if (rec and rec.get('miss') and rec.get('v') == PHOTO_CACHE_VER and not refresh and
                time.time() - float(rec.get('ts') or 0) < 3 * 86400):
            return None
        res = None
        if _photo_sem.acquire(timeout=20):
            try:
                res = _fetch_artist_photo(name)
            finally:
                _photo_sem.release()
        old = idx.get(name) or {}
        if res and res.get('data'):
            data = res['data']
            try:
                os.makedirs(PHOTO_DIR, exist_ok=True)
                fn = hashlib.sha1(name.encode('utf-8')).hexdigest()[:20] + '.jpg'
                with open(os.path.join(PHOTO_DIR, fn), 'wb') as f:
                    f.write(data)
                nr = {'file': fn, 'artist': res.get('artist') or '',
                      'source': res.get('source') or '', 'ts': time.time(),
                      'miss': False, 'v': PHOTO_CACHE_VER}
                if res.get('ne_id'):
                    nr['ne_id'] = res['ne_id']
                bio = res.get('bio') or ''
                if bio:
                    nr.update({'bio': bio, 'bio_source': res.get('source') or '',
                               'bio_ts': time.time(), 'bio_v': PHOTO_CACHE_VER})
                elif old.get('bio'):
                    for k in ('bio', 'bio_source', 'bio_ts', 'bio_v'):
                        if k in old:
                            nr[k] = old[k]
                idx[name] = nr
                _photo_save_index()
            except Exception:
                pass
            return data
        nr = {'file': '', 'artist': (res or {}).get('artist') or '',
              'ts': time.time(), 'miss': True, 'v': PHOTO_CACHE_VER}
        if res and res.get('ne_id'):
            nr['ne_id'] = res['ne_id']
        if res and res.get('bio'):
            nr.update({'bio': res['bio'], 'bio_source': res.get('source') or '',
                       'bio_ts': time.time(), 'bio_v': PHOTO_CACHE_VER})
        elif old.get('bio'):
            for k in ('bio', 'bio_source', 'bio_ts', 'bio_v'):
                if k in old:
                    nr[k] = old[k]
        idx[name] = nr
        _photo_save_index()
        return None


def _valid_cn(name, cn):
    cn = (cn or '').strip()
    if not cn or not name or re.search(r'[\u4e00-\u9fff]', name):
        return ''
    if _norm_artist(cn) == _norm_artist(name):
        return ''
    if re.search(r'[A-Za-z0-9]', cn) and not re.search(r'[\u4e00-\u9fff]', cn):
        return ''
    return cn


def _cached_cn(name):
    """不带网络请求的中文名（照片缓存 / 热度缓存里已有的）。"""
    try:
        rec = _photo_index().get(name) or {}
        cn = rec.get('cn') or ''
        if not cn:
            cn = (pop_cached(name) or {}).get('cn') or ''
    except Exception:
        cn = ''
    return _valid_cn(name, cn)


def _artist_cn(name):
    """外国歌手的中文名（来自 QQ 歌手资料 / 手动匹配）；没有或和原名一样就返回空。"""
    if not name or re.search(r'[\u4e00-\u9fff]', name):
        return ''
    cn = ''
    try:
        rec = _photo_index().get(name) or {}
        cn = (rec.get('cn') or '')
        if not cn:
            rec = pop_cached(name)
            cn = (rec or {}).get('cn') or ''
        if not cn:
            pr = popularity(name)
            cn = (pr or {}).get('cn') or ''
    except Exception:
        cn = ''
    cn = (cn or '').strip()
    if not cn or _norm_artist(cn) == _norm_artist(name):
        return ''
    if re.search(r'[A-Za-z0-9]', cn) and not re.search(r'[\u4e00-\u9fff]', cn):
        return ''
    return cn


def artist_profile(name, refresh=False):
    """歌手简介：网易云优先，没有（或匹配不到）用 QQ 音乐补资料和照片。"""
    if not name:
        return {'bio': '', 'bio_source': '', 'artist': '', 'source': '', 'photo': False}

    def _cached(rec):
        if rec and rec.get('manual') and rec.get('bio_v') == PHOTO_CACHE_VER and not refresh:
            return {'bio': rec.get('bio') or '', 'bio_source': rec.get('bio_source') or '',
                    'artist': rec.get('artist') or '', 'source': rec.get('source') or '',
                    'photo': bool(_rec_photo_bytes(rec))}
        if (rec and rec.get('bio_v') == PHOTO_CACHE_VER and rec.get('bio_ts') and not refresh and
                time.time() - float(rec.get('bio_ts') or 0) < 14 * 86400):
            return {'bio': rec.get('bio') or '', 'bio_source': rec.get('bio_source') or '',
                    'artist': rec.get('artist') or '', 'source': rec.get('source') or '',
                    'photo': bool(_rec_photo_bytes(rec))}
        return None

    hit = _cached(_photo_index().get(name))
    if hit:
        hit['cn'] = _artist_cn(name)
        return hit
    with _photo_glock:
        nl = _photo_nlocks.setdefault(name, threading.Lock())
    with nl:
        idx = _photo_index()
        rec = dict(idx.get(name) or {})
        hit = _cached(rec)
        if hit:
            hit['cn'] = _artist_cn(name)
            return hit
        try:
            s = _artist_session()
        except Exception:
            return {'bio': '', 'bio_source': '', 'artist': rec.get('artist') or '',
                    'source': rec.get('source') or '', 'cn': _artist_cn(name),
                    'photo': bool(_rec_photo_bytes(rec))}
        bio, bio_source = '', ''
        artist = rec.get('artist') or ''
        source = rec.get('source') or ''
        ne_id = rec.get('ne_id') or 0
        data = None
        have_photo = bool(_rec_photo_bytes(rec))
        if not ne_id:
            ne = _netease_resolve(s, name)
            if ne:
                ne_id = ne.get('id') or 0
                artist = ne.get('name') or artist
                if not have_photo:
                    data = _download_pic(s, _ne_pic_url(ne.get('picUrl')))
                    if data:
                        source = 'ne'
        if ne_id:
            bio = _netease_bio(s, ne_id)
            if bio:
                bio_source = 'ne'
        if len(bio) < 80 or (not have_photo and not data):
            q = _qq_resolve(s, name)
            if q:
                qb = q.get('bio') or ''
                if len(qb) > len(bio):
                    bio = qb
                    bio_source = 'qq'
                if not artist and q.get('name'):
                    artist = q.get('name')
                if not have_photo and not data and q.get('data'):
                    data = q['data']
                    source = 'qq'
                    artist = q.get('name') or artist
        if data:
            try:
                os.makedirs(PHOTO_DIR, exist_ok=True)
                fn = hashlib.sha1(name.encode('utf-8')).hexdigest()[:20] + '.jpg'
                with open(os.path.join(PHOTO_DIR, fn), 'wb') as f:
                    f.write(data)
                rec['file'] = fn
                rec['miss'] = False
                rec['ts'] = time.time()
                rec['v'] = PHOTO_CACHE_VER
            except Exception:
                pass
        if artist:
            rec['artist'] = artist
        if source:
            rec['source'] = source
        if ne_id:
            rec['ne_id'] = ne_id
        rec['bio'] = bio
        rec['bio_source'] = bio_source
        rec['bio_ts'] = time.time()
        rec['bio_v'] = PHOTO_CACHE_VER
        if rec.get('file'):
            rec['miss'] = False
            rec['v'] = PHOTO_CACHE_VER
        idx[name] = rec
        _photo_save_index()
        return {'bio': bio, 'bio_source': bio_source, 'artist': artist,
                'source': rec.get('source') or '', 'cn': _artist_cn(name),
                'photo': bool(rec.get('file')) and not rec.get('miss')}


# ---- 歌手文件夹资料：cover.jpg + artist.nfo（不再写单曲 nfo） ----

def _artist_nfo_text(name, info):
    """生成歌手文件夹里的 artist.nfo（Emby / Kodi 可读的艺人介绍）。"""
    info = info or {}
    bio = (info.get('bio') or '').strip()
    cn = (info.get('cn') or '').strip()
    real = (info.get('artist') or '').strip()
    alias = cn or (real if real and real != name else '')
    lines = ['<?xml version="1.0" encoding="utf-8" standalone="yes"?>', '<artist>',
             f'  <name>{html.escape(name)}</name>']
    if alias:
        lines.append(f'  <alias>{html.escape(alias)}</alias>')
    if bio:
        lines.append(f'  <biography>{html.escape(bio)}</biography>')
    lines.append('  <thumb>cover.jpg</thumb>')
    lines.append('</artist>')
    return '\n'.join(lines) + '\n'


def _write_file_if_changed(path, data):
    try:
        if os.path.isfile(path):
            with open(path, 'rb') as f:
                if f.read() == data:
                    return False
        tmp = path + '.tmp'
        try:
            with open(tmp, 'wb') as f:
                f.write(data)
            os.replace(tmp, path)
        except Exception:
            with open(path, 'wb') as f:
                f.write(data)
        return True
    except Exception:
        return False


def _sync_artist_meta(name, info=None):
    """把歌手的照片和介绍写到库中对应的歌手文件夹：cover.jpg + artist.nfo。
    只写本地库的歌手目录（同名目录存在于多个库时都会同步）；不写任何单曲 nfo。"""
    name = (name or '').strip()
    if not name or name in ('.', '..') or os.path.basename(name) != name:
        return 0
    rec = _photo_index().get(name) or {}
    if info is None:
        info = {'bio': rec.get('bio') or '', 'bio_source': rec.get('bio_source') or '',
                'artist': rec.get('artist') or '', 'cn': _artist_cn(name)}
    photo = _rec_photo_bytes(rec)
    xml = _artist_nfo_text(name, info).encode('utf-8')
    n = 0
    try:
        libs = load_libs()
    except Exception:
        libs = []
    for lib in libs:
        if is_remote_lib(lib):
            continue
        base = lib.get('path') or ''
        if not base:
            continue
        folder = os.path.join(base, name)
        if not os.path.isdir(folder):
            continue
        if photo and _write_file_if_changed(os.path.join(folder, 'cover.jpg'), photo):
            n += 1
        if _write_file_if_changed(os.path.join(folder, 'artist.nfo'), xml):
            n += 1
    return n


# ---- 手动匹配歌手：搜索候选 + 绑定并写入缓存 ----

QQ_SMARTBOX = 'https://c.y.qq.com/splcloud/fcgi-bin/smartbox_new.fcg'


def _ne_search_artists(s, q, limit=10):
    out = []
    try:
        r = s.get('https://music.163.com/api/cloudsearch/pc',
                  params={'s': q, 'type': 100, 'limit': limit, 'offset': 0},
                  headers={'Referer': 'https://music.163.com/'}, timeout=10)
        arts = ((r.json().get('result') or {}).get('artists') or [])
    except Exception:
        arts = []
    for a in arts[:limit]:
        if not a.get('id') or not a.get('name'):
            continue
        out.append({'source': 'ne', 'id': a.get('id') or 0, 'mid': '',
                    'name': a.get('name') or '',
                    'alias': ' / '.join(a.get('alias') or a.get('alia') or []),
                    'pic': _ne_pic_url(a.get('picUrl') or '')})
    return out


def _qq_search_artists(s, q, limit=10):
    out, seen = [], set()
    try:
        r = s.get(QQ_SMARTBOX,
                  params={'key': q, 'format': 'json', 'inCharset': 'utf8',
                          'outCharset': 'utf-8', 'platform': 'yqq'},
                  headers={'Referer': 'https://y.qq.com/'}, timeout=10)
        items = (((r.json().get('data') or {}).get('singer') or {}).get('itemlist') or [])
    except Exception:
        items = []
    for a in items:
        mid, nm = a.get('mid'), a.get('name')
        if not mid or not nm or mid in seen:
            continue
        seen.add(mid)
        out.append({'source': 'qq', 'id': int(a.get('id') or 0), 'mid': mid,
                    'name': nm, 'alias': '',
                    'pic': QQ_PIC_TMPL.format(mid)})
    return out[:limit]


def search_artists(q):
    """同时搜网易云和 QQ 音乐的歌手，返回候选列表（照片 + 名字 + 别名）。"""
    q = (q or '').strip()
    if not q:
        return []
    try:
        s = _artist_session()
    except Exception:
        return []
    ne = _ne_search_artists(s, q)
    qq = _qq_search_artists(s, q)
    return ne + qq


def bind_artist(name, source, ident):
    """手动指定歌手对应的平台条目：抓头像/简介/中文名写入缓存，并标 manual 不再被自动匹配覆盖。"""
    name = (name or '').strip()
    source = (source or '').strip()
    if not name:
        return {'ok': False, 'error': '缺少歌手名'}
    try:
        s = _artist_session()
    except Exception:
        return {'ok': False, 'error': '网络不可用'}
    data = None
    artist, bio, bio_source, cn, ne_id, mid = '', '', '', '', 0, ''
    if source == 'ne':
        try:
            ne_id = int(ident or 0)
        except Exception:
            ne_id = 0
        if not ne_id:
            return {'ok': False, 'error': '缺少网易云歌手 id'}
        try:
            r = s.get('https://music.163.com/api/artist/head/info/get',
                      params={'id': ne_id}, headers={'Referer': 'https://music.163.com/'}, timeout=10)
            a = ((r.json().get('data') or {}).get('artist') or {})
        except Exception:
            a = {}
        artist = a.get('name') or ''
        pic = a.get('cover') or a.get('avatar') or ''
        if pic:
            data = _download_pic(s, _ne_pic_url(pic))
        bio = _clean_html_text(a.get('briefDesc') or '')
        if bio:
            bio_source = 'ne'
            cn = _parse_cn_name(bio)
        # 网易云简介太短时，用 QQ 同名歌手补简介和中文名（不覆盖照片）
        if len(bio) < 80 or not data:
            q = _qq_resolve(s, artist or name)
            if q:
                if len(q.get('bio') or '') > len(bio):
                    bio = q.get('bio') or ''
                    bio_source = 'qq'
                    cn = _parse_cn_name(bio) or cn
                if not data and q.get('data'):
                    data = q['data']
    elif source == 'qq':
        mid = str(ident or '').strip()
        if not mid:
            return {'ok': False, 'error': '缺少 QQ 歌手 mid'}
        info = _qq_singer_detail(s, mid)
        artist = info.get('name') or ''
        bio = info.get('bio') or ''
        bio_source = 'qq' if bio else ''
        cn = info.get('cn') or ''
        data = _download_pic(s, info.get('pic') or '', referer='https://y.qq.com/')
        if not data:
            for m in (info.get('pmid'), mid):
                if m:
                    data = _download_pic(s, QQ_PIC_TMPL.format(m), referer='https://y.qq.com/')
                    if data:
                        break
    else:
        return {'ok': False, 'error': '不支持的来源'}
    if not data and not artist and not bio:
        return {'ok': False, 'error': '没抓到该歌手的资料'}

    with _photo_glock:
        nl = _photo_nlocks.setdefault(name, threading.Lock())
    with nl:
        idx = _photo_index()
        rec = dict(idx.get(name) or {})
        if data:
            try:
                os.makedirs(PHOTO_DIR, exist_ok=True)
                fn = hashlib.sha1(name.encode('utf-8')).hexdigest()[:20] + '.jpg'
                with open(os.path.join(PHOTO_DIR, fn), 'wb') as f:
                    f.write(data)
                rec.update({'file': fn, 'miss': False, 'v': PHOTO_CACHE_VER, 'ts': time.time()})
            except Exception:
                pass
        if artist:
            rec['artist'] = artist
        rec['source'] = source
        if ne_id:
            rec['ne_id'] = ne_id
        if mid:
            rec['qq_mid'] = mid
        if bio:
            rec.update({'bio': bio, 'bio_source': bio_source, 'bio_ts': time.time(),
                        'bio_v': PHOTO_CACHE_VER})
        if cn:
            rec['cn'] = cn
        rec['manual'] = True
        rec['bio_v'] = PHOTO_CACHE_VER
        rec.setdefault('bio', '')
        rec.setdefault('bio_source', '')
        idx[name] = rec
        _photo_save_index()
    try:
        _sync_artist_meta(name, {'bio': rec.get('bio') or '', 'bio_source': rec.get('bio_source') or '',
                                 'artist': rec.get('artist') or '', 'cn': _artist_cn(name)})
    except Exception:
        pass
    return {'ok': True, 'name': name, 'source': source, 'artist': rec.get('artist') or '',
            'bio': rec.get('bio') or '', 'bio_source': rec.get('bio_source') or '',
            'cn': _artist_cn(name), 'photo': bool(rec.get('file'))}


_prefetch_lock = threading.Lock()
_prefetching = set()


def prefetch_photos(lid, names):
    """后台慢慢把这个库还没缓存的歌手照片查好，滚动时就不用等。"""
    with _prefetch_lock:
        if lid in _prefetching or not names:
            return
        _prefetching.add(lid)

    def run():
        try:
            for n in names:
                rec = _photo_index().get(n)
                if rec:
                    fp = os.path.join(PHOTO_DIR, rec.get('file') or '')
                    if rec.get('file') and os.path.isfile(fp):
                        continue
                    if rec.get('miss') and rec.get('v') == PHOTO_CACHE_VER and \
                            time.time() - float(rec.get('ts') or 0) < 3 * 86400:
                        continue
                artist_photo(n)
        except Exception:
            pass
        finally:
            with _prefetch_lock:
                _prefetching.discard(lid)

    threading.Thread(target=run, daemon=True, name='photo-prefetch').start()


def _pop_load():
    global _pop_cache
    with _pop_lock:
        if _pop_cache is None:
            try:
                with open(POP_FILE, 'r', encoding='utf-8') as f:
                    d = json.load(f)
                _pop_cache = d if isinstance(d, dict) else {}
            except Exception:
                _pop_cache = {}
        return _pop_cache


def _pop_save():
    with _pop_lock:
        try:
            os.makedirs(PHOTO_DIR, exist_ok=True)
            tmp = POP_FILE + '.tmp'
            with open(tmp, 'w', encoding='utf-8') as f:
                json.dump(_pop_cache or {}, f, ensure_ascii=False, indent=1)
            os.replace(tmp, POP_FILE)
        except Exception:
            pass


def _fetch_popularity(name):
    """QQ 音乐歌手页的粉丝数（关注数 concernNum）当热度；匹配不到返回 None。"""
    try:
        s = _artist_session()
        cands = _qq_search_cands(s, name)
        if not cands:
            return None
        a, sc = _pick_artist(name, cands)
        if not a or sc < 80:
            return None
        info = {}
        for attempt in range(3):
            info = _qq_singer_detail(s, a['mid'])
            if info.get('ok'):
                break
            time.sleep(0.6 + attempt * 0.7)          # 页面偶发抽风，重试两次
        if not info.get('ok'):
            return {'transient': True}
        if not info.get('concern'):
            return None
        return {'score': int(info.get('concern') or 0),
                'songs': int(info.get('songs') or 0),
                'artist': info.get('name') or a.get('name') or '',
                'cn': info.get('cn') or '',
                'mid': a['mid']}
    except Exception:
        return {'transient': True}


def _pop_fresh(rec, now=None):
    """rec 是否还在有效期内。soft miss（页面抓取失败）只留 10 分钟就重试。"""
    if not rec or rec.get('v') != POP_VER:
        return False
    now = now or time.time()
    age = now - float(rec.get('ts') or 0)
    if rec.get('miss'):
        return age < (POP_SOFT_TTL if rec.get('soft') else POP_MISS_TTL)
    return bool(rec.get('score')) and age < POP_TTL


def popularity(name, refresh=False):
    """返回 {score, songs, artist, mid} 或 None；结果缓存 14 天。"""
    if not name:
        return None
    rec = _pop_load().get(name)
    if not refresh and rec:
        if rec.get('miss'):
            if _pop_fresh(rec):
                return None
        elif _pop_fresh(rec):
            return rec
    with _pop_lock:
        nl = _pop_nlocks.setdefault(name, threading.Lock())
    with nl:
        cache = _pop_load()
        rec = cache.get(name)
        if not refresh and rec:
            if rec.get('miss'):
                if _pop_fresh(rec):
                    return None
            elif _pop_fresh(rec):
                return rec
        res = None
        if _pop_sem.acquire(timeout=20):
            try:
                res = _fetch_popularity(name)
            finally:
                _pop_sem.release()
        if res and res.get('score'):
            cache[name] = {'score': int(res['score']), 'songs': int(res.get('songs') or 0),
                           'artist': res.get('artist') or '', 'cn': res.get('cn') or '',
                           'mid': res.get('mid') or '',
                           'ts': time.time(), 'miss': False, 'v': POP_VER}
            _pop_save()
            return cache[name]
        if res and res.get('transient'):
            cache[name] = {'score': 0, 'ts': time.time(), 'miss': True, 'soft': True, 'v': POP_VER}
        else:
            cache[name] = {'score': 0, 'ts': time.time(), 'miss': True, 'v': POP_VER}
        _pop_save()
        return None


def pop_cached(name):
    rec = _pop_load().get(name)
    if rec and not rec.get('miss') and rec.get('score'):
        return rec
    return None


def warm_popularity(lid, names):
    """后台把这个库还没查过热度的歌手慢慢查一遍（限并发，缓存落盘后只查新增）。"""
    with _pop_lock:
        if lid in _pop_warming or not names:
            return
        if time.time() - float(_pop_warm_last.get(lid) or 0) < 30:
            return
        _pop_warming.add(lid)
        _pop_warm_last[lid] = time.time()
    names = list(names)

    def run():
        try:
            cache = _pop_load()
            todo = []
            now = time.time()
            for n in names:
                rec = cache.get(n)
                if rec and _pop_fresh(rec, now) and not rec.get('soft'):
                    continue
                todo.append(n)
            if todo:
                from concurrent.futures import ThreadPoolExecutor
                with ThreadPoolExecutor(max_workers=5) as ex:
                    list(ex.map(popularity, todo))
        except Exception:
            pass
        finally:
            with _pop_lock:
                _pop_warming.discard(lid)

    threading.Thread(target=run, daemon=True, name='pop-warm').start()


def photo_placeholder(name):
    """没匹配到照片时的占位图：按名字取色的渐变 + 首字。"""
    h = int(hashlib.md5((name or '?').encode('utf-8')).hexdigest()[:6], 16)
    hue = h % 360
    ch = (name or '?').strip()[:1] or '?'
    if re.match(r'[a-z0-9]', ch):
        ch = ch.upper()
    ch = ch.replace('&', '&amp;').replace('<', '&lt;').replace('>', '&gt;')
    svg = (
        '<svg xmlns="http://www.w3.org/2000/svg" width="420" height="420" viewBox="0 0 420 420">'
        '<defs><linearGradient id="g" x1="0" y1="0" x2="1" y2="1">'
        f'<stop offset="0" stop-color="hsl({hue},44%,36%)"/>'
        f'<stop offset="1" stop-color="hsl({(hue + 46) % 360},48%,14%)"/></linearGradient></defs>'
        '<rect width="420" height="420" fill="url(#g)"/>'
        f'<text x="210" y="262" text-anchor="middle" font-size="150" font-weight="700" '
        'font-family="Microsoft YaHei,PingFang SC,Arial,sans-serif" '
        f'fill="rgba(255,255,255,.82)">{ch}</text></svg>')
    return svg.encode('utf-8')


# ---- 歌手文件夹资料：每位歌手目录写 cover.jpg + artist.nfo（不写单曲 nfo） ----

def export_emby_meta(lib, artist_name=''):
    base = (lib or {}).get('path') or ''
    if not base or not os.path.isdir(base):
        return {'ok': False, 'error': '媒体库目录不存在'}
    if artist_name:
        if os.path.basename(artist_name) != artist_name or artist_name in ('.', '..'):
            return {'ok': False, 'error': '名称不合法'}
        folder = os.path.join(base, artist_name)
        if not os.path.isdir(folder):
            return {'ok': False, 'error': '歌手文件夹不存在'}
        folders = [(artist_name, folder)]
    else:
        folders = []
        try:
            for n in sorted(os.listdir(base), key=lambda s: s.lower()):
                if n.startswith('.') or n.startswith('@'):
                    continue
                p = os.path.join(base, n)
                if os.path.isdir(p):
                    folders.append((n, p))
        except OSError as e:
            return {'ok': False, 'error': str(e)}
    stats = {'ok': True, 'artists': 0, 'covers': 0, 'covers_skipped': 0, 'nfos': 0}
    for aname, folder in folders:
        stats['artists'] += 1
        rec = _photo_index().get(aname) or {}
        photo = _rec_photo_bytes(rec)
        if photo:
            try:
                with open(os.path.join(folder, 'cover.jpg'), 'wb') as f:
                    f.write(photo)
                stats['covers'] += 1
            except Exception:
                stats['covers_skipped'] += 1
        else:
            stats['covers_skipped'] += 1
        try:
            info = {'bio': rec.get('bio') or '', 'bio_source': rec.get('bio_source') or '',
                    'artist': rec.get('artist') or '', 'cn': _artist_cn(aname)}
            xml = _artist_nfo_text(aname, info).encode('utf-8')
            _write_file_if_changed(os.path.join(folder, 'artist.nfo'), xml)
            stats['nfos'] += 1
        except Exception:
            pass
    return stats


# ---- MV 封面缩略图：抽一帧缓存到 photo_cache/thumbs ----

THUMB_DIR = os.path.join(PHOTO_DIR, 'thumbs')
THUMB_SEM = threading.Semaphore(4)
_thumb_locks = {}
_thumb_glock = threading.Lock()


def video_thumb(path):
    """取视频一帧当封面（JPEG 字节），取不到返回 None。按路径+大小+时间缓存。"""
    if is_remote_path(path):
        return remote_video_thumb(path)
    try:
        st = os.stat(path)
    except OSError:
        return None
    key = hashlib.sha1(f'{path}|{st.st_size}|{int(st.st_mtime)}'.encode('utf-8')).hexdigest()[:24]
    fp = os.path.join(THUMB_DIR, key + '.jpg')
    try:
        if os.path.isfile(fp) and os.path.getsize(fp) > 300:
            with open(fp, 'rb') as f:
                return f.read()
    except OSError:
        pass
    with _thumb_glock:
        lock = _thumb_locks.setdefault(key, threading.Lock())
    with lock:
        try:
            if os.path.isfile(fp) and os.path.getsize(fp) > 300:
                with open(fp, 'rb') as f:
                    return f.read()
        except OSError:
            pass
        exe = core.ffmpeg_exe()
        if not exe:
            return None
        if not THUMB_SEM.acquire(timeout=25):
            return None
        tmp = fp + '.tmp.jpg'
        try:
            os.makedirs(THUMB_DIR, exist_ok=True)
            info = probe_media(path)
            dur = float(info.get('dur') or 0)
            cands = []
            if dur > 12:
                cands.append(max(2.0, min(dur * 0.12, 40.0)))
            cands += [1.0, 0.0]
            for ts in cands:
                try:
                    cmd = [exe, '-hide_banner', '-loglevel', 'error', '-nostdin',
                           '-ss', f'{ts:.2f}', '-i', path, '-frames:v', '1',
                           '-vf', "scale='min(480,iw)':-2", '-q:v', '5', '-y', tmp]
                    subprocess.run(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                                   timeout=25, creationflags=getattr(core, 'NO_WINDOW', 0))
                except Exception:
                    continue
                if os.path.isfile(tmp) and os.path.getsize(tmp) > 300:
                    os.replace(tmp, fp)
                    with open(fp, 'rb') as f:
                        return f.read()
            return None
        except Exception:
            return None
        finally:
            THUMB_SEM.release()
            try:
                if os.path.exists(tmp):
                    os.remove(tmp)
            except OSError:
                pass


# ---------------- HTTP ----------------
class Handler(BaseHTTPRequestHandler):
    server_version = 'MVLyrics/' + VERSION
    protocol_version = 'HTTP/1.1'

    def log_message(self, fmt, *args):
        pass                                   # 不刷屏，容器日志留给错误

    # --- 输出helpers ---
    def _json(self, obj, code=200):
        try:
            secs = tuple({x.get('pass') for x in load_libs()
                          if is_remote_lib(x) and x.get('pass')})
            obj = _scrub_obj(obj, secs)
        except Exception:
            pass
        body = json.dumps(obj, ensure_ascii=False).encode('utf-8')
        self.send_response(code)
        self.send_header('Content-Type', 'application/json; charset=utf-8')
        self.send_header('Content-Length', str(len(body)))
        self.send_header('Cache-Control', 'no-store')
        self.end_headers()
        self.wfile.write(body)

    def _text(self, text, code=200, ctype='text/plain; charset=utf-8', extra=None):
        body = text.encode('utf-8') if isinstance(text, str) else text
        self.send_response(code)
        self.send_header('Content-Type', ctype)
        self.send_header('Content-Length', str(len(body)))
        for k, v in (extra or {}).items():
            self.send_header(k, v)
        self.end_headers()
        self.wfile.write(body)

    # --- 路由 ---
    def do_HEAD(self):
        u = urlparse(self.path)
        if u.path == '/api/video':
            return self._video(parse_qs(u.query))
        self.send_response(405)
        self.send_header('Content-Length', '0')
        self.end_headers()

    def do_GET(self):
        u = urlparse(self.path)
        q = parse_qs(u.query)
        path = u.path

        if path in ('/', '/index.html'):
            with open(os.path.join(HERE, 'index.html'), 'r', encoding='utf-8') as f:
                return self._text(f.read(), ctype='text/html; charset=utf-8')

        if path == '/api/state':
            st = JOB.snapshot()
            st['root'] = ROOT
            st['version'] = VERSION
            st['proxy'] = _mask_url_auth(core.PROXY)
            st['yt'] = core.ytdlp_info()
            st['desktop'] = DESKTOP
            st['tc'] = {'done': bool(TC_INFO.get('done')),
                        'enc': TC_INFO.get('enc') or 'x264',
                        'gpu': bool(TC_INFO.get('gpu'))}
            return self._json(st)

        if path == '/api/config':
            return self._json({'ok': True, 'proxy': _mask_url_auth(core.PROXY),
                               'proxy_env': bool(os.environ.get('MVS_PROXY'))})

        if path == '/api/events':
            return self._stream(int(q.get('since', ['0'])[0] or 0))

        if path == '/api/stream':
            return self._preview_stream(q)

        if path == '/api/tc_probe':
            force = (q.get('force') or [''])[0].strip().lower() in ('1', 'true', 'yes')
            return self._json({'ok': True, **tc_info(force)})

        if path == '/api/browse':
            rawp = (q.get('path') or [ROOT])[0]
            if is_remote_path(rawp) or rawp == 'remote:':
                rl = remote_listing(rawp)
                return self._json(rl, 400 if rl.get('error') else 200)
            p = safe_path(rawp)
            if not p or not os.path.isdir(p):
                return self._json({'error': '目录不存在或不在允许范围', 'items': []}, 400)
            return self._json(dir_listing(p))

        if path == '/api/list':
            rawp = (q.get('path') or [''])[0].strip()
            if is_remote_path(rawp):
                lib, rel = parse_vpath(rawp)
                if not lib:
                    return self._json({'error': '远程挂载不存在或已移除'}, 404)
                try:
                    vids = _remote_videos(lib, rel)
                except RemoteError as e:
                    return self._json({'error': str(e)}, 502)
                rows = []
                for rp, has_srt in vids[:3000]:
                    vp = vpath(lib, rp)
                    artist, title = core.parse_media_name(vp)
                    rows.append({'file': vp, 'name': rp.rpartition('/')[2] or rp,
                                 'artist': artist, 'title': title,
                                 'srt': (vp + '.srt') if has_srt else ''})
                return self._json({'ok': True, 'path': vpath(lib, rel), 'total': len(vids),
                                   'files': rows, 'remote': True})
            p = safe_path(rawp)
            if not p or not os.path.isdir(p):
                return self._json({'error': '目录不存在或不在允许范围'}, 400)
            files = core.collect_videos(p, True)
            rows = []
            for f in files[:3000]:
                artist, title = core.parse_media_name(f)
                rows.append({'file': f, 'name': os.path.basename(f),
                             'artist': artist, 'title': title,
                             'srt': local_srt(f)})
            return self._json({'ok': True, 'path': p, 'total': len(files), 'files': rows})

        if path == '/api/srt':
            rawf = (q.get('file') or [''])[0]
            if is_remote_path(rawf):
                lib, rel = parse_vpath(rawf)
                if not lib:
                    return self._text('（还没有生成字幕）')
                srel = _remote_sibling_srt(lib, rel) if rel else ''
                if not srel:
                    return self._text('（还没有生成字幕）')
                try:
                    data = _remote_read_small(lib, srel, 1024 * 1024)
                except RemoteError as e:
                    return self._text('读取字幕失败：' + str(e))
                return self._text(data.decode('utf-8-sig', 'ignore')[:20000])
            f = safe_path(rawf) or ''
            row = JOB.by_file.get(f)
            srt = (row or {}).get('srt') or ''
            if srt and os.path.exists(srt):
                with open(srt, 'r', encoding='utf-8-sig', errors='ignore') as fh:
                    return self._text(fh.read()[:20000])
            return self._text('（还没有生成字幕）')

        if path == '/api/cues':
            rawf = (q.get('file') or [''])[0]
            if is_remote_path(rawf):
                lib, rel = parse_vpath(rawf)
                if not lib or not rel:
                    return self._json({'cues': [], 'error': '视频不存在或挂载已移除'})
                srel = _remote_sibling_srt(lib, rel)
                if not srel:
                    return self._json({'cues': [], 'error': '这个视频旁边还没有 .srt 字幕'})
                try:
                    data = _remote_read_small(lib, srel, 2 * 1024 * 1024)
                except RemoteError as e:
                    return self._json({'cues': [], 'error': '读取字幕失败：' + str(e)})
                cues = srt_cues(data.decode('utf-8-sig', 'ignore'))
                if not cues:
                    return self._json({'cues': [], 'error': '字幕文件是空的或格式不对'})
                svp = vpath(lib, srel)
                off = LOCAL_OFF.get(svp, 0)
                return self._json({'cues': cues, 'offset': off,
                                   'src': '远程字幕', 'local': True, 'path': svp})
            # 必须过 safe_path：下面会用它拼出字幕路径并读文件，
            # 不校验就能读容器里任意 .srt / .zh.srt。
            f = safe_path(rawf) or ''
            row = JOB.by_file.get(f)
            srt = (row or {}).get('srt') or ''
            hit_row = bool(srt and os.path.exists(srt))
            if not hit_row:
                # 任务里没有这个文件的结果，就看视频旁边有没有现成的字幕
                srt = local_srt(f)
                hit_row = bool(srt)
            if not hit_row:
                return self._json({'cues': [], 'error': '还没有字幕（预览时可直接「重下歌词」）'})
            with open(srt, 'r', encoding='utf-8-sig', errors='ignore') as fh:
                cues = srt_cues(fh.read())
            if not cues:
                return self._json({'cues': [], 'error': '字幕文件是空的或格式不对'})
            local = not (row and (row.get('srt') == srt))
            off = LOCAL_OFF.get(srt, 0) if local else (row or {}).get('offset', 0)
            return self._json({'cues': cues, 'offset': off,
                               'src': (row or {}).get('src', '') if not local else '本地字幕',
                               'local': local, 'path': srt})

        if path == '/api/video':
            return self._video(q)

        if path == '/api/export':
            buf = io.StringIO()
            w = csv.writer(buf)
            w.writerow(core.CSV_HEAD)
            with JOB.lock:
                rows = list(JOB.rows)
            for r in rows:
                w.writerow([r.get('status', ''), f"{r.get('score', 0):.0f}", r.get('offset', 0),
                            r.get('basis', ''), r.get('file', ''), r.get('artist', ''),
                            r.get('title', ''), r.get('song', ''), r.get('msg', '')])
            data = '\ufeff' + buf.getvalue()
            return self._text(data, ctype='text/csv; charset=utf-8',
                              extra={'Content-Disposition':
                                     'attachment; filename="lyrics_report.csv"'})

        if path == '/api/libs':
            libs = []
            for it in load_libs():
                if is_remote_lib(it):
                    item = _remote_public_lib(it)
                    rec = _r_get_cache(it, '')
                    if rec is not None:
                        names = sorted(
                            [e['name'] for e in rec['entries']
                             if e.get('is_dir') and not (e.get('name') or '').startswith('.')],
                            key=lambda s: s.lower())
                        item['artists'] = len(names)
                        item['cover'] = names[0] if names else ''
                        if not _r_fresh(rec):
                            _r_schedule(it, '')
                    else:
                        item['artists'] = 0
                        item['cover'] = ''
                        item['pending'] = True
                        _r_schedule(it, '')
                    libs.append(item)
                    continue
                item = dict(it)
                item.pop('pass', None)
                item['kind'] = 'local'
                try:
                    names = sorted(
                        (n for n in os.listdir(it['path'])
                         if not n.startswith('.') and os.path.isdir(os.path.join(it['path'], n))),
                        key=lambda s: s.lower())
                    item['artists'] = len(names)
                    item['cover'] = names[0] if names else ''
                except OSError:
                    item['artists'] = 0
                    item['cover'] = ''
                    item['missing'] = True
                libs.append(item)
            return self._json({'ok': True, 'libs': libs, 'root': ROOT})

        if path == '/api/library':
            lib = find_lib((q.get('id') or [''])[0])
            if not lib:
                return self._json({'error': '媒体库不存在'}, 404)
            if is_remote_lib(lib):
                try:
                    artists, pending = _remote_library_artists(lib)
                except RemoteError as e:
                    return self._json({'error': '连接远程媒体库失败：' + str(e)}, 502)
            else:
                p = safe_path(lib['path'])
                if not p or not os.path.isdir(p):
                    return self._json({'error': '目录不存在或不在允许范围：' + lib['path']}, 400)
                artists = library_artists(lib)
                pending = 0
            prefetch_photos(lib.get('id') or lib.get('path'), [a['name'] for a in artists])
            kw = (q.get('q') or [''])[0].strip().lower()
            if kw:
                artists = [a for a in artists if kw in ((a.get('name') or '') + ' ' + (a.get('cn') or '')).lower()]
            total = len(artists)
            total_videos = sum(a['videos'] for a in artists if isinstance(a.get('videos'), int))
            lib_view = _remote_public_lib(lib) if is_remote_lib(lib) else dict(lib)
            return self._json({'ok': True, 'lib': lib_view, 'total': total,
                               'total_videos': total_videos, 'pending': pending,
                               'artists': artists})

        if path == '/api/library_hot':
            lib = find_lib((q.get('id') or [''])[0])
            if not lib:
                return self._json({'error': '媒体库不存在'}, 404)
            remote_lib = is_remote_lib(lib)
            if remote_lib:
                try:
                    all_art, pending_hot = _remote_library_artists(lib)
                except RemoteError as e:
                    return self._json({'error': '连接远程媒体库失败：' + str(e)}, 502)
            else:
                if not os.path.isdir(lib['path']):
                    return self._json({'error': '目录不存在或不在允许范围：' + lib['path']}, 400)
                all_art = library_artists(lib)
                pending_hot = 0
            try:
                limit = max(4, min(int((q.get('limit') or ['12'])[0]), 30))
            except Exception:
                limit = 12
            skip = {'其他', '其它', '其他歌手', '其它歌手', '杂项', '未分类', '未知', 'unknown',
                    'other', 'others', 'misc', '合集'}
            pool = [a for a in all_art if (a.get('name') or '').strip().lower() not in skip]
            if not pool:
                pool = list(all_art)
            cands = [a for a in pool if a.get('videos') is None or (a.get('videos') or 0) > 0] or pool
            lid = lib.get('id') or lib.get('path')
            warm_popularity(lid, [a['name'] for a in cands])
            now = time.time()
            need = 0
            rows = []
            for a in cands:
                rec = pop_cached(a['name'])
                it = dict(a)
                if rec:
                    it['hot'] = rec.get('score') or 0
                    it['hot_artist'] = rec.get('artist') or ''
                else:
                    it['hot'] = 0
                cn = rec.get('cn') if rec else ''
                if not cn:
                    cn = _cached_cn(a['name'])
                if cn:
                    it['cn'] = cn
                rows.append(it)
                crec = _pop_load().get(a['name'])
                if not _pop_fresh(crec, now) or crec.get('soft'):
                    need += 1
            # 热度（QQ 音乐粉丝数）优先；没查到的排在后面按 MV 数量
            rows.sort(key=lambda a: (-(a.get('hot') or 0), -(a.get('videos') or 0),
                                     a.get('name') or ''))
            # 只放识别出歌手（拿到 QQ 粉丝数）的，没匹配到的不进热门
            hot = [a for a in rows if a.get('hot')][:limit]
            # 「最新」：按文件夹里最新一个视频的修改时间
            latest_rows = []
            for a in cands:
                it = dict(a)
                if remote_lib:
                    it['latest'] = a.get('latest') or 0
                else:
                    it['latest'] = latest_video_mtime(os.path.join(lib['path'], a['name']))
                latest_rows.append(it)
            latest_rows.sort(key=lambda a: (-(a.get('latest') or 0), -(a.get('videos') or 0),
                                            a.get('name') or ''))
            latest = latest_rows[:limit]
            prefetch_photos(lid, [a['name'] for a in hot] + [a['name'] for a in latest])
            return self._json({'ok': True, 'lib': {'id': lib.get('id'), 'name': lib.get('name')},
                               'artists': hot, 'latest': latest,
                               'warming': need > 0 or pending_hot > 0,
                               'ranked': sum(1 for a in rows if a.get('hot'))})

        if path == '/api/library_artist':
            lib = find_lib((q.get('id') or [''])[0])
            if not lib:
                return self._json({'error': '媒体库不存在'}, 404)
            name = (q.get('name') or [''])[0]
            if not name or os.path.basename(name) != name or name in ('.', '..'):
                return self._json({'error': '名称不合法'}, 400)
            if is_remote_lib(lib):
                try:
                    rows = _remote_artist_videos(lib, name)
                except RemoteError as e:
                    return self._json({'error': '读取远程文件夹失败：' + str(e)}, 502)
                return self._json({'ok': True, 'id': lib.get('id'), 'name': name,
                                   'folder': vpath(lib, name), 'videos': rows})
            folder = safe_path(os.path.join(lib['path'], name))
            if not folder or not os.path.isdir(folder):
                return self._json({'error': '文件夹不存在'}, 404)
            files = core.collect_videos(folder, True)
            rows = []
            for f in files[:2000]:
                artist, title = core.parse_media_name(f)
                job = JOB.by_file.get(f) or {}
                rows.append({'file': f, 'name': os.path.basename(f),
                             'artist': artist, 'title': title,
                             'srt': bool(local_srt(f)),
                             'status': job.get('status') or '',
                             'offset': job.get('offset'),
                             'off_conf': job.get('off_conf'),
                             'src': job.get('src') or ''})
            return self._json({'ok': True, 'id': lib.get('id'), 'name': name,
                               'folder': folder, 'videos': rows})

        if path == '/api/photo':
            name = (q.get('name') or [''])[0].strip()
            if not name:
                return self._json({'error': '缺少 name'}, 400)
            data = artist_photo(name, bool(q.get('refresh')))
            if data:
                self.send_response(200)
                self.send_header('Content-Type', 'image/jpeg')
                self.send_header('Content-Length', str(len(data)))
                self.send_header('Cache-Control', 'public, max-age=86400')
                self.end_headers()
                self.wfile.write(data)
                return
            svg = photo_placeholder(name)
            self.send_response(200)
            self.send_header('Content-Type', 'image/svg+xml; charset=utf-8')
            self.send_header('Content-Length', str(len(svg)))
            self.send_header('Cache-Control', 'no-store')
            self.end_headers()
            self.wfile.write(svg)
            return

        if path == '/api/artist_info':
            name = (q.get('name') or [''])[0].strip()
            if not name:
                return self._json({'error': '缺少 name'}, 400)
            want_refresh = bool(q.get('refresh'))
            if want_refresh:
                try:
                    artist_photo(name, True)       # 强制重新抓一次头像
                except Exception:
                    pass
            info = artist_profile(name, want_refresh)
            try:
                _sync_artist_meta(name, info)      # 歌手文件夹：cover.jpg + artist.nfo
            except Exception:
                pass
            return self._json({'ok': True, 'name': name, **info})

        if path == '/api/artist_search':
            kw = (q.get('q') or [''])[0].strip()
            if not kw:
                return self._json({'ok': True, 'items': []})
            return self._json({'ok': True, 'items': search_artists(kw)})

        if path == '/api/thumb':
            rawf = (q.get('file') or [''])[0]
            if is_remote_path(rawf):
                data = video_thumb(rawf)
                if not data:
                    return self._json({'error': 'thumb pending'}, 404)
                return self._text(data, ctype='image/jpeg',
                                  extra={'Cache-Control': 'private, max-age=86400'})
            f = safe_path(rawf) or ''
            if not f or not os.path.isfile(f) or not f.lower().endswith(core.VIDEO_EXT):
                return self._json({'error': 'not found'}, 404)
            data = video_thumb(f)
            if not data:
                return self._json({'error': 'no thumb'}, 404)
            return self._text(data, ctype='image/jpeg',
                              extra={'Cache-Control': 'private, max-age=86400'})

        return self._json({'error': 'not found'}, 404)

    def do_POST(self):
        u = urlparse(self.path)
        n = int(self.headers.get('Content-Length') or 0)
        try:
            body = json.loads(self.rfile.read(n) or b'{}')
        except Exception:
            body = {}

        if u.path == '/api/artist_bind':
            # 网易云绑定用数字 id；QQ 音乐必须用字母数字的 mid（数字 id 不是 mid，之前误传给 QQ 导致抓不到资料）
            _src = (body.get('source') or '').strip()
            if _src == 'qq':
                _ident = body.get('mid') or body.get('id')
            else:
                _ident = body.get('id') or body.get('mid')
            return self._json(bind_artist(body.get('name'), _src, _ident))
        if u.path == '/api/desktop/open':
            if not DESKTOP:
                return self._json({'error': '此接口仅在桌面版可用'}, 404)
            f = safe_path((body.get('file') or '').strip())
            if not f or not os.path.isfile(f) or not f.lower().endswith(core.VIDEO_EXT):
                return self._json({'error': '视频不存在（只有本地文件可以用本机播放器打开）'}, 400)
            try:
                if os.name == 'nt':
                    os.startfile(f)          # 系统默认播放器
                else:
                    subprocess.Popen(['xdg-open', f])
                return self._json({'ok': True})
            except Exception as e:
                return self._json({'error': f'打开本机播放器失败：{e}'}, 500)
        if u.path == '/api/start':
            return self._start(body)
        if u.path == '/api/config':
            return self._config(body)
        if u.path == '/api/proxy_test':
            return self._proxy_test(body)
        if u.path == '/api/yt_probe':
            return self._yt_probe(body)
        if u.path == '/api/qq_probe':
            return self._json({'ok': True, 'result': qq_probe((body.get('mid') or '').strip())})
        if u.path == '/api/yt_test':
            return self._yt_test(body)
        if u.path == '/api/stop':
            JOB.stop.set()
            return self._json({'ok': True})
        if u.path == '/api/accept':
            return self._accept(body)
        if u.path == '/api/shift':
            return self._shift(body)
        if u.path == '/api/offset':
            return self._offset(body)
        if u.path == '/api/search':
            return self._search(body)
        if u.path == '/api/song':
            return self._song(body)
        if u.path == '/api/pick':
            return self._pick(body)
        if u.path == '/api/prepare':
            return self._prepare(body)
        if u.path == '/api/clear':
            with JOB.lock:
                JOB.rows.clear()
                JOB.by_file.clear()
                JOB.index.clear()
                JOB.events.clear()
                # seq 不归零：SSE 客户端按 since 游标取事件，归零会让它一直收不到新事件
                JOB.done = 0
                JOB.total = 0
                JOB.append = False
                JOB.active = set()
                JOB.queue = set()
                JOB.counts = {'ok': 0, 'maybe': 0, 'skip': 0, 'fail': 0}
            return self._json({'ok': True})
        if u.path == '/api/libs':
            return self._libs_post(body)
        if u.path == '/api/emby_export':
            lib = find_lib((body.get('id') or '').strip())
            if not lib:
                return self._json({'ok': False, 'error': '媒体库不存在'}, 404)
            if is_remote_lib(lib):
                return self._json({'ok': False, 'error': '网络挂载的媒体库暂不支持写入 Emby 资料（NFO / cover）'}, 400)
            return self._json(export_emby_meta(lib, (body.get('name') or '').strip()))
        return self._json({'error': 'not found'}, 404)

    # --- 媒体库管理 ---
    def _libs_post(self, body):
        act = (body.get('action') or '').strip()
        libs = load_libs()
        if act == 'test':
            ok, res = remote_test_config(body)
            if not ok:
                return self._json({'ok': False, 'error': res}, 400)
            return self._json({'ok': True, **res})
        if act == 'add':
            kind = (body.get('kind') or 'local').strip().lower()
            if kind in REMOTE_KINDS:
                try:
                    rlib = _build_remote_lib(body)
                except RemoteError as e:
                    return self._json({'ok': False, 'error': str(e)}, 400)
                for x in libs:
                    if is_remote_lib(x) and (x.get('id') == rlib['id'] or
                                             (lib_kind(x) == lib_kind(rlib) and
                                              _remote_endpoint(x) == _remote_endpoint(rlib))):
                        return self._json({'ok': False, 'error': '这个远程目录已经是媒体库了'}, 400)
                try:
                    entries = _remote_adapter(rlib).listdir('')
                except RemoteError as e:
                    return self._json({'ok': False, 'error': '连接失败：' + str(e)}, 400)
                except Exception as e:
                    return self._json({'ok': False, 'error': '连接失败：' + str(e)[:140]}, 400)
                _r_put_cache(rlib, '', {'ts': time.time(), 'entries': _r_norm_entries(entries)})
                name = (body.get('name') or '').strip()
                if not name:
                    if rlib['kind'] == 'webdav':
                        seg = (rlib.get('subpath') or '').split('/')[-1] or \
                              (rlib.get('url') or '').rstrip('/').split('/')[-1] or \
                              (urlparse(rlib.get('url') or '').hostname or 'WebDAV')
                        name = unquote(seg)
                    else:
                        seg = (rlib.get('subpath') or '').split('/')[-1] or \
                              (rlib.get('share') or '') or (rlib.get('host') or 'SMB')
                        name = seg
                lib_out = {'id': rlib['id'], 'name': name[:40], 'kind': rlib['kind']}
                keys = ('url', 'subpath', 'user', 'pass') if rlib['kind'] == 'webdav' else \
                       ('host', 'port', 'share', 'subpath', 'user', 'pass', 'domain')
                for k in keys:
                    lib_out[k] = rlib.get(k)
                lib_out['added'] = int(time.time())
                libs.append(lib_out)
                save_libs(libs)
                return self._json({'ok': True, 'lib': _remote_public_lib(lib_out)})
            raw = (body.get('path') or '').strip()
            p = safe_path(raw) if raw else None
            if not p or not os.path.isdir(p):
                return self._json({'ok': False, 'error': '目录不存在或不在允许范围'}, 400)
            if any(not is_remote_lib(x) and os.path.normpath(x['path']) == p for x in libs):
                return self._json({'ok': False, 'error': '这个目录已经是媒体库了'}, 400)
            name = (body.get('name') or '').strip()
            if not name:
                name = os.path.basename(p.rstrip('\\/')) or p
            it = {'id': lib_id(p), 'name': name[:40], 'path': p, 'added': int(time.time())}
            libs.append(it)
            save_libs(libs)
            return self._json({'ok': True, 'lib': it})
        if act == 'remove':
            lid = (body.get('id') or '').strip()
            left = [x for x in libs if x.get('id') != lid]
            if len(left) == len(libs):
                return self._json({'ok': False, 'error': '媒体库不存在'}, 404)
            save_libs(left)
            return self._json({'ok': True})
        if act == 'rename':
            lid = (body.get('id') or '').strip()
            name = (body.get('name') or '').strip()[:40]
            if not name:
                return self._json({'ok': False, 'error': '名称不能为空'}, 400)
            for x in libs:
                if x.get('id') == lid:
                    x['name'] = name
                    save_libs(libs)
                    pub = _remote_public_lib(x) if is_remote_lib(x) else dict(x)
                    return self._json({'ok': True, 'lib': pub})
            return self._json({'ok': False, 'error': '媒体库不存在'}, 404)
        return self._json({'ok': False, 'error': '未知操作'}, 400)

    # --- 业务 ---
    def _start(self, body):
        if JOB.running:
            return self._json({'error': '已有任务在跑'}, 409)
        redo = bool(body.get('redownload'))       # 重新下载：接着现有表格跑，强制覆盖
        folder_raw = (body.get('folder') or '').strip()
        want = body.get('files') or []          # 直接指定要处理的视频
        remote_mode = is_remote_path(folder_raw) or any(
            is_remote_path(str(x).strip()) for x in want)
        remote_fs = None
        if remote_mode:
            # 远程挂载（WebDAV / SMB）：路径为 dav://<库id>/<相对路径> 虚拟路径
            want_s = [str(x).strip() for x in want if str(x).strip()]
            if want_s and not all(is_remote_path(x) for x in want_s):
                return self._json({'error': '不能把本地文件和远程文件放在同一批处理'}, 400)
            lib = rel = None
            files, seen = [], set()
            if want_s:
                for vp in want_s:
                    lib2, rel2 = _remote_video_ok(vp)
                    if not lib2 or vp in seen:
                        continue
                    if lib is not None and lib2.get('id') != lib.get('id'):
                        return self._json({'error': '一次只能处理同一个远程库里的文件'}, 400)
                    lib, rel = lib2, rel2
                    seen.add(vp)
                    files.append(vpath(lib, rel))
                if not files:
                    return self._json({'error': '指定的文件都不存在或已从远程移除'}, 400)
                if folder_raw and is_remote_path(folder_raw):
                    libf, relf = parse_vpath(folder_raw)
                    if not libf or libf.get('id') != lib.get('id'):
                        return self._json({'error': '文件夹和文件不在同一个远程库'}, 400)
                    folder = vpath(libf, relf)
                else:
                    folder = vpath(lib, rel.rpartition('/')[0])   # 重新下载不传目录时按文件推断
            else:
                lib, rel = parse_vpath(folder_raw)
                if not lib:
                    return self._json({'error': '远程挂载不存在或已移除'}, 400)
                folder = vpath(lib, rel)
                try:
                    vids = _remote_videos(lib, rel)
                except RemoteError as e:
                    return self._json({'error': '读取远程目录失败：' + str(e)}, 502)
                files = [vpath(lib, rp) for rp, _ok in vids]
            remote_fs = _RemoteJobFS()
        else:
            folder = safe_path(folder_raw)
            if want:
                files, seen = [], set()
                for x in want:
                    p = safe_path(str(x).strip())
                    if p and os.path.isfile(p) and p.lower().endswith(core.VIDEO_EXT) and p not in seen:
                        seen.add(p)
                        files.append(p)
                if not files:
                    return self._json({'error': '指定的文件都不存在或不在挂载目录里'}, 400)
                if not folder_raw:
                    folder = os.path.dirname(files[0])       # 重新下载不传目录时按文件推断
            else:
                if not folder or not os.path.isdir(folder):
                    return self._json({'error': '文件夹不存在（要挂载进容器才可见）'}, 400)
                files = core.collect_videos(folder, True)
        only = (body.get('only') or '').strip()
        if only:
            if remote_mode:
                files = [f for f in files if only.lower() in f.rpartition('/')[2].lower()]
            else:
                files = [f for f in files if only.lower() in os.path.basename(f).lower()]
        if not files:
            return self._json({'error': '该目录下没有视频文件'}, 400)

        try:
            goff = float(body.get('offset') or 0)
        except (TypeError, ValueError):
            goff = 0.0
        opt = core.Options(
            mode=body.get('mode') or 'bi', offset=goff,
            auto_offset=bool(body.get('auto_offset', True)),
            overwrite=True if redo else bool(body.get('overwrite')),
            lang_suffix=bool(body.get('lang_suffix')),
            skip_existing=False if redo else bool(body.get('skip_existing', True)),
            use_duration=bool(body.get('use_duration', True)),
            source_head=bool(body.get('source_head', True)),
            mt=bool(body.get('mt', True)))
        opt.dry = False if redo else bool(body.get('dry'))
        opt.source = (body.get('source') or '').strip().lower()   # ''/qq/ne

        with JOB.lock:
            append = bool(redo and JOB.rows)
            pending = []
            JOB.running = True
            JOB.stop.clear()
            JOB.folder = folder
            JOB.total = len(files)
            JOB.done = 0
            JOB.append = append
            JOB.active = set()
            JOB.queue = set(files)          # 选词时据此判断「这条还在队列里」
            if append:
                for p in files:                 # 选中行先标成排队中，表格里能看出在重跑哪些
                    row = JOB.by_file.get(p)
                    if row is None:
                        row = blank_row(p)
                        JOB.index[p] = len(JOB.rows)
                        JOB.rows.append(row)
                        JOB.by_file[p] = row
                    row.update(status='run', msg='排队中…', score=0, song='', src='',
                               has_trans=False, basis='', offset=0.0, mt=False, lang='')
                    pending.append(dict(row))
                _recount()
            else:
                JOB.rows = []
                JOB.by_file = {}
                JOB.index = {}
                JOB.counts = {'ok': 0, 'maybe': 0, 'skip': 0, 'fail': 0}
            JOB.events = []
            JOB.started = time.time()
        JOB.emit('begin', folder=folder, total=len(files), dry=opt.dry, append=append,
                 counts=dict(JOB.counts))
        for row in pending:
            JOB.emit('update', row=row)
        JOB.thread = threading.Thread(target=run_job, args=(folder, files, opt, remote_fs),
                                      daemon=True)
        JOB.thread.start()
        return self._json({'ok': True, 'total': len(files), 'folder': folder,
                           'append': append, 'remote': remote_mode})

    def _config(self, body):
        if 'proxy' not in body:
            return self._json({'ok': False, 'error': '缺少 proxy 字段'}, 400)
        val = core.set_proxy(body.get('proxy'))
        CFG['proxy'] = val
        try:
            save_cfg(CFG)
        except Exception as e:
            return self._json({'ok': False, 'error': f'保存失败：{e}', 'proxy': _mask_url_auth(val)}, 500)
        return self._json({'ok': True, 'proxy': _mask_url_auth(val)})

    def _proxy_test(self, body):
        raw = (body.get('proxy') or '').strip().rstrip('/')
        if raw and '://' not in raw:
            raw = 'http://' + raw
        px = {'http': raw, 'https': raw} if raw else None
        urls = None
        if body.get('url'):
            # 诊断用：一次探多个地址，名字取主机名，方便看是「域名被切」还是「全都通」
            urls = []
            for u in (body.get('url') or '').split(','):
                u = u.strip()
                if u:
                    urls.append((re.sub(r'^https?://', '', u).split('/')[0][:24], u))
        return self._json({'ok': True, 'proxy': _mask_url_auth(raw), 'result': probe(px, urls)})

    def _yt_probe(self, body):
        """诊断：列出某视频的字幕轨（人工/自动/自动翻译）。"""
        vid = (body.get('id') or '').strip()
        if not vid:
            return self._json({'error': '缺少 id'}, 400)
        yt = core.YouTubeSubs(proxy=body.get('proxy'))
        meta = yt.subs_meta(vid)
        out = {'ok': bool(meta), 'meta': meta, 'err': core.YT_ERR[0]}
        if body.get('full'):
            t0 = time.time()
            lrc, tl = yt.lyric(vid)
            out.update(dbg=yt.dbg, secs=round(time.time() - t0, 1),
                       lines=len(core.parse_lrc(lrc)), zh=bool(tl),
                       lang=core.lyric_lang(lrc),
                       sample=[s for _t, s in core.parse_lrc(lrc)[:3]])
        return self._json(out)

    def _yt_test(self, body):
        """诊断：跑一次 yt-dlp，把版本/能否搜到/真实报错直接回给网页。"""
        kw = (body.get('keyword') or 'test').strip() or 'test'
        info = core.ytdlp_info(refresh=True)
        out = {'ok': True, 'yt': info, 'proxy': _mask_url_auth(core.PROXY),
               'keyword': kw, 'results': 0, 'err': '', 'secs': 0}
        if not info.get('ready'):
            out.update(ok=False, err=info.get('err') or 'yt-dlp 不可用')
            return self._json(out)
        # 允许临时指定出口试连通性（socks5:// 也支持）：只传给这个实例，不动全局设置
        px = body.get('proxy')
        if px is not None:
            out['proxy'] = _mask_url_auth((px or '').strip().rstrip('/'))
        t = time.time()
        try:
            rows = core.YouTubeSubs(proxy=px).search(kw, 3)
        except Exception as e:
            rows, out['err'] = [], f'{type(e).__name__}: {e}'[:200]
        out.update(results=len(rows), secs=round(time.time() - t, 1),
                   err=out['err'] or core.YT_ERR[0],
                   sample=[r.get('name') for r in rows[:3]])
        return self._json(out)

    def _accept(self, body):
        """人工确认：把待复核 / 失败的一行直接标成成功，不再重下。

        undo=True 时还原成确认前的状态。只动内存里的行，不碰字幕文件。
        """
        files = body.get('files')
        if not files:
            one = (body.get('file') or '').strip()
            files = [one] if one else []
        out_files = []
        for x in files:
            x = str(x).strip()
            if is_remote_path(x):
                out_files.append(x)          # 远程行直接按虚拟路径当 key
            else:
                pp = safe_path(x)
                if pp:
                    out_files.append(pp)
        files = out_files
        if not files:
            return self._json({'error': '缺少文件'}, 400)
        undo = bool(body.get('undo'))
        out, err = [], None
        with JOB.lock:
            for f in files:
                row = JOB.by_file.get(f)
                name = f.rstrip('/').rpartition('/')[2] or f
                if not row:
                    err = f'没有这条记录：{name}'
                    break
                if undo:
                    prev = row.get('prev_status')
                    if not row.get('accepted') or not prev:
                        err = f'{name} 不是人工确认过的'
                        break
                    row['status'] = prev
                    row['accepted'] = False
                    row['prev_status'] = ''
                    row['msg'] = row.get('prev_msg') or ''
                    row['prev_msg'] = ''
                else:
                    st = row.get('status')
                    if st == 'run':
                        err = f'{name} 还在处理中'
                        break
                    if st == 'ok' and not row.get('accepted'):
                        continue                       # 本来就是成功，不用确认
                    srt = row.get('srt')
                    if not srt or not _vp_or_local_exists(srt):
                        err = f'{name} 还没有字幕可确认，先重下'
                        break
                    row['prev_status'] = st or 'maybe'
                    row['prev_msg'] = row.get('msg') or ''
                    row['status'] = 'ok'
                    row['accepted'] = True
                    row['msg'] = '人工确认通过'
                out.append(dict(row))
            _recount()
            counts = dict(JOB.counts)
        if err and not out:
            return self._json({'error': err}, 400)
        for r in out:
            JOB.emit('update', row=r, counts=counts)
        return self._json({'ok': True, 'rows': out, 'counts': counts, 'error': err})

    def _shift(self, body):
        f = (body.get('file') or '').strip()
        try:
            delta = float(body.get('delta') or 0)
        except (TypeError, ValueError):
            delta = 0.0
        row = JOB.by_file.get(f)
        if not row:
            return self._json({'error': '没有这条记录'}, 400)
        srt = row.get('srt')
        if not srt:
            return self._json({'error': '该文件还没有 .srt'}, 400)
        if is_remote_path(srt):
            lib, rel = parse_vpath(srt)
            if not lib or not rel:
                return self._json({'error': '远程挂载不存在或已移除'}, 400)
            try:
                data = _remote_read_small(lib, rel, 4 * 1024 * 1024)
                txt = data.decode('utf-8-sig', 'ignore')
                new = core.shift_srt_text(txt, delta)
                _remote_write_small(lib, rel, new.encode('utf-8-sig'))
            except Exception as e:
                return self._json({'error': f'调整失败：{e}'}, 500)
            svp = vpath(lib, rel)
            LOCAL_OFF[svp] = round(LOCAL_OFF.get(svp, 0.0) + delta, 2)
        else:
            if not os.path.exists(srt):
                return self._json({'error': '该文件还没有 .srt'}, 400)
            try:
                core.shift_srt_file(srt, delta)
            except Exception as e:
                return self._json({'error': f'调整失败：{e}'}, 500)
        row['offset'] = round(float(row.get('offset') or 0) + delta, 2)
        row['basis'] = '手动调整'
        JOB.emit('update', row=row)
        return self._json({'ok': True, 'offset': row['offset']})

    def _offset(self, body):
        """按绝对偏移重设字幕时间轴（网页拖动校准用）。"""
        rawf = (body.get('file') or '').strip()
        try:
            target = float(body.get('offset'))
        except (TypeError, ValueError):
            return self._json({'error': 'offset 无效'}, 400)
        if is_remote_path(rawf):
            lib, rel = parse_vpath(rawf)
            if not lib or not rel:
                return self._json({'error': '远程视频不存在或挂载已移除'}, 400)
            srel = _remote_sibling_srt(lib, rel)
            if not srel:
                return self._json({'error': '该视频旁边还没有 .srt 字幕'}, 400)
            svp = vpath(lib, srel)
            base = LOCAL_OFF.get(svp, 0.0)
            delta = round(target - base, 2)
            if abs(delta) >= 0.01:
                try:
                    data = _remote_read_small(lib, srel, 4 * 1024 * 1024)
                    txt = data.decode('utf-8-sig', 'ignore')
                    new = core.shift_srt_text(txt, delta)
                    _remote_write_small(lib, srel, new.encode('utf-8-sig'))
                except Exception as e:
                    return self._json({'error': f'调整远程字幕失败：{e}'}, 500)
            LOCAL_OFF[svp] = round(target, 2)
            return self._json({'ok': True, 'offset': LOCAL_OFF[svp], 'delta': delta, 'local': True})
        f = safe_path(rawf)
        row = JOB.by_file.get(f) if f else None
        srt = (row or {}).get('srt')
        local = False
        if not srt or not os.path.exists(srt):
            # 不是在任务里跑出来的文件：直接用视频旁边已有的字幕
            srt = local_srt(f) if f else ''
            local = bool(srt)
            if not srt:
                return self._json({'error': '该文件还没有 .srt'}, 400)
        base = LOCAL_OFF.get(srt, 0.0) if local else float((row or {}).get('offset') or 0)
        delta = round(target - base, 2)
        if abs(delta) >= 0.01:
            try:
                core.shift_srt_file(srt, delta)
            except Exception as e:
                return self._json({'error': f'调整失败：{e}'}, 500)
        if local:
            LOCAL_OFF[srt] = round(target, 2)
            return self._json({'ok': True, 'offset': LOCAL_OFF[srt], 'delta': delta,
                               'local': True})
        row['offset'] = round(target, 2)
        row['basis'] = '手动校准'
        JOB.emit('update', row=row)
        return self._json({'ok': True, 'offset': row['offset'], 'delta': delta})

    def _search(self, body):
        """手动选词：按关键词 + 指定源搜一批候选，不过滤低分，交给用户挑。"""
        rawf = (body.get('file') or '').strip()
        if is_remote_path(rawf):
            lib, rel = _remote_video_ok(rawf)
            if not lib:
                return self._json({'error': '远程文件不存在或已从挂载移除'}, 400)
            f = vpath(lib, rel)
        else:
            f = safe_path(rawf)
            if not f or not os.path.isfile(f):
                return self._json({'error': '文件不存在或不在挂载目录里'}, 400)
        row = JOB.by_file.get(f) or {}
        artist, title = core.parse_media_name(f)
        kw = (body.get('keyword') or '').strip()
        if not kw:
            kw = f'{artist} {title}'.strip() or title
        if not kw:
            return self._json({'error': '文件名解析不出歌名，请自己填关键词'}, 400)
        src = (body.get('source') or '').strip().lower()
        vdur = row.get('video_dur') or None
        try:
            cands = core.search_candidates(make_pool(src), kw, artist, title, vdur, limit=20)
        except Exception as e:
            return self._json({'error': f'搜索失败：{e}'}, 500)
        warn = ''
        if (not cands and src in ('yt', 'youtube', 'youtube字幕', 'all', '全部')):
            info = core.ytdlp_info()
            warn = (core.YT_ERR[0] or info.get('err')
                    or 'YouTube 没返回结果（先确认代理能连上 YouTube）')
        return self._json({'ok': True, 'keyword': kw, 'artist': artist, 'title': title,
                           'video_dur': vdur or 0, 'results': cands, 'warn': warn})

    def _song(self, body):
        """取某个词条的歌词内容（预览，不写文件）。"""
        s = body.get('song') or {}
        if not s.get('id'):
            return self._json({'error': '缺少歌曲 id'}, 400)
        song = {'id': s.get('id')}
        if s.get('src'):
            song['src'] = s['src']            # 没写源就按池子顺序试
        try:
            lrc, tl = make_pool(s.get('src') or '').lyric(song)
        except Exception as e:
            return self._json({'error': f'取词失败：{e}'}, 500)
        if not (lrc or '').strip():
            return self._json({'error': '这个条目没有提供歌词（多半是纯音乐/无版权）'}, 200)
        ok, why = core.lyric_quality(lrc, tl)
        lang = core.lyric_lang(lrc)
        return self._json({'ok': True, 'count': len(core.parse_lrc(lrc)),
                           'has_zh': bool(tl) and core.is_zh_trans(tl),
                           'lang': lang, 'lang_name': core.LANG_NAME.get(lang, lang or ''),
                           'usable': ok, 'quality': why or '',
                           'lines': lyric_pairs(lrc, tl)})

    def _pick(self, body):
        """用户选定的词条 → 直接生成并覆盖这一个字幕文件。"""
        rawf = (body.get('file') or '').strip()
        remote = is_remote_path(rawf)
        if remote:
            lib, rel = _remote_video_ok(rawf)
            if not lib:
                return self._json({'error': '远程文件不存在或已从挂载移除'}, 400)
            f = vpath(lib, rel)
        else:
            f = safe_path(rawf)
            if not f or not os.path.isfile(f):
                return self._json({'error': '文件不存在或不在挂载目录里'}, 400)
        # 只挡住「这一个文件」正在跑/还在队列里的情况：其它文件照常可以让用户改，
        # 否则任务一跑起来（可能几分钟）整个选词功能就不能用了。
        with JOB.lock:
            busy = f in JOB.active
            queued = f in JOB.queue
        if busy or queued:
            return self._json({'error': '这个文件正在这一轮任务里（处理中或排队中），'
                                        '等它跑完再保存；急的话先点「停止」'}, 409)
        s = body.get('song') or {}
        if not s.get('id'):
            return self._json({'error': '缺少歌曲信息'}, 400)
        try:
            goff = float(body.get('offset') or 0)
        except (TypeError, ValueError):
            goff = 0.0
        opt = core.Options(
            mode=body.get('mode') or 'bi', offset=goff,
            auto_offset=bool(body.get('auto_offset', True)),
            overwrite=True, lang_suffix=bool(body.get('lang_suffix')),
            # 手动选词也要做片头分析：以前写死 use_duration=False，
            # 导致「按片头偏移」勾了也不生效，重下的字幕偏移永远是 0。
            skip_existing=False, use_duration=bool(body.get('use_duration', True)),
            source_head=bool(body.get('source_head', True)),
            mt=bool(body.get('mt', True)))
        opt.dry = False
        opt.pick = {'id': s.get('id'), 'src': s.get('src') or '',
                    'name': s.get('name') or '', 'artists': s.get('artists') or [],
                    'album': s.get('album') or '', 'duration': s.get('duration') or 0,
                    'yt': bool(s.get('yt')) or 'youtube' in (s.get('src') or '').lower()}
        prev_fs = getattr(core, 'REMOTE_FS', None)
        if remote:
            core.REMOTE_FS = _RemoteJobFS()
        try:
            res = core.process_one(
                f, make_pool(opt.pick.get('src') or ''), opt, dry=False,
                report=lambda stage, info, p=f: JOB.emit('stage', file=p,
                                                         stage=stage, info=info))
        except Exception as e:
            return self._json({'error': f'处理失败：{e}'}, 500)
        finally:
            if remote:
                core.REMOTE_FS = prev_fs
        if res.get('status') == 'fail':
            return self._json({'ok': False, 'error': res.get('msg') or '生成失败'})
        old = JOB.by_file.get(f) or {}
        res['video_dur'] = res.get('video_dur') or old.get('video_dur') or 0
        patch_row(res)
        return self._json({'ok': True, 'row': res})

    def _prepare(self, body):
        """只回报「怎么放」和时长，不生成任何文件。"""
        rawf = (body.get('file') or '').strip()
        if is_remote_path(rawf):
            lib, rel = parse_vpath(rawf)
            if not lib or not rel or not rel.lower().endswith(core.VIDEO_EXT):
                return self._json({'error': '视频不存在或挂载已移除'}, 400)
            entry = r_peek_entry(lib, rel)
            if not entry or entry.get('is_dir'):
                return self._json({'error': '视频不存在'}, 404)
            want_enc = (body.get('mode') or '').lower() == 'encode'
            sel = _tc_sel(body.get('q'), body.get('br'))
            is_inline_ext = rel.lower().endswith(INLINE_EXT) and not want_enc and not sel
            if is_inline_ext and not DESKTOP:
                return self._json({'ok': True, 'inline': True})
            if sel:
                # 手动转码：不读远程文件头（外网慢时这一步会卡），直接回报可转码
                info = {'dur': 0.0, 'vcodec': '', 'acodec': '', 'pix': '', 'h': 0}
            else:
                try:
                    info = probe_media_remote(lib, rel, rawf)
                except RemoteError as e:
                    return self._json({'error': '读取远程视频信息失败：' + str(e)}, 502)
            if is_inline_ext and _inline_ok(info):
                return self._json({'ok': True, 'inline': True})
            mode = 'encode' if (want_enc or sel) else _pick_mode(info)
            out = {'ok': True, 'inline': False, 'mode': mode,
                   'dur': round(info['dur'] or 0, 2),
                   'vcodec': info['vcodec'], 'acodec': info['acodec']}
            if sel:
                out['tc'] = sel[0]
                out['tc_br'] = sel[1]
                out['tc_hw'] = tc_info().get('enc') or 'x264'
            return self._json(out)
        f = safe_path(rawf)
        if not f or not os.path.isfile(f) or not f.lower().endswith(core.VIDEO_EXT):
            return self._json({'error': '视频不存在或不在挂载目录里'}, 400)
        want_enc = (body.get('mode') or '').lower() == 'encode'
        sel = _tc_sel(body.get('q'), body.get('br'))
        is_inline_ext = f.lower().endswith(INLINE_EXT) and not want_enc and not sel
        if is_inline_ext and not DESKTOP:
            return self._json({'ok': True, 'inline': True})
        if sel:
            # 手动转码：不需要读文件头（探测大文件/网络盘可能很慢），立刻回报
            info = {'dur': 0.0, 'vcodec': '', 'acodec': '', 'pix': '', 'h': 0}
        else:
            info = probe_media(f)
        if is_inline_ext and _inline_ok(info):
            return self._json({'ok': True, 'inline': True})
        mode = 'encode' if (want_enc or sel) else _pick_mode(info)
        out = {'ok': True, 'inline': False, 'mode': mode,
               'dur': round(info['dur'] or 0, 2),
               'vcodec': info['vcodec'], 'acodec': info['acodec']}
        if sel:
            out['tc'] = sel[0]
            out['tc_br'] = sel[1]
            out['tc_hw'] = tc_info().get('enc') or 'x264'
        return self._json(out)

    def _preview_stream(self, q):
        """把 AVI/MKV/TS 边解封装/转码边推给浏览器；不落地任何文件。"""
        rawf = (q.get('file') or [''])[0]
        remote_stream = is_remote_path(rawf)
        input_src = None
        if remote_stream:
            lib, rel = parse_vpath(rawf)
            if not lib or not rel or not rel.lower().endswith(core.VIDEO_EXT):
                return self._json({'error': '视频不存在'}, 404)
            entry = r_peek_entry(lib, rel)
            if not entry or entry.get('is_dir'):
                return self._json({'error': '视频不存在'}, 404)
            input_src = _loopback_url(rawf)
        else:
            f = safe_path(rawf)
            if not f or not os.path.isfile(f) or not f.lower().endswith(core.VIDEO_EXT):
                return self._json({'error': '视频不存在'}, 404)
            input_src = f
        sel = _tc_sel((q.get('q') or [''])[0], (q.get('br') or [''])[0])
        tc_spec = f'{sel[0]}:{sel[1]}' if sel else ''
        exe = tc_ffmpeg_exe() if sel else core.ffmpeg_exe()
        if not exe:
            return self._json({'error': '容器里没有 ffmpeg（imageio-ffmpeg 没装）'}, 500)
        try:
            start = max(0.0, float((q.get('start') or ['0'])[0] or 0))
        except (TypeError, ValueError):
            start = 0.0
        want = (q.get('mode') or [''])[0].lower()
        if sel:
            # 手动转码不需要源文件信息：跳过 probe，点了就立刻建转码进程，不在读文件头/等网络上卡住
            info = {'dur': 0.0, 'vcodec': '', 'acodec': '', 'pix': '', 'h': 0}
        elif remote_stream:
            try:
                info = probe_media_remote(lib, rel, rawf)
            except RemoteError as e:
                return self._json({'error': '读取远程视频信息失败：' + str(e)}, 502)
        else:
            info = probe_media(f)
        mode = 'encode' if (want == 'encode' or sel) else _pick_mode(info)
        tcinfo = tc_info() if sel else None
        sem = TC_SEM if sel else STREAM_SEM
        if not sem.acquire(blocking=False):
            msg = '同时在转码的视频太多了，稍后再试' if sel else '同时在预览的视频太多了，关掉一个再试'
            return self._json({'error': msg}, 429)
        p = None
        try:
            p = subprocess.Popen(
                stream_cmd(exe, input_src, info, mode, start,
                           input_seek=remote_stream or bool(sel),
                           quality=tc_spec or None, tc=tcinfo),
                stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                env=_tc_gpu_env() if sel else None,
                creationflags=getattr(core, 'NO_WINDOW', 0))
            self.send_response(200)
            self.send_header('Content-Type', 'video/mp4')
            self.send_header('Cache-Control', 'no-store')
            self.send_header('Transfer-Encoding', 'chunked')
            self.end_headers()
            while True:
                buf = p.stdout.read(65536)
                if not buf:
                    break
                self.wfile.write(b'%x\r\n' % len(buf) + buf + b'\r\n')
                self.wfile.flush()
            self.wfile.write(b'0\r\n\r\n')
            self.wfile.flush()
        except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError):
            self.close_connection = True        # 用户拖进度/关窗，正常
        except Exception:
            self.close_connection = True
        finally:
            if p is not None:
                try:
                    p.kill()
                except OSError:
                    pass
            sem.release()

    def _video(self, q):
        """MP4/MOV/WebM 直读（带 Range，能拖进度条）。远程文件按 Range 代理转发。"""
        rawf = (q.get('file') or [''])[0]
        if is_remote_path(rawf):
            return self._video_remote(rawf)
        f = safe_path(rawf)
        if not f or not os.path.isfile(f) or not f.lower().endswith(core.VIDEO_EXT):
            return self._json({'error': '视频不存在'}, 404)
        return self._send_media(f, mimetypes.guess_type(f)[0] or 'application/octet-stream')

    def _video_remote(self, vp):
        lib, rel = parse_vpath(vp)
        if not lib or not rel or not rel.lower().endswith(core.VIDEO_EXT):
            return self._json({'error': '视频不存在'}, 404)
        if self.command not in ('GET', 'HEAD'):
            return self._json({'error': 'method not allowed'}, 405)
        entry = r_peek_entry(lib, rel)
        if not entry or entry.get('is_dir'):
            return self._json({'error': '视频不存在'}, 404)
        size = int(entry.get('size') or 0)
        mtime = int(entry.get('mtime') or 0)
        if size <= 0:
            try:
                st = _remote_adapter(lib).stat(rel)
                size = int(st.get('size') or 0)
                mtime = mtime or int(st.get('mtime') or 0)
            except Exception:
                pass
        if size <= 0:
            return self._json({'error': '远程文件为空或读不到大小'}, 502)
        etag = '"r-%x-%x"' % (mtime, size)
        inm = self.headers.get('If-None-Match')
        if inm and etag in inm:
            self.send_response(304)
            self.send_header('ETag', etag)
            self.send_header('Cache-Control', 'private, max-age=7200')
            self.end_headers()
            return
        start, end, code = 0, size - 1, 200
        m = re.match(r'bytes=(\d*)-(\d*)', self.headers.get('Range') or '')
        if m:
            a, b = m.group(1), m.group(2)
            if a:
                start = int(a)
                end = int(b) if b else size - 1
            elif b:
                start = max(0, size - int(b))
            end = min(end, size - 1)
            if start > end or start >= size:
                self.send_response(416)
                self.send_header('Content-Range', 'bytes */%d' % size)
                self.send_header('Content-Length', '0')
                self.end_headers()
                return
            code = 206
        ctype = mimetypes.guess_type(rel)[0] or 'application/octet-stream'
        gen = None
        first = b''
        if self.command == 'GET':
            gen = _remote_adapter(lib).iter_range(rel, start, end)
            try:
                first = next(gen)
            except StopIteration:
                first = b''
            except RemoteError as e:
                return self._json({'error': str(e)}, 502)
            except Exception as e:
                return self._json({'error': '读取远程视频失败：' + str(e)[:120]}, 502)
        self.send_response(code)
        self.send_header('Content-Type', ctype)
        self.send_header('Accept-Ranges', 'bytes')
        self.send_header('ETag', etag)
        if mtime:
            self.send_header('Last-Modified', self.date_time_string(mtime))
        self.send_header('Cache-Control', 'private, max-age=7200')
        self.send_header('Content-Length', str(end - start + 1))
        if code == 206:
            self.send_header('Content-Range', 'bytes %d-%d/%d' % (start, end, size))
        self.end_headers()
        if not gen:
            return
        try:
            if first:
                self.wfile.write(first)
            for chunk in gen:
                self.wfile.write(chunk)
        except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError):
            self.close_connection = True
        except Exception:
            self.close_connection = True
        finally:
            try:
                gen.close()
            except Exception:
                pass

    def _send_media(self, f, ctype):
        """直读原片。带 ETag/Last-Modified，让浏览器自己缓存已下载的片段。"""
        try:
            st = os.stat(f)
        except OSError:
            return self._json({'error': '视频不存在'}, 404)
        size = st.st_size
        etag = '"%x-%x"' % (int(st.st_mtime), size)
        lastmod = self.date_time_string(int(st.st_mtime))
        inm = self.headers.get('If-None-Match')
        if inm and etag in inm:
            self.send_response(304)
            self.send_header('ETag', etag)
            self.send_header('Cache-Control', 'private, max-age=7200')
            self.end_headers()
            return
        start, end, code = 0, size - 1, 200
        m = re.match(r'bytes=(\d*)-(\d*)', self.headers.get('Range') or '')
        if m:
            a, b = m.group(1), m.group(2)
            if a:
                start = int(a)
                end = int(b) if b else size - 1
            elif b:
                start = max(0, size - int(b))
            end = min(end, size - 1)
            if start > end or start >= size:
                self.send_response(416)
                self.send_header('Content-Range', f'bytes */{size}')
                self.send_header('Content-Length', '0')
                self.end_headers()
                return
            code = 206
        self.send_response(code)
        self.send_header('Content-Type', ctype)
        self.send_header('Accept-Ranges', 'bytes')
        self.send_header('ETag', etag)
        self.send_header('Last-Modified', lastmod)
        self.send_header('Cache-Control', 'private, max-age=7200')
        self.send_header('Content-Length', str(end - start + 1))
        if code == 206:
            self.send_header('Content-Range', f'bytes {start}-{end}/{size}')
        self.end_headers()
        if self.command == 'HEAD':
            return
        try:
            with open(f, 'rb') as fh:
                fh.seek(start)
                left = end - start + 1
                while left > 0:
                    chunk = fh.read(min(262144, left))
                    if not chunk:
                        break
                    self.wfile.write(chunk)
                    left -= len(chunk)
        except (BrokenPipeError, ConnectionResetError):
            pass

    # --- SSE ---
    def _stream(self, since):
        # 断线重连时浏览器会带 Last-Event-ID，用它续上，避免重复刷日志
        last_id = self.headers.get('Last-Event-ID')
        if last_id and last_id.isdigit():
            since = max(since, int(last_id))
        self.send_response(200)
        self.send_header('Content-Type', 'text/event-stream; charset=utf-8')
        self.send_header('Cache-Control', 'no-cache')
        self.send_header('X-Accel-Buffering', 'no')
        self.end_headers()
        last = since
        idle = 0
        try:
            while True:
                evs = JOB.since(last)
                if evs:
                    idle = 0
                    for e in evs:
                        last = e['seq']
                        payload = json.dumps(e, ensure_ascii=False)
                        self.wfile.write(f'id: {e["seq"]}\ndata: {payload}\n\n'.encode('utf-8'))
                    self.wfile.flush()
                else:
                    idle += 1
                    if idle % 30 == 0:                      # 每 15 秒发个心跳
                        self.wfile.write(b': ping\n\n')
                        self.wfile.flush()
                time.sleep(0.5)
        except (BrokenPipeError, ConnectionResetError, OSError):
            return


class Server(ThreadingHTTPServer):
    daemon_threads = True

    def handle_error(self, request, client_address):
        import sys
        exc = sys.exc_info()[1]
        if isinstance(exc, (ConnectionAbortedError, ConnectionResetError, BrokenPipeError)):
            return                                 # 浏览器关页面就断流，属正常
        super().handle_error(request, client_address)


def main():
    os.makedirs(ROOT, exist_ok=True) if os.name != 'nt' else None
    srv = Server(('0.0.0.0', PORT), Handler)

    def prewarm():
        try:
            for lib in load_libs():
                try:
                    names = [a['name'] for a in library_artists(lib)
                             if (a.get('name') or '').strip().lower() not in
                             ('其他', '其它', '其他歌手', '其它歌手', '杂项', '未分类', '未知',
                              'unknown', 'other', 'others', 'misc', '合集')]
                    warm_popularity(lib.get('id') or lib.get('path'), names)
                except Exception:
                    pass
        except Exception:
            pass

    threading.Thread(target=prewarm, daemon=True, name='pop-prewarm').start()
    threading.Thread(target=_tc_warm, daemon=True, name='tc-warm').start()
    print(f'MV 歌词字幕 Web 版 v{VERSION}  http://0.0.0.0:{PORT}  根目录 {ROOT}', flush=True)
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        pass


if __name__ == '__main__':
    main()
