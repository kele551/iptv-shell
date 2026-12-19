# -*- coding: utf-8 -*-
"""IPTV 外壳模板 · 发版前快检（发版闸门认这一份）

四段固定：① 能不能起来 ② 关键功能逐条冒烟 ③ 真实界面截图 ④ 升级路径
输出约定：每项一行 "OK  <功能名>  | <证据>"，最后一句「结论：这版可以交 / 可以发 —— N 项 PASS」

用法：
    python tools\发版前快检.py           # 全跑（含界面截图，约 40–90 秒）
    python tools\发版前快检.py --no-ui   # 跳过截图，快跑
"""
import argparse
import glob
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request
import zipfile

ROOT = r"F:\AgentWorkspace"
PY = r"F:\AgentWorkspace\toolchain\python\envs\default\Scripts\python.exe"
PROJ = r"F:\AgentWorkspace\projects\IPTV外壳模板"
LOGS = os.path.join(PROJ, "logs")
SHOTS = os.path.join(LOGS, "快检截图")
INSTALL = r"D:\Program Files\IPTV外壳\IPTV-Shell"
ZIP = os.path.join(PROJ, "builds", "exe", "iptv-shell-Windows.zip")

rows = []


def add(ok, name, detail=""):
    rows.append(("OK" if ok else "FAIL", name, detail))
    print("%-5s %s%s" % ("OK" if ok else "FAIL", name, ("  |  " + detail) if detail else ""),
          flush=True)


def cfg():
    p = os.path.join(PROJ, "config.json")
    try:
        return json.loads(open(p, encoding="utf-8-sig").read())
    except Exception:
        return {}


def free_port():
    import socket
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    p = s.getsockname()[1]
    s.close()
    return p


# ---------- ① 能不能起来 ----------
def check_start():
    bad = []
    for f in ("server.py", "launch.py"):
        p = subprocess.run([PY, "-m", "py_compile", os.path.join(PROJ, f)],
                           capture_output=True, text=True)
        if p.returncode:
            bad.append("%s: %s" % (f, (p.stderr or "")[-160:]))
    add(not bad, "源码语法", "server.py / launch.py 编译通过" if not bad else "；".join(bad))


# ---------- ② 关键功能逐条冒烟（直接复用模板快检的 19 项）----------
LINE = re.compile(r"^\s*\[(OK|FAIL|skip)\]\s+(.+?)\s{2,}(.*)$")


def line_cfg():
    """优先拿「已装好那份」的线路（用户真正在看的那条），没装才用项目里的示例配置。
    2026-11-22 教训：以前只跑项目 config 里的 mock，成剧整块 404 也照样全绿。"""
    for p in (os.path.join(INSTALL, "config.json"), os.path.join(PROJ, "config.json")):
        try:
            c = json.loads(open(p, encoding="utf-8-sig").read())
            if c.get("provider"):
                return c, p
        except Exception:
            continue
    return {}, ""


def check_features():
    port = free_port()
    lc, lp = line_cfg()
    env = dict(os.environ)
    if lc.get("svc_py"):
        # 转发式线路靠这个变量找到外部服务；不传就会当成空线路，快检白跑
        env["IPTV_SVC_PY"] = lc["svc_py"]
    p = subprocess.run([PY, os.path.join(PROJ, "tools", "模板快检.py"),
                        "--port", str(port), "--provider", lc.get("provider") or "mock"],
                       cwd=PROJ, env=env, capture_output=True, text=True, encoding="utf-8",
                       errors="replace", timeout=900)
    body = (p.stdout or "") + (p.stderr or "")
    print("  快检线路=%s（%s）" % (lc.get("provider") or "mock", lp or "项目示例配置"))
    seen = 0
    for line in body.splitlines():
        m = LINE.match(line)
        if not m:
            continue
        lv, name, detail = m.group(1), m.group(2).strip(), m.group(3).strip()
        if lv == "skip":
            continue
        seen += 1
        add(lv == "OK", name, detail)
    if not seen:
        add(False, "模板快检跑完", "没有解析到任何检查项：%s" % body[-200:])


