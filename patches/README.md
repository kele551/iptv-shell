# 热更补丁（IPTV 外壳）

外壳是 onedir 包，`server.py` 本来就是外挂文件：改界面/逻辑不用重新打包，只发签名补丁，**下次启动生效**。
补丁只覆盖 `server.py`（必要时带 `web/`）；**用户的 `config.json`、`providers/`、`data/` 永远不进补丁**。

## 现在发到哪了（2026-12-02）

| 项 | 值 |
|---|---|
| 已发 | **seq=2**（冷启动误记 + 版本提示）、**seq=3**（系统播放器）、**seq=4**（4K50 降负：profile=fast + vo=gpu + video-sync=desync）、**seq=5**（分段流式取片）、**seq=6**（修 `PROV.mod` 取 `_svc`）、**seq=7**（`/seg` 回 Content-Length/Range）、**seq=8**（摘最新分片，seq=9 已撤）、**seq=9**（普通台 `--video-sync=display-vdrop`，取消摘最新分片）、**seq=10**（4K 去掉 desync 改音频同步 + 加大缓冲，修口型对不上）、**seq=11**（4K 色调映射改 bt.2390、缩放改 spline36、恢复抖动，修发灰发糊）、**seq=12**（分片整流：先等片写完再发 + 退一片交给播放器 + 普通台加缓冲，治「每分钟定住一下」） |
| 下个补丁从 | **seq=13** 起 |
| `min_launcher` | **1.1.14**（先装 1.1.14 修订包，才会读用户目录的补丁） |
| seq=1 | 已撤，**不要复用这个号**（它会把 server.py 换回旧代码） |

`seq` 只能加不能减；已经发出去的号不许改内容再发（签名与校验和都会对不上）。

## 客户端怎么用

- `launch.py` 在加载 server.py 前 `boot()`；`server.py` 起服务后 `start_watchdog(端口, '/api/diag')`。
- 补丁源顺序：raw.githubusercontent.com → GitHub Pages → jsDelivr；自测可用环境变量 `IPTV_PATCH_BASE` 顶掉。
- 补丁文件、状态、日志都在**用户可写目录**：`%LOCALAPPDATA%\IPTV外壳\patch\`（`.hotpatch-shell/`、`hotpatch-shell.log`）。
  这样装在 `Program Files` 也不需要管理员，安装位置不影响热更；自测可用环境变量 `IPTV_PATCH_DIR` 换位置。
- `launch.py` 加载顺序：用户补丁目录 → 安装目录(`_internal`) → 包内，所以补丁永远优先于包里的旧文件。
- `/api/meta` 的 `patchSeq` 是当前生效序号；装完第一次启动要自证健康（`/api/diag` 能通），连续两次没自证自动回滚。
- 补丁日志长这样才算通：`补丁 seq=N 已落盘` → 下次启动 `启动自证通过，补丁 seq=N 生效`。

## 版本提示（不是补丁，但同一个仓库）

- 仓库根与 `docs/` 各一份 `version.json`（`app=shell`、`version`、`release_url`）；服务端 `/api/update.json`
  拉三源（raw → Pages → jsDelivr）比版本号，**只提示不自动下载**，页面左下角出现「有新版本 x，点这里升级」。
- 它是**服务端注入**的：只发 `server.py` 补丁就能带上这个功能，不用换 `web/index.html`。
- 换版本号时改 `version.json`（两处保持一致），别写进补丁。

## 出一份补丁

```bat
python F:\AgentWorkspace\projects\热点新闻\tools\热更原型.py pack ^
  --app shell --seq 3 ^
  --src  <改了文件的暂存目录> ^
  --files server.py ^
  --out  F:\AgentWorkspace\projects\IPTV外壳模板\patches ^
  --min-launcher 1.1.14 --key F:\AgentWorkspace\secrets\raw\iptvshell-ed25519.key
