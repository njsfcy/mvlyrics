# -*- coding: utf-8 -*-
"""
MV 歌词字幕自动下载工具  v2.0
=================================================================
给 MV 批量配「带中文翻译」的歌词字幕，自动命名为 <视频文件名>.srt。

流程：扫描视频 → 解析歌手/歌名 → 网易云搜索匹配 → 取原文歌词 + 中文翻译
      → 生成 SRT（开头写明来源）→ 写入视频同目录

时间轴说明：
  歌词时间轴来自唱片版，MV 若带片头（很常见，约 3 秒）会整体偏早。
  程序会读取 MV 音频，检测「正片起点」和「MV 比歌曲多出的时长」，
  给出建议偏移并按需写入；界面上可直接对单个/整个文件夹一键平移。

命令行：
  python "MV歌词字幕自动下载.pyw" --cli "D:\\MV\\aespa" --mode bi --dry
=================================================================
"""
import os
import re
import csv
import sys
import json
import time
import queue
import shutil
import threading
import subprocess
import tempfile
import unicodedata
import traceback
from concurrent.futures import ThreadPoolExecutor

import requests

VIDEO_EXT = ('.mp4', '.mkv', '.ts', '.avi', '.webm', '.mov', '.flv',
             '.m2ts', '.mpg', '.m4v', '.wmv')
UA = ('Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 '
      '(KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36')
SCORE_ACCEPT, SCORE_MAYBE = 70, 45
NO_WINDOW = 0x08000000 if os.name == 'nt' else 0     # 调 ffmpeg 时不弹黑窗口

# 出网代理：环境变量 MVS_PROXY，或由网页端写入（形如 http://192.168.1.49:7890）
PROXY = (os.environ.get('MVS_PROXY') or '').strip()


def set_proxy(url):
    """设置出网代理，传空串表示直连；返回规范化后的值。"""
    global PROXY
    url = (url or '').strip().rstrip('/')
    if url and '://' not in url:
        url = 'http://' + url
    PROXY = url
    return PROXY


def proxies():
    p = PROXY.strip()
    return {'http': p, 'https': p} if p else None

BAD_WORD = re.compile(
    r'(?:\blive\b|inst\.?$|instrumental|remix|伴奏|纯音乐|钢琴|cover|翻唱|\bmr\b|'
    r'sped\s*up|slowed|\b8d\b|dj版|抖音|铃声|片段|demo|tutorial|教程|'
    r'tribute|karaoke|カラオケ|orchestra|music\s*box|オルゴール|八音盒|演奏|piano|bgm)', re.I)

# 网易云「纯音乐」占位歌词的特征（拿到歌词后还要再验一遍）
INSTR_LRC = re.compile(
    r'(?:纯音乐|纯音樂|请欣赏|請欣賞|没有填词|沒有填詞|此歌曲为|此歌曲為|'
    r'无歌词|無歌詞|instrumental)', re.I)

# ---------------- 文件名解析 ----------------
DATE_PREFIX = re.compile(r'^\s*(?:\d{6,8}|\d{4}[.\-/]\d{1,2}[.\-/]\d{1,2})\s+')
BRACKET = re.compile(r'[\(\[][^\)\]]*[\)\]]')
_Q_LOOSE = (
    # 站点名不再当画质标签删：Genie / Melon / Bugs 本身就是歌名（如少女时代《Genie》、
    # 《Bugs》），带括号时本来就会被整段丢掉，留在这里只会把正名清空。
    r'gom\s*tv|gomtv|vimeo|youtube|naver|mtv|sbs|mbc|kbs|jtbc|mnet|'
    r'uhd|4k|8k|2160p?|1440p?|1080[pi]?|720p?|576p?|480p?|hdr(?:10)?|dolby\s*vision|'
    r'web[\s-]?dl|webrip|blu-?ray|bdrip|hdtv|prores|remux|hi10p|fullhd|'
    r'\d{3,4}\s*[x*]\s*\d{3,4}|\d{3,4}i')
# 短编码必须带词边界，否则 Middle 里的 "dd"、"Macarena" 里的 "aac" 会被误删
_Q_TIGHT = (
    r'ddp?\d?|ac-?3|dts(?:[-\s]?hd|:?x)?|truehd|atmos|hevc|h\.?\s*26[45]|x\.?\s*26[45]|'
    r'avc|aac|flac|mp3|opus|pcm|xvid|divx|10bit|8bit|fhd|dv')
QUALITY = re.compile(
    r'(?:' + _Q_LOOSE + r'|(?<![A-Za-z0-9])(?:' + _Q_TIGHT + r')(?![A-Za-z0-9]))', re.I)
TITLE_NOISE = re.compile(
    r'(?:\b(?:music\s*video|m/v|official\s*(?:music\s*)?video|official\s*mv|mv|'
    r'lyric\s*video|color\s*coded|han\s*[/|]\s*rom|rom\s*[/|]\s*eng|'
    r'performance\s*ver\.?|dance\s*practice|choreography|teaser|trailer|'
    r'full\s*vision|passthrough)\b|'
    r'官方(?:版|mv|视频)?|高清|超清|完整版|正式版|中文字幕|中字|字幕|音悦台|'
    r'自制|搬运|转载|修复版|重制版|精彩片段|精彩集锦|花絮|现场版|友情出演|客串出演)', re.I)
# 资源组名（…-PTerMV）、结尾年份、纯符号括号
RELEASE_GROUP = re.compile(r'-[A-Za-z0-9]{2,}$')
YEAR_TAIL = re.compile(r'[\s\-_.·]*[\(\[]?(?:19|20)\d{2}[\)\]]?\s*$')
FULL_BRACKET = re.compile(r'[【\[（(][^】\]）)]*[】\]）)]')
CJK = re.compile(r'[\u3400-\u9fff\u3040-\u30ff\uac00-\ud7af]')
# 节目/平台前缀：这些不算歌手
NOISE_PREFIX = re.compile(
    r'^(?:venta\s*x|1thek|m2|stone\s*music|bugs!?|melon|genie|sbs|mbc|kbs|jtbc|mnet|arirang|'
    r'dingo(?:\s*music)?|the\s*show|show\s*music\s*core|m\s*countdown|it\'?s\s*live|'
    r'simply\s*kpop|kbs\s*kpop|mbc\s*kpop|sbs\s*kpop|music\s*bank|inkigayo)\b', re.I)
VER_TAIL = re.compile(
    r'[\s\-–—]*[\(\[]?\s*(?:japanese|korean|chinese|english|eng|jpn|kor)\s*ver\.?\s*[\)\]]?[\s\-–—]*', re.I)
RELEASE_DOTS = re.compile(
    r'\.(?:1080p|720p|2160p|1440p|480p|4k|web[\s-]?dl|webrip|bluray|bdrip|hdtv|'
    r'h26[45]|x26[45]|aac|flac|mp3|prores|pcm|dts|avc)', re.I)


def nfkc(s):
    return unicodedata.normalize('NFKC', s or '')


def tidy(s, drop_brackets=True):
    if drop_brackets:
        s = FULL_BRACKET.sub(' ', s)             # 括号内容按噪声丢掉（ASCII / 全角都算）
    else:
        s = re.sub(r'[【\[（(\)\]）】]', ' ', s)  # 只去括号符号，内容留着（(G)I-DLE）
    s = re.sub(r'[《》「」〈〉]', ' ', s)          # 书名号只去符号，保留曲名
    return re.sub(r'\s+', ' ', s).strip(' -_.·|,;/、\'"“”‘’')


def _strip_group(s):
    """摘掉结尾的资源组（…AAC-PTerMV、…x264-GROUP）。前面有画质/编码标记才认，
    避免把 Alcohol-Free、(G)I-DLE 这种正常的连字符词当成资源组。"""
    m = re.search(r'^(.*\S)-([A-Za-z0-9]{2,})$', s)
    if m and QUALITY.search(m.group(1)):
        return m.group(1)
    return s


def _clean(s, group=True):
    s = QUALITY.sub(' ', s)
    s = TITLE_NOISE.sub(' ', s)
    s = VER_TAIL.sub(' ', s)
    if group:
        s = _strip_group(s.strip())
    s = YEAR_TAIL.sub(' ', s)
    return tidy(s)


def _clean_artist(a):
    a = re.sub(r'[\(（][^)）]*[\uac00-\ud7af\u3040-\u30ff][^)）]*[\)）]?', ' ', a)
    a = tidy(a, drop_brackets=False)
    for _ in range(3):                           # 去掉「VENTA X」「'THE SHOW'」这类叠前缀
        a = NOISE_PREFIX.sub(' ', a).strip(' -–—\'"“”‘’')
        a = a.strip()
    return _clean(a, group=False)


def parse_media_name(path):
    """把文件名拆成 (歌手, 歌名)。

    认这些写法：`歌手 - 歌名`、`歌手.-.歌名.1080p.WEB-DL`（PT 站）、`歌手 歌名`、`歌名 歌手`、
    `【站点】歌手-歌名`、`歌手 - 中文名  英文名 - 拼音 年份`、`[歌名].歌手 - 歌名` 等。
    拆分把握不大时 artist 留空、歌名保留整串，交给检索与打分去认。
    """
    base = os.path.splitext(os.path.basename(path))[0]
    base = DATE_PREFIX.sub('', nfkc(base)).strip()
    base = re.sub(r'[_＿]+', ' ', base)

    # 1) 开头站点/画质标签：【TG·CH】、[180 VR]、[8K S3D]、[MV]
    m = re.match(r'^[【\[]([^】\]]{1,24})[】\]]\s*(.+)$', base)
    if m and (not CJK.search(m.group(1)) or QUALITY.search(m.group(1))
              or TITLE_NOISE.search(m.group(1))):
        base = m.group(2)

    # 2) 开头方括号里是「中文歌手 - 中文歌名」：比后面的英文名/拼音更准，直接用
    m = re.match(r'^[\[【]([^\]】]{2,60}?)\s+[-–—]\s+([^\]】]{1,60}?)[\]】]', base)
    if m and CJK.search(m.group(1)) and CJK.search(m.group(2)):
        a, t = _clean_artist(m.group(1)), _clean(m.group(2))
        if a and t:
            return a, t

    # 2b) 其余方括号前缀（站点/画质/英文别名）照旧丢掉，后半段继续解析
    m = re.match(r'^[\[【]([^\]】]{2,60}?)\s+[-–—]\s+([^\]】]{1,60}?)[\]】]\s*[.。]?\s*(.+)$', base)
    if m:
        base = m.group(3)

    # 3) PT 站把分隔符写成点：Artist.-.Title.1080p.WEB-DL / Title.2022.2160p
    if RELEASE_DOTS.search(base):
        base = base.replace('.', ' ')
    # 4) 双语 PT 命名「歌手 - 中文名  英文名 - 拼音 年份」：前半已经完整，后半只留噪声
    if re.search(r'\s{2,}', base):
        left = re.split(r'\s{2,}', base)[0].strip()
        if ' - ' in left:
            base = left
    base = re.sub(r'\s+', ' ', base).strip()
    base = _strip_group(base)                              # 先摘掉 -PTerMV 这类资源组

    artist, title = '', base
    m = re.match(r'^(.+?)\s+[-–—]\s+(.+)$', base)                       # 歌手 - 歌名
    if not m:                                                          # 歌手 '歌名' / 歌手(韩文) ‘歌名’
        m = re.match(r'^(.+?)\s*[\)\]\s]\s*[‘’\'"”](.+?)[‘’\'"”]', base)
    if not m:                                                          # 中文紧贴横线：周杰伦-算什么男人
        m = re.match(r'^([^-–—]{2,40}?)[-–—]\s*(.{2,90})$', base)
        if m and not CJK.search(m.group(1)):
            m = None
    if m:
        a, t = m.group(1).strip(), m.group(2).strip()
        if NOISE_PREFIX.search(a) and ' - ' in t:      # VENTA X -'THE SHOW' MAMAMOO - 歌名
            a, t = re.split(r'\s+-\s+', t)[-2:]
        t = re.split(r'\s{2,}', t)[0].strip() or t     # 双语 PT 命名只留正名
        artist, title = _clean_artist(a), _clean(t)
    else:
        title = _clean(base)
    if artist and not title:
        artist, title = '', artist
    return artist, title


def sim_key(s):
    s = nfkc(s).lower()
    s = re.sub(r'\s*(?:feat\.?|ft\.?|with)\s+.*$', '', s)
    return re.sub(r'[^0-9a-z\u4e00-\u9fff\uac00-\ud7af\u3040-\u30ff]+', '', s)


# ---------------- 网易云 ----------------
class NetEase:
    ENDPOINTS = ('https://music.163.com/api/cloudsearch/pc',
                 'https://music.163.com/api/search/get',
                 'https://music.163.com/api/search/get/web')

    def __init__(self):
        self.s = requests.Session()
        self.s.headers.update({'User-Agent': UA, 'Referer': 'https://music.163.com/'})
        px = proxies()
        if px:
            self.s.proxies.update(px)
        self.lock = threading.Lock()
        self.last = 0.0
        self.gap = 0.25

    def _pace(self):
        with self.lock:
            d = time_gap = self.gap - (time_now() - self.last)
            self.last = time_now()
        if d > 0:
            import time as _t
            _t.sleep(d)

    def search(self, keyword, limit=12):
        import time as _t
        for attempt in range(3):
            self._pace()
            for url in self.ENDPOINTS:
                try:
                    r = self.s.get(url, params={'s': keyword, 'type': 1,
                                                'limit': limit, 'offset': 0}, timeout=10)
                    if r.status_code != 200:
                        continue
                    songs = (r.json().get('result') or {}).get('songs') or []
                    if songs:
                        return [self._norm(x) for x in songs]
                except Exception:
                    continue
            _t.sleep(1.0 + attempt * 1.2)
        return []

    @staticmethod
    def _norm(x):
        arts = x.get('artists') or x.get('ar') or []
        alb = x.get('album') or x.get('al') or {}
        dur = x.get('duration') or x.get('dt') or 0
        dur = dur / 1000.0 if dur > 10000 else float(dur or 0)
        return {'id': x.get('id'), 'name': x.get('name') or '',
                'artists': [a.get('name') or '' for a in arts],
                'album': alb.get('name') or '', 'duration': dur}

    def lyric(self, sid):
        import time as _t
        if isinstance(sid, dict):
            sid = sid.get('id')
        for _ in range(2):
            self._pace()
            try:
                d = self.s.get('https://music.163.com/api/song/lyric',
                               params={'id': sid, 'lv': -1, 'kv': -1, 'tv': -1},
                               timeout=10).json()
                lrc = ((d.get('lrc') or {}).get('lyric') or '').strip()
                tl = ((d.get('tlyric') or {}).get('lyric') or '').strip()
                return lrc, tl
            except Exception:
                _t.sleep(0.8)
        return '', ''


