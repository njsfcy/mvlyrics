# -*- coding: utf-8 -*-
"""MV 歌词字幕 · Windows 桌面版

把网页版（app.py + index.html）的全部功能原样装进一个桌面窗口：
- 启动时在本机随机端口跑 app.py 的内嵌 HTTP 服务，只监听 127.0.0.1；
- 用系统自带的 Microsoft Edge 以「应用窗口」模式（--app，无地址栏）显示界面；
  没有 Edge 时退回系统默认浏览器。
- 桌面模式下播放不依赖浏览器解码器：视频统一交给本机 ffmpeg 解封装/转码成
  通用格式（H.264 + AAC 的 fMP4），HEVC / 10bit / MKV / AVI / TS / DTS 等都能播；
  还可以调用本机默认播放器打开原文件（/api/desktop/open）。

不需要 Docker、不需要命令行参数，双击 exe 即用。

数据目录（默认 %APPDATA%\\MvLyrics，与网页版/容器互不影响）：
  settings.json / libraries.json / photo_cache / logs

用法：
  MvLyrics.exe [--root <曲库根目录>] [--data <数据目录>] [--port <端口>] [--debug]
"""
import os
import sys
import json
import time
import socket
import argparse
import subprocess
import threading
import webbrowser

APP_TITLE = 'MV 歌词字幕'
APP_ID = 'MvLyrics'

# 告诉 app.py 当前是桌面版：只绑 127.0.0.1、按真实编码决定播放方式、启用桌面专属接口
os.environ['MVS_DESKTOP'] = '1'


def _frozen():
    return bool(getattr(sys, 'frozen', False))


def _app_dir():
    """index.html / core.pyw / assets 所在目录（源码运行是项目目录，打包后是解包目录）。"""
    if _frozen():
        return getattr(sys, '_MEIPASS', os.path.dirname(sys.executable))
    return os.path.dirname(os.path.abspath(__file__))


# ---------------- 子进程模式：`MvLyrics.exe -m yt_dlp ...` ----------------
# core.pyw 用 [sys.executable, '-m', 'yt_dlp'] 调 yt-dlp；打包后 sys.executable 是本 exe，
# 所以这里把 `-m yt_dlp` 转交给内置的 yt-dlp（windowed 模式 stdout 默认是 None，要先接上管道）。
def _ensure_std_streams():
    if os.name != 'nt' or (sys.stdout is not None and sys.stderr is not None):
        return
    try:
        import ctypes
        import msvcrt
        k = ctypes.windll.kernel32
        k.GetStdHandle.restype = ctypes.c_void_p
        k.GetStdHandle.argtypes = [ctypes.c_int]
        for idx, name in ((-11, 'stdout'), (-12, 'stderr')):
            if getattr(sys, name) is None:
                h = k.GetStdHandle(idx)
                if h and h not in (0, ctypes.c_void_p(-1).value):
                    fd = msvcrt.open_osfhandle(int(h), os.O_WRONLY)
                    setattr(sys, name, os.fdopen(fd, 'w', encoding='utf-8', errors='replace', buffering=1))
    except Exception:
        pass


def _maybe_ytdlp(argv):
    if len(argv) >= 3 and argv[1] == '-m' and argv[2] == 'yt_dlp':
        _ensure_std_streams()
        import yt_dlp
        sys.exit(yt_dlp.main(argv[3:]) or 0)


# ---------------- 桌面环境 ----------------
def _data_dir(arg=None):
    if arg:
        return os.path.abspath(arg)
    env = os.environ.get('MVS_DESKTOP_DATA')
    if env:
        return os.path.abspath(env)
    if os.name == 'nt':
        base = os.environ.get('APPDATA') or os.path.join(os.path.expanduser('~'), 'AppData', 'Roaming')
        return os.path.join(base, APP_ID)
    return os.path.join(os.path.expanduser('~'), '.config', APP_ID)


def _local_dir():
    if os.name == 'nt':
        base = os.environ.get('LOCALAPPDATA') or os.environ.get('APPDATA') or os.path.expanduser('~')
        return os.path.join(base, APP_ID)
    return os.path.join(os.path.expanduser('~'), '.cache', APP_ID)