```

三件套（`patch.json` / `patch.sig` / `shell-patch-<seq>.zip`）**原样复制**到 `docs/patches/`，不要重新 pack（时间戳变了签名就变）。

发完必须回读核对：`/api/diag` 的 `patchSeq` 变成新号、`errors` 为空、`/api/update.json` 能返回 `has_update`。

## 首发的两个坑（别再踩）

1. **补丁目录必须在用户区**。曾经落到 `Program Files\<程序>\_internal`，普通用户写不进去，热更永远装不上，日志只留一句「权限不足」。
2. **`min_launcher` 别乱写**。装的是 1.1.13 的包，`min_launcher=1.1.14` 的补丁会被直接跳过（日志：`需要新外壳`），
   这是有意为之：老包加载顺序还是旧逻辑，补丁装了也不生效。



## seq 现状（2026-12-03）

- 已发：**seq=19**（17 普通台反交错/拷贝硬解/重采样，18 开关值归一，19 流畅优先轻缩放）。
- 已发：**seq=20**（2026-12-03 12:20）——分片**边下边发**（首包 0.4 秒）+ `Range` 只补尾巴（短片不再整片重下）+ **涉及 4K 一律重开播放器窗口**（修 4K↔4K 色斑）+ **不写 `direct` 就默认走代转并发预取**。
- 已发：**seq=21**（2026-12-03 12:35）——**相邻频道预热**（换台顺手备下一个台 2 片，`warm_next` 可关）+ **频道健康度**（按台记耗时/失败，界面标「慢 / 易卡」，存本机 `频道健康度.json`）+ **数字键直选 / 收藏 / 最近观看** + **录制**（`F9`，原始 TS，存 `%LOCALAPPDATA%\IPTV外壳\录制`，上限 `rec_max_min` 默认 180 分钟）。这个补丁第一次带上 `web/index.html`，页面从此也能热更（`_index_path()` 优先读补丁目录）。
- **下个从 seq=22 起**，`min_launcher` 仍 1.1.14。
- 验收：CCTV-1/CCTV-3 50.0 帧、稳态 0 丢帧；4K deinterlace=no、spline36、bt.2390。

### seq=20 之后怎么配（新键都有默认值，老配置不用动）

| 键 | 默认 | 说明 |
|---|---|---|
| `direct` | 不写 = 走本机代转（推荐） | 写 `true` 才是老行为（播放器直连 CDN，只有一条连接，被运营商限速 1.5 MB/s，4K 必卡） |
| `buffer_segments` | 6 | 提前预取几片 |
| `buffer_parallel` | 4 | 预取并发路数（实测 4～6 路能到 5～8 MB/s） |
| `buffer_max_mb` | 96 | 内存分片缓存上限，全程不落盘 |

为什么改默认：实测运营商**按单连接**限速 1.52 MB/s（≈12 Mbps）。高清一片 4.3 MB 要 3 秒、4K 一片 28 MB 要 19 秒；
4 路并发 5.09 MB/s，6 路 4.9～8.3 MB/s。直连喂不动 4K，代转+边下边发才跑得起来，而且首帧更快（0.9 秒 vs 5.7 秒）。

**seq=22（2026-12-03 12:56）**：本地时移（暂停 / 后退 30 秒 / 回到直播），含 server.py + web/index.html。下一版 seq=23。

**seq=23（2026-12-03 15:23）**：录制存到系统「视频」文件夹（默认 `视频\IPTV录制`，读注册表 `My Video`，用户把视频夹挪到 F 盘也跟着走；`config.json` 写 `rec_dir` 可改），开始录制时提示里带出目录；**界面重排**——顶栏压到 56px、标题/状态/工具/页签一级一层，五个文字按钮改真按钮并强制单行（之前窗口一窄每个中文字竖排成一列），窄窗口整条降到第二行；左栏选中态改成实心块，频道列表从「一张张卡片」改成分隔线行（一屏多看 2～3 台，偶数行不再跳），进度条压到 2px。含 server.py + web/index.html。下一版 seq=24。

**seq=24（2026-12-03 16:0x）**：修「北京卫视4K 全屏黑斑」。真机截图定位：同一台 4K 频道窗口化画面干净、一进全屏就整片黑块，换 Vulkan 呈现后全屏干净 —— 是 Intel 核显 + D3D11 全屏合成（MPO/flip）的毛病，跟解码无关。所以 4K 窗口改走 `--gpu-api=vulkan`，解码同时改 `d3d11va-copy`（零拷贝在 10bit 上也会出黑块；实测两种硬解丢帧数一样，不掉流畅度）。机器不支持 Vulkan 时自动去掉该参数重开一次，不会变成播不出来。只含 server.py。下一版 seq=25。

**seq=25（2026-12-03 21:4x）**：**频道台标**（零体积方案）——包内不带一张图，页面按需请求 `/logo?name=<台名>`（清单带 `tvg-logo` 时走 `/logo?u=<直链>`），服务端先查本机缓存（`%LOCALAPPDATA%\IPTV外壳\logos`），未命中再从公开台标库（fanmingming/live 的 tv/ 目录，按台名精确匹配、大小写敏感）多候选取图：剥括注/画质副缀/连字符、大小写兜底；同台并发只飞一次、失败 6 小时负缓存；缓存 30MB 上限 LRU 清理；拉不到回 404，页面露出「首字灰徽章」占位。频道行号旁 26×26 圆角徽章 + 节目单头部小台标；`build_live_json`/`_channels_now` 透传 `logo` 字段；`providers/m3u.py` 解析 `tvg-logo`（repo 源码级，随下次整包发布）。含 server.py + web/index.html。下一版 seq=26。本机已部署自测，未 push。