class QQMusic:
    """QQ 音乐：曲库比网易云更全（韩团、华语尤明显）。

    2026-12 起 QQ 改了匿名搜索策略，原来两条路都断了：
      · u.y.qq.com/musicu.fcg 的 DoSearchForQQMusicDesktop 返 code 0，但 song.list 恒为空；
      · c.y.qq.com/soso/client_search_cp 直接 subcode -10003「query error」。
    现在匿名可用的是 shc.y.qq.com 的 search_for_qq_cp（H5 搜索，字段同老接口），
    再退 splcloud/smartbox_new 联想词；歌词走 musicu 的 GetPlayLyricInfo（一直正常）。
    """
    MUSICU = 'https://u.y.qq.com/cgi-bin/musicu.fcg'
    SHC = 'https://shc.y.qq.com/soso/fcgi-bin/search_for_qq_cp'
    SEARCH = 'https://c.y.qq.com/soso/fcgi-bin/client_search_cp'
    SMARTBOX = 'https://c.y.qq.com/splcloud/fcgi-bin/smartbox_new.fcg'
    LYRIC = 'https://c.y.qq.com/lyric/fcgi-bin/fcg_query_lyric_new.fcg'

    def __init__(self):
        self.s = requests.Session()
        self.s.headers.update({'User-Agent': UA, 'Referer': 'https://y.qq.com/'})
        px = proxies()
        if px:
            self.s.proxies.update(px)
        self.lock = threading.Lock()
        self.last = 0.0

    def _pace(self, gap=0.2):
        import time as _t
        with self.lock:
            wait = gap - (_t.time() - self.last)
            self.last = _t.time()
        if wait > 0:
            _t.sleep(wait)

    @staticmethod
    def _txt(v):
        """新接口的 lyric/trans/roma 是 base64，偶尔给明文；统一成纯文本。"""
        from html import unescape
        if not v:
            return ''
        v = str(v).strip()
        if not v.startswith('['):
            try:
                import base64
                v = base64.b64decode(v + '=' * (-len(v) % 4)).decode('utf-8', 'ignore')
            except Exception:
                pass
        return unescape(v).strip()

    def _search_new(self, keyword, limit):
        body = {'comm': {'ct': '19', 'cv': '1859', 'uin': '0'},
                'req': {'method': 'DoSearchForQQMusicDesktop',
                        'module': 'music.search.SearchCgiService',
                        'param': {'num_per_page': max(1, min(limit, 30)),
                                  'page_num': 1, 'query': keyword, 'search_type': 0}}}
        r = self.s.post(self.MUSICU, data=json.dumps(body), timeout=12)
        d = (r.json().get('req') or {}).get('data') or {}
        return (((d.get('body') or {}).get('song') or {}).get('list') or [])

    @staticmethod
    def _norm(x):
        """musicu / H5 搜索 / 联想词字段不同，统一成一套。"""
        from html import unescape
        mid = x.get('songmid') or x.get('mid')
        if not mid:
            return None
        try:
            dur = float(x.get('interval') or 0)
        except (TypeError, ValueError):
            dur = 0.0
        alb = x.get('album') if isinstance(x.get('album'), dict) else {}
        return {'id': mid,
                'name': unescape(str(x.get('songname') or x.get('name') or '')),
                'artists': [a.get('name') for a in (x.get('singer') or [])
                            if isinstance(a, dict) and a.get('name')],
                'album': unescape(str(alb.get('name') or x.get('albumname') or '')),
                'duration': dur}

    def _search_shc(self, keyword, limit):
        """H5 搜索：2026-12 起唯一还能匿名拿到完整列表的入口。"""
        r = self.s.get(self.SHC, params={'w': keyword, 'format': 'json',
                                         'n': max(1, min(limit, 30)), 'p': 1,
                                         'remoteplace': 'txt.yqq.song', 't': 0,
                                         'aggr': 1, 'cr': 1, 'new_json': 1,
                                         'g_tk': 5381},
                       headers={'Referer': 'https://y.qq.com/portal/player.html'},
                       timeout=12)
        return (((r.json().get('data') or {}).get('song') or {}).get('list') or [])

    def _search_smartbox(self, keyword):
        """联想词兜底：条数少、没有时长，但匿名可用。"""
        r = self.s.get(self.SMARTBOX, params={'key': keyword, 'format': 'json',
                                              'g_tk': 5381}, timeout=12)
        items = (((r.json().get('data') or {}).get('song') or {}).get('itemlist') or [])
        return [{'songmid': x.get('mid'), 'songname': x.get('name'),
                 'singer': [{'name': x.get('singer') or ''}],
                 'albumname': '', 'interval': 0} for x in items]

    def search(self, keyword, limit=12):
        """shc(H5) → musicu → 联想词，三路都空才算没结果。"""
        n = max(1, min(limit, 30))
        for i in range(2):
            self._pace()
            try:
                rows = [r for r in (self._norm(x) for x in self._search_shc(keyword, n)) if r]
            except Exception:
                rows = []
            if rows:
                return rows
            import time as _t
            _t.sleep(0.6 + i * 0.8)
        self._pace()
        try:
            rows = [r for r in (self._norm(x) for x in self._search_new(keyword, n)) if r]
        except Exception:
            rows = []
        if rows:
            return rows
        self._pace()
        try:
            return [r for r in (self._norm(x) for x in self._search_smartbox(keyword)) if r]
        except Exception:
            return []

    def lyric(self, mid):
        from html import unescape
        if isinstance(mid, dict):
            mid = mid.get('id')
        self._pace()
        try:
            body = {'comm': {'ct': '11', 'cv': '1003006', 'v': '1003006', 'uin': '0'},
                    'req': {'module': 'music.musichallSong.PlayLyricInfo',
                            'method': 'GetPlayLyricInfo',
                            # 关键：必须显式要 trans/roma，否则只回原文（客户端里明明有译文）
                            'param': {'songMID': mid, 'songID': 0,
                                      'trans': 1, 'roma': 1}}}
            r = self.s.post(self.MUSICU, data=json.dumps(body), timeout=12)
            d = (r.json().get('req') or {}).get('data') or {}
            lrc = self._txt(d.get('lyric'))
            tr = self._txt(d.get('trans'))
            if lrc:
                return lrc, tr
        except Exception:
            pass
        try:
            r = self.s.get(self.LYRIC, params={'songmid': mid, 'format': 'json',
                                               'nobase64': 1, 'g_tk': 5381},
                           headers={'Referer': 'https://y.qq.com/portal/player.html'},
                           timeout=12)
            d = r.json()
            return (unescape(d.get('lyric') or '').strip(),
                    unescape(d.get('trans') or '').strip())
        except Exception:
            return '', ''


# ---------------- YouTube 字幕源 ----------------
# 有些 MV 是国外站/粉丝上传版本，网易云和 QQ 都收不到词；YouTube 上常有字幕轨
# （人工字幕，或自动生成的）。这里用 yt-dlp 搜视频、抓 VTT 字幕，再转成 LRC 走
# 同一条出字幕流程。自动字幕断句乱、还夹 [Music] 之类，而且时间轴绑的是「这个视频」
# 而不是唱片版，所以 process_one 里一律判成待复核，不覆盖已有字幕。
YT_CMD = [None]            # 缓存：[] 表示不可用
YT_INFO = {}               # {'ready','ver','err'}
YT_ERR = ['']              # 最近一次失败原因，给网页端提示用
YT_TRACKS = {}             # vid → {'main','main_kind','zh','zh_kind','all'}
VTT_TS = re.compile(r'(\d{1,3}):(\d{2}):(\d{2})[.,](\d{3})\s*-->\s*'
                    r'(\d{1,3}):(\d{2}):(\d{2})[.,](\d{3})')
VTT_TAG = re.compile(r'<[^>]*>')
VTT_NOISE = re.compile(r'^[\[\(（【][^\]\)）】]{0,30}[\]\)）】]$')
VTT_WORD = re.compile(r'[A-Za-z\u00c0-\u024f\u0400-\u04ff\u3400-\u9fff'
                      r'\u3040-\u30ff\uac00-\ud7af]')


def ytdlp_cmd():
    """返回跑 yt-dlp 的命令前缀（list）；找不到返回 []。

    容器里没有 pip 可用，所以直接把官方的单文件 zipapp（yt-dlp）放到程序目录，
    用当前解释器执行它；先拷到本地临时目录，免得 NAS 共享盘上没法直接执行。
    """
    if YT_CMD[0] is not None:
        return YT_CMD[0]
    cmd = []
    exe = (os.environ.get('MVS_YTDLP') or '').strip()
    if exe and os.path.exists(exe):
        cmd = [exe]
    elif shutil.which('yt-dlp'):
        cmd = [shutil.which('yt-dlp')]
    else:
        here = os.path.dirname(os.path.abspath(__file__))
        for name in ('yt-dlp', 'yt-dlp.pyz', 'yt-dlp.exe'):
            src = os.path.join(here, name)
            if not os.path.exists(src):
                continue
            try:
                tmp = os.path.join(tempfile.gettempdir(), 'mvlyrics-ytdlp')
                os.makedirs(tmp, exist_ok=True)
                dst = os.path.join(tmp, 'yt-dlp.pyz')
                if (not os.path.exists(dst)
                        or os.path.getsize(dst) != os.path.getsize(src)):
                    shutil.copyfile(src, dst)
                cmd = [sys.executable, dst]
            except Exception:
                cmd = [sys.executable, src]
            break
    if not cmd:
        try:
            import yt_dlp                                    # noqa: F401
            cmd = [sys.executable, '-m', 'yt_dlp']
        except Exception:
            cmd = []
    YT_CMD[0] = cmd
    return cmd


def ytdlp_info(refresh=False):
    """yt-dlp 能不能用 + 版本号；结果缓存，免得网页每次轮询都起一个进程。"""
    if YT_INFO and not refresh:
        return YT_INFO
    cmd = ytdlp_cmd()
    if not cmd:
        YT_INFO.update(ready=False, ver='', err='程序目录里没有 yt-dlp，容器里也没装')
        return YT_INFO
    try:
        r = subprocess.run(cmd + ['--version'], capture_output=True, timeout=25,
                           creationflags=NO_WINDOW)
        out = (r.stdout or b'').decode('utf-8', 'ignore').strip().splitlines()
        ver = out[-1][:24] if out else ''
        err = (r.stderr or b'').decode('utf-8', 'ignore').strip()[-200:]
        YT_INFO.update(ready=bool(ver), ver=ver,
                       err='' if ver else (err or f'退出码 {r.returncode}'))
    except Exception as e:
        YT_INFO.update(ready=False, ver='', err=f'{type(e).__name__}: {e}'[:200])
    return YT_INFO


def parse_vtt(text):
    """VTT → [(起, 止, 文本)]。

    YouTube 自动字幕是「滚动」的：每条 cue 都把上一句又抄一遍，直接转会得到
    大量重复行；这里只保留这一屏新出现的行，并把连续重复的 cue 合并。
    """
    from html import unescape
    cues, prev = [], []
    blocks = re.split(r'\n{2,}', (text or '').replace('\r\n', '\n').replace('\r', '\n'))
    for block in blocks:
        lines = block.split('\n')
        idx = next((i for i, l in enumerate(lines) if '-->' in l), None)
        if idx is None:
            continue
        m = VTT_TS.search(lines[idx])
        if not m:
            continue
        g = [int(x) for x in m.groups()]
        st = g[0] * 3600 + g[1] * 60 + g[2] + g[3] / 1000.0
        en = g[4] * 3600 + g[5] * 60 + g[6] + g[7] / 1000.0
        body = []
        for ln in lines[idx + 1:]:
            ln = unescape(VTT_TAG.sub('', ln))
            ln = ln.replace('\u200b', '').replace('\ufeff', '').replace('\xa0', ' ')
            ln = re.sub(r'\s+', ' ', ln).strip()
            if not ln or VTT_NOISE.match(ln) or not VTT_WORD.search(ln):
                continue
            # 自动字幕偶尔会漏出单个残留字符（「Й」「♪」之类），不能当一句歌词
            if len(re.sub(r'[\W_]+', '', ln)) < 2:
                continue
            body.append(ln)
        if not body:
            continue
        new = [l for l in body if l not in prev]
        prev = body
        if new:
            cues.append((st, en, ' / '.join(new)))
    out = []
    for c in cues:
        if out and out[-1][2] == c[2]:
            continue
        out.append(c)
    return out


def merge_cues(cues, max_len=32, max_span=8.0):
    """把自动字幕的碎句拼回整句。

    自动字幕按 2~4 秒硬切，一句歌词常被切成两三段（「내가 널 계속」「만날 줄 알았어」），
    既不好读，机器翻译更糟。这里在「上一句没有标点收尾、还不到 32 字、且与下一句
    时间上接得住」时合并成一条。
    """
    out = []
    for st, en, txt in cues:
        if (out and len(out[-1][2]) < max_len
                and st - out[-1][1] <= 0.8 and en - out[-1][0] <= max_span
                and not re.search(r'[.?!。？！:：]$', out[-1][2])):
            p = out[-1]
            out[-1] = (p[0], en, p[2] + ' ' + txt)
        else:
            out.append((st, en, txt))
    return out


