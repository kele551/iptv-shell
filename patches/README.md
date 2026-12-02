# 热更补丁（IPTV 外壳）

外壳是 onedir 包，`server.py` 本来就是外挂文件：改界面/逻辑不用重新打包，只发签名补丁，**下次启动生效**。
补丁只覆盖 `server.py`（必要时带 `web/`）；**用户的 `config.json`、`providers/`、`data/` 永远不进补丁**。

## 客户端怎么用

- `launch.py` 在加载 server.py 前 `boot()`；`server.py` 起服务后 `start_watchdog(端口, '/api/diag')`。
- 补丁源顺序：raw.githubusercontent.com → GitHub Pages → jsDelivr；自测可用环境变量 `IPTV_PATCH_BASE` 顶掉。
- 补丁文件、状态、日志都在**用户可写目录**：`%LOCALAPPDATA%\IPTV外壳\patch\`（`.hotpatch-shell/`、`hotpatch-shell.log`）。
  这样装在 `Program Files` 也不需要管理员，安装位置不影响热更；自测可用环境变量 `IPTV_PATCH_DIR` 换位置。
- `launch.py` 加载顺序：用户补丁目录 → 安装目录(`_internal`) → 包内，所以补丁永远优先于包里的旧文件。
- `/api/diag` 的 `patchSeq` 是当前生效序号。

## 出一份补丁

```bat
python F:\Harness\projects\热点新闻\tools\热更原型.py pack ^
  --app shell --seq 2 ^
  --src  <改了文件的暂存目录> ^
  --files server.py ^
  --out  F:\Harness\projects\IPTV外壳模板\patches ^
  --min-launcher 1.1.14 --key F:\Harness\secrets\raw\iptvshell-ed25519.key
```

三件套（`patch.json` / `patch.sig` / `shell-patch-<seq>.zip`）**原样复制**到 `docs/patches/`，不要重新 pack（时间戳变了签名就变）。