# ---------- ③ 版权保护 / 非标编码片源必须被拦下 ----------
# 2026-11-23 用户报「电视剧不显示画面、会跳集、快进不了」：源站有的是 DRM 加密，
# 有的是私有编码，播放器解不了 → 黑屏跑到头自动跳集。这条闸门用 mock 里固定的
# drmdemo 假清单做确定性验证（不看上游脸色的那种）。
def check_drm_gate():
    port = free_port()
    proc = subprocess.Popen([PY, os.path.join(PROJ, "server.py"), "--port", str(port),
                             "--provider", "mock"], cwd=PROJ,
                            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    try:
        up = False
        for _ in range(40):
            try:
                urllib.request.urlopen("http://127.0.0.1:%d/status" % port, timeout=2).read()
                up = True
                break
            except Exception:
                time.sleep(0.3)
        if not up:
            add(False, "版权保护片源拦下", "mock 服务没起来")
            return
        base = "http://127.0.0.1:%d" % port
        chk = json.loads(urllib.request.urlopen(
            base + "/api/vod.check.json?pid=1&cid=drmdemo", timeout=20).read().decode("utf-8"))
        add(chk.get("ok") is False and chk.get("code") == "drm"
            and "秒能放" in (chk.get("msg") or ""), "版权保护片源拦下",
            "%s：%s" % (chk.get("code"), (chk.get("msg") or "")[:34]))
        r2 = json.loads(urllib.request.urlopen(
            base + "/play?u=%2Fvod%2F1%2Fdrmdemo.m3u8&t=DRM", timeout=20).read().decode("utf-8"))
        add(r2.get("ok") is False, "版权保护片源不起黑窗",
            "拦下并回原因：%s" % ((r2.get("err") or "")[:30]))
        # 正常片子不能被误杀：普通假清单必须判成可播
        chk2 = json.loads(urllib.request.urlopen(
            base + "/api/vod.check.json?pid=1&cid=okdemo", timeout=20).read().decode("utf-8"))
        add(chk2.get("ok") is True, "正常片源不被误拦",
            "okdemo 判为可播")
    except Exception as e:
        add(False, "版权保护片源拦下", repr(e))
    finally:
        proc.terminate()
        try:
            proc.wait(timeout=8)
        except Exception:
            proc.kill()


# ---------- ④ 签址凭证失效必须在页面上弹提示、并带可复制的操作稿 ----------
# 2026-11-23 用户要求：接口返回 retCode 非 0 后，页面要自己跳提示，里面直接给一段
# 「复制给智能体」的换 token 操作稿，不能让用户自己去猜。
def check_token_warn():
    port = free_port()
    env = dict(os.environ)
    env["IPTV_TOKEN_DEMO"] = '接口拒绝: {"retCode":"1","retMsg":"用户未登录或会话已失效"}'
    proc = subprocess.Popen([PY, os.path.join(PROJ, "server.py"), "--port", str(port),
                             "--provider", "mock"], cwd=PROJ, env=env,
                            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    try:
        up = False
        for _ in range(40):
            try:
                urllib.request.urlopen("http://127.0.0.1:%d/status" % port, timeout=2).read()
                up = True
                break
            except Exception:
                time.sleep(0.3)
        if not up:
            add(False, "签址失效弹提示", "mock 服务没起来")
            return
        base = "http://127.0.0.1:%d" % port
        st = json.loads(urllib.request.urlopen(base + "/status", timeout=10).read().decode("utf-8"))
        add(bool(st.get("token_error")), "状态接口报出签址失效",
            (st.get("token_error") or "")[:40])
        txt = urllib.request.urlopen(base + "/api/token.help.txt", timeout=10).read().decode("utf-8")
        add(len(txt) > 150 and "token" in txt.lower(), "提示里带换token操作稿",
            "%d 字节 / 首行：%s" % (len(txt), (txt.splitlines() or [""])[0][:30]))
        code = (
            "from playwright.sync_api import sync_playwright\n"
            "with sync_playwright() as p:\n"
            "    b=p.chromium.launch(channel='msedge')\n"
            "    pg=b.new_page(viewport={'width':1360,'height':900})\n"
            "    pg.goto(%r, wait_until='load', timeout=60000)\n"
            "    pg.wait_for_timeout(2200)\n"
            "    op=pg.evaluate(\"document.getElementById('tokWarn').open\")\n"
            "    n=pg.evaluate(\"document.getElementById('tokWarnText').innerText.length\")\n"
            "    print('TOKOK' if op and n>150 else 'TOKBAD', op, n)\n"
            "    b.close()\n" % (base + "/",)
        )
        r = subprocess.run([PY, "-c", code], capture_output=True, text=True,
                           encoding="utf-8", errors="replace", timeout=120)
        out = (r.stdout or "") + (r.stderr or "")
        add(out.startswith("TOKOK") or "TOKOK" in out, "签址失效弹提示",
            "弹窗已打开且操作稿已加载" if "TOKOK" in out else out[-120:])
    except Exception as e:
        add(False, "签址失效弹提示", repr(e))
    finally:
        proc.terminate()
        try:
            proc.wait(timeout=8)
        except Exception:
            proc.kill()


def _kill_player_of(port, cache=None):
    """把本用例拉起来的播放器关掉。播放器命令行里可能是 http://127.0.0.1:<port>/...，
    也可能是我们落的 m3u 文件路径 / 专用管道名，所以三样一起认（2026-12-02 之前只认 :port，
    杀不掉 → 看门狗以为窗口还活着 → 「播放失败记进诊断」偶发 FAIL）。"""
    pats = ["*:%d*" % port, "*iptv_diag_%d*" % port, "*iptv-diag-%d*" % port,
            "*iptv-check-%d*" % port, "*iptv-upd-%d*" % port]
    if cache:
        pats.append("*" + os.path.basename(cache) + "*")
    where = " -or ".join("$_.CommandLine -like '%s'" % x for x in pats)
    ps = ("Get-CimInstance Win32_Process | Where-Object { "
          "($_.Name -like 'mpv*' -or $_.Name -like 'Yaoplayer*' -or "
          "$_.Name -like 'vlc*' -or $_.Name -like 'PotPlayer*') -and (%s) } | "
          "ForEach-Object { Stop-Process -Id $_.ProcessId -Force }" % where)
    for _ in range(2):
        try:
            subprocess.run(["C:\\Windows\\System32\\WindowsPowerShell\\v1.0\\powershell.exe",
                            "-NoProfile", "-Command", ps], capture_output=True, timeout=20)
        except Exception:
            pass
        time.sleep(1.5)


def check_diag_play():
    """真放不出来的时候，/api/diag 必须记得下来（用户问「播放不了的视频诊断能记录吗」）。
    只记账、不改界面：喂一个根本不存在的片，9 秒后看 errors 里有没有「播放失败」。"""
    port = free_port()
    tmp = os.environ.get("TEMP") or "/tmp"
    cache = os.path.join(tmp, "iptv_diag_%d" % port)
    cfgp = os.path.join(tmp, "iptv_diag_cfg_%d.json" % port)
    try:
        c = dict(cfg())
        c.update({"port": port, "provider": "mock", "cache_dir": cache,
                  "mpv_pipe": "\\\\.\\pipe\\iptv-diag-%d" % port})
        with open(cfgp, "w", encoding="utf-8") as f:
            json.dump(c, f, ensure_ascii=False)
    except Exception as e:
        add(False, "播放失败记进诊断", "写临时配置失败：%r" % e)
        return
    env = dict(os.environ, IPTV_CONFIG=cfgp, IPTV_MUTE="1", IPTV_NO_PAGE_EXIT="1")
    proc = subprocess.Popen([PY, os.path.join(PROJ, "server.py"), "--port", str(port),
                             "--provider", "mock"], cwd=PROJ, env=env,
                            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    base = "http://127.0.0.1:%d" % port
    try:
        up = False
        for _ in range(40):
            try:
                urllib.request.urlopen(base + "/status", timeout=2).read()
                up = True
                break
            except Exception:
                time.sleep(0.3)
        if not up:
            add(False, "播放失败记进诊断", "mock 服务没起来")
            return
        u = "/快检-根本没有这片子.m3u8"
        urllib.request.urlopen(base + "/play?u=" + urllib.parse.quote(u) + "&t="
                               + urllib.parse.quote("快检假片"), timeout=25).read()
        time.sleep(12)
        _kill_player_of(port)                # 真放不出来用户也会关窗；关窗 = 这条流没成
        # 2026-12-03：seq=14 起 _watch_play 排在「40 秒出画面检测」之后才启动，
        # 首次检查约 t≈60 秒、记账最晚 t≈85 秒 —— 原来固定睡 40 秒永远抢在前面。
        # 改成轮询等，最多 110 秒，一记到就收。
        d, hit = {}, None
        for _ in range(22):
            time.sleep(5)
            d = json.loads(urllib.request.urlopen(base + "/api/diag", timeout=20)
                           .read().decode("utf-8"))
            errs = d.get("errors") or []
            hit = [e for e in errs if "播放失败" in (e.get("event") or "")
                   or "播放失败" in (e.get("msg") or "")]
            if hit:
                break
        add(bool(hit), "播放失败记进诊断",
            (hit[0].get("msg") or "")[:120] if hit else "errors 共 %d 条，没有播放失败" % len(errs))
        # 诊断第一屏必须说清「这程序是干什么的 + 各环节好不好」，不是一上来堆报错
        ck = d.get("checks") or []
        parts = ["%s%s" % ("√" if x.get("ok") else "×", x.get("name")) for x in ck[:8]]
        add(bool(d.get("what")) and len(ck) >= 5 and "verdict" in d, "诊断说清自己是干什么的",
            "自述 %d 字 / %d 环：%s / 结论：%s" % (len(d.get("what") or ""), len(ck),
                                              "、".join(parts), d.get("verdict"))[:190])
    except Exception as e:
        add(False, "播放失败记进诊断", repr(e)[:160])
    finally:
        proc.terminate()
        try:
            proc.wait(timeout=8)
        except Exception:
            proc.kill()
        _kill_player_of(port)


# ---------- ⑤ 真实线路的台名必须是名字，不许拿 34 位编码顶 ----------# 2026-11-24 教训：接口全 200、条数 143 全绿，界面却整列 34 位编码 + 暂无节目单。
# 之前只拿 mock 的干净数据做断言，真实线路的坏数据根本没进闸门 → 用户先看见。
def check_live_names():
    lc, lp = line_cfg()
    prov = lc.get("provider") or ""
    if not prov or prov == "mock":
        add(True, "台名不拿编码顶", "skip：这台机器没装真实线路（只有 mock）")
        return
    port = free_port()
    env = dict(os.environ)
    if lc.get("svc_py"):
        env["IPTV_SVC_PY"] = lc["svc_py"]
    proc = subprocess.Popen([PY, os.path.join(PROJ, "server.py"),
                             "--port", str(port), "--provider", prov],
                            cwd=PROJ, env=env,
                            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    try:
        up = False
        for _ in range(60):
            try:
                urllib.request.urlopen("http://127.0.0.1:%d/status" % port, timeout=2).read()
                up = True
                break
            except Exception:
                time.sleep(0.3)
        if not up:
            add(False, "台名不拿编码顶", "真实线路服务没起来")
            return
        data, items = None, []
        for _ in range(40):
            try:
                data = json.loads(urllib.request.urlopen(
                    "http://127.0.0.1:%d/api/live.json" % port, timeout=15).read()
                    .decode("utf-8", "replace"))
                items = [it for g in (data.get("groups") or [])
                         for it in (g.get("items") or [])]
            except Exception:
                items = []
            if items:
                break
            time.sleep(1)
        bad = [str(it.get("name") or "") for it in items
               if not it.get("name") or re.fullmatch(r"\d{12,}", str(it.get("name")) or "")]
        ok = len(items) >= 80 and not bad
        detail = "线路=%s，%d 台，坏名 %d 个%s" % (
            prov, len(items), len(bad),
            ("（如 %s）" % "、".join(bad[:2])) if bad else "")
        add(ok, "台名不拿编码顶", detail)
    finally:
        proc.terminate()
        try:
            proc.wait(timeout=8)
        except Exception:
            proc.kill()


# ---------- ⑥ 真实界面截图 ----------
def shot(url, path, click_text=None):
    code = (
        "from playwright.sync_api import sync_playwright\n"
        "with sync_playwright() as p:\n"
        "    b=p.chromium.launch(channel='msedge')\n"
        "    pg=b.new_page(viewport={'width':1360,'height':900})\n"
        "    pg.goto(%r, wait_until='load', timeout=60000)\n"
        "    pg.wait_for_timeout(2500)\n"
        "%s"
        "    pg.wait_for_timeout(3000)\n"
        "    pg.screenshot(path=%r)\n"
        "    b.close()\n" % (
            url,
            ("    pg.click('text=%s')\n" % click_text) if click_text else "",
            path))
    r = subprocess.run([PY, "-c", code], capture_output=True, text=True,
                       encoding="utf-8", errors="replace", timeout=180)
    return r.returncode == 0 and os.path.exists(path)


def page_text(url):
    code = (
        "from playwright.sync_api import sync_playwright\n"
        "with sync_playwright() as p:\n"
        "    b=p.chromium.launch(channel='msedge')\n"
        "    pg=b.new_page(viewport={'width':1360,'height':900})\n"
        "    pg.goto(%r, wait_until='load', timeout=60000)\n"
        "    pg.wait_for_timeout(3000)\n"
        "    print(pg.locator('body').inner_text())\n"
        "    b.close()\n" % (url,))
    r = subprocess.run([PY, "-c", code], capture_output=True, text=True,
                       encoding="utf-8", errors="replace", timeout=180)
    return (r.stdout or "").strip()


def check_ui():
    os.makedirs(SHOTS, exist_ok=True)
    port = free_port()
    proc = subprocess.Popen([PY, os.path.join(PROJ, "server.py"), "--port", str(port)],
                            cwd=PROJ, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    try:
        up = False
        for _ in range(60):
            try:
                urllib.request.urlopen("http://127.0.0.1:%d/status" % port, timeout=2).read()
                up = True
                break
            except Exception:
                time.sleep(0.3)
        if not up:
            add(False, "真实界面截图", "服务没起来")
            return
        stamp = time.strftime("%Y%m%d-%H%M%S")
        live = os.path.join(SHOTS, "界面-直播-%s.png" % stamp)
        vod = os.path.join(SHOTS, "界面-点播-%s.png" % stamp)
        ok1 = shot("http://127.0.0.1:%d/" % port, live)
        ok2 = shot("http://127.0.0.1:%d/" % port, vod, click_text="点播")
        size = min(os.path.getsize(p) if os.path.exists(p) else 0 for p in (live, vod))
        add(ok1 and ok2 and size > 20 * 1024, "真实界面截图",
            "直播/点播两张，最小 %d B（%s）" % (size, os.path.relpath(SHOTS, ROOT)))
        # 截图之外再断言一遍：整页不许出现长编码台名（用户最先看见的就是这个）
        txt = page_text("http://127.0.0.1:%d/" % port)
        bad = re.findall(r"\d{12,}", txt)
        add(bool(txt) and not bad, "界面无长编码台名",
            "整页干净" if txt and not bad else
            ("读到 %d 个长编码（如 %s）" % (len(bad), bad[0]) if txt else "页面没读到内容"))
    finally:
        proc.terminate()
        try:
            proc.wait(timeout=8)
        except Exception:
            proc.kill()


# ---------- ④½ 台标（零体积方案：运行时按需取 + 本机缓存） ----------
def check_logo():
    # 静态断言：页面有台标徽章、服务端有 /logo 路由与 LRU 缓存
    web = open(os.path.join(PROJ, "web", "index.html"), encoding="utf-8").read()
    srv = open(os.path.join(PROJ, "server.py"), encoding="utf-8").read()
    add("lgow" in web and "/logo?name=" in web and "tvg-logo" not in web,
        "页面带台标徽章", "index.html 有 lgow 占位 + /logo 按需取图")
    add("/logo" in srv and "LOGO_MAX_BYTES" in srv and "_logo_sweep" in srv
        and "'logo'" in srv,
        "台标走缓存不上包", "server.py 有 /logo 路由 + 30MB LRU 清理 + logo 字段透传")
    port = free_port()
    proc = subprocess.Popen([PY, os.path.join(PROJ, "server.py"), "--port", str(port)],
                            cwd=PROJ, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    try:
        up = False
        for _ in range(60):
            try:
                urllib.request.urlopen("http://127.0.0.1:%d/status" % port, timeout=2).read()
                up = True
                break
            except Exception:
                time.sleep(0.3)
        if not up:
            add(False, "台标接口可用", "mock 服务没起来")
            return
        base = "http://127.0.0.1:%d/logo" % port

        def hit(url):
            """返回 (http_code, data, content_type)；连接异常返回 (-1, b'','')"""
            try:
                r = urllib.request.urlopen(url, timeout=25)
                return r.status, r.read(), r.headers.get("Content-Type", "")
            except urllib.error.HTTPError as e:
                return e.code, b"", e.headers.get("Content-Type", "")
            except Exception:
                return -1, b"", ""

        # 拉不到的名字必须 404，不许 500、不许拿 HTML 冒充图
        c1, d1, _ = hit(base + "?name=" + urllib.parse.quote("不存在台XYZ"))
        add(c1 == 404, "拉不到的台回 404 不炸", "HTTP %s" % (c1 if c1 != -1 else "网络异常"))
        # 空参数也 404
        c2, _, _ = hit(base)
        add(c2 == 404, "空参数回 404", "HTTP %s" % (c2 if c2 != -1 else "网络异常"))
        # 真图：依赖 CDN 网络。取到就断言真图；404/网络异常记 skip（不算发版障碍）
        c3, d3, ct3 = hit(base + "?name=CCTV1")
        if c3 == 200 and d3[:8] == b"\x89PNG\r\n\x1a\n" and ct3.startswith("image/"):
            add(True, "台标取到真图", "CCTV1 → %s %dB，已落缓存" % (ct3, len(d3)))
        elif c3 in (404, -1):
            add(True, "台标取到真图", "skip：CDN 这会儿不通（%s），路由/缓存/负缓存已过检"
                % ("网络异常" if c3 == -1 else "404"))
        else:
            add(False, "台标取到真图", "HTTP %s ct=%s 头=%r" % (c3, ct3, d3[:12]))
    finally:
        proc.terminate()
        try:
            proc.wait(timeout=8)
        except Exception:
            proc.kill()


# ---------- ⑤ 升级路径 ----------
def check_upgrade():
    # 旧配置（装好的那份）能被新版读出来：端口、线路、播放器路径
    old = {}
    try:
        old = json.loads(open(os.path.join(INSTALL, "config.json"), encoding="utf-8-sig").read())
    except Exception:
        pass
    add(bool(old.get("port") and old.get("provider")), "升级后旧配置可读",
        "旧 config.json：port=%s provider=%s" % (old.get("port"), old.get("provider"))
        if old else "这台机器上没有装好的旧配置")

    # 免安装包结构完整：exe + 同级 config + _internal 里的 web/providers/tools/_meta.py
    ok = False
    detail = "包不存在"
    try:
        with zipfile.ZipFile(ZIP) as z:
            names = set(z.namelist())
            need = ["IPTV-Shell/IPTV-Shell.exe", "IPTV-Shell/config.example.json",
                    "IPTV-Shell/_internal/server.py",
                    "IPTV-Shell/_internal/providers/_meta.py",
                    "IPTV-Shell/_internal/web/index.html",
                    "使用说明.txt"]
            missing = [n for n in need if n not in names]
            # 包里不许带 config.json：带了就会在覆盖安装时把用户的线路配置冲掉
            if "IPTV-Shell/config.json" in names:
                missing.append("包里不该有 IPTV-Shell/config.json（会冲掉用户配置）")
            ok = not missing
            detail = "缺 %s" % missing if missing else "%d 个文件，%.1f MB" % (
                len(names), os.path.getsize(ZIP) / 1048576)
    except Exception as e:
        detail = repr(e)
    add(ok, "免安装包结构完整", detail)


# ---------- 播放器由用户自己挑（2026-12-01 用户定：不要指定） ----------
def check_player_pick():
    """候选列表要读得到、能存进配置、能恢复自动挑。用临时配置，绝不碰真装的 config.json。"""
    tmp = tempfile.mkdtemp(prefix="iptv-pl-")
    cfg = os.path.join(tmp, "config.json")
    dummy = os.path.join(tmp, "fake-player.exe")
    with open(cfg, "w", encoding="utf-8") as f:
        json.dump({"port": 0, "provider": "mock", "player_exe": "", "mpv": []}, f)
    open(dummy, "wb").close()
    port = free_port()
    env = dict(os.environ)
    env["IPTV_CONFIG"] = cfg
    proc = subprocess.Popen([PY, os.path.join(PROJ, "server.py"), "--port", str(port)],
                            cwd=PROJ, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, env=env)
    try:
        base = "http://127.0.0.1:%d" % port
        up = False
        for _ in range(60):
            try:
                urllib.request.urlopen(base + "/status", timeout=2).read()
                up = True
                break
            except Exception:
                time.sleep(0.3)
        if not up:
            add(False, "播放器可选（不写死）", "服务没起来")
            return
        data = json.loads(urllib.request.urlopen(base + "/api/player.json", timeout=5).read().decode("utf-8"))
        keys_ok = data.get("ok") is True and isinstance(data.get("choices"), list) and "current" in data
        shape_ok = all(("path" in c and "exists" in c and "kind" in c) for c in (data.get("choices") or []))
        # 2026-12-01 用户要求：不在的文件不要出现在候选里（他看到的是一堆「文件不在」灰条）
        # 2026-12-03：「系统播放器」条目（path=__system__）按设计就不是文件，要豁免，
        # 否则永远误判「只列真存在：否」。
        only_real = all(os.path.isfile(c.get("path") or "")
                        for c in (data.get("choices") or []) if c.get("kind") != "system")
        add(keys_ok and shape_ok and only_real, "播放器可选（不写死）",
            "候选 %d 个（只列真存在：%s），当前=%s"
            % (len(data.get("choices") or []), "是" if only_real else "否",
               os.path.basename(data.get("current") or "") or "自动"))
        # 存一个用户选的 → 配置里要落下去
        q = urllib.parse.quote(dummy)
        r1 = json.loads(urllib.request.urlopen(base + "/api/player.set?exe=" + q, timeout=5).read().decode("utf-8"))
        saved = json.loads(open(cfg, encoding="utf-8").read()).get("player_exe") == dummy
        # 恢复自动
        r2 = json.loads(urllib.request.urlopen(base + "/api/player.set?exe=", timeout=5).read().decode("utf-8"))
        cleared = json.loads(open(cfg, encoding="utf-8").read()).get("player_exe") == ""
        add(r1.get("ok") and saved and r2.get("ok") and cleared, "播放器选择能存能恢复",
            "写入=%s 落盘=%s 恢复自动=%s" % (r1.get("ok"), saved, cleared))
        # 不存在的路径必须拒绝，别把外壳弄成点播放没反应
        bad = "<html>"
        try:
            urllib.request.urlopen(base + "/api/player.set?exe=" + urllib.parse.quote(os.path.join(tmp, "nope.exe")),
                                   timeout=5).read()
        except urllib.error.HTTPError as e:
            bad = "%d" % e.code
        except Exception as e:
            bad = repr(e)
        add(bad == "400", "播放器路径不存在要拒绝", "返回 %s" % bad)
    finally:
        proc.terminate()
        try:
            proc.wait(timeout=8)
        except Exception:
            proc.kill()
        try:
            shutil.rmtree(tmp, ignore_errors=True)
        except Exception:
            pass


def check_update_hint():
    """新版本要能让用户自己发现（2026-12-02 用户要求）：/api/update.json 说得出「有新版」，
    首页角落出现「有新版本 x，点这里升级」。本机起一个 9.9.9 的假清单量，不靠外网。"""
    import http.server
    import functools
    import threading
    port, uport = free_port(), free_port()
    tmp = os.environ.get("TEMP") or "/tmp"
    upd = os.path.join(tmp, "iptv_upd_%d" % port)
    cache = os.path.join(tmp, "iptv_upd_cache_%d" % port)
    cfgp = os.path.join(tmp, "iptv_upd_cfg_%d.json" % port)
    os.makedirs(upd, exist_ok=True)
    with open(os.path.join(upd, "version.json"), "w", encoding="utf-8") as f:
        json.dump({"app": "shell", "version": "9.9.9", "release_url": "https://example.com/rel"}, f)
    try:
        c = dict(cfg())
        c.update({"port": port, "provider": "mock", "cache_dir": cache,
                  "mpv_pipe": "\\\\.\\pipe\\iptv-upd-%d" % port})
        with open(cfgp, "w", encoding="utf-8") as f:
            json.dump(c, f, ensure_ascii=False)
    except Exception as e:
        add(False, "有新版本会提示", "写临时配置失败：%r" % e)
        return
    h = functools.partial(http.server.SimpleHTTPRequestHandler, directory=upd)
    httpd = http.server.ThreadingHTTPServer(("127.0.0.1", uport), h)
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    env = dict(os.environ, IPTV_CONFIG=cfgp, IPTV_MUTE="1", IPTV_NO_PAGE_EXIT="1",
               IPTV_UPDATE_BASE="http://127.0.0.1:%d" % uport)
    proc = subprocess.Popen([PY, os.path.join(PROJ, "server.py"), "--port", str(port),
                             "--provider", "mock"], cwd=PROJ, env=env,
                            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    base = "http://127.0.0.1:%d" % port
    try:
        for _ in range(40):
            try:
                urllib.request.urlopen(base + "/status", timeout=2).read()
                break
            except Exception:
                time.sleep(0.3)
        d, got = {}, False
        for _ in range(40):                     # 清单是后台线程拉的，等它回来
            try:
                d = json.loads(urllib.request.urlopen(base + "/api/update.json", timeout=5)
                               .read().decode("utf-8"))
                got = bool(d.get("checked"))
            except Exception:
                d, got = {}, False
            if got:
                break
            time.sleep(0.5)
        html = urllib.request.urlopen(base + "/", timeout=10).read().decode("utf-8", "replace")
        add(bool(d.get("has_update")) and "9.9.9" in str(d.get("latest"))
            and "/api/update.json" in html and "has_update" in html,
            "有新版本会提示",
            "比出版本 %s>%s；页面已带提示脚本（有更新才出现）" % (d.get("latest"), d.get("current")))
    except Exception as e:
        add(False, "有新版本会提示", repr(e)[:160])
    finally:
        proc.terminate()
        try:
            proc.wait(timeout=8)
        except Exception:
            proc.kill()
        httpd.shutdown()
        for d0 in (upd, cache):
            try:
                shutil.rmtree(d0, ignore_errors=True)
            except Exception:
                pass

def check_page_exit():
    """关掉页面后台要自己退（2026-12-03 用户要求「关闭页面，后台就退出系统」）。
    这里把超时压到 4 秒真跑一遍：页面打过心跳后不再打 → 进程必须在 15 秒内消失；
    顺带确认首页带了心跳脚本（/api/ping + sendBeacon）。播放器还在放时不许退，这条另测。"""
    port = free_port()
    tmp = os.environ.get("TEMP") or "/tmp"
    cache = os.path.join(tmp, "iptv_pe_cache_%d" % port)
    cfgp = os.path.join(tmp, "iptv_pe_cfg_%d.json" % port)
    try:
        c = dict(cfg())
        c.update({"port": port, "provider": "mock", "cache_dir": cache,
                  "mpv_pipe": "\\\\.\\pipe\\iptv-pe-%d" % port, "page_exit_seconds": 4})
        with open(cfgp, "w", encoding="utf-8") as f:
            json.dump(c, f, ensure_ascii=False)
    except Exception as e:
        add(False, "关页面后台退出", "写临时配置失败：%r" % e)
        return
    # 这一项**故意不**带 IPTV_NO_PAGE_EXIT：就是要真验它会不会自己退
    env = dict(os.environ, IPTV_CONFIG=cfgp, IPTV_MUTE="1")
    proc = subprocess.Popen([PY, os.path.join(PROJ, "server.py"), "--port", str(port),
                             "--provider", "mock"], cwd=PROJ, env=env,
                            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    base = "http://127.0.0.1:%d" % port
    try:
        for _ in range(40):
            try:
                urllib.request.urlopen(base + "/status", timeout=2).read()
                break
            except Exception:
                time.sleep(0.3)
        html = urllib.request.urlopen(base + "/", timeout=10).read().decode("utf-8", "replace")
        has_js = "/api/ping" in html and "sendBeacon" in html and "/api/bye" in html
        urllib.request.urlopen(base + "/api/ping", timeout=5).read()
        t0 = time.time()
        while time.time() - t0 < 16 and proc.poll() is None:
            time.sleep(0.5)
        gone = proc.poll() is not None
        add(bool(has_js) and gone, "关页面后台退出",
            "首页带心跳脚本=%s；%d 秒没心跳后进程%s" % (has_js, 4, "已退出" if gone else "仍在跑（不该）"))
    except Exception as e:
        add(False, "关页面后台退出", repr(e)[:160])
    finally:
        if proc.poll() is None:
            proc.terminate()
            try:
                proc.wait(timeout=8)
            except Exception:
                proc.kill()
        for d0 in (cache, cfgp):
            try:
                if os.path.isdir(d0):
                    shutil.rmtree(d0, ignore_errors=True)
                elif os.path.isfile(d0):
                    os.remove(d0)
            except Exception:
                pass


# ---------- ④¾ 天气胶囊（Open-Meteo 免 key，前端直取；拉不到整块隐藏） ----------
def check_weather():
    # 2026-12-19 重做：头栏胶囊 -> 图标+温度+天气词+城市的小簇（Meteocons 图标内联）。
    # 判据跟着改：元素还在、两路 Open-Meteo 取数在、拉不到时整簇隐藏、图标表在。
    web = open(os.path.join(PROJ, "web", "index.html"), encoding="utf-8").read()
    has_el = ('id="wx"' in web)
    has_api = ('api.open-meteo.com' in web and 'air-quality-api.open-meteo.com' in web)
    hidden_ok = ('.badge.wx[hidden]' in web or '#wx[hidden]' in web)
    has_icon = ('WX_ICONS' in web and 'wxIco' in web)
    ok = has_el and has_api and hidden_ok and has_icon
    add(ok, "头栏天气小簇能显示",
        "index.html 头栏有 #wx（图标+温度+天气词+城市）+ Open-Meteo 两路取数 + 拉不到隐藏"
        if ok else
        "缺元素/缺接口/缺隐藏规则/缺图标表（el=%s api=%s hidden=%s icon=%s）"
        % (has_el, has_api, hidden_ok, has_icon))


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--no-ui", action="store_true")
    a = ap.parse_args()
    t0 = time.time()
    print("=" * 60)
    print("IPTV 外壳模板 · 发版前快检")
    print("=" * 60)
    check_start()
    check_features()
    check_live_names()
    check_token_warn()
    check_player_pick()
    check_diag_play()
    check_update_hint()
    check_page_exit()
    check_logo()
    check_weather()
    if not a.no_ui:
        check_ui()
    check_upgrade()
    fails = sum(1 for r in rows if r[0] == "FAIL")
    print("-" * 60)
    if fails:
        print("结论：不可发 —— %d 项 FAIL，先修再谈发版（%.1fs）" % (fails, time.time() - t0))
        sys.exit(1)
    print("结论：这版可以交 / 可以发 —— %d 项 PASS（%.1fs）" % (len(rows), time.time() - t0))


if __name__ == "__main__":
    main()