def cues_to_lrc(cues):
    """[(起, 止, 文本)] → LRC（只留起播时间，后面的流程按下一句算结束）。"""
    return '\n'.join('[%02d:%05.2f]%s' % (int(t // 60), t % 60, s)
                     for t, _e, s in cues)


class YouTubeSubs:
    """YouTube 字幕源：yt-dlp 搜视频 → 抓人工/自动字幕（VTT）→ LRC。

    拿到的是「视频字幕」而不是唱片版歌词：断句、标点、时间轴都跟着那个视频，
    自动字幕还会混进 [Music]/[Applause]。所以结果一律低置信（process_one 判待复核）。
    """

    NAME = 'YouTube字幕'
    LANGS = ('ko', 'ko-orig', 'ja', 'ja-orig', 'zh-Hans', 'zh-CN', 'zh',
             'zh-Hant', 'zh-TW', 'zh-HK', 'en', 'en-orig')
    # 中文轨按「简体优先」排；YouTube 的自带中文翻译一般就是 zh-Hans
    ZH = ('zh-Hans', 'zh-CN', 'zh', 'zh-Hant', 'zh-TW', 'zh-HK')

    def __init__(self, proxy=None):
        self.err = ''
        self.dbg = {}
        self.proxy = proxy           # 显式指定出口（诊断用），None 表示跟随全局

    def available(self):
        return bool(ytdlp_cmd())

    def _base(self):
        cmd = ytdlp_cmd()
        if not cmd:
            self.err = '没有 yt-dlp'
            YT_ERR[0] = self.err
            return []
        args = list(cmd) + ['--no-warnings', '--no-color', '--ignore-config',
                            '--socket-timeout', '20', '--retries', '1']
        px = self.proxy.rstrip('/') if self.proxy else (proxies() or {}).get('http', '')
        if px:
            args += ['--proxy', px]
        return args

    def _run(self, args, timeout=90):
        self.err = ''
        try:
            r = subprocess.run(args, capture_output=True, timeout=timeout,
                               creationflags=NO_WINDOW)
        except subprocess.TimeoutExpired:
            self.err = 'yt-dlp 超时'
            YT_ERR[0] = self.err
            return '', ''
        except Exception as e:
            self.err = f'{type(e).__name__}: {e}'[:200]
            YT_ERR[0] = self.err
            return '', ''
        out = (r.stdout or b'').decode('utf-8', 'ignore')
        err = (r.stderr or b'').decode('utf-8', 'ignore')
        if r.returncode == 0:
            YT_ERR[0] = ''
        if r.returncode != 0 and err:
            bad = [l.strip() for l in err.splitlines() if l.strip().startswith('ERROR')]
            self.err = (bad[-1] if bad else err.strip().splitlines()[-1])[:200]
            YT_ERR[0] = self.err
        return out, err

    def search(self, keyword, limit=8):
        n = max(1, min(int(limit or 8), 15))
        YT_ERR[0] = ''
        base = self._base()
        if not base:
            return []
        out, _err = self._run(base + ['--flat-playlist', '-J', '--skip-download',
                                      'ytsearch%d:%s' % (n, keyword)], timeout=90)
        entries = []
        if out.strip():
            try:
                d = json.loads(out[out.index('{'):out.rindex('}') + 1])
                entries = [e for e in (d.get('entries') or []) if e]
            except Exception:
                entries = []
        rows = []
        for e in entries:
            vid = str(e.get('id') or '')
            if len(vid) < 8:                     # 搜不到时 yt-dlp 会塞 [null]
                continue
            raw = e.get('title') or ''
            # YouTube 标题里 「M/V」带斜杠、1thek 用「_」分隔歌手与歌名，
            # 先规整成文件名习惯的写法，否则 parse_media_name 会把 M/V 当路径。
            t0 = re.sub(r'(?i)\bm\s*/\s*v\b', 'MV', raw)
            t0 = re.sub(r'\s[_＿]\s', ' - ', t0)
            t0 = re.sub(r'[/\\]', ' ', t0)
            artist, t2 = parse_media_name(t0)
            name = t2 or re.sub(r'\s+', ' ', raw).strip()
            if not name:
                continue
            ch = (e.get('channel') or e.get('uploader') or '').strip()
            ch = re.sub(r'\s*-\s*Topic$', '', ch).strip()
            # 频道名大多是搬运号（웅키 / LadyQri），只在标题里拆不出歌手时才拿来用
            arts = [artist] if artist else ([ch] if ch else [])
            try:
                dur = float(e.get('duration') or 0)
            except (TypeError, ValueError):
                dur = 0.0
            rows.append({'id': vid, 'name': name, 'artists': arts, 'album': '',
                         'duration': dur, 'yt': True, 'yt_title': raw,
                         'src': self.NAME})
        return rows

    def subs_meta(self, vid):
        """-J 探一次元信息：人工轨 / 自动轨（含 YouTube 自带的多语言翻译）分别有哪些。"""
        base = self._base()
        if not base or not vid:
            return {}
        url = 'https://www.youtube.com/watch?v=' + str(vid)
        out, _err = self._run(base + ['-J', '--skip-download', '--no-playlist',
                                      url], timeout=90)
        if not out.strip():
            return {}
        try:
            d = json.loads(out[out.index('{'):out.rindex('}') + 1])
        except Exception:
            return {}
        return {'sub': sorted((d.get('subtitles') or {}).keys()),
                'auto': sorted((d.get('automatic_captions') or {}).keys()),
                'title': d.get('title') or '', 'dur': d.get('duration') or 0}

    def _read_vtts(self, folder):
        """读一趟下载下来的 VTT，按语言归成 cue 列表；少于 3 条的当噪声丢掉。"""
        out = {}
        try:
            names = os.listdir(folder)
        except OSError:
            return out
        for f in names:
            if not f.endswith('.vtt'):
                continue
            lang = f[:-4].split('.', 1)[1] if '.' in f[:-4] else ''
            try:
                with open(os.path.join(folder, f), encoding='utf-8',
                          errors='ignore') as fh:
                    cues = parse_vtt(fh.read())
            except Exception:
                cues = []
            if len(cues) >= 3:
                out[lang] = cues
        return out

    def lyric(self, vid):
        if isinstance(vid, dict):
            vid = vid.get('id')
        base = self._base()
        if not base or not vid:
            return '', ''
        tmp = tempfile.mkdtemp(prefix='mvlyrics-yt-')
        try:
            url = 'https://www.youtube.com/watch?v=' + str(vid)
            # 先看这个视频到底有哪些轨：人工上传的，和自动生成的（含 YouTube 自带的
            # 多语言翻译）。照着清单只下「原文 + 中文」两条，既快，也不会因为一次
            # 抓十几个语种撞上 HTTP 429。
            meta = self.subs_meta(vid) or {}
            sub = set(meta.get('sub') or [])
            aut = set(meta.get('auto') or [])
            have = sub | aut

            def first(langs, pool):
                return next((l for l in langs if l in pool), '')

            # 主轨取原文语种；只有中文轨时才拿中文当主轨。同语种人工优先。
            orig = [l for l in self.LANGS if l in have and l not in self.ZH]
            main = (first(orig, sub) or first(orig, aut)
                    or first(self.ZH, sub) or first(self.ZH, aut))
            # 中文轨：人工优先，其次 YouTube 自带的自动翻译（比机翻贴题）
            zh = '' if not main else (
                next((l for l in self.ZH if l in sub and l != main), '')
                or next((l for l in self.ZH if l in aut and l != main), ''))

            def fetch_one(lang, kind_tag):
                """单独抓一条轨：一条 429 不会连累另一条。"""
                flag = '--write-subs' if kind_tag == 'sub' else '--write-auto-subs'
                d = os.path.join(tmp, '%s-%s' % (kind_tag, lang))
                os.makedirs(d, exist_ok=True)
                common = base + ['--skip-download', '--no-playlist',
                                 '--sub-format', 'vtt', '--sleep-subtitles', '1',
                                 '--sub-langs', lang,
                                 '-o', os.path.join(d, '%(id)s.%(ext)s')]
                for attempt in (0, 1, 2):
                    self._run(common + [flag, url], timeout=120)
                    got = self._read_vtts(d)
                    if got:
                        return got.get(lang) or next(iter(got.values()))
                    if '429' not in (self.err or ''):
                        break
                    time.sleep(2.0 * (attempt + 1))     # 限流：2s / 4s 退避再试
                return None

            def fetch(pairs):
                out, kind = {}, {}
                for l, kk in pairs:
                    cues = fetch_one(l, kk)
                    if cues:
                        out[l] = cues
                        kind[l] = '人工' if kk == 'sub' else '自动'
                return out, kind

            pairs = []
            if main:
                pairs.append((main, 'sub' if main in sub else 'auto'))
            if zh and zh != main:
                pairs.append((zh, 'sub' if zh in sub else 'auto'))
            tracks, kind = fetch(pairs)

            if not tracks:
                # 元信息没拿到（或被限流）：退回「人工全语种 → 只补中文自动轨」
                tracks, kind = {}, {}
                for k, flag, langs in (
                        ('man', '--write-subs', list(self.LANGS)),
                        ('zh', '--write-auto-subs', list(self.ZH))):
                    if k == 'zh' and any(l in tracks for l in self.ZH):
                        break
                    d = os.path.join(tmp, k)
                    os.makedirs(d, exist_ok=True)
                    common = base + ['--skip-download', '--no-playlist',
                                     '--sub-format', 'vtt',
                                     '--sub-langs', ','.join(langs),
                                     '-o', os.path.join(d, '%(id)s.%(ext)s')]
                    self._run(common + [flag, url], timeout=120)
                    for l, cues in self._read_vtts(d).items():
                        tracks.setdefault(l, cues)
                        kind.setdefault(l, '人工' if flag == '--write-subs' else '自动')

            self.dbg = {'man': sorted(sub), 'auto': sorted(aut),
                        'tracks': sorted(tracks), 'err': self.err}
            if not tracks:
                if not self.err:
                    self.err = '这个视频没有可用字幕'
                    YT_ERR[0] = self.err
                return '', ''
            order = ([l for l in self.LANGS if l in tracks]
                     + [l for l in tracks if l not in self.LANGS])
            main = order[0]
            lrc = cues_to_lrc(merge_cues(tracks[main]))
            tl = ''
            zh = next((l for l in self.ZH if l in tracks and l != main), '')
            if zh:
                zl = cues_to_lrc(merge_cues(tracks[zh]))
                # 两条轨的 cue 边界略有差异，先按最近时间贴回主轨；对不上再用原轨
                al = align_trans(lrc, zl)
                tl = al if len(parse_lrc(al)) >= max(3, int(.6 * len(parse_lrc(lrc)))) else zl
            YT_TRACKS[str(vid)] = {'main': main, 'main_kind': kind.get(main, ''),
                                   'zh': zh, 'zh_kind': kind.get(zh, ''),
                                   'all': ['%s(%s)' % (l, kind.get(l, ''))
                                           for l in order]}
            return lrc, tl
        finally:
            shutil.rmtree(tmp, ignore_errors=True)


class LyricsPool:
    """多源歌词池：同时查网易云与 QQ 音乐，候选按分排序、同曲跨源去重。

    - 命中哪一源就用哪一源的歌词；
    - 若主源没有中文翻译，会自动去另一源找同曲翻译并按时间轴贴回来；
    - 主源没有可用歌词时，自动用同曲的另一个源再取一次。
    """

    def __init__(self, sources=None):
        self.sources = sources or [('网易云', NetEase()), ('QQ音乐', QQMusic())]

    def search(self, keyword, limit=12):
        out = []
        for name, src in self.sources:
            try:
                songs = src.search(keyword, limit)
            except Exception:
                songs = []
            for s in songs:
                s['src'] = name
                out.append(s)
        return out

    def lyric(self, song):
        sid = song.get('id') if isinstance(song, dict) else song
        name = song.get('src') if isinstance(song, dict) else None
        for sname, src in self.sources:
            if name is not None and sname != name:
                continue
            try:
                return src.lyric(sid)
            except Exception:
                return '', ''
        return '', ''


def align_trans(lrc_main, trans_lrc):
    """把另一来源的翻译按最近时间贴到主歌词的时间轴上（跨源时间轴略有差异）。"""
    main, tr = parse_lrc(lrc_main), parse_lrc(trans_lrc)
    if not main or not tr:
        return ''
    out, j = [], 0
    for t, _ in main:
        best, bi = 99.0, -1
        for k in range(max(0, j - 2), min(len(tr), j + 3)):
            d = abs(tr[k][0] - t)
            if d < best:
                best, bi = d, k
        if bi >= 0 and best <= 0.8:
            out.append('[%02d:%05.2f]%s' % (int(t // 60), t % 60, tr[bi][1]))
            j = bi
    return '\n'.join(out)


# ---------------- 机器翻译（无官方中文译文时的兜底） ----------------
# 实测：NAS 直连 Google 不通，但走网页里配置的代理（如 192.168.1.10:7890）1.6 秒就出结果；
# 腾讯翻译君在部分宽带上直接连不上。所以按「有代理先用 Google」的顺序试，成功后记住通道。
MT_SL = {'ko': 'ko', 'ja': 'ja', 'en': 'en', 'other': 'auto'}
MT_CH = [None]         # None=还没试过 / 'google' / 'tencent' / 'none'（本次任务放弃机翻）
MT_FAIL = [0]


def _mt_google(texts, sl):
    r = requests.get('https://translate.googleapis.com/translate_a/single',
                     params={'client': 'gtx', 'sl': sl if sl != 'auto' else 'auto',
                             'tl': 'zh-CN', 'dt': 't', 'q': '\n'.join(texts)},
                     proxies=proxies(), timeout=12)
    seg = r.json()[0]
    got = ''.join(x[0] for x in seg if x and x[0]).split('\n')
    if len(got) == len(texts) and any(re.search(r'[\u4e00-\u9fff]', g or '') for g in got):
        return got
    return []


def _mt_tencent(texts, sl):
    r = requests.post('https://transmart.qq.com/api/imt', timeout=8, json={
        'header': {'fn': 'auto_translation',
                   'client_key': 'browser-chrome-110.0.0-Mac OS-df4bd4c5-a65d-44b2-'
                                 'a40f-42f34f3535f2-1677486696487'},
        'type': 'plain', 'model_category': 'normal',
        'source': {'lang': sl, 'text_list': texts}, 'target': {'lang': 'zh'}})
    out = r.json().get('auto_translation') or []
    if len(out) == len(texts) and any(re.search(r'[\u4e00-\u9fff]', x or '') for x in out):
        return out
    return []


def translate_texts(texts, sl='auto'):
    """把一批歌词行翻成中文。失败返回 []，调用方据此跳过，不影响主流程。"""
    texts = [t.strip() for t in texts]
    if not texts or MT_CH[0] == 'none' or MT_FAIL[0] >= 2:
        return []
    order = ['google', 'tencent'] if proxies() else ['tencent', 'google']
    if MT_CH[0] in ('google', 'tencent'):
        order = [MT_CH[0]]
    for ch in order:
        try:
            got = (_mt_google if ch == 'google' else _mt_tencent)(texts, sl)
            if got:
                MT_CH[0], MT_FAIL[0] = ch, 0
                return got
        except Exception:
            pass
        MT_FAIL[0] += 1
    MT_CH[0] = 'none'
    return []


def reset_mt():
    """每次任务开始时重置机翻通道状态（上一次任务失败不代表这次也失败）。"""
    MT_CH[0] = None
    MT_FAIL[0] = 0


def machine_translate(lrc, lang):
    """无官方中文译文时按原时间轴机翻，返回 LRC 文本；失败返回 ''。"""
    rows = parse_lrc(lrc)
    texts = [s for _, s in rows]
    if len(texts) < 2:
        return ''
    sl = MT_SL.get(lang, 'auto')
    got = []
    for i in range(0, len(texts), 80):      # 分块：一次请求不宜过长
        part = texts[i:i + 80]
        tr = translate_texts(part, sl)
        if len(tr) != len(part):
            return ''
        got.extend(tr)
    if len(got) != len(texts):
        return ''
    out = []
    for (t, src), zh in zip(rows, got):
        zh = (zh or '').strip()
        if zh and re.sub(r'\s+', '', zh) != re.sub(r'\s+', '', src):
            out.append('[%02d:%05.2f]%s' % (int(t // 60), t % 60, zh))
    return '\n'.join(out) if len(out) >= 2 else ''


def time_now():
    import time as _t
    return _t.time()


def score_song(artist, title, song, video_dur=None, name_hint=None):
    kt, kn = sim_key(title), sim_key(song['name'])
    ka = sim_key(artist)
    ks = [sim_key(a) for a in song['artists'] if a]
    hint_hit = ''
    if not ka:
        # 歌手没拆出来（「歌手 歌名」「歌名 歌手」「只有歌名」）：先看候选艺人名是不是
        # 就写在文件名里；是的话把它从歌名里剥掉，再按正常歌名比对，避免整串当歌名丢分
        hint = sim_key(name_hint or title)
        if hint:
            toks = set(re.split(r'[\s\-.·,;]+', hint)) - {''}
            for k in ks:
                if k and k in hint and (len(k) >= 3 or k in toks) and len(k) > len(hint_hit):
                    hint_hit = k
            if hint_hit:
                kt = kt.replace(hint_hit, '', 1) or kt
    keys = [kt]
    if not ka and title and not hint_hit:
        toks = title.split()
        if 2 <= len(toks) <= 6:                    # 不知道谁是歌手，就两种切法都试
            for sub in (toks[1:], toks[:-1]):
                k2 = sim_key(' '.join(sub))
                if k2 and k2 not in keys:
                    keys.append(k2)
    s = 0.0
    best = 0
    for key in keys:
        if not key or not kn:
            continue
        if key == kn:
            best = max(best, 45)
        elif key in kn or kn in key:
            best = max(best, 30 if min(len(key), len(kn)) >= 4 else 18)
    s += best
    if ka and ks:
        if ka == ks[0]:
            s += 30
        elif artist_overlap(artist, song):
            s += 24
    elif not ka:
        s += 8
        if hint_hit:
            s += 18                      # 艺人名确实出现在文件名里，等同艺人匹配
    if not BAD_WORD.search(title):
        if BAD_WORD.search(song['name']):
            s -= 24
        if any(BAD_WORD.search(a) for a in song['artists'] if a):
            s -= 30                       # 翻奏/伴奏类艺人（如 Piano Tribute…）
        elif BAD_WORD.search(song.get('album') or ''):
            s -= 14
    title_hit = best > 0
    song['title_hit'] = title_hit          # 歌名到底有没有对上，取词阶段要用
    if video_dur and song['duration']:
        diff = video_dur - song['duration']
        if -3 <= diff <= 25:
            s += 18
        elif -10 <= diff <= 45:
            s += 9
        elif diff < -25 or diff > 90:
            s -= 25
        # 歌名跨语言（韩文原名 vs 英文名）对不上时，靠「同一艺人 + 时长吻合」推定。
        # 必须是两种语言才准：PAGE / Gulliver! 这种同语言但完全不同的曲名不能推定，
        # 否则会把同艺人的另一首歌当成本曲。
        ko_ja = lambda x: bool(RE_HANGUL.search(x) or RE_KANA.search(x))
        if (not title_hit and ko_ja(song['name']) != ko_ja(title)
                and ka and ks and ka == ks[0] and abs(diff) <= 3):
            s += 28 - abs(diff)
            song['guess'] = True
    if song['album']:
        s += 2
    return max(0.0, min(100.0, s))


def artist_overlap(artist, song):
    """候选艺人与 MV 歌手是否有任何可信交集（子串双向 + 分词）。"""
    ka = sim_key(artist)
    ks = [sim_key(a) for a in song['artists'] if a]
    if not ka or not ks:
        return True
    for k in ks:
        if not k:
            continue
        if ka == k:
            return True
        if len(k) >= 3 and k in ka:
            return True
        if len(ka) >= 3 and ka in k:
            return True
    ta = set(re.split(r'[\s,，&×x+]+', artist.lower())) - {''}
    tb = set()
    for k in song['artists']:
        tb |= set(re.split(r'[\s,，&×x+]+', k.lower()))
    return bool(ta & tb)


def find_songs(ne, artist, title, video_dur=None, keep=6, name_hint=None):
    """返回按分数从高到低的候选列表 [(song, score), …]，供逐个回退。"""
    queries = []
    if artist and title:
        queries.append((f'{artist} {title}', 30))
        first = title.split()[0] if title.split() else ''
        if len(title.split()) >= 2 and len(first) >= 2:
            queries.append((f'{artist} {first}', 30))   # 歌名后挂了主演/花絮等噪声时用
    if title:
        queries.append((f'{title} {artist}'.strip(), 20))
        queries.append((title, 20))               # 兜底：只按歌名（应对改名/译名）
        if not artist:
            toks = title.split()                  # 歌手在前 / 歌手在后，各试一次
            if 2 <= len(toks) <= 6 and len(title) <= 64:
                queries.append((' '.join(toks[1:]), 20))
                queries.append((' '.join(toks[:-1]), 20))
    if artist:
        queries.append((artist, 30))              # 只按艺人：应对歌名完全不同（韩文原名等）
    seen, scored = set(), {}
    for q, lim in queries:
        if not q:
            continue
        for song in ne.search(q, lim):
            # 同一首歌在不同源的 id 不同，按「歌名+主艺人+时长」归并，只保留最高分，
            # 其余源存进 alts，用于补翻译 / 主源无词时回退
            key = (sim_key(song['name']),
                   sim_key((song.get('artists') or [''])[0]),
                   round((song.get('duration') or 0) / 2))
            if key in scored:
                cur = scored[key][0]
                if song.get('src') and song.get('src') != cur.get('src'):
                    cur.setdefault('alts', []).append(song)
                continue
            seen.add(key)
            sc = score_song(artist, title, song, video_dur, name_hint)
            if song.get('src') == 'QQ音乐':
                sc = min(100.0, sc + 2)      # 同分时略偏 QQ（曲库覆盖更好）
            elif song.get('yt'):
                sc = max(0.0, sc - 8)        # YouTube 只是兜底：字幕轨质量差，先让位
            scored[key] = (song, sc)
        if scored and max(v[1] for v in scored.values()) >= 85:
            break
    ranked = sorted(scored.values(), key=lambda x: -x[1])
    return ranked[:keep]


def find_song(ne, artist, title, video_dur=None):
    r = find_songs(ne, artist, title, video_dur, keep=1)
    return r[0] if r else (None, 0.0)


def search_candidates(ne, keyword, artist='', title='', video_dur=None, limit=18):
    """手动选词用的原始候选列表：只按一次关键词搜，不提前收敛，全部打分后排序。

    和 find_songs 的区别：不丢弃低分候选（用户就是要从一堆同名/翻奏里挑），
    也不做「85 分就停」的短路，所以能一次把双源结果摆出来让人自己选。
    """
    keyword = (keyword or '').strip()
    if not keyword:
        return []
    try:
        songs = ne.search(keyword, max(15, min(limit, 30)))
    except Exception:
        return []
    out, seen = [], set()
    for s in songs:
        key = (sim_key(s.get('name') or ''),
               sim_key((s.get('artists') or [''])[0]),
               round(float(s.get('duration') or 0) / 2))
        if key in seen:
            continue
        seen.add(key)
        try:
            sc = score_song(artist, title, s, video_dur, name_hint=title or keyword)
        except Exception:
            sc = 0.0
        out.append({'src': s.get('src') or '', 'id': s.get('id'),
                    'name': s.get('name') or '',
                    'artists': [a for a in (s.get('artists') or []) if a],
                    'album': s.get('album') or '',
                    'duration': round(float(s.get('duration') or 0), 1),
                    'score': round(sc), 'yt': bool(s.get('yt'))})
    out.sort(key=lambda x: (-x['score'], x['name']))
    return out[:limit]


# ---------------- 音频分析（前奏/时长） ----------------
FFMPEG = None


def ffmpeg_exe():
    global FFMPEG
    if FFMPEG:
        return FFMPEG
    # 优先用同目录自带 / 指定的 ffmpeg（Docker 镜像里 /app/ffmpeg 带硬件编码，
    # 一份就能做音频分析/探时长，不必再塞一个 70 MB 的 imageio-ffmpeg）
    cand = []
    envp = os.environ.get('MVS_FFMPEG') or ''
    if envp:
        cand.append(envp)
    try:
        cand.append(os.path.join(os.path.dirname(os.path.abspath(__file__)), 'ffmpeg'))
    except Exception:
        pass
    for p in cand:
        try:
            if p and os.path.isfile(p):
                if not os.access(p, os.X_OK):
                    os.chmod(p, 0o755)
                FFMPEG = p
                return FFMPEG
        except OSError:
            pass
    try:
        import imageio_ffmpeg
        FFMPEG = imageio_ffmpeg.get_ffmpeg_exe()
    except Exception:
        FFMPEG = shutil.which('ffmpeg') or ''
    return FFMPEG or None


def read_audio(path, max_sec=400, sr=8000, start=None):
    """解码一段音频成 float32 单声道；start 给定时从那一秒开始读（片尾检测用）。"""
    exe = ffmpeg_exe()
    if not exe:
        return None
    cmd = [exe, '-v', 'error', '-nostdin']
    if start and start > 0:
        cmd += ['-ss', f'{float(start):.3f}']
    cmd += ['-i', path, '-t', str(max_sec), '-vn', '-ac', '1', '-ar', str(sr),
            '-f', 'f32le', '-']
    try:
        p = subprocess.run(cmd, capture_output=True, timeout=180,
                           creationflags=NO_WINDOW)
        if p.returncode != 0 or len(p.stdout) < sr:
            return None
        import numpy as np
        return np.frombuffer(p.stdout, dtype=np.float32)
    except Exception:
        return None


def video_duration(path):
    """用 ffmpeg 读容器里的真实时长（秒）；取不到返回 None。

    read_audio 只解码前 400 秒（够找前奏就行），直接拿它当总长会把长视频算短。
    """
    exe = ffmpeg_exe()
    if not exe:
        return None
    try:
        # 不能加 -v error：Duration 是 info 级，会被一起吞掉（实测恒返回 None）；
        # 没有输出文件时 ffmpeg 退出码是 1，所以只解析 stderr，不看返回码。
        p = subprocess.run([exe, '-hide_banner', '-nostdin', '-i', path],
                           capture_output=True, timeout=90,
                           creationflags=NO_WINDOW)
        msg = (p.stderr or b'').decode('utf-8', 'ignore')
        m = re.search(r'Duration:\s*(\d+):(\d+):(\d+(?:\.\d+)?)', msg)
        if m:
            return int(m.group(1)) * 3600 + int(m.group(2)) * 60 + float(m.group(3))
    except Exception:
        pass
    return None


def _frames_db(x, sr=8000, hop=400):
    """每 50ms 一帧的 RMS 分贝；数据太短返回 None。"""
    import numpy as np
    if x is None:
        return None
    n = len(x) // hop
    if n < 8:
        return None
    e = np.sqrt((x[:n * hop].reshape(n, hop) ** 2).mean(1))
    return 20 * np.log10(e + 1e-8)


def _smooth(db, win):
    import numpy as np
    if win <= 1:
        return db
    return np.convolve(db, np.ones(win) / win, mode='same')


def _loud_mask(db, sr=8000, hop=400):
    """平滑后判定「响」的布尔序列与帧长（秒）。"""
    import numpy as np
    hop_s = hop / sr
    sm = _smooth(db, max(1, int(round(0.25 / hop_s))))      # 0.25s 平滑，抹掉单个音头
    peak = float(np.percentile(sm, 95))
    # 门限只跟「最响的那部分」挂钩：整段都是音乐时没有安静段可当底噪，
    # 拿低分位当底噪会把门限抬到音乐之上（实测会漏掉全部正片）。
    thr = max(peak - 24.0, -50.0)
    return sm > thr, hop_s


def _clip_db(db, floor=-60.0):
    """数字静音会掉到 -160dB，不封顶的话它会把任何对比统计都拉歪。"""
    import numpy as np
    return np.maximum(db, floor)


def find_body_end(db, ref_level, sr=8000, hop=400, gap_sec=1.5, island_sec=12.0):
    """响亮主体结束的时刻（秒，相对本段起点）；判不出返回 None。

    ref_level 是主体中位响度（由开头那段算出来传进来），片尾这段自己
    可能是纯静音，拿它自己的中位数当基准会错。

    歌曲中间常有停顿（鼓点收掉、留白），所以不能简单取「最后一段响亮」：
    MV 结束后常隔着几秒静音又冒出片尾卡、下集预告那种几秒的响动，
    把它当歌尾会把「按原曲时长反推的起点」顶晚好几秒。
    做法：按 1.5s 以上的静音把响亮内容切成若干段，只认「足够长」的段
    （12s 以内，且不超过最长段的一半），取其中最后一段的结束时刻。
    """
    import numpy as np
    if db is None or len(db) < 20 or ref_level is None:
        return None
    hop_s = hop / sr
    sm = _clip_db(_smooth(db, max(1, int(round(0.25 / hop_s)))))
    hi = sm >= (ref_level - 10.0)
    gap = max(1, int(round(gap_sec / hop_s)))
    runs = []
    i, n = 0, len(hi)
    while i < n:
        if hi[i]:
            j = i
            while j < n and hi[j]:
                j += 1
            if runs and i - runs[-1][1] <= gap:
                runs[-1][1] = j
            else:
                runs.append([i, j])
            i = j
        else:
            i += 1
    if not runs:
        return None
    need = max(3, int(round(1.0 / hop_s)))
    longest = max(r[1] - r[0] for r in runs)
    min_len = max(need, int(round(min(island_sec, 0.5 * longest * hop_s) / hop_s)))
    for st, en in reversed(runs):
        if en - st >= min_len:
            return round(en * hop_s, 2)
    st, en = max(runs, key=lambda r: r[1] - r[0])
    return round(en * hop_s, 2)


def _activity(x, win=1024, hop=200):
    """谱通量活动度曲线 + 帧长（秒）；用来区分「MV 前置环境声」和「歌曲安静前奏」。"""
    import numpy as np
    n = (len(x) - win) // hop
    if n < 20:
        return None, hop / 8000.0
    idx = np.arange(win)[None, :] + hop * np.arange(n)[:, None]
    S = np.abs(np.fft.rfft(x[idx] * np.hanning(win), axis=1))
    fl = np.maximum(0, np.diff(np.log1p(S * 50), axis=0)).sum(1)
    return np.concatenate([[0.0], fl]), hop / 8000.0


def _quiet_intro_plausible(info, o_end, onset):
    """片尾反推的起点比测到的前奏早时，判断中间那段是不是「歌曲的安静前奏」。

    返回 (能不能用, 不能用的原因)。
    判据两条，缺一不可：
      1) 这段得真的有声（纯数字静音肯定不是前奏）
      2) 这段的活动度不能比片头那截前置内容还低（否则它才是环境声）
    """
    import numpy as np
    if o_end < 0.3:
        return False, '按原曲时长放不下'
    db, hs = info.get('_db'), info.get('_hop_s')
    act, as_ = info.get('_act'), info.get('_act_s')
    peak = info.get('peak')
    if db is None or act is None or peak is None:
        return False, '缺少依据'
    i0, j0 = int(max(0.0, o_end) / hs), int(onset / hs)
    if j0 - i0 < 4:
        return False, '区间太短'
    if float(np.median(db[i0:j0])) < peak - 40.0:
        return False, '几乎无声'
    a_i = float(np.mean(act[int(max(0.0, o_end) / as_):int(onset / as_)]))
    k = int(max(0.0, o_end) / as_)
    a_p = float(np.mean(act[:k])) if k >= 4 else 0.0
    if a_p > 0 and a_i < a_p * 0.8:
        return False, '比片头前置内容还安静'
    return True, ''


def find_onset(db, sr=8000, hop=400):
    """正片起点（秒）；判定不出返回 None。

    比旧版严三点：
      1) 要连续响满 1.0s（旧版 0.45s，一句台词/一个 whoosh 就会误判）
      2) 之后 5 秒内至少 80% 仍然响 —— 音乐是连续的，对白/音效有停顿
      3) 跳过开头 0.15s，避开容器与编码带来的首帧噪声
    """
    import numpy as np
    if db is None or len(db) < 20:
        return None
    over, hop_s = _loud_mask(db, sr, hop)
    need = max(3, int(round(1.0 / hop_s)))
    hold = max(need, int(round(5.0 / hop_s)))
    i0 = int(round(0.15 / hop_s))
    for i in range(i0, len(over) - need + 1):
        if not over[i:i + need].all():
            continue
        seg = over[i:i + hold]
        if len(seg) < hold or seg.mean() >= 0.8:
            return round(i * hop_s, 2)
    return None


def find_tail(db, sr=8000, hop=400):
    """这一段里最后一次「持续响」的结束时刻（秒，相对本段起点）；整段都安静返回 None。"""
    import numpy as np
    if db is None or len(db) < 20:
        return None
    over, hop_s = _loud_mask(db, sr, hop)
    need = max(3, int(round(1.0 / hop_s)))
    idx = np.flatnonzero(over)
    if len(idx) == 0:
        return None
    j = int(idx[-1])
    if not over[max(0, j - need + 1):j + 1].all():
        j = -1
        for i in range(len(over) - need, -1, -1):
            if over[i:i + need].all():
                j = i + need - 1
                break
        if j < 0:
            return None
    return round((j + 1) * hop_s, 2)


def analyze_audio(path, head_sec=120, tail_sec=90):
    """返回 {'dur','onset','body_end','tail'} 及若干下划线开头的内部曲线。

    onset    响亮主体的起点（秒）——拍子进来说话，MV 前面常有环境声/对白，
             也有歌曲自带安静前奏的情况，所以它不一定等于「歌曲从哪开始」。
    body_end 响亮主体的终点（秒）。歌曲时长已知时，body_end - 歌曲时长
             就是一个独立于 onset 的起点估计，两者互相校验。
    tail     主体结束到片尾的时长。

    只解码开头 120s（+ 必要时结尾 90s），旧版要解 400s，CPU 省一半多；
    短片整片都在开头这一段里，片尾直接从同一段里量，不再多跑一次 ffmpeg。
    """
    import numpy as np
    dur = video_duration(path)
    head = read_audio(path, max_sec=head_sec)
    db_head = _frames_db(head)
    onset = find_onset(db_head)

    over, hop_s = _loud_mask(db_head) if db_head is not None else (None, 0.05)
    ref_level = None
    peak = None
    sm_head = None
    if db_head is not None and over is not None and int(over.sum()) >= 4:
        sm_head = _clip_db(_smooth(db_head, max(1, int(round(0.25 / hop_s)))))
        ref_level = float(np.median(sm_head[over]))
        peak = float(np.percentile(sm_head, 95))
    act, act_s = _activity(head) if head is not None else (None, 0.025)

    body_end = None
    if dur and dur <= head_sec + 5:
        e = find_body_end(db_head, ref_level)
        if e is not None:
            body_end = e
    elif dur:
        t0 = max(0.0, dur - tail_sec)
        tx = read_audio(path, max_sec=tail_sec, start=t0)
        if tx is not None:
            e = find_body_end(_frames_db(tx), ref_level)
            body_end = round(t0 + e, 2) if e is not None else round(dur - tail_sec, 2)
    tail = round(max(0.0, dur - body_end), 2) if (dur and body_end is not None) else None
    return {'dur': dur, 'onset': onset, 'body_end': body_end, 'tail': tail,
            'peak': peak, '_db': sm_head, '_hop_s': hop_s,
            '_act': act, '_act_s': act_s}


def suggest_offset(video_dur, music_start, song_dur, tail=None, info=None):
    """返回 (建议偏移秒, 依据文字, 置信度)。

    置信度 2 = 可以直接套用；1 = 两路依据真的对不上，建议复核；0 = 不要自动套用。

    两路依据：音轨里「响亮主体」的起点 onset，以及「主体终点 - 原曲时长」。
    MV 前面的环境声、对白、logo 会把 onset 顶晚，歌曲自带的安静前奏也会；
    片尾反推只依赖原曲时长和主体在哪结束，是独立的一路。

    两者不一致时先分清是「真矛盾」还是「有解释的正常偏差」：
      · 反推更早且那段确实是歌曲的安静前奏  → 采信反推
      · 反推更早且反推点已在视频开头之前    → 歌曲结尾渐弱/被剪短，采信 onset
      · 反推更晚（视频里音乐连续比原曲长）  → 真对不上，才标「建议复核」
    以前只要不一致就标存疑，结果 22 条里 12 条在报警，绝大多数是后两种
    正常现象，白白让人复核。
    """
    if not video_dur:
        return 0.0, '', 0
    song_dur = float(song_dur or 0)
    info = info or {}
    body_end = info.get('body_end')
    o_end = round(body_end - song_dur, 2) if (body_end and song_dur) else None

    if music_start is not None and music_start < 0.3:
        return 0.0, '音频一开头就是正片（无前奏）', 2

    if music_start is not None and 0.3 <= music_start <= 180:
        if not song_dur:
            return round(music_start, 1), f'前奏 {music_start:.1f}s（无歌曲时长可校验）', 1
        if o_end is None:
            if music_start + song_dur > video_dur + 3:
                return (0.0,
                        f'音频前奏 {music_start:.1f}s 但歌曲放不下（版本可能不符），未自动偏移', 0)
            return round(music_start, 1), f'前奏 {music_start:.1f}s（无片尾依据，建议复核）', 1

        d = o_end - music_start
        if abs(d) <= 2.5:
            return (round(music_start, 1),
                    f'前奏 {music_start:.1f}s（按原曲时长反推 {o_end:.1f}s，两者吻合）', 2)
        if d < -2.5:
            # 反推更早只有两种可能：歌曲自带安静前奏（该采信反推），
            # 或者歌曲结尾渐弱/被剪短导致 body_end 偏早（该采信音轨前奏）。
            if o_end >= 0.3:
                ok, why = _quiet_intro_plausible(info, o_end, music_start)
                if ok:
                    return (round(o_end, 1),
                            f'按原曲时长反推 {o_end:.1f}s（响亮主体 {body_end:.1f}s 结束；'
                            f'音轨测到的前奏是 {music_start:.1f}s，中间是歌曲自带的安静前奏）', 2)
                return (round(music_start, 1),
                        f'前奏 {music_start:.1f}s（按原曲时长反推 {o_end:.1f}s，'
                        f'但反推起点处{why}，无法确认是歌曲前奏，建议复核）', 1)
            return (round(music_start, 1),
                    f'前奏 {music_start:.1f}s（按原曲时长反推 {o_end:.1f}s；'
                    f'视频里响亮段比原曲短 {song_dur - body_end:.1f}s，'
                    f'是歌曲结尾渐弱或被剪短，按音轨前奏取值）', 2)
        return (round(music_start, 1),
                f'前奏 {music_start:.1f}s（按原曲时长反推 {o_end:.1f}s，'
                f'视频里的音乐连续比原曲长 {d:.1f}s，两路依据对不上，建议复核）', 1)

    if o_end is not None and 0.3 <= o_end <= 60:               # 没起点，用片尾反推
        return round(o_end, 1), f'按原曲时长反推 {o_end:.1f}s', 1

    if song_dur:
        extra = video_dur - song_dur
        if 0.5 <= extra <= 8:
            return (round(extra / 2, 1),
                    f'总长多 {extra:.1f}s，按片头片尾各半估（不准，建议复核）', 1)
        if extra > 8:
            return 0.0, f'总长多 {extra:.1f}s，无法判断片头，未自动偏移', 0
    return 0.0, '', 0


# ---------------- LRC → SRT ----------------
def parse_lrc(text):
    if not text:
        return []
    off = 0.0
    m = re.search(r'\[offset:\s*([+-]?\d+)\]', text)
    if m:
        off = int(m.group(1)) / 1000.0
    rows = []
    for line in text.splitlines():
        stamps = re.findall(r'\[(\d{1,3}):(\d{1,2})(?:[.:](\d{1,3}))?\]', line)
        if not stamps:
            continue
        body = re.sub(r'\[[^\]]*\]', '', line).strip()
        if not body or re.match(r'^(作词|作曲|编曲|Lyrics|Composer|Arranger|制作人)', body):
            continue
        # QQ 译文里带的版权声明/来源声明，不能当歌词写进字幕
        if re.search(r'享有本翻译|翻译作品.{0,6}著作权|TME.{0,4}享有|本歌词由|'
                     r'未经许可.{0,8}(转载|使用)|^\s*//\s*$', body):
            continue
        for mm, ss, ms in stamps:
            t = int(mm) * 60 + int(ss) + (int(ms.ljust(3, '0')) / 1000.0 if ms else 0)
            rows.append((max(0.0, t - off), body))
    rows.sort(key=lambda r: r[0])
    return rows


# ---------------- 语言识别 ----------------
# 判断歌词/译文到底是中文还是韩文原文。QQ 有些歌会把韩文原文塞进 trans 字段，
# 不校验就直接贴回 SRT，出来的就是「两行韩文」；所以译文必须过中文校验。
RE_HAN = re.compile(r'[\u4e00-\u9fff]')
RE_HANGUL = re.compile(r'[\uac00-\ud7af]')
RE_KANA = re.compile(r'[\u3040-\u30ff]')
LANG_NAME = {'zh': '中文', 'ko': '韩文', 'ja': '日文', 'en': '英文', 'other': '其他'}


def _lyric_lines(text):
    rows = parse_lrc(text)
    if rows:
        return [s for _, s in rows]
    return [l.strip() for l in (text or '').splitlines() if l.strip()]


def lyric_lang(text):
    """判断歌词主体语言：zh / ko / ja / en / other / ''（空）。"""
    lines = _lyric_lines(text)
    if not lines:
        return ''
    n = len(lines)
    han = sum(1 for l in lines if RE_HAN.search(l))
    hang = sum(1 for l in lines if RE_HANGUL.search(l))
    kana = sum(1 for l in lines if RE_KANA.search(l))
    if han / n >= 0.4:
        return 'zh'
    if hang / n >= 0.4:
        return 'ko'
    if kana / n >= 0.4:
        return 'ja'
    if sum(1 for l in lines if re.search(r'[A-Za-z]', l)) / n >= 0.5:
        return 'en'
    return 'other'


def is_zh_trans(text):
    """这段文本能不能当中文译文：至少 3 行含汉字，且含汉字的行占比 ≥ 0.3。"""
    lines = _lyric_lines(text)
    if not lines:
        return False
    zh = sum(1 for l in lines if RE_HAN.search(l))
    return zh >= 3 and zh / len(lines) >= 0.3


def lyric_quality(lrc, tlyric=''):
    """判断一份网易云歌词是否真的能用：返回 (可用?, 原因)。
    用于拦掉「纯音乐，请欣赏」这类占位词、以及只有一句的卡拉版。"""
    texts = [s for _, s in parse_lrc(lrc)]
    if not texts:
        return False, '无歌词'
    if any(INSTR_LRC.search(t) for t in texts):
        return False, '纯音乐/无词'
    if len(texts) <= 2:
        return False, f'仅 {len(texts)} 行'
    uniq = {re.sub(r'\s+', '', t) for t in texts}
    if len(uniq) == 1 and len(texts) > 3:
        return False, '单句重复'
    return True, ''


def srt_time(x):
    x = max(0.0, x)
    h = int(x // 3600)
    m = int((x % 3600) // 60)
    return f'{h:02d}:{m:02d}:{x % 60:06.3f}'.replace('.', ',')


def make_srt(lrc, tlyric, mode='bi', offset=0.0, source_head=None):
    orig = parse_lrc(lrc)
    trans = parse_lrc(tlyric)
    if not orig:
        return None
    tmap = {}
    for t, s in trans:
        tmap.setdefault(round(t, 1), s)
    has_tr = bool(tmap)

    cues = []
    for t, text in orig:
        zh = tmap.get(round(t, 1), '')
        if not zh and has_tr:
            for d in (0.1, -0.1, 0.2, -0.2, 0.3, -0.3, 0.5, -0.5):
                zh = tmap.get(round(t + d, 1), '')
                if zh:
                    break
        if mode == 'zh':
            # 只中文：没有中文译文就不出行（避免退化成韩文/英文原文）
            lines = [zh] if zh else []
        elif mode == 'orig':
            lines = [text]
        else:
            lines = ([text] if text else []) + ([zh] if zh else [])
        if lines:
            cues.append((t, lines))

    ded = []
    for t, lines in cues:
        if ded and ded[-1][1] == lines:
            continue
        ded.append((t, lines))
    if not ded:
        return None

    body = []
    for i, (t, lines) in enumerate(ded):
        st = t + offset
        en = (ded[i + 1][0] + offset) if i + 1 < len(ded) else st + 4.0
        if en - st > 9.0:
            en = st + 9.0
        if en - st < 0.8:
            en = st + 0.8
        if st < 0:
            st, en = 0.0, max(0.8, en - st)
        body.append((st, en, lines))

    out = []
    if source_head:
        # 把来源放在最前面：首句之前若有空档就单独一条，否则并入首句
        first = body[0][0]
        if first >= 1.2:
            out.append((0.2, min(first - 0.15, 3.0), source_head))
        else:
            body[0] = (body[0][0], body[0][1], source_head + body[0][2])
    out.extend(body)

    buf = []
    for i, (st, en, lines) in enumerate(out, 1):
        buf.append(f'{i}\n{srt_time(st)} --> {srt_time(en)}\n' + '\n'.join(lines) + '\n')
    return '\n'.join(buf)


SRT_TS = re.compile(r'(\d{2}):(\d{2}):(\d{2})[,.](\d{3})\s*-->\s*(\d{2}):(\d{2}):(\d{2})[,.](\d{3})')


def shift_srt_text(text, delta):
    def sec(g):
        return int(g[0]) * 3600 + int(g[1]) * 60 + int(g[2]) + int(g[3]) / 1000

    def repl(m):
        g = m.groups()
        st = max(0.0, sec(g[:4]) + delta)
        en = max(st + 0.5, sec(g[4:]) + delta)
        return f'{srt_time(st)} --> {srt_time(en)}'

    return SRT_TS.sub(repl, text)


def shift_srt_file(path, delta):
    with open(path, 'r', encoding='utf-8-sig') as f:
        txt = f.read()
    new = shift_srt_text(txt, delta)
    with open(path, 'w', encoding='utf-8-sig', newline='\n') as f:
        f.write(new)
    return new != txt


# ---------------- 单文件处理 ----------------
class Options:
    def __init__(self, mode='bi', offset=0.0, auto_offset=True, overwrite=False,
                 lang_suffix=False, skip_existing=True, use_duration=True, source_head=True,
                 mt=True):
        self.mode = mode
        self.offset = offset
        self.auto_offset = auto_offset
        self.overwrite = overwrite
        self.lang_suffix = lang_suffix
        self.skip_existing = skip_existing
        self.use_duration = use_duration
        self.source_head = source_head
        self.mt = mt          # 没有官方中文译文时用机翻兜底（SRT 头会标注）


# Web 版挂载 WebDAV / SMB 时由 app.py 注入的文件适配器（exists/size/write/analyze_audio）；
# 桌面版和本地路径下保持 None，行为完全不变。
REMOTE_FS = None


def process_one(path, ne, opt, dry=False, report=None):
    rp = report or (lambda *a, **k: None)
    rf = REMOTE_FS
    base = os.path.splitext(path)[0]
    srt_path = base + ('.zh.srt' if opt.lang_suffix else '.srt')
    res = {'file': path, 'srt': srt_path, 'artist': '', 'title': '', 'song': '',
           'score': 0, 'status': '', 'msg': '', 'offset': 0.0, 'basis': '',
           'has_trans': False, 'song_dur': 0, 'video_dur': 0, 'src': '',
           'lang': '', 'mt': False}

    def _exists(p):
        return rf.exists(p) if rf is not None else os.path.exists(p)

    def _size(p):
        if rf is not None:
            n = rf.size(p)
            if n is None:
                raise OSError('读不到文件大小')
            return int(n)
        return os.path.getsize(p)

    if _exists(srt_path) and opt.skip_existing and not opt.overwrite:
        res.update(status='skip', msg='已有字幕')
        rp('完成', '已有字幕，跳过')
        return res

    try:
        if _size(path) < 1 << 20:          # 空文件/残片直接判失败
            res.update(status='fail', msg='视频文件为空或损坏')
            return res
    except OSError:
        pass

    rp('解析', '识别文件名')
    artist, title = parse_media_name(path)
    res['artist'], res['title'] = artist, title
    if not title:
        res.update(status='fail', msg='无法解析文件名')
        return res

    vdur, mstart, tail = None, None, None
    ainfo = None
    if opt.use_duration:
        rp('解析', '读取视频时长/前奏')
        try:
            ainfo = rf.analyze_audio(path) if rf is not None else analyze_audio(path)
        except Exception:
            ainfo = None
        if not isinstance(ainfo, dict):
            ainfo = {'dur': None, 'onset': None, 'tail': None}
        vdur, mstart, tail = ainfo.get('dur'), ainfo.get('onset'), ainfo.get('tail')
        res['video_dur'] = vdur or 0
        res['tail'] = tail

    rp('搜索', f'多源检索：{artist} {title}'.strip())
    picked = getattr(opt, 'pick', None)
    if picked:
        # 网页里手动选定的词条：跳过搜索与自动匹配，直接用这一条取词
        p = dict(picked)
        src_name = p.get('src') or 'QQ音乐'
        song = {'id': p.get('id'), 'name': p.get('name') or title,
                'artists': [a for a in (p.get('artists') or []) if a]
                           or ([artist] if artist else []),
                'album': p.get('album') or '',
                'duration': float(p.get('duration') or 0),
                'src': src_name, 'title_hit': True, 'picked': True,
                'yt': bool(p.get('yt'))}          # 手动选 YouTube 词条也要保持「待复核」
        cands = [(song, 100.0)]
    else:
        cands = find_songs(ne, artist, title, vdur, name_hint=title)
    # 文件名里根本没歌手时（如 "2EYES Shooting Star MV"），候选艺人必须真的出现在
    # 文件名里，否则很容易被同名英文歌顶替（Shooting Star → 泰星 Bright）。
    if not artist and cands and not picked:
        hint = sim_key(title)
        kept = []
        for cand, cs in cands:
            if any(sim_key(a) and sim_key(a) in hint for a in cand['artists'] if a):
                kept.append((cand, cs))
        if kept:
            cands = kept
        else:
            cands = []
    if not cands or cands[0][1] < SCORE_MAYBE:
        try:
            tiny = _size(path) < 1 << 20
        except OSError:
            tiny = False
        sc0 = cands[0][1] if cands else 0
        res.update(status='fail',
                   msg='视频文件为空或损坏' if tiny else f'未找到匹配歌曲（{sc0:.0f}分）')
        if cands:
            res['song'] = f"{cands[0][0]['name']} - {','.join(cands[0][0]['artists'])}"
        return res

    # 取词：按候选顺序找可用歌词；需要中文时优先「带中文翻译」的候选
    need_zh = opt.mode in ('bi', 'zh')
    song, sc, lrc, tl, skipped = None, 0, '', '', []
    picks = []                     # [(song, score, lrc, tl)]
    for cand, cscore in cands:
        if cscore < SCORE_MAYBE:
            break
        # 歌名对不上、也不是跨语言推定 → 不认（否则同艺人的另一首歌会被顶上来）
        if not cand.get('title_hit') and not cand.get('guess'):
            skipped.append(f"{cand['name']}·歌名不符")
            continue
        if cscore < SCORE_ACCEPT and not artist_overlap(artist, cand):
            # 歌名完全一致 + 时长几乎一致：多半只是艺人中英别名（少女时代 / Girls' Generation）
            same_title = sim_key(cand['name']) == sim_key(title)
            if not vdur or not cand['duration']:
                near = True                    # 读不到时长（如 .ts/现场版），只能靠同名
            else:
                near = abs(vdur - cand['duration']) <= 45
            if not (same_title and near):
                skipped.append(f"{cand['name']}·{','.join(cand['artists'])}·艺人不符")
                continue
            cand['guess'] = True
            cand['alias'] = True
        rp('取词', f"候选 {cscore:.0f}分：{cand['name']} - {','.join(cand['artists'])}")
        got = None
        for cand2 in [cand] + list(cand.get('alts') or []):
            clrc, ctl = ne.lyric(cand2)
            if not clrc:
                continue
            ok, why = lyric_quality(clrc, ctl)
            if not ok:
                skipped.append(f"{cand2['name']}·{why}")
                continue
            if ctl and not is_zh_trans(ctl):      # 韩文原文/罗马音冒充翻译的，丢掉
                ctl = ''
            got = (cand2, clrc, ctl)
            break
        if not got:
            skipped.append(f"{cand['name']}·无可用歌词")
            continue
        picks.append((got[0], cscore, got[1], got[2]))
        if not need_zh or is_zh_trans(got[2]):
            break                                 # 已经拿到中文译文，不用再找
        if len(picks) >= 3:
            break

    if not picks:
        msg = '未找到可用歌词'
        if skipped:
            msg += '（跳过 ' + '、'.join(skipped[:3]) + ('…' if len(skipped) > 3 else '') + '）'
        res.update(status='fail', msg=msg)
        return res

    zh_picks = [p for p in picks if is_zh_trans(p[3])]
    song, sc, lrc, tl = (zh_picks[0] if zh_picks else picks[0])

    res['song'] = f"{song['name']} - {','.join(song['artists'])}"
    res['score'], res['song_dur'] = sc, song['duration']
    res['src'] = song.get('src') or '网易云'
    lang = lyric_lang(lrc)
    res['lang'] = lang
    rp('取词', f"命中（{res['src']}）：{res['song']}"
              + (f" · {LANG_NAME.get(lang, lang)}" if lang else ''))

    # 中文歌：原文本身就是中文，只中文模式直接用
    if opt.mode == 'zh' and lang == 'zh':
        tl = lrc

    # 主源没带中文译文：先找同曲另一源的中文译文贴回时间轴，再考虑机翻
    if need_zh and not is_zh_trans(tl):
        tl = ''
        for alt in (song.get('alts') or []):
            _l2, t2 = ne.lyric(alt)
            if is_zh_trans(t2):
                tl = align_trans(lrc, t2)
                if tl:
                    rp('翻译', f"用{alt.get('name') or '另一源'}的中文译文")
                    break

    res['mt'] = False
    if need_zh and not is_zh_trans(tl) and lang and lang != 'zh' and getattr(opt, 'mt', False):
        rp('翻译', '无官方中文译文，尝试机器翻译')
        mtl = machine_translate(lrc, lang)
        if mtl:
            tl, res['mt'] = mtl, True
    res['has_trans'] = is_zh_trans(tl)
    yt_info = YT_TRACKS.get(str(song.get('id') or '')) if song.get('yt') else None

    if opt.mode == 'zh' and lang != 'zh' and not res['has_trans']:
        res.update(status='maybe', msg=f"无中文翻译（{LANG_NAME.get(lang, lang)}原文），"
                                      "只中文模式不写文件")
        return res

    auto, basis, conf = suggest_offset(vdur, mstart, song['duration'], tail, ainfo)
    off = opt.offset
    applied = bool(opt.auto_offset and auto and conf >= 1)
    if applied:
        off += auto
        res['basis'] = f'自动 {auto:+.1f}s（{basis}）'
    else:
        res['basis'] = (basis + ' · 未套用') if basis else ''
    res['offset'] = round(off, 2)
    res['off_conf'] = conf

    head = None
    if opt.source_head:
        tag = ''
        if res['mt']:
            tag = ' · 中文为机器翻译'
        elif yt_info and yt_info.get('zh'):
            tag = ' · 中文为 YouTube %s字幕' % (yt_info.get('zh_kind') or '')
        elif need_zh and lang and lang != 'zh' and not res['has_trans']:
            tag = f' · {LANG_NAME.get(lang, lang)}原文，无中文翻译'
        head = [f"《{song['name']}》  {', '.join(song['artists'])}",
                f"歌词来源：{res['src']}{tag}  ID {song['id']}"]

    rp('生成', f'偏移 {off:+.1f}s')
    srt = make_srt(lrc, tl, opt.mode, off, head)
    if not srt:
        res.update(status='fail', msg='歌词无时间轴')
        return res

    # 跨语言推定的结果永不判为「成功」，一律进待复核
    res['status'] = ('ok' if (sc >= SCORE_ACCEPT and not song.get('guess')
                              and not song.get('yt')) else 'maybe')
    notes = []
    if song.get('picked'):
        notes.append('手动选定词条')
    if song.get('yt'):
        notes.append('YouTube 视频字幕（自动/人工），断句与时间轴随该视频，建议复核')
        if yt_info and yt_info.get('all'):
            notes.append('字幕轨：' + '、'.join(yt_info['all']))
    if sc < SCORE_ACCEPT:
        notes.append('低置信度，建议复核')
    if song.get('alias'):
        notes.append('歌名一致但艺人名对不上（中英/韩英别名或读不到时长），建议核对')
    elif song.get('guess'):
        notes.append('歌名跨语言，按艺人+时长推定，务必核对')
    if conf == 0 and basis:
        notes.append(basis)
        if res['status'] == 'ok':
            res['status'] = 'maybe'
    if res['mt']:
        notes.append('中文为机器翻译，建议校对')
    elif need_zh and lang and lang != 'zh' and not res['has_trans']:
        notes.append(f'该曲无中文翻译（{LANG_NAME.get(lang, lang)}原文）')
        if res['status'] == 'ok':
            res['status'] = 'maybe'
    if skipped:
        notes.append(f"跳过 {len(skipped)} 个纯音乐/无词候选")
    res['msg'] = '；'.join(notes)
    if not dry:
        # 绝不拿「待复核 / 失败」的结果覆盖已有字幕：除非是用户在网页里手动选定的词条
        keep_old = (res['status'] != 'ok' and not song.get('picked')
                    and _exists(srt_path))
        if keep_old:
            res['kept'] = True
            tag = '待复核' if res['status'] == 'maybe' else '失败'
            res['msg'] = '；'.join(x for x in (
                res['msg'], f'已保留原有字幕：本次结果{tag}，未覆盖') if x)
            rp('跳过', '保留原字幕（新结果未达标）')
        else:
            rp('写入', os.path.basename(srt_path))
            try:
                if rf is not None:
                    rf.write(srt_path, srt)
                else:
                    with open(srt_path, 'w', encoding='utf-8-sig', newline='\n') as f:
                        f.write(srt)
            except Exception as e:
                res.update(status='fail', msg=f'写入失败：{e}')
    return res


def collect_videos(folder, recursive=True):
    out = []
    if recursive:
        for root, dirs, files in os.walk(folder):
            dirs[:] = [d for d in dirs if not d.startswith('.')]
            for f in files:
                if f.lower().endswith(VIDEO_EXT):
                    out.append(os.path.join(root, f))
    else:
        for f in os.listdir(folder):
            p = os.path.join(folder, f)
            if os.path.isfile(p) and f.lower().endswith(VIDEO_EXT):
                out.append(p)
    return sorted(out)


# ---------------- 记录 ----------------
CSV_HEAD = ['状态', '得分', '偏移', '依据', '文件', '歌手', '歌名', '匹配歌曲', '说明']


def write_csv(rows, folder):
    """把处理记录写到 folder；该目录不可写（网络盘/权限）时退回当前目录。"""
    def dump(path):
        with open(path, 'w', encoding='utf-8-sig', newline='') as f:
            w = csv.writer(f)
            w.writerow(CSV_HEAD)
            for r in rows:
                w.writerow([r['status'], f"{r.get('score', 0):.0f}", r.get('offset', 0),
                            r.get('basis', ''), r['file'], r.get('artist', ''),
                            r.get('title', ''), r.get('song', ''), r.get('msg', '')])

    target = os.path.join(folder or os.getcwd(), '_歌词下载记录.csv')
    try:
        dump(target)
        return target
    except OSError:
        alt = os.path.join(os.getcwd(), '_歌词下载记录.csv')
        if os.path.abspath(alt) != os.path.abspath(target):
            try:
                dump(alt)
                return alt
            except OSError:
                pass
        return ''


# ---------------- 命令行 ----------------
def run_cli(argv):
    import argparse
    # 允许把目录直接当第一个参数写：--cli "D:\\MV" --dry
    if '--path' not in argv:
        for i, a in enumerate(argv):
            if not a.startswith('-'):
                argv = argv[:i] + ['--path', a] + argv[i + 1:]
                break
    ap = argparse.ArgumentParser(description='MV 歌词字幕自动下载（网易云）')
    ap.add_argument('--path', required=True)
    ap.add_argument('--mode', default='bi', choices=['bi', 'zh', 'orig'])
    ap.add_argument('--offset', type=float, default=0.0)
    ap.add_argument('--auto-offset', action='store_true', default=True,
                    help='按片头自动偏移（默认开）')
    ap.add_argument('--no-auto-offset', dest='auto_offset', action='store_false',
                    help='不按片头偏移，只按 --offset')
    ap.add_argument('--overwrite', action='store_true')
    ap.add_argument('--lang-suffix', action='store_true')
    ap.add_argument('--no-recursive', action='store_true')
    ap.add_argument('--no-duration', action='store_true')
    ap.add_argument('--dry', action='store_true')
    ap.add_argument('--no-mt', action='store_true', help='没有官方中文译文时不用机翻')
    ap.add_argument('--workers', type=int, default=3)
    ap.add_argument('--only', default='', help='只处理文件名包含该关键字的视频')
    a = ap.parse_args(argv)

    opt = Options(mode=a.mode, offset=a.offset, auto_offset=a.auto_offset,
                  overwrite=a.overwrite, lang_suffix=a.lang_suffix,
                  skip_existing=not a.overwrite, use_duration=not a.no_duration,
                  mt=not a.no_mt)
    reset_mt()
    files = collect_videos(a.path, not a.no_recursive)
    if a.only:
        files = [f for f in files if a.only.lower() in os.path.basename(f).lower()]
    print(f'视频 {len(files)} 个')
    ne = LyricsPool()
    stats, rows = {}, []

    def work(p):
        try:
            return process_one(p, ne, opt, dry=a.dry)
        except Exception as e:
            return {'file': p, 'srt': '', 'artist': '', 'title': '', 'song': '', 'score': 0,
                    'status': 'fail', 'msg': f'异常 {e}', 'offset': 0, 'basis': ''}

    with ThreadPoolExecutor(max_workers=max(1, a.workers)) as ex:
        for i, r in enumerate(ex.map(work, files), 1):
            stats[r['status']] = stats.get(r['status'], 0) + 1
            rows.append(r)
            flag = {'ok': '✔', 'maybe': '?', 'skip': '-', 'fail': '✘'}.get(r['status'], ' ')
            print(f'{flag} {i:4d}/{len(files)}  {os.path.basename(r["file"])[:52]:<54} '
                  f'{r["score"]:3.0f}  {r.get("offset", 0):+5.1f}s  {r.get("msg", "")}')

    print(f"\n成功 {stats.get('ok', 0)} | 待复核 {stats.get('maybe', 0)} | "
          f"跳过 {stats.get('skip', 0)} | 失败 {stats.get('fail', 0)}")
    print('记录：', write_csv(rows, os.getcwd() if a.dry else a.path))


# ---------------- 图形界面 ----------------
C = {
    'bg': '#14171c', 'card': '#1d2127', 'card2': '#232830', 'line': '#2e343d',
    'fg': '#e6e9ee', 'muted': '#8892a0', 'accent': '#4f8cff', 'accent2': '#3a6fd8',
    'ok': '#3fb950', 'warn': '#d29922', 'err': '#f2545b', 'skip': '#6b7684',
}
FONT = 'Microsoft YaHei UI'


def run_gui():
    import tkinter as tk
    from tkinter import ttk, filedialog, messagebox

    root = tk.Tk()
    root.title('MV 歌词字幕自动下载')
    lw, lh = root.winfo_screenwidth(), root.winfo_screenheight()
    w, h = min(1150, lw - 140), min(880, lh - 120)
    root.geometry(os.environ.get('MVS_UI_SIZE') or
                  f'{w}x{h}+{max(0, (lw - w) // 2)}+{max(0, (lh - h) // 2 - 24)}')
    root.minsize(920, 620)
    root.configure(bg=C['bg'])

    st = ttk.Style(root)
    try:
        st.theme_use('clam')
    except Exception:
        pass
    st.configure('TCombobox', fieldbackground=C['card2'], background=C['card2'],
                 foreground=C['fg'], arrowcolor=C['fg'], borderwidth=0, padding=4)
    st.map('TCombobox', fieldbackground=[('readonly', C['card2'])],
           foreground=[('readonly', C['fg'])])
    st.configure('TProgressbar', background=C['accent'], troughcolor=C['card2'],
                 borderwidth=0, thickness=6)
    st.configure('Treeview', background=C['card'], fieldbackground=C['card'],
                 foreground=C['fg'], rowheight=26, borderwidth=0, font=(FONT, 9))
    st.configure('Treeview.Heading', background=C['card2'], foreground=C['muted'],
                 borderwidth=0, font=(FONT, 9))
    st.map('Treeview', background=[('selected', '#2b3a55')],
           foreground=[('selected', '#ffffff')])
    st.layout('Treeview', [('Treeview.treearea', {'sticky': 'nswe'})])

    def card(parent, **kw):
        f = tk.Frame(parent, bg=C['card'], highlightbackground=C['line'],
                     highlightthickness=1, bd=0)
        return f

    def label(parent, text, size=9, color=None, bold=False, bg=None):
        return tk.Label(parent, text=text, bg=bg or C['card'], fg=color or C['fg'],
                        font=(FONT, size, 'bold' if bold else 'normal'))

    def button(parent, text, cmd, kind='ghost', width=10):
        bg = {'primary': C['accent'], 'ghost': C['card2'], 'danger': '#3a2124'}[kind]
        fg = {'primary': '#ffffff', 'ghost': C['fg'], 'danger': C['err']}[kind]
        b = tk.Button(parent, text=text, command=cmd, width=width, bg=bg, fg=fg,
                      activebackground=C['accent2'] if kind == 'primary' else C['line'],
                      activeforeground=fg, relief='flat', bd=0, cursor='hand2',
                      font=(FONT, 9), padx=6, pady=6)
        return b

    # ---- 顶部标题 ----
    header = tk.Frame(root, bg=C['bg'])
    header.pack(fill='x', padx=18, pady=(14, 4))
    tk.Label(header, text='MV 歌词字幕自动下载', bg=C['bg'], fg=C['fg'],
             font=(FONT, 15, 'bold')).pack(side='left')
    tk.Label(header, text='网易云歌词 + 中文翻译', bg=C['bg'],
             fg=C['muted'], font=(FONT, 9)).pack(side='left', padx=10, pady=(6, 0))
    tk.Label(header, text='v2.1', bg=C['bg'], fg=C['skip'],
             font=(FONT, 8)).pack(side='right', pady=(8, 0))
    tk.Label(header, text='偏了可双击表格行微调', bg=C['bg'], fg=C['skip'],
             font=(FONT, 8)).pack(side='right', pady=(8, 0), padx=(0, 10))

    # ---- 路径条 ----
    bar = card(root)
    bar.pack(fill='x', padx=18, pady=(2, 4))
    path_var = tk.StringVar()
    entry = tk.Entry(bar, textvariable=path_var, bg=C['card'], fg=C['muted'],
                     insertbackground=C['fg'], relief='flat', font=(FONT, 10), bd=0)
    entry.pack(side='left', fill='x', expand=True, padx=(14, 8), pady=9)
    PH = '点右侧「选择文件夹」，或直接粘贴 MV 文件夹路径'
    path_var.set(PH)
    entry.bind('<FocusIn>', lambda e: (path_var.set('') if path_var.get() == PH else None,
                                       entry.configure(fg=C['fg'])))
    entry.bind('<FocusOut>', lambda e: (path_var.set(PH) if not path_var.get().strip() else None,
                                        entry.configure(fg=C['fg'] if path_var.get() != PH else C['muted'])))
    button(bar, '选择文件夹', lambda: pick(), 'ghost', 12).pack(side='left', padx=(0, 10), pady=8)

    # ---- 选项条 ----
    opt_bar = card(root)
    opt_bar.pack(fill='x', padx=18, pady=4)
    r1 = tk.Frame(opt_bar, bg=C['card'])
    r1.pack(fill='x', padx=12, pady=(9, 2))
    r2 = tk.Frame(opt_bar, bg=C['card'])
    r2.pack(fill='x', padx=12, pady=(0, 9))

    label(r1, '字幕内容', 9, C['muted']).pack(side='left', padx=(2, 6))
    mode_cb = ttk.Combobox(r1, width=10, state='readonly', values=['原文+中文', '只中文', '只原文'])
    mode_cb.current(0)
    mode_cb.pack(side='left')

    label(r1, '整体偏移', 9, C['muted']).pack(side='left', padx=(22, 6))
    off_var = tk.StringVar(value='0')
    tk.Spinbox(r1, from_=-180, to=180, increment=0.5, width=6, textvariable=off_var,
               bg=C['card2'], fg=C['fg'], relief='flat', insertbackground=C['fg'],
               buttonbackground=C['card2'], font=(FONT, 9)).pack(side='left')
    label(r1, '秒', 9, C['muted']).pack(side='left', padx=(4, 0))

    v = {}
    def chk(parent, text, default=True):
        var = tk.BooleanVar(value=default)
        tk.Checkbutton(parent, text=text, variable=var, bg=C['card'], fg=C['fg'],
                       selectcolor=C['card2'], activebackground=C['card'],
                       activeforeground=C['fg'], font=(FONT, 9), bd=0,
                       highlightthickness=0, cursor='hand2').pack(side='left', padx=(0, 15))
        return var

    v['auto'] = chk(r1, '按片头偏移')
    v['dur'] = chk(r2, '读视频时长')
    v['head'] = chk(r2, '开头标注来源')
    v['skip'] = chk(r2, '跳过已有')
    v['suffix'] = chk(r2, '命名 .zh.srt', False)
    v['over'] = chk(r2, '覆盖已有', False)
    v['mt'] = chk(r2, '无中文时机翻')
    tk.Label(r2, text='没有官方中文译文时会用机翻，字幕头标注「中文为机器翻译」',
             bg=C['card'], fg=C['skip'], font=(FONT, 8)).pack(side='right')

    # ---- 进度区 ----
    prog_card = card(root)
    prog_card.pack(fill='x', padx=18, pady=4)
    p1 = tk.Frame(prog_card, bg=C['card'])
    p1.pack(fill='x', padx=12, pady=(9, 3))
    cur_lbl = tk.Label(p1, text='就绪', bg=C['card'], fg=C['fg'], font=(FONT, 10, 'bold'),
                       anchor='w')
    cur_lbl.pack(side='left')
    stage_lbl = tk.Label(p1, text='', bg=C['card'], fg=C['accent'], font=(FONT, 9), anchor='e')
    stage_lbl.pack(side='right')
    prog = ttk.Progressbar(prog_card, mode='determinate')
    prog.pack(fill='x', padx=12, pady=(0, 5))
    p2 = tk.Frame(prog_card, bg=C['card'])
    p2.pack(fill='x', padx=12, pady=(0, 9))
    counters = {}
    for key, name, color in (('ok', '成功', C['ok']), ('maybe', '待复核', C['warn']),
                             ('skip', '跳过', C['skip']), ('fail', '失败', C['err'])):
        lb = tk.Label(p2, text=f'{name} 0', bg=C['card'], fg=color, font=(FONT, 9))
        lb.pack(side='left', padx=(0, 16))
        counters[key] = (lb, name, color)

    # ---- 细节日志（把每一步都摊在主界面，不再弹窗） ----
    log_wrap = tk.Frame(prog_card, bg=C['card'])
    log_wrap.pack(fill='x', padx=12, pady=(0, 10))
    log_box = tk.Text(log_wrap, height=6, bg=C['card2'], fg=C['muted'], relief='flat', bd=0,
                      font=(FONT, 8), padx=8, pady=6, wrap='word', cursor='arrow',
                      insertbackground=C['fg'], spacing1=1, spacing3=1)
    log_sb = ttk.Scrollbar(log_wrap, orient='vertical', command=log_box.yview)
    log_box.configure(yscrollcommand=log_sb.set, state='disabled')
    log_box.pack(side='left', fill='both', expand=True)
    log_sb.pack(side='right', fill='y')
    for tag, col in (('dim', C['skip']), ('ok', C['ok']), ('warn', C['warn']),
                     ('err', C['err']), ('info', C['accent'])):
        log_box.tag_configure(tag, foreground=col)

    def log_line(text, tag='dim'):
        log_box.configure(state='normal')
        log_box.insert('end', text + '\n', tag)
        n = int(log_box.index('end-1c').split('.')[0])
        if n > 400:
            log_box.delete('1.0', f'{n - 400}.0')
        log_box.see('end')
        log_box.configure(state='disabled')

    def log_clear():
        log_box.configure(state='normal')
        log_box.delete('1.0', 'end')
        log_box.configure(state='disabled')

    # ---- 表格 ----
    table_card = card(root)
    table_card.pack(fill='both', expand=True, padx=18, pady=4)
    cols = ('status', 'file', 'artist', 'title', 'song', 'score', 'offset', 'basis')
    heads = {'status': '状态', 'file': '文件', 'artist': '识别歌手', 'title': '识别歌名',
             'song': '匹配歌曲', 'score': '得分', 'offset': '偏移', 'basis': '依据'}
    widths = {'status': 52, 'file': 206, 'artist': 94, 'title': 110, 'song': 168,
              'score': 42, 'offset': 54, 'basis': 180}
    tw = tk.Frame(table_card, bg=C['card'])
    tw.pack(fill='both', expand=True, padx=8, pady=8)
    tree = ttk.Treeview(tw, columns=cols, show='headings', selectmode='browse', height=8)
    for c in cols:
        tree.heading(c, text=heads[c], anchor='w')
        tree.column(c, width=widths[c], anchor='w', stretch=(c in ('file', 'song')))
    vs = ttk.Scrollbar(tw, orient='vertical', command=tree.yview)
    tree.configure(yscrollcommand=vs.set)
    tree.pack(side='left', fill='both', expand=True)
    vs.pack(side='right', fill='y')
    tree.tag_configure('ok', foreground=C['ok'])
    tree.tag_configure('maybe', foreground=C['warn'])
    tree.tag_configure('fail', foreground=C['err'])
    tree.tag_configure('skip', foreground=C['skip'])
    tree.tag_configure('run', foreground=C['accent'])

    # ---- 底部按钮 ----
    bottom = tk.Frame(root, bg=C['bg'])
    bottom.pack(fill='x', padx=18, pady=(4, 14))
    start_btn = button(bottom, '▶  开始下载', None, 'primary', 14)
    start_btn.pack(side='left')
    stop_btn = button(bottom, '■  停止', None, 'danger', 10)
    stop_btn.pack(side='left', padx=8)
    stop_btn.configure(state='disabled')

    def open_folder():
        folder = state.get('folder') or ''
        if folder and os.path.isdir(folder):
            try:
                os.startfile(folder)
            except Exception:
                pass
    button(bottom, '打开文件夹', open_folder, 'ghost', 10).pack(side='left', padx=8)

    hint = tk.Label(bottom, text='双击表格某行可微调该文件的字幕偏移（±0.5s）',
                    bg=C['bg'], fg=C['muted'], font=(FONT, 9))
    hint.pack(side='left', padx=12)

    # ---- 状态 ----
    state = {'running': False, 'stop': threading.Event(), 'rows': {}, 'total': 0,
             'done': 0, 'folder': '', 'opt': None}
    q = queue.Queue()

    def pick():
        d = filedialog.askdirectory()
        if d:
            path_var.set(d)

    def reset_counts():
        for k, (lb, name, color) in counters.items():
            lb.configure(text=f'{name} 0')

    def add_count(status):
        if status in counters:
            lb, name, color = counters[status]
            cur = int(lb.cget('text').split()[-1]) + 1
            lb.configure(text=f'{name} {cur}')

    def insert_row(r):
        iid = tree.insert('', 'end', values=(
            '排队', os.path.basename(r['file']), '', '', '', '', '', ''), tags=('run',))
        state['rows'][iid] = r
        state['iid_by_path'] = state.get('iid_by_path', {})
        state['iid_by_path'][r['file']] = iid
        return iid

    def update_row(r, status=None):
        iid = state.get('iid_by_path', {}).get(r['file'])
        if not iid:
            return
        stt = status or r.get('status', '')
        icon = {'ok': '✔', 'maybe': '?', 'skip': '—', 'fail': '✘', 'run': '⋯'}.get(stt, stt)
        detail = '；'.join(x for x in (r.get('basis', ''), r.get('msg', '')) if x)
        tree.item(iid, values=(
            icon, os.path.basename(r['file']), r.get('artist', ''), r.get('title', ''),
            r.get('song', ''), f"{r.get('score', 0):.0f}" if r.get('score') else '',
            f"{r.get('offset', 0):+.1f}s" if r.get('offset') else '',
            detail), tags=(stt or 'run',))
        if stt in ('ok', 'maybe', 'fail'):
            tree.see(iid)

    def start():
        folder = path_var.get().strip()
        if not folder or folder == PH or not os.path.isdir(folder):
            messagebox.showwarning('提示', '请先选择有效的文件夹')
            return
        if not ffmpeg_exe():
            if not messagebox.askokcancel('缺少组件',
                                          '未找到 ffmpeg，无法读取视频时长与前奏检测。\n'
                                          '可执行：pip install imageio-ffmpeg\n\n继续（偏移将按 0 处理）？'):
                return
        mode_map = {'原文+中文': 'bi', '只中文': 'zh', '只原文': 'orig'}
        try:
            goff = float(off_var.get() or 0)
        except ValueError:
            goff = 0.0
        state['opt'] = Options(mode=mode_map.get(mode_cb.get(), 'bi'), offset=goff,
                               auto_offset=v['auto'].get(), overwrite=v['over'].get(),
                               lang_suffix=v['suffix'].get(), skip_existing=v['skip'].get(),
                               use_duration=v['dur'].get(), source_head=v['head'].get(),
                               mt=v['mt'].get())
        reset_mt()
        files = collect_videos(folder, True)
        if not files:
            messagebox.showinfo('提示', '该文件夹下没有视频文件')
            return
        tree.delete(*tree.get_children())
        state['rows'].clear()
        state['iid_by_path'] = {}
        state['total'], state['done'] = len(files), 0
        state['folder'] = folder
        state['stop'].clear()
        prog['maximum'] = len(files)
        prog['value'] = 0
        reset_counts()
        log_clear()
        log_line(f'开始处理：{folder}', 'info')
        log_line(f'共 {len(files)} 个视频，并发 3 路；每步进展都会记在这里', 'dim')
        cur_lbl.configure(text=f'准备处理 {len(files)} 个视频')
        stage_lbl.configure(text='')
        for f in files:
            insert_row({'file': f, 'status': '', 'artist': '', 'title': '', 'song': '',
                        'score': 0, 'offset': 0, 'basis': ''})
        start_btn.configure(state='disabled')
        stop_btn.configure(state='normal')
        state['running'] = True
        threading.Thread(target=batch, args=(files, state['opt']), daemon=True).start()

    def batch(files, opt):
        ne = LyricsPool()

        def rep(path, stage, info):
            q.put(('stage', path, stage, info))

        def work(p):
            if state['stop'].is_set():
                return None
            try:
                return process_one(p, ne, opt, report=lambda s, i: rep(p, s, i))
            except Exception as e:
                return {'file': p, 'srt': '', 'artist': '', 'title': '', 'song': '',
                        'score': 0, 'status': 'fail', 'msg': f'异常：{e}',
                        'offset': 0, 'basis': ''}

        with ThreadPoolExecutor(max_workers=3) as ex:
            for r in ex.map(work, files):
                if r is None:
                    break
                q.put(('result', r))
        q.put(('done', None))

    def stop():
        state['stop'].set()
        cur_lbl.configure(text='正在停止…')
        stop_btn.configure(state='disabled')

    def pump():
        try:
            while True:
                kind, *payload = q.get_nowait()
                if kind == 'stage':
                    path, stage, info = payload
                    cur_lbl.configure(text=os.path.basename(path)[:52])
                    stage_lbl.configure(text=f'{stage}　{info}')
                    log_line(f'··· {os.path.basename(path)[:38]}　[{stage}] {info}', 'dim')
                elif kind == 'result':
                    r = payload[0]
                    if r is None:
                        continue
                    state['done'] += 1
                    prog['value'] = state['done']
                    update_row(r)
                    add_count(r['status'])
                    if r['status'] in ('ok', 'maybe', 'fail'):
                        state['rows'][state['iid_by_path'][r['file']]] = r
                    mark = {'ok': '✔', 'maybe': '?', 'skip': '—', 'fail': '✘'}.get(
                        r['status'], '·')
                    tag = {'ok': 'ok', 'maybe': 'warn', 'fail': 'err'}.get(r['status'], 'dim')
                    tail = r.get('song') or r.get('msg', '')
                    log_line(f"{mark} {os.path.basename(r['file'])[:38]}  "
                             f"{r.get('score', 0):.0f}分  {tail}", tag)
                    cur_lbl.configure(
                        text=f"已完成 {state['done']} / {state['total']}")
                elif kind == 'done':
                    finish()
        except queue.Empty:
            pass
        root.after(120, pump)

    def finish():
        state['running'] = False
        start_btn.configure(state='normal')
        stop_btn.configure(state='disabled')
        stage_lbl.configure(text='已结束')
        cur_lbl.configure(text=f"处理完成，共 {state['done']} / {state['total']}")
        log_line(f"全部结束：处理 {state['done']} / {state['total']}", 'info')
        export_csv(silent=True)

    def export_csv(silent=False):
        rows = [r for r in state['rows'].values() if r.get('status')]
        if not rows:
            if not silent:
                messagebox.showinfo('提示', '还没有结果')
            return
        path = write_csv(rows, state['folder'])
        if not silent:
            if path:
                messagebox.showinfo('已导出', path)
            else:
                messagebox.showerror('导出失败', '目标目录与当前目录都不可写')

    # ---- 双击微调 ----
    def on_double(event):
        iid = tree.focus()
        r = state['rows'].get(iid)
        if not r:
            return
        tune_dialog(r)

    def tune_dialog(r):
        srt = r.get('srt') or os.path.splitext(r['file'])[0] + '.srt'
        if not os.path.exists(srt):
            messagebox.showinfo('提示', '该文件还没有生成字幕')
            return
        d = tk.Toplevel(root)
        d.title('微调字幕偏移')
        d.configure(bg=C['card'])
        d.geometry('460x230')
        d.transient(root)
        tk.Label(d, text=os.path.basename(r['file']), bg=C['card'], fg=C['fg'],
                 font=(FONT, 10, 'bold'), wraplength=420, justify='left').pack(padx=16, pady=(14, 4), anchor='w')
        info = f"建议偏移 {r.get('offset', 0):+.1f}s" + (f"（{r.get('basis')}）" if r.get('basis') else '')
        tk.Label(d, text=info, bg=C['card'], fg=C['muted'], font=(FONT, 9)).pack(padx=16, anchor='w')
        tk.Label(d, text='输入要移动的秒数（正数=歌词延后，负数=提前）', bg=C['card'], fg=C['muted'],
                 font=(FONT, 9)).pack(padx=16, pady=(10, 2), anchor='w')
        var = tk.StringVar(value='0.5')
        e = tk.Entry(d, textvariable=var, bg=C['card2'], fg=C['fg'], insertbackground=C['fg'],
                     relief='flat', font=(FONT, 11))
        e.pack(padx=16, fill='x')
        e.focus_set()

        def apply(delta):
            try:
                shift_srt_file(srt, float(delta))
            except Exception as ex:
                messagebox.showerror('失败', str(ex))
                return
            r['offset'] = round(r.get('offset', 0) + float(delta), 2)
            tree.item(iid=state['iid_by_path'][r['file']],
                      values=(tree.item(state['iid_by_path'][r['file']], 'values')[0],
                              os.path.basename(r['file']), r.get('artist', ''),
                              r.get('title', ''), r.get('song', ''),
                              f"{r.get('score', 0):.0f}",
                              f"{r['offset']:+.1f}s", '手动调整'))

        btns = tk.Frame(d, bg=C['card'])
        btns.pack(padx=16, pady=14, fill='x')
        for t in ('-1', '-0.5', '+0.5', '+1'):
            button(btns, t, lambda t=t: apply(t), 'ghost', 6).pack(side='left', padx=3)
        button(btns, '应用', lambda: apply(var.get() or 0), 'primary', 8).pack(side='right')

    tree.bind('<Double-1>', on_double)
    start_btn.configure(command=start)
    stop_btn.configure(command=stop)

    # 按内容自适应窗口尺寸，避免在高 DPI 下控件被裁切
    root.update_idletasks()
    need_w = min(lw - 16, max(w, root.winfo_reqwidth() + 4))
    need_h = min(lh - 56, max(h, root.winfo_reqheight() + 4))
    root.geometry(f'{need_w}x{need_h}+{max(0, (lw - need_w) // 2)}+{max(0, (lh - need_h) // 2 - 20)}')

    root.after(120, pump)

    # 仅用于开发自检：MVS_UI_RUN 指定目录则自动开跑
    auto_dir = os.environ.get('MVS_UI_RUN')
    if auto_dir:
        path_var.set(auto_dir)
        root.after(400, start)

    # 仅用于开发自检：设置 MVS_UI_SNAP 环境变量时自动截图退出
    snap = os.environ.get('MVS_UI_SNAP')
    if snap:
        def _snap():
            try:
                from PIL import ImageGrab
                if os.environ.get('MVS_UI_SNAP_FIT'):
                    root.geometry(os.environ['MVS_UI_SNAP_FIT'])
                root.update_idletasks(); root.lift(); root.focus_force()
                time.sleep(0.4); root.update()
                x, y = root.winfo_rootx(), root.winfo_rooty()
                w, h = root.winfo_width(), root.winfo_height()
                ImageGrab.grab((max(0, x - 8), max(0, y - 34), x + w + 8, y + h + 8)).save(snap)
                print(f'已截图 {snap}  窗口 {root.winfo_width()}x{root.winfo_height()}')
            except Exception as e:
                print('截图失败', e)
            root.destroy()
        root.after(int(os.environ.get('MVS_UI_SNAP_DELAY', '1200')), _snap)

    root.mainloop()


if __name__ == '__main__':
    if '--cli' in sys.argv:
        sys.argv.remove('--cli')
        run_cli(sys.argv[1:])
    else:
        try:
            run_gui()
        except Exception:
            traceback.print_exc()
            try:
                input('出错了，按回车退出…')
            except Exception:
                pass