def _setup_log(data):
    """windowed 模式没有控制台：把 stdout / stderr 记到数据目录的 logs/desktop.log。"""
    try:
        ld = os.path.join(data, 'logs')
        os.makedirs(ld, exist_ok=True)
        f = open(os.path.join(ld, 'desktop.log'), 'a', encoding='utf-8', errors='replace', buffering=1)
        if sys.stdout is None:
            sys.stdout = f
        if sys.stderr is None:
            sys.stderr = f
    except Exception:
        pass


def _msgbox(text, title=APP_TITLE, icon=0x40):
    try:
        import ctypes
        u = ctypes.windll.user32
        u.MessageBoxW.argtypes = [ctypes.c_void_p, ctypes.c_wchar_p, ctypes.c_wchar_p, ctypes.c_uint]
        u.MessageBoxW.restype = ctypes.c_int
        u.MessageBoxW(None, text, title, icon)
    except Exception:
        try:
            print(text)
        except Exception:
            pass


_mutex = None


def _single_instance():
    """同一用户只允许开一个桌面窗口；已在运行则返回 False。"""
    global _mutex
    if os.name != 'nt':
        return True
    try:
        import ctypes
        k = ctypes.windll.kernel32
        k.CreateMutexW.restype = ctypes.c_void_p
        k.CreateMutexW.argtypes = [ctypes.c_void_p, ctypes.c_bool, ctypes.c_wchar_p]
        _mutex = k.CreateMutexW(None, False, 'Local\\MvLyricsDesktop')
        return k.GetLastError() != 183          # ERROR_ALREADY_EXISTS
    except Exception:
        return True


def _find_edge():
    if os.name != 'nt':
        return ''
    for env in ('ProgramFiles(x86)', 'ProgramFiles', 'LOCALAPPDATA'):
        base = os.environ.get(env)
        if not base:
            continue
        p = os.path.join(base, r'Microsoft\Edge\Application\msedge.exe')
        if os.path.exists(p):
            return p
    return ''


def _free_port():
    try:
        s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        s.bind(('127.0.0.1', 0))
        p = s.getsockname()[1]
        s.close()
        return p
    except OSError:
        return 20000


def _patch_dir_listing(app):
    """Windows 桌面版：目录浏览在盘符根（如 C:\\）把其它盘符也列在顶部，方便切 D:\\、E:\\。"""
    if os.name != 'nt':
        return
    orig = app.dir_listing

    def dir_listing_win(path):
        r = orig(path)
        try:
            p = os.path.abspath(path)
            if os.path.dirname(p).lower() == p.lower():
                items = r.get('items') or []
                have = {os.path.abspath(it['path']).lower() for it in items if it.get('type') == 'dir'}
                drives = []
                for ch in 'ABCDEFGHIJKLMNOPQRSTUVWXYZ':
                    d = ch + ':\\'
                    if os.path.exists(d) and d.lower() not in have:
                        try:
                            nvid = sum(1 for f in os.listdir(d) if f.lower().endswith(app.core.VIDEO_EXT))
                        except OSError:
                            nvid = 0
                        drives.append({'name': d, 'path': d, 'type': 'dir', 'videos': nvid})
                if drives:
                    r['items'] = drives + items
        except Exception:
            pass
        return r

    app.dir_listing = dir_listing_win


_PREWARM_SKIP = ('其他', '其它', '其他歌手', '其它歌手', '杂项', '未分类', '未知',
                 'unknown', 'other', 'others', 'misc', '合集')


def _prewarm(app):
    """后台预热歌手热度（和网页版 main() 里做的一样）。"""
    try:
        for lib in app.load_libs():
            try:
                names = [a['name'] for a in app.library_artists(lib)
                         if (a.get('name') or '').strip().lower() not in _PREWARM_SKIP]
                app.warm_popularity(lib.get('id') or lib.get('path'), names)
            except Exception:
                pass
    except Exception:
        pass


