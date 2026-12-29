# MV 歌词字幕自动下载（Web 版）

把 MV 文件夹变成带中文字幕的文件夹：自动识别「歌手 - 歌名」、匹配中文歌词、校准时间轴，写出同名 `.zh.srt`。
自带媒体库页面，可按歌手浏览、全屏播放、调整字幕；也支持挂载 WebDAV / SMB 共享。

**一条命令起服务，镜像内置全部依赖，部署时不需要联网装任何东西。**

| 项目 | 说明 |
|---|---|
| 镜像 | [`njsfcy/mvlyrics:4.10`](https://hub.docker.com/r/njsfcy/mvlyrics)（`latest` 同版本） |
| 体积 / 平台 | 约 100 MB / linux-amd64 |
| 端口 | `20213` |

## 界面预览

| 批量下载歌词主界面 | 媒体库首页（最新 / 热门） |
| --- | --- |
| ![批量下载歌词主界面](docs/screenshots/01-lyrics.jpg) | ![媒体库首页](docs/screenshots/02-library-home.jpg) |
| **歌手页（简介 / 下载字幕 / 检索资料）** | **全屏播放器（双语字幕）** |
| ![歌手页](docs/screenshots/04-artist-page.jpg) | ![全屏播放器](docs/screenshots/06-theater.jpg) |

<p align="center">
  <img src="docs/screenshots/05-lyrics-adjust.jpg" width="820" alt="歌词调整">
  <br><sub>歌词调整：整体偏移 / 对准选中句 / 保存到字幕</sub>
</p>

## 主要功能

- **批量下载字幕**：递归扫描目录，按「歌手 - 歌名」自动搜索网易云 / QQ 音乐 / YouTube 字幕，匹配打分并生成 `.zh.srt`，已有字幕默认跳过
- **人工复核与校准**：可疑条目可复核或重下；内置播放器边看边调偏移，满意再写回
- **媒体库**：把 MV 目录设为媒体库（本地目录 / WebDAV / SMB），按歌手分组浏览，首页「最新 / 热门」，自动匹配歌手照片、中文名和简介
- **全屏播放**：点 MV 直接播放，字幕自动叠加，进度可拖动，右上角「歌词调整」可微调并保存字幕
- **远程挂载**：支持 WebDAV / SMB 共享，不用挂载到系统，网络慢时浏览和播放也不卡
- **歌手文件夹资料**：歌手目录自动保存 `cover.jpg`（照片）和 `artist.nfo`（简介），不写单曲 `.nfo`

## 快速开始

### docker run

```bash
docker run -d --name mvlyrics \
  -p 20213:20213 \
  -v /你的/MV目录:/mv \
  -v /你的配置目录:/config \
  -e TZ=Asia/Shanghai \
  -e MVS_CONFIG=/config/settings.json \
  --restart unless-stopped \
  njsfcy/mvlyrics:4.10
```

打开 `http://NAS地址:20213`。

### docker compose

```yaml
services:
  mvlyrics:
    image: njsfcy/mvlyrics:4.10
    container_name: mvlyrics
    ports:
      - "20213:20213"
    volumes:
      - /你的/MV目录:/mv
      - /你的配置目录:/config
    environment:
      - TZ=Asia/Shanghai
      - MVS_ROOT=/mv
      - MVS_CONFIG=/config/settings.json
      - MVS_WORKERS=3
    restart: unless-stopped
```

> 建议把 `MVS_CONFIG` 指到 `/config/settings.json`，否则设置写在容器里，重建容器会丢。
> 媒体库列表和照片缓存也可以放到 `/config`：`MVS_LIBS=/config/libraries.json`、`MVS_PHOTOS=/config/photo_cache`。

## 怎么用

### 1. 批量下载字幕

1. 点「浏览…」选择曲库里的文件夹（可选本地目录、WebDAV、SMB）
2. 在「歌词设置」里选择歌词来源、字幕内容（原文 / 译文 / 双语）、偏移、是否跳过已有字幕
3. 点「▶ 开始下载」，等待逐条匹配
4. 对「待复核 / 失败」的行，可以「预览校准」「选词」「重新下载」或「通过」
5. 生成的 `.zh.srt` 与视频同目录，同名播放器会自动加载

### 2. 偏移校准怎么用

自动对齐后如果字幕和画面差了一点，可以这样校：

1. 在列表里点该行的「预览校准」，或播放时点右上角「歌词调整」，打开校准窗
2. 调偏移：
   - **整体偏移**：整首字幕统一平移，适合固定片头
   - **按片头偏移**：自动按视频实际片头算出要平移多少秒
   - 手动微调：`-0.5` / `+0.5` 粗调，方向键按 5 毫秒细调；也可以点某一句「对准选中句」
3. 调满意后点「保存到字幕」，时间轴写回同名 `.srt`（本地、远程都一样）
4. 「重下歌词」会丢弃改动重新抓取（远程库不支持）

列表里的偏移徽章：**偏移可信**可以直接用；**偏移存疑**建议看一眼依据再定；**未套用**表示这次没有自动偏移。

### 3. 媒体库

- 点顶部「媒体库」→「＋ 新建」，选择目录类型并保存，即可把任意目录设为媒体库
- 首页展示每个媒体库的「最新 / 热门」；进入媒体库可按中文名搜索歌手、刷新、增删
- 点歌手进入歌手页：右上角「下载字幕」按当前设置给这位歌手批量下字幕，「检索资料」重新抓取照片和简介
- 点任意 MV 全屏播放；播放器右上角「歌词调整」可调偏移并保存到字幕

### 4. 远程挂载（WebDAV / SMB）

「＋ 新建」弹窗顶部选择 **WebDAV** 或 **SMB 共享**，填地址、账号、密码（SMB 还需共享名和端口），点「测试连接」确认能列出子目录后保存。
远程媒体库同样支持浏览、播放、下载字幕（`.srt` 写回远程），也可以在「歌词字幕」页的「浏览…」窗口直接进入远程目录；任一处添加的挂载两边共用。

远程库需要注意：

- 视频只读，不能「重下歌词」，也不能选词替换；但可以照常预览、调偏移、把字幕保存回远程
- 远程目录里已有同名 `.srt` / `.zh.srt` 就会显示字幕；要新下载字幕，在「歌词字幕」页的 WebDAV / SMB 页签选它再「开始下载」
- 歌手资料（`cover.jpg` / `artist.nfo`）只写本地库，远程库不写文件

## 环境变量

| 变量 | 默认 | 说明 |
|---|---|---|
| `MVS_PORT` | `20213` | 监听端口 |
| `MVS_ROOT` | `/mv` | 本地曲库根目录（容器内） |
| `MVS_CONFIG` | `/app/settings.json` | 设置文件，建议 `/config/settings.json` |
| `MVS_WORKERS` | `3` | 并发下载数，NAS 性能弱可调 1~2 |
| `MVS_LIBS` | `/app/libraries.json` | 媒体库列表，建议 `/config/libraries.json` |
| `MVS_PHOTOS` | `/app/photo_cache` | 照片 / 封面缓存，建议 `/config/photo_cache` |
| `MVS_PREVIEW_DIR` | `/tmp/mvpreview` | 预览转码缓存目录 |
| `TZ` | 系统默认 | 时区 |

## 常见疑问

- **YouTube 字幕一直失败？** YouTube 需要走代理：在「歌词设置」里填代理地址，或给容器加 `HTTPS_PROXY`；网易云 / QQ 不需要。
- **远程库连不上？** 用弹窗里的「测试连接」看报错：WebDAV 检查地址前缀（常见要带 `/dav`）、端口和账号；SMB 检查 445 端口、共享名和账号权限。连不上不影响其他媒体库。
- **已有字幕会被覆盖吗？** 默认跳过不动；只有主动选「重新覆盖」才会动。

## 说明

- 只写 `.srt`，不烧字幕、不改视频
- 歌词来自公开搜索接口，冷门曲目可能确实没有中文歌词
- 默认按局域网使用设计，没有登录鉴权；映射到公网请在前面加 HTTPS 反向代理和访问控制
- 本工具仅用于个人本地 MV 的字幕对齐与学习，请遵守所在地区法律与各平台服务条款，不要用于商业用途或二次分发

## 最近更新

- **4.10** 歌手页新增「下载字幕」「检索资料」；不再写单曲 `.nfo`，只在歌手文件夹保存 `cover.jpg` + `artist.nfo`；移除导出 Emby 按钮
- **4.9** 歌词字幕页文件夹选择支持「本地 / WebDAV / SMB」三页签；远程目录可直接批量下字幕并写回；修复 QQ 手动绑定歌手资料
- **4.8** 新增 WebDAV / SMB 远程挂载媒体库
- **4.7** 全新媒体库界面：歌手页、MV 海报墙、全屏播放器、最新 / 热门

Docker Hub 页面：**https://hub.docker.com/r/njsfcy/mvlyrics**