def _parse_args(argv=None):
    ap = argparse.ArgumentParser(prog='MvLyrics', add_help=True)
    ap.add_argument('--root', default=None, help='本地曲库根目录（「浏览…」的起点，默认 C:\\）')
    ap.add_argument('--data', default=None, help='数据目录（默认 %%APPDATA%%\\MvLyrics）')
    ap.add_argument('--port', type=int, default=0, help='内嵌服务端口（默认随机空闲端口，只监听 127.0.0.1）')
    ap.add_argument('--browser', action='store_true', help='不用 Edge 应用窗口，改用系统默认浏览器打开')
    ap.add_argument('--selftest', default=None, help='自动化自检：结果写到这个 JSON 文件后退出（不开窗口）')
    ap.add_argument('--multi', action='store_true', help='允许多开（调试用）')
    ap.add_argument('--print-url', action='store_true', help='把服务地址打印到 stdout（调试用）')
    args, _unknown = ap.parse_known_args(argv)
    return args


def main(argv=None):
    argv = sys.argv if argv is None else argv
    _maybe_ytdlp(argv)
    args = _parse_args(argv[1:])

    data = _data_dir(args.data)
    os.makedirs(data, exist_ok=True)
    _setup_log(data)

    if os.name == 'nt' and not args.selftest and not args.multi:
        if not _single_instance():
            _msgbox('MV 歌词字幕已经在运行，请切换到已打开的窗口。')
            return 0

    root = args.root or os.environ.get('MVS_ROOT') or ('C:\\' if os.name == 'nt' else os.path.expanduser('~'))
    photo_dir = os.path.join(data, 'photo_cache')
    local = _local_dir()
    preview_dir = os.path.join(local, 'preview')
    for d in (photo_dir, preview_dir, local):
        try:
            os.makedirs(d, exist_ok=True)
        except OSError:
            pass
    os.environ['MVS_ROOT'] = root
    os.environ.setdefault('MVS_CONFIG', os.path.join(data, 'settings.json'))
    os.environ.setdefault('MVS_LIBS', os.path.join(data, 'libraries.json'))
    os.environ.setdefault('MVS_PHOTOS', photo_dir)
    os.environ.setdefault('MVS_PREVIEW_DIR', preview_dir)

    port = args.port or _free_port()
    os.environ['MVS_PORT'] = str(port)

    app_dir = _app_dir()
    if app_dir not in sys.path:
        sys.path.insert(0, app_dir)

    import app                                                    # 网页版后端（含全部接口）
    app.PORT = port
    _patch_dir_listing(app)

    # 内嵌服务：只绑 127.0.0.1，不暴露到局域网
    srv = None
    last_err = None
    for _ in range(8):
        try:
            srv = app.Server(('127.0.0.1', port), app.Handler)
            break
        except OSError as e:
            last_err = e
            if args.port:
                break
            port = _free_port()
            app.PORT = port
    if srv is None:
        msg = f'内嵌服务启动失败（端口 {port}）：{last_err}'
        if args.selftest:
            open(args.selftest, 'w', encoding='utf-8').write(json.dumps({'ok': False, 'error': msg}, ensure_ascii=False))
            return 1
        _msgbox(msg)
        return 1
    app.PORT = srv.server_address[1]
    url = f'http://127.0.0.1:{app.PORT}/'
    threading.Thread(target=srv.serve_forever, name='mvlyrics-http', daemon=True).start()
    threading.Thread(target=_prewarm, args=(app,), name='mvlyrics-prewarm', daemon=True).start()
    if args.print_url:
        print(f'MvLyrics desktop v{app.VERSION}  {url}', flush=True)

    try:
        if args.selftest:
            return _selftest(app, url, args.selftest)
        if args.browser:
            webbrowser.open(url)
            _msgbox(f'已用默认浏览器打开：\n{url}\n\n关闭这个提示后桌面服务会继续运行，直到本程序退出。', icon=0x40)
            return 0
        return _run_edge_app(url, data)
    finally:
        try:
            srv.shutdown()
        except Exception:
            pass


# ---------------- Edge 应用窗口 ----------------
def _run_edge_app(url, data):
    exe = _find_edge()
    if not exe:
        webbrowser.open(url)
        _msgbox('没有找到 Microsoft Edge，已改用默认浏览器打开。\n建议安装 Edge 以获得独立窗口体验。', icon=0x30)
        return 0
    prof = os.path.join(_local_dir(), 'edge-app')
    try:
        os.makedirs(prof, exist_ok=True)
    except OSError:
        pass
    cmd = [exe, f'--app={url}', f'--user-data-dir={prof}',
           '--window-size=1480,920', '--no-first-run', '--no-default-browser-check']
    print(f'[desktop] Edge app: {url}', flush=True)
    try:
        p = subprocess.Popen(cmd)
    except Exception as e:
        print(f'[desktop] Edge 启动失败：{e}', flush=True)
        webbrowser.open(url)
        return 0
    try:
        p.wait()
    except KeyboardInterrupt:
        pass
    finally:
        try:
            if p.poll() is None:
                p.terminate()
        except Exception:
            pass
    return 0


# ---------------- 自动化自检（不开窗口，只查服务与本地能力） ----------------
def _selftest(app, url, out_path):
    import urllib.request
    rep = {'ok': False, 'url': url, 'version': getattr(app, 'VERSION', ''), 'desktop': True}
    try:
        def get_json(p):
            with urllib.request.urlopen(url.rstrip('/') + p, timeout=15) as r:
                return json.loads(r.read().decode('utf-8'))

        st = get_json('/api/state')
        rep['state'] = {k: st.get(k) for k in ('version', 'root', 'desktop', 'running')}
        html = urllib.request.urlopen(url, timeout=15).read().decode('utf-8', 'ignore')
        rep['html_ok'] = ('btnLib' in html and 'pOpenExt' in html and 'tOpenExt' in html)
        rep['libs'] = get_json('/api/libs').get('ok')

        # 本地能力
        try:
            rep['ffmpeg'] = app.core.ffmpeg_exe() or ''
            rep['ffmpeg_ok'] = bool(rep['ffmpeg'] and os.path.exists(rep['ffmpeg']))
        except Exception as e:
            rep['ffmpeg_ok'] = False
            rep['ffmpeg_err'] = f'{type(e).__name__}: {e}'
        try:
            info = app.core.ytdlp_info()
            rep['ytdlp'] = {'ready': bool(info.get('ready')), 'ver': info.get('ver'), 'err': info.get('err')}
        except Exception as e:
            rep['ytdlp'] = {'ready': False, 'err': f'{type(e).__name__}: {e}'}
        try:
            import smbclient                                     # noqa: F401
            rep['smbclient'] = True
        except Exception as e:
            rep['smbclient'] = f'{type(e).__name__}: {e}'

        # 盘符列表（Windows）：C:\ 的目录项里应出现其它盘
        try:
            r = get_json('/api/browse?path=' + urllib.request.quote('C:\\'))
            names = [it['name'] for it in r.get('items', [])[:8]]
            rep['drive_listing'] = names
        except Exception as e:
            rep['drive_listing'] = f'ERR {e}'

        # 桌面解码策略：HEVC MP4 必须走转码/解封装，H.264 MP4 可直接播
        files = {}
        try:
            files = json.loads(os.environ.get('MVS_SELFTEST_MEDIA') or '{}')
        except Exception:
            files = {}
        for name, path in files.items():
            try:
                req = urllib.request.Request(url.rstrip('/') + '/api/prepare',
                                             data=json.dumps({'file': path}).encode(),
                                             headers={'Content-Type': 'application/json'})
                r = json.loads(urllib.request.urlopen(req, timeout=30).read().decode('utf-8'))
                rep.setdefault('prepare', {})[name] = {k: r.get(k) for k in ('ok', 'inline', 'mode', 'vcodec', 'acodec', 'error')}
            except Exception as e:
                rep.setdefault('prepare', {})[name] = f'ERR {e}'

        rep['ok'] = bool(rep.get('state', {}).get('desktop') and rep.get('html_ok') and rep.get('ffmpeg_ok')
                         and rep.get('ytdlp', {}).get('ready') and rep.get('smbclient') is True)
    except Exception as e:
        import traceback
        rep['error'] = f'{type(e).__name__}: {e}'
        rep['trace'] = traceback.format_exc()[-800:]
    try:
        open(out_path, 'w', encoding='utf-8').write(json.dumps(rep, ensure_ascii=False, indent=1))
    except Exception:
        pass
    return 0 if rep.get('ok') else 1


if __name__ == '__main__':
    rc = main()
    try:
        sys.stdout.flush()
        sys.stderr.flush()
    except Exception:
        pass
    # 窗口已关闭：服务线程和任务线程都是 daemon，直接退出
    os._exit(rc or 0)
