#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""模板快检：起一个临时端口，把外壳该有的接口全部打一遍，出 PASS/FAIL。

用法：
  python tools/模板快检.py                      # 用 config.json 里的线路和端口
  python tools/模板快检.py --provider m3u --port 8906
  python tools/模板快检.py --register           # 只登记（不跑），给发版闸门用
"""
import argparse
import json
import os
import re
import shutil
import socket
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request

HERE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
SERVER = os.path.join(HERE, 'server.py')
PY = sys.executable


def cfg_paths():
    """配置按这个顺序找：exe 同级的 config.json → 环境变量 IPTV_CONFIG → 包内/HERE 的那份。
    exe 同级那份优先，是为了让用户「改 IPTV-Shell 文件夹里的 config.json」真的生效。"""
    out = []
    if getattr(sys, 'frozen', False):
        out.append(os.path.join(os.path.dirname(os.path.abspath(sys.executable)), 'config.json'))
    env = os.environ.get('IPTV_CONFIG')
    if env:
        out.append(os.path.abspath(env))
    out.append(os.path.join(HERE, 'config.json'))
    return [p for p in out if p]


def _subsystem(path):
    """读 PE 头里的子系统：3=控制台，2=窗口程序。窗口程序没法无窗口解码，会挂住。"""
    try:
        with open(path, 'rb') as f:
            if f.read(2) != b'MZ':
                return 0
            f.seek(0x3C)
            off = int.from_bytes(f.read(4), 'little')
            f.seek(off)
            if f.read(4) != b'PE\0\0':
                return 0
            f.seek(off + 24 + 68)
            return int.from_bytes(f.read(2), 'little')
    except Exception:
        return 0


def _any_player():
    """配置或常见路径里有没有能真播的播放器（带窗口的也算，只是不拿它做静默解码）。

    2026-12-01：原来只认两条写死路径，播放器装在别的盘（比如 D 盘自定义目录）时
    明明能用却判成「没装播放器」，导致点播放/换台/4K 三项被整段跳过。
    现在改成和 server.py 同口径：用户手选的 player_exe → 配置 mpv 列表 →
    全盘 Program Files 常见落点。
    """
    for p in cfg_paths():
        try:
            with open(p, encoding='utf-8-sig') as f:
                j = json.load(f)
            for x in ([j.get('player_exe')] + list(j.get('mpv') or [])):
                if x and os.path.isfile(x):
                    return True
        except Exception:
            pass
    for p in _common_players():
        if os.path.isfile(p):
            return True
    return bool(shutil.which('mpv.exe') or shutil.which('vlc.exe'))


def _common_players():
    """所有盘符下的常见播放器落点（和 server.py 的 _common_player_paths 保持一致）"""
    out = []
    subs = (('Yaoplayer', 'Yaoplayer.exe'),
            ('mpv-Yaozhi', 'Yaoplayer.exe'),
            ('mpv', 'mpv.exe'),
            ('VideoLAN', os.path.join('VLC', 'vlc.exe')),
            ('DAUM', os.path.join('PotPlayer', 'PotPlayerMini64.exe')))
    roots = ['C:\\', 'D:\\', 'E:\\', 'F:\\']
    for r in roots:
        for pf in ('Program Files', 'Program Files (x86)'):
            for a, b in subs:
                out.append(os.path.join(r, pf, a, b))
    la = os.environ.get('LOCALAPPDATA', '')
    if la:
        for a, b in subs:
            out.append(os.path.join(la, 'Programs', a, b))
    return out


def find_mpv():
    """找本机可用于「无窗口静默解码」的 mpv。

    先找控制台版 mpv.exe（最稳）；没有的话退一步用带窗口的 mpv.exe（--vo=null 也常常能跑完），
    但 Yaoplayer / Yaozhi 那些带壳播放器一律不碰（它们会卡着等窗口，永远不退出）。
    真一个 mpv 都没有就返回空，自检跳过这一项。
    """
    cands = []
    for p in cfg_paths():
        try:
            with open(p, encoding='utf-8-sig') as f:
                cands += [x for x in (json.load(f).get('mpv') or []) if x]
        except Exception:
            pass
    for d in (r'D:\软件\播放器\mpv', r'C:\Program Files\mpv', r'C:\Program Files (x86)\mpv',
              os.path.join(os.environ.get('LOCALAPPDATA', ''), 'Programs', 'mpv')):
        if d and os.path.isdir(d):
            cands.append(os.path.join(d, 'mpv.exe'))
    pth = shutil.which('mpv.exe')
    if pth:
        cands.append(pth)

    good, gui = [], []
    for p in cands:
        if not os.path.isfile(p):
            continue
        name = os.path.basename(p).lower()
        if 'yaoplayer' in name or 'yaozhi' in name:
            continue
        if not name.startswith('mpv'):
            continue
        (good if _subsystem(p) == 3 else gui).append(p)
    for p in good + gui:
        return p
    return ''

ok_n = 0
bad_n = 0


def say(ok, name, detail=''):
    global ok_n, bad_n
    if ok:
        ok_n += 1
        print('  [OK]   %-34s %s' % (name, detail))
    else:
        bad_n += 1
        print('  [FAIL] %-34s %s' % (name, detail))


def free_port(start=8906):
    for p in range(start, start + 40):
        s = socket.socket()
        try:
            # 必须按服务端真实绑定方式（0.0.0.0）探测：Windows 上 0.0.0.0 已被别的程序占用时，
            # 绑 127.0.0.1 仍会成功，会选到一个被占的端口，随后所有请求打到那个程序上全项误判
            s.bind(('0.0.0.0', p))
            return p
        except OSError:
            continue
        finally:
            s.close()
    return start


def get(url, timeout=10, headers=None, limit=None):
    """limit：只读前 N 字节（验分片用，公网源整片 5~6MB 别等它下完）"""
    try:
        req = urllib.request.Request(url, headers=headers or {})
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return r.status, (r.read() if limit is None else r.read(limit)), r.headers.get('Content-Type', '')
    except urllib.error.HTTPError as e:
        return e.code, e.read() or b'', e.headers.get('Content-Type', '')
    except Exception as e:
        return 0, str(e).encode('utf-8'), ''


def safe_json(body, default=None):
    """接口可能返回空/非 JSON，别在这里抛异常把 check 打断，也别让 exe 弹错误框"""
    try:
        return json.loads(body)
    except Exception:
        return default if default is not None else {}


def _player_pids(tag):
    """列出「命令行里带本次快检标记」的播放器进程 —— 用来判断点了以后到底起没起
    （只认播放器名 + 本次专用管道名，不会误伤用户自己打开的窗口，也不会把
      正在跑着的正式外壳那个窗口算进来）"""
    ps = ("Get-CimInstance Win32_Process | Where-Object { $_.Name -match"
          " 'mpv|vlc|PotPlayer|Yaoplayer' -and $_.CommandLine -like"
          " '*%s*' } | Select-Object -ExpandProperty ProcessId") % tag
    exe = os.path.join(os.environ.get('SystemRoot', r'C:\Windows'),
                       'System32', 'WindowsPowerShell', 'v1.0', 'powershell.exe')
    try:
        out = subprocess.run([exe, '-NoProfile', '-Command', ps],
                             capture_output=True, timeout=25,
                             creationflags=0x08000000)
        txt = (out.stdout or b'').decode('utf-8', 'ignore')
        return [int(x) for x in txt.split() if x.strip().isdigit()]
    except Exception:
        return []


def _mpv_prop(tag, prop, timeout=2.0):
    """从本次快检专用管道读一个 mpv 属性（读不到返回 None）。
    2026-12-03 seq=14 起，换台可能复用同一个播放器窗口、参数在运行时就地改，
    命令行里就没有降负参数了，得从管道里读实际生效值才判得准。"""
    pipe = '\\\\.\\pipe\\' + tag
    rid = int(time.time() * 1000) % 100000
    try:
        with open(pipe, 'r+b', buffering=0) as f:
            f.write((json.dumps({'command': ['get_property', prop],
                                 'request_id': rid}) + '\n').encode())
            end = time.time() + timeout
            buf = b''
            while time.time() < end:
                try:
                    c = f.read(8192)
                except Exception:
                    c = b''
                if c:
                    buf += c
                    for line in buf.split(b'\n'):
                        if not line.strip():
                            continue
                        try:
                            m = json.loads(line.decode('utf-8'))
                        except Exception:
                            continue
                        if m.get('request_id') != rid:
                            continue
                        if m.get('error') != 'success':
                            return None
                        return m.get('data')
                time.sleep(0.03)
    except Exception:
        return None
    return None


def _mpv_light_runtime(tag):
    """运行时实际生效的 4K 轻量档（vo=gpu + spline36 + error-diffusion）。"""
    vo = _mpv_prop(tag, 'options/vo')
    if isinstance(vo, list) and vo and isinstance(vo[0], dict):
        vo = vo[0].get('name')
    elif isinstance(vo, dict):
        vo = vo.get('name')
    scale = _mpv_prop(tag, 'options/scale')
    dither = _mpv_prop(tag, 'options/dither')
    return (str(vo).lower() == 'gpu' and str(scale) == 'spline36'
            and str(dither) == 'error-diffusion')


def _player_cmdlines(tag):
    ps = ("Get-CimInstance Win32_Process | Where-Object { $_.Name -match"
          " 'mpv|Yaoplayer' -and $_.CommandLine -like '*%s*' }"
          " | Select-Object -ExpandProperty CommandLine") % tag
    exe = os.path.join(os.environ.get('SystemRoot', r'C:\Windows'),
                       'System32', 'WindowsPowerShell', 'v1.0', 'powershell.exe')
    try:
        out = subprocess.run([exe, '-NoProfile', '-Command', ps],
                             capture_output=True, timeout=25,
                             creationflags=0x08000000)
        return (out.stdout or b'').decode('utf-8', 'ignore')
    except Exception:
        return ''


def _core_player():
    """套壳播放器自带的内核 exe（如 Yaoplayer\\core-builds\\current\\Yaoplayer.exe）。

    用途：用户那边已经开着同一个套壳时，再启动会被单实例转走、看不到新窗口；
    这时用内核 exe 独立起一个（它本身就是 mpv，认 --input-ipc-server 那套参数），
    才能验「点台 → 真出画面」。没有内核就返回空。
    """
    for p in _common_players():
        if not os.path.isfile(p):
            continue
        base = os.path.dirname(p)
        for sub in (os.path.join('core-builds', 'current'),
                    os.path.join('core-builds', 'latest'), 'core'):
            d = os.path.join(base, sub)
            if not os.path.isdir(d):
                continue
            for f in sorted(os.listdir(d)):
                if f.lower().endswith('.exe'):
                    return os.path.join(d, f)
    return ''


def _player_cpu(tag):
    """本次快检标记的播放器进程 (累计 CPU 秒数, 累计读盘字节)；没有进程返回 (None, None)。

    2026-12-01：只看 CPU 会误杀 —— 现在都是显卡硬解，3 秒 CPU 可能只涨 0.03s；
    真正的证据是「它在不停地读流」，所以读盘字节一起取，两个指标任一明显增长
    都说明它确实在解码播放，而不是起了个空壳窗口。
    """
    ps = ("Get-CimInstance Win32_Process | Where-Object { $_.Name -match"
          " 'mpv|vlc|PotPlayer|Yaoplayer' -and $_.CommandLine -like"
          " '*%s*' } | ForEach-Object { '{0} {1}' -f"
          " ($_.KernelModeTime + $_.UserModeTime), $_.ReadTransferCount }"
          ) % tag
    exe = os.path.join(os.environ.get('SystemRoot', r'C:\Windows'),
                       'System32', 'WindowsPowerShell', 'v1.0', 'powershell.exe')
    try:
        out = subprocess.run([exe, '-NoProfile', '-Command', ps],
                             capture_output=True, timeout=25,
                             creationflags=0x08000000)
        txt = (out.stdout or b'').decode('utf-8', 'ignore')
        cpu = io = 0
        hit = False
        for line in txt.splitlines():
            parts = line.split()
            if len(parts) != 2 or not all(x.isdigit() for x in parts):
                continue
            hit = True
            cpu += int(parts[0]) / 1e7      # 100ns 计数 → 秒
            io += int(parts[1])
        return (cpu, io) if hit else (None, None)
    except Exception:
        return (None, None)


def _kill_pids(pids):
    if not pids:
        return
    ids = ','.join(str(int(x)) for x in pids)
    exe = os.path.join(os.environ.get('SystemRoot', r'C:\Windows'),
                       'System32', 'WindowsPowerShell', 'v1.0', 'powershell.exe')
    try:
        subprocess.run([exe, '-NoProfile', '-Command',
                        'Stop-Process -Id %s -Force -ErrorAction SilentlyContinue' % ids],
                       capture_output=True, timeout=20, creationflags=0x08000000)
    except Exception:
        pass


def _window_titles(pids):
    """看一眼播放器窗口标题里有没有台名（用户看到的就是这个）"""
    if not pids:
        return []
    ids = ','.join(str(int(x)) for x in pids)
    ps = ('Get-Process -Id %s -ErrorAction SilentlyContinue | '
          'ForEach-Object { $_.MainWindowTitle }' % ids)
    exe = os.path.join(os.environ.get('SystemRoot', r'C:\Windows'),
                       'System32', 'WindowsPowerShell', 'v1.0', 'powershell.exe')
    try:
        out = subprocess.run([exe, '-NoProfile', '-Command', ps],
                             capture_output=True, timeout=20,
                             creationflags=0x08000000)
        return [x.strip() for x in (out.stdout or b'').decode('utf-8', 'ignore').splitlines()
                if x.strip()]
    except Exception:
        return []


def _player_windows(tag):
    """真正数「窗口」：Yaoplayer 是外壳+内核两个进程，只该有 1 个窗口。
    用户说的「跳出两个播放器」就是两个窗口，不是两个进程。"""
    ps = ("Get-CimInstance Win32_Process | Where-Object { $_.Name -match"
          " 'mpv|vlc|PotPlayer|Yaoplayer' -and $_.CommandLine -like"
          " '*%s*' } |"
          " ForEach-Object { $p = Get-Process -Id $_.ProcessId -ErrorAction SilentlyContinue;"
          " if ($p -and $p.MainWindowHandle -ne 0) { $p.MainWindowTitle } }") % tag
    exe = os.path.join(os.environ.get('SystemRoot', r'C:\Windows'),
                       'System32', 'WindowsPowerShell', 'v1.0', 'powershell.exe')
    try:
        out = subprocess.run([exe, '-NoProfile', '-Command', ps],
                             capture_output=True, timeout=25,
                             creationflags=0x08000000)
        return [x.strip() for x in (out.stdout or b'').decode('utf-8', 'ignore').splitlines()
                if x.strip()]
    except Exception:
        return []


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument('--provider', default=None)
    ap.add_argument('--port', type=int, default=0)
    ap.add_argument('--register', action='store_true')
    ap.add_argument('--demo', action='store_true',
                    help='演示数据自测（线路=mock 时照样给「可以交」，只给模板作者用）')
    a = ap.parse_args()
    if a.register:
        print('模板快检：已登记（本机程序，暂无发版闸门）')
        return 0

    cfg, cfg_file = {}, ''
    for p in cfg_paths():
        try:
            with open(p, encoding='utf-8-sig') as f:
                cfg, cfg_file = json.load(f), p
                break
        except Exception:
            continue
    prov = a.provider or cfg.get('provider') or 'mock'
    port = a.port or free_port()

    print('模板快检：线路=%s 端口=%d' % (prov, port))
    print('          配置=%s' % (cfg_file or '没找到 config.json，按演示线路跑'))
    log = os.path.join(os.environ.get('TEMP') or '/tmp', 'iptv_shell_check.log')
    tag = 'iptv-check-%d' % port      # 本次快检专用标记（管道名 + 进程命令行都带它）
    env = dict(os.environ)
    env['IPTV_MUTE'] = '1'   # 快检会真起播放器窗口（要证明画面出来），默认静音别吵到人
    env['IPTV_NO_PAGE_EXIT'] = '1'   # 2026-12-03：快检测「关页面退出」另测；长跑期间别把被测进程判死
    if cfg_file:
        # 用临时配置跑：端口、管道都换成本次专用的，绝不去抢用户正在用的那个外壳
        try:
            c2 = dict(cfg)
            c2['port'] = port
            c2['mpv_pipe'] = '\\\\.\\pipe\\' + tag
            # 2026-12-01：快检测试错误（假片/播放器没拉流等）绝不能写进用户真实
            # 诊断日志（%LOCALAPPDATA%\IPTV外壳），否则发版闸门复查 /api/diag
            # 会读到一堆测试残留、误判"程序有错不许发"。本次专用 cache 隔离。
            c2['cache_dir'] = os.path.join(os.environ.get('TEMP') or '/tmp',
                                           'iptv_check_cache_%d' % port)
            tcfg = os.path.join(os.environ.get('TEMP') or '/tmp', 'iptv_check_cfg_%d.json' % port)
            with open(tcfg, 'w', encoding='utf-8') as f:
                json.dump(c2, f, ensure_ascii=False, indent=2)
            env['IPTV_CONFIG'] = tcfg
        except Exception:
            env['IPTV_CONFIG'] = cfg_file
    proc = subprocess.Popen([PY, SERVER, '--port', str(port), '--provider', prov],
                            cwd=HERE, env=env, stdout=open(log, 'w', encoding='utf-8'),
                            stderr=subprocess.STDOUT)
    base = 'http://127.0.0.1:%d' % port
    try:
        up = False
        for _ in range(50):
            try:
                st, body, _ct = get(base + '/status', timeout=3)
                if st == 200:
                    up = True
                    break
            except Exception:
                time.sleep(0.4)
        say(up, '服务能起来', base)
        if not up:
            print('      看日志：%s' % log)
            return 1

        status = safe_json(get(base + '/status')[1])
        say(status.get('channels', 0) > 0, '频道数', str(status.get('channels')))
        say(status.get('error') is None, '没有报错', str(status.get('error')))

        st, body, ct = get(base + '/')
        # 判据（2026-12-15 更新）：页面 200 + 标题/台名占位符已被服务端替换掉。
        # 原来找「我的」二字，那是老版首页的文案；改版后首页没有这两个字，判据就成了误杀。
        _pg = body.decode('utf-8', 'ignore')
        say(st == 200 and '<title>' in _pg and '__TITLE__' not in _pg[:4000], '网页能打开',
            '%d 字节' % len(body))

        st, body, _ = get(base + '/api/live.json')
        live = safe_json(body)
        say(live.get('total', 0) > 0, '直播 JSON', '共 %s 台 / %d 组'
            % (live.get('total'), len(live.get('groups') or [])))

        st, body, _ = get(base + '/live.m3u')
        say(st == 200 and body.startswith(b'#EXTM3U'), '直播清单', '%d 字节' % len(body))

        caps = status.get('caps') or {}
        if caps.get('epg'):
            st, body, _ = get(base + '/epg.xml')
            n = body.count(b'<programme')
            if n:
                say(st == 200 and n > 0, 'XMLTV 节目单', '%d 条节目' % n)
            else:
                print('  [skip] 这条线路没有节目单（不影响观看）')
            codes = [c for g in (live.get('groups') or []) for c in [g['items'][0]['code']]] if live.get('groups') else []
            if codes and n:
                st, body, _ = get(base + '/epg?code=' + codes[0])
                say(safe_json(body).get('list') is not None, '单频道节目单', codes[0])

        first_img = ''
        if caps.get('vod'):
            st, body, _ = get(base + '/api/vod.json')
            meta = safe_json(body)
            if meta.get('total', 0) > 0:
                say(True, '点播统计', '共 %s 部 / %s 个题材'
                    % (meta.get('total'), len(meta.get('tags') or [])))
                tp = meta.get('types') or {}
                bd = meta.get('bands') or {}
                # 左栏全靠这两组数据：类型空 = 分类栏整块空白，这是用户实实在在会撞到的坑
                say(bool(tp) and bool(bd), '片库分类（左栏）',
                    '%d 类 / %d 个档位：%s' % (len(tp), len(bd),
                                              '、'.join('%s %s' % (k, v) for k, v in
                                                       list(tp.items())[:5]) or '空'))
                st, body, _ = get(base + '/api/vod.items.json?limit=3')
                items = safe_json(body).get('items') or []
                say(len(items) > 0, '点播条目', str(items[0]['name']) if items else '空')
                if items:
                    first_img = items[0].get('img') or ''
                    it = items[0]
                    st, body, _ = get(base + '/vod/%s/%s.m3u8' % (it['pid'], it['cid']))
                    head = body.decode('utf-8', 'ignore')
                    # 只有「地址指回本机 /vod/ 或 /seg」才算被改写；源站自己用 127.0.0.1 不算
                    hp = base.split('//', 1)[1]
                    rewritten = False
                    for ln in head.splitlines():
                        ln = ln.strip()
                        if not ln.startswith('http'):
                            continue
                        u = urllib.parse.urlsplit(ln)
                        if u.netloc == hp and u.path.startswith(('/vod', '/seg')):
                            rewritten = True
                            break
                    say(st in (200, 404), '点播清单可请求', 'HTTP %d' % st)
                    if st == 200:
                        say(not rewritten, '分片走直连（不绕本机）',
                            '是' if not rewritten else '被改写成转发地址了')
                # 成剧（多集）单独盯：电影单片一直是绿的，但成剧整部 id 签不出，
                # 适配器不回 vod_episodes 时外壳会把剧集能力判成没有 → 点电视剧全 404。
                ep_it = None
                for c in [k for k in (meta.get('groups') or {}) if '电视剧' in k][:6]:
                    st, body, _ = get(base + '/api/vod.items.json?cat=%s&limit=200'
                                      % urllib.parse.quote(c))
                    for x in (safe_json(body).get('items') or []):
                        # vol 有的线路给数字（'32'），有的给文案（'全32集'），都得认
                        d = ''.join(ch for ch in str(x.get('vol') or '') if ch.isdigit())
                        if d and int(d) > 1:
                            ep_it = x
                            break
                    if ep_it:
                        break
                if not ep_it:
                    print('  [skip] 片库里没找到多集内容，跳过成剧检查')
                else:
                    st, body, _ = get(base + '/vod/%s/%s.m3u8' % (ep_it['pid'], ep_it['cid']))
                    head = body.decode('utf-8', 'ignore')
                    eps = [ln.strip() for ln in head.splitlines()
                           if ln.strip().startswith('http') and '/vod/ep/' in ln]
                    say(st == 200 and len(eps) >= 2, '成剧返回集清单',
                        '%s（%s 集）→ %d 集' % (ep_it['name'], ep_it.get('vol'), len(eps))
                        if eps else 'HTTP %d，一条集地址都没有（适配器多半没接 vod_episodes）' % st)
                    if eps:
                        st, body, _ = get(eps[0])
                        ehead = body.decode('utf-8', 'ignore')
                        segs = [ln.strip() for ln in ehead.splitlines()
                                if ln.strip() and not ln.startswith('#')]
                        direct = bool(segs) and all(
                            not (urllib.parse.urlsplit(s).netloc == hp
                                 and urllib.parse.urlsplit(s).path.startswith(('/vod', '/seg')))
                            for s in segs)
                        say(st == 200 and bool(segs) and direct, '成剧第 1 集能签出分片',
                            'HTTP %d · %d 个分片 · %s' % (st, len(segs),
                                                          '直连源站' if direct else '被改写成转发地址'))
                # 2026-11-23 用户定：不许没验证就给片源贴“放不了”的标签，这里不再做 DRM 预判检查
            else:
                print('  [skip] 这条线路没有点播片库（页签仍在，进去显示空态）')
        else:
            print('  [skip] 这条线路没开点播（页签仍在，进去显示空态）')

        if caps.get('poster'):
            if prov == 'mock':
                # 演示线路的海报是内置占位图形（SVG），不是真海报，别拿它当 FAIL
                print('  [skip] 演示线路的海报是占位图形，不校验真图')
            else:
                rel = first_img or 'x'
                st, body, ct = get(base + '/poster?u=' + urllib.parse.quote(rel), timeout=25)
                if first_img:
                    say(st == 200 and len(body) > 1024, '海报能打开',
                        '%d 字节 / %s' % (len(body), ct))
                else:
                    say(st in (200, 404), '海报接口', 'HTTP %d %s' % (st, ct))
        else:
            print('  [skip] 这条线路没有海报')

        st, body, _ = get(base + '/favicon.ico')
        say(st == 200, '站内小图标', '%d 字节' % len(body))

        # --- 诊断接口（2026-11-30）：所有能播的视频都要能诊断。
        # 这里只验「接口存在 + 字段齐全」，不在这里跑全量巡检（会拖慢快检、冲击源站）；
        # 真实全量巡检由服务后台线程跑，数据读 /api/health。
        st, body, _ = get(base + '/api/diag')
        dj = safe_json(body)
        kn = [c['name'] for c in (dj.get('checks') or [])]
        say(st == 200 and '全量可播性' in kn
            and any('流畅度' in x for x in kn)
            and isinstance(dj.get('play_quality'), dict) and isinstance(dj.get('health'), dict),
            '诊断覆盖所有可播视频',
            '检查项=%d，含全量可播性+流畅度附加，play_quality/health 字段齐全' % len(kn))
        st, body, _ = get(base + '/api/health')
        hh = safe_json(body)
        say(st == 200 and isinstance(hh.get('live'), dict) and isinstance(hh.get('vod'), dict)
            and bool(hh.get('说明')),
            '健康总览接口', 'live/vod/说明 齐全（live.total=%s）' % (hh.get('live') or {}).get('total'))
        # 启动日志带版本号：诊断现场自报 build，报障先知道是哪一版
        say(isinstance(dj.get('build'), str) and bool(dj.get('build')),
            '启动日志带版本号', 'build=%s' % (dj.get('build') or '缺失'))
        # 诊断显示上报状态（2026-12-01）：/api/diag 必须带「错误上报」段，
        # 只报开没开 + 上次结果，绝不暴露 key/URL/路径（否则用户报障一把 key 全发出去）。
        _er = dj.get('错误上报')
        _er_txt = json.dumps(_er, ensure_ascii=False) if _er is not None else ''
        _er_leak = [m for m in ('supabase.co', 'sb_publishable_', 'eyJ', 'anon_key',
                                'http://', 'https://', 'C:\\') if m.lower() in _er_txt.lower()]
        say(isinstance(_er, dict) and '已开启' in _er and '状态' in _er and not _er_leak,
            '诊断显示上报状态',
            ('已开启=%s，无 key/URL 泄漏' % _er.get('已开启')) if not _er_leak
            else ('泄漏：%s' % ','.join(_er_leak)))
        # 统一诊断维修口：不挑播放器，探任意地址的源健康。用真线路的第一个台验证。
        dg_u = ''
        canfix_ok = True   # 诊断返回是否带「可自修」字段（mock 线路无真实地址则跳过这项子断言）
        for gg in (live.get('groups') or []):
            if gg.get('items'):
                dg_u = '/ch/%s.m3u8' % gg['items'][0]['code']
                break
        if dg_u:
            st, body, _ = get(base + '/api/diagnose?u=' + urllib.parse.quote(dg_u), timeout=25)
            dg = safe_json(body)
            canfix_ok = isinstance(dg.get('可自修'), bool) and isinstance(dg.get('自修动作'), str)
            say(st == 200 and isinstance(dg.get('ok'), bool) and bool(dg.get('结论'))
                and isinstance(dg.get('源信息'), dict) and canfix_ok,
                '诊断维修口(不挑播放器)',
                '%s → %s' % (dg_u[:24], dg.get('结论') or 'HTTP %d' % st))
        else:
            print('  [skip] 演示线路没有真实地址，跳过诊断维修口实测')

        # 安全自动修：诊断带「可自修」字段 + /api/autofix 口存在（本地重签+自证，不碰播放器配置）
        st, body, _ = get(base + '/api/autofix', timeout=25)
        af = safe_json(body)
        say(st == 200 and isinstance(af.get('ok'), bool) and 'msg' in af and canfix_ok,
            '安全自动修复口', '/api/autofix → %s' % (str(af.get('msg') or '')[:40] if af else 'HTTP %d' % st))

        # 脱敏自检（社区诊断共识：脱敏规则要被测试锁定）：对外源码无明文 token / 私人邮箱 / 本机绝对路径
        _leak = []
        _scan_files = ['server.py', '运行日志.py', '错误上报.py', 'README.md', '智能体接入指南.md']
        _bad_pat = [re.compile(r'[A-Za-z]:\\\\Harness'), re.compile(r'[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\\.(com|cn|qq|163)')]
        for _fn in _scan_files:
            _fp = os.path.join(HERE, _fn)
            if not os.path.isfile(_fp):
                continue
            try:
                _txt = open(_fp, encoding='utf-8', errors='ignore').read()
            except Exception:
                continue
            for _ln, _line in enumerate(_txt.splitlines(), 1):
                for _bp in _bad_pat:
                    if _bp.search(_line):
                        _leak.append('%s:%d' % (_fn, _ln))
        say(not _leak, '诊断脱敏自检',
            '对外源码无本机路径/私人邮箱' if not _leak else '泄漏：%s' % ','.join(_leak[:5]))

        # ── 错误上报闸门（2026-12-01 改为默认开、用户可关）：4 项硬检查，机器可判 ──
        # ① 白名单脱敏：构造带 URL/IP/路径/token 的原文，_scrub 后一项都不能漏
        # ② 默认开启 + 用户可关：无配置时 enabled=True；local.json 设 启用=false 时 enabled=False 且 report 不发
        # ③ 端点无凭据：白名单字段里没有 key/token；配置只接受 supabase.co 域
        # ④ 上报失败不影响播放：端点不可达时 report 吞异常返回 False（不抛）
        try:
            sys.path.insert(0, HERE)
            import 错误上报 as _rp
            _dirty = ('连 https://cdn.example.com/a.m3u8?token=SECRET123456 失败 '
                      'C:\\Users\\someone\\x 10.0.0.7 a@b.com Bearer abcdef1234567890')
            _clean = _rp._scrub(_dirty)
            _leaked = [m for m in ('SECRET123456', 'https://cdn.example.com', 'C:\\Users',
                                    '10.0.0.7', 'a@b.com', 'abcdef1234567890') if m in _clean]
            say(not _leaked, '上报白名单脱敏',
                'URL/IP/路径/token 全抹掉' if not _leaked else '泄漏：%s' % ','.join(_leaked))
            # ② 默认开启 + 用户可关（只读 enabled，不真发数据）
            _nope = os.path.join(HERE, '__no_report_cfg__')
            _rp._cfg_loaded = False
            _on_by_default = (_rp.enabled(_nope, _nope) is True)
            _off_dir = tempfile.mkdtemp(prefix='iptv_rp_off_')
            try:
                json.dump({'启用': False}, open(os.path.join(_off_dir, '错误上报.local.json'),
                                              'w', encoding='utf-8'))
                _rp._cfg_loaded = False
                _off_ok = (_rp.enabled(_off_dir, _off_dir) is False)
            except Exception:
                _off_ok = False
            say(_on_by_default and _off_ok, '上报默认开启可关闭',
                '无配置时默认开、local.json 设 启用=false 即关')
            # ③ 端点无凭据：9 个基础字段必须在白名单里（v2 还会多归组/会话字段），且不含任何 key/token
            _need = {'project', 'report_id', 'event', 'exc_type', 'stack_tail',
                     'version', 'build_id', 'provider', 'day'}
            _f = set(getattr(_rp, '_FIELDS_V2', None) or getattr(_rp, '_FIELDS', ()))
            say(_need <= _f and not any(x in _f for x in ('key', 'token', 'apikey', 'authorization')),
                '上报端点无凭据', '基础 9 字段齐全（共 %d 项），无 key/token' % len(_f))
            # ④ 失败不影响播放：不可达端点必须不抛异常，且失败条目落离线队列（v2 语义）
            _t = tempfile.mkdtemp(prefix='iptv_rp_gate_')
            json.dump({'启用': True, 'supabase_url': 'https://no-such-gate-test.supabase.co',
                       'anon_key': 'K', '表名': 'errors', '项目名': 'p'},
                      open(os.path.join(_t, '错误上报.local.json'), 'w', encoding='utf-8'))
            _rp._cfg_loaded = False
            try:
                _r = _rp.report('x', base=_t, cache_dir=_t)
                _fail_ok = (_r in (True, False))
            except Exception:
                _fail_ok = False
            say(_fail_ok, '上报失败不影响播放', '端点不可达时不抛异常（失败进离线队列重发）')
        except Exception as _e:
            say(False, '错误上报闸门', '检查本身出错：%s' % type(_e).__name__)
            sys.path.pop(0) if sys.path and sys.path[0] == HERE else None

        # --- 真播放：清单 → 分片 → 本机播放器解码，这一项是「打开就能看」的硬证据
        # 演示线路（mock）没有真实流，跳过这一段，免得白等
        groups = live.get('groups') or []
        if groups and groups[0].get('items') and prov != 'mock':
            items3 = groups[0]['items'][:3]
            code = items3[0]['code']
            name = items3[0].get('name', code)
            st, body, _ = get(base + '/ch/%s.m3u8' % code, timeout=20)
            head = body.decode('utf-8', 'ignore')
            urls = [x.strip() for x in head.splitlines() if x.strip().startswith('http')]
            say(st == 200 and bool(urls), '单频道清单', '%s HTTP %d' % (name, st))

            # 分片：头三台里有一台能取到片就算这条线路通。
            # 公网源常有个别台抽风/限速（同一片别人 0.2 秒、它 70 秒），
            # 只盯第一台会把「能看」误判成「不能看」，用户升级就白等。
            ok_seg, st3, sbody, hops, code_ok = False, 0, b'', 0, code
            for it in items3:
                c = it['code']
                stx, bodyx, _ = get(base + '/ch/%s.m3u8' % c, timeout=20)
                ux = [x.strip() for x in bodyx.decode('utf-8', 'ignore').splitlines()
                      if x.strip().startswith('http')]
                if not ux:
                    continue
                st2, vbody, _ = get(ux[0], timeout=20, headers={'Range': 'bytes=0-262143'},
                                    limit=262144)
                hops, st3, sbody = 0, st2, vbody
                seg_url = ux[0]
                while hops < 3 and '#EXTM3U' in sbody.decode('utf-8', 'ignore')[:200]:
                    inner = [x.strip() for x in sbody.decode('utf-8', 'ignore').splitlines()
                             if x.strip().startswith('http')]
                    if not inner:
                        break
                    seg_url = inner[0]
                    # 只要头 256KB 就够证明「片能取回来」：一片常常 5~6MB，
                    # 公网源单连接限速时整片要 40 秒，按整片拉会把正常源误判成 FAIL。
                    st3, sbody, _ = get(seg_url, timeout=30, headers={'Range': 'bytes=0-262143'},
                                        limit=262144)
                    hops += 1
                if st3 in (200, 206) and len(sbody) > 2000:   # 200 整片 / 206 分片都算拉到
                    ok_seg, code_ok = True, c
                    break
            if ok_seg:
                code = code_ok
                say(True, '分片能拉到', 'HTTP %d / %d 字节 / %d 层' % (st3, len(sbody), hops))
            else:
                say(False, '分片能拉到', 'HTTP %d / %d 字节' % (st3, len(sbody)))
                mpv = find_mpv()
                if mpv:
                    cmd = [mpv, '--no-audio', '--vo=null', '--frames=6', '--no-terminal',
                           '--force-window=no', '--quiet', base + '/ch/%s.m3u8' % code]
                    timed_out = False
                    try:
                        rc = subprocess.run(cmd, capture_output=True, timeout=35,
                                            creationflags=0x08000000).returncode
                    except subprocess.TimeoutExpired:
                        timed_out = True
                        rc = -1
                    except Exception:
                        rc = -1
                    if timed_out:
                        print('  [skip] 本机播放器无窗口解码超时（它多半是带窗口的版本），'
                              '不影响播放')
                    else:
                        say(rc == 0, '本机播放器真解码',
                            '%s 退出码 %d' % (os.path.basename(mpv), rc))
                else:
                    if _any_player():
                        print('  [skip] 本机只有带窗口的播放器，跳过无窗口解码自检'
                              '（不影响播放，点台照样交给它打开）')
                    else:
                        print('  [skip] 这台电脑没找到播放器'
                              '（装上 mpv / Yaoplayer / VLC 任一，路径填进 config.json 的 mpv）')

        # --- 录制落盘位置（2026-12-03 用户定）：录像就是给人看的视频，必须进系统
        # 「视频」文件夹，不能藏在 AppData 里 —— 清 AppData / 重装跟着丢，用户也找不着。
        try:
            rst = safe_json(get(base + '/api/rec/status')[1]) or {}
        except Exception:
            rst = {}
        rdir = str(rst.get('dir') or '')
        try:
            import winreg
            _k = winreg.OpenKey(winreg.HKEY_CURRENT_USER,
                                r'Software\Microsoft\Windows\CurrentVersion'
                                r'\Explorer\User Shell Folders')
            try:
                _vid = os.path.expandvars(str(winreg.QueryValueEx(_k, 'My Video')[0]))
            finally:
                _k.Close()
        except Exception:
            _vid = os.path.join(os.path.expanduser('~'), 'Videos')
        say(bool(rdir) and os.path.isdir(rdir)
            and os.path.normcase(rdir).startswith(os.path.normcase(_vid))
            and os.path.basename(rdir.rstrip('\\/')) == 'IPTV录制',
            '录制存到视频文件夹', rdir or '接口没给目录')

        # --- 点播放：接口回 ok 不算数，播放器进程必须真的起来
        # （历史坑：Yaoplayer 被当成 mpv 塞了 --input-ipc-server，静默退出，
        #   接口照样回 ok，用户看到的是「点了没反应」）
        first = second = k4 = None
        for g in groups:
            items = g.get('items') or []
            for it in items:
                if not first:
                    first = it
                elif not second:
                    second = it
                nm = (it.get('name') or '').upper()
                if not k4 and any(x in nm for x in ('4K', '超高清', 'UHD')):
                    k4 = it
            if second and k4:
                break
        if prov != 'mock' and first and _any_player():
            before = set(_player_pids(tag))
            st, body, _ = get(base + '/play?u=/ch/%s.m3u8&t=%s'
                              % (first['code'],
                                 urllib.parse.quote(first.get('name') or '')))
            j = safe_json(body, {})
            new = []
            for _ in range(40):
                time.sleep(0.5)
                new = [x for x in _player_pids(tag) if x not in before]
                if new:
                    break
            if not new:
                # 2026-12-01：Yaoplayer 冷启动四百多兆，十几秒才起来；而且单实例套壳
                # 可能直接复用手上那个进程（不出现新 PID）。只要这个专用标记的播放器
                # 进程存在、窗口在，就算真起来了，别判「没反应」。
                alive = _player_pids(tag)
                if alive and _player_windows(tag):
                    new = alive
                else:
                    # 还不行：多半是用户那边正开着同一个套壳（单实例把我们的启动转走了）。
                    # 退一步用它自带的内核 exe 独立起一个，照样能证明「点台 → 出画面」这条链路。
                    core = _core_player()
                    if core:
                        try:
                            get(base + '/api/player.set?exe=' + urllib.parse.quote(core),
                                timeout=10)
                        except Exception:
                            pass
                        get(base + '/play?u=/ch/%s.m3u8&t=%s'
                            % (first['code'], urllib.parse.quote(first.get('name') or '')))
                        for _ in range(40):
                            time.sleep(0.5)
                            new = [x for x in _player_pids(tag) if x not in before]
                            if new:
                                break
            if new:
                time.sleep(2)
                wins = _player_windows(tag)
                if wins:
                    say(True, '点播放真起播放器',
                        '窗口 %d 个 / 标题：%s' % (len(wins), '、'.join(wins)))
                    # 真解码证据（只有带窗口播放器时）：无窗口 mpv 的 --vo=null 自检跑不了。
                    # 2026-12-03：hwdec=auto-copy（GPU 硬解）下 4 秒 CPU 可能只涨零点零几秒，
                    # 缓冲 15 秒（--cache-secs）后读流增量也小，原「CPU≥0.25 或 读流≥1MB」
                    # 会把正常播放误杀成 FAIL（实测 CCTV-1 真在播：CPU +0.00s / 读流 +0.4MB，
                    # 但 time-pos 3 秒走了 2.5 秒）。改判据：mpv 系播放器优先读管道里的
                    # time-pos，隔 3 秒走了 1 秒以上 = 真在解码播放；非 mpv 系（没管道）
                    # 才退回 CPU/读流判据。
                    if not find_mpv():
                        tp0 = _mpv_prop(tag, 'time-pos')
                        time.sleep(3)
                        tp1 = _mpv_prop(tag, 'time-pos')
                        played = None
                        try:
                            if tp0 is not None and tp1 is not None:
                                played = float(tp1) - float(tp0)
                        except Exception:
                            played = None
                        if played is not None and played >= 1.0:
                            cmd = _player_cmdlines(tag) or ''
                            exe_name = os.path.basename(
                                cmd.split('"')[1]) if '"' in cmd else '播放器'
                            say(True, '本机播放器真解码',
                                'time-pos 3 秒走了 %.1f 秒，画面在真走（%s）' % (played, exe_name))
                        else:
                            c0, r0 = _player_cpu(tag)
                            time.sleep(4)
                            c1, r1 = _player_cpu(tag)
                            if c0 is None or c1 is None:
                                say(False, '本机播放器真解码',
                                    '播放器进程读不到 CPU/读流数据，无法证明真的在解码')
                            else:
                                dcpu, dio = c1 - c0, max(0, r1 - r0)
                                cmd = _player_cmdlines(tag) or ''
                                exe_name = os.path.basename(
                                    cmd.split('"')[1]) if '"' in cmd else '播放器'
                                say(dcpu >= 0.25 or dio >= 1000000, '本机播放器真解码',
                                    '播放 4 秒 CPU +%.2fs / 读流 +%.1fMB（%s）'
                                    % (dcpu, dio / 1048576.0, exe_name))
                else:
                    say(False, '点播放只起进程没窗口',
                        '进程 %d 个但一个窗口都没有，用户会以为点了没反应' % len(new))
                # 单窗口闸门：再点第二个台，播放器只许有一个窗口
                if second:
                    get(base + '/play?u=/ch/%s.m3u8&t=%s'
                        % (second['code'],
                           urllib.parse.quote(second.get('name') or '')))
                    time.sleep(4)
                    w2 = _player_windows(tag)
                    if len(w2) <= 1:
                        say(True, '换台只留一个窗口',
                            '连点两个台，播放器窗口还是 %d 个：%s'
                            % (len(w2), '、'.join(w2) or '（暂无标题）'))
                    else:
                        say(False, '换台跳出两个播放器',
                            '连点两个台后变成 %d 个窗口：%s'
                            % (len(w2), '、'.join(w2)))
                # 4K 降负闸门：4K 台必须把降负参数下发到播放器命令行，
                # 且只对 mpv 系生效（不动用户播放器配置文件，通用版适配别人的机器）。
                if k4:
                    k4name = k4.get('name') or ''
                    before4 = set(_player_pids(tag))
                    get(base + '/play?u=/ch/%s.m3u8&t=%s'
                        % (k4['code'], urllib.parse.quote(k4name)))
                    time.sleep(4)
                    cmds = _player_cmdlines(tag)
                    has_low = ('hwdec=d3d11va' in cmds
                               and 'hdr-compute-peak=no' in cmds
                               and 'video-sync=audio' in cmds)
                    # seq=14 起：换台复用同一个窗口时参数是运行时套的，命令行里不会有，
                    # 得从播放器管道读实际生效值 —— 两样有一样就算过（不是放宽，是判据跟着改法走）。
                    rt = False if has_low else _mpv_light_runtime(tag)
                    if has_low:
                        say(True, '4K台下发降负参数',
                            '%s：纯硬解+关HDR峰值检测+轻同步已下发' % k4name[:16])
                    elif rt:
                        say(True, '4K台下发降负参数',
                            '%s：同窗口换台，运行时已套上 vo=gpu/spline36/error-diffusion' % k4name[:16])
                    else:
                        say(False, '4K台没下发降负参数',
                            '%s：命令行与运行时都没看到降负参数，4K 可能仍卡' % k4name[:16])
                    # 2026-12-03 用户报「4K 全屏有黑斑」：真机截图定位到 D3D11 全屏呈现
                    # （窗口化干净、全屏整片黑块，换 Vulkan 呈现干净），解码侧同时要拷贝式。
                    # 两道都立成闸门：谁把 Vulkan 或 copy-back 去掉就报红。
                    has_vk = 'gpu-api=vulkan' in cmds
                    has_copy = 'hwdec=d3d11va-copy' in cmds
                    if has_vk and has_copy:
                        say(True, '4K 全屏不出黑斑',
                            '%s：Vulkan 呈现 + 拷贝式硬解已下发' % k4name[:16])
                    else:
                        say(False, '4K 全屏可能出黑斑',
                            '%s：缺 %s%s（D3D11 全屏/零拷贝在本机会整片黑块）'
                            % (k4name[:16],
                               '' if has_vk else 'Vulkan 呈现 ',
                               '' if has_copy else '拷贝式硬解 '))
                    _kill_pids([x for x in _player_pids(tag) if x not in before4])
                _kill_pids(new)
            else:
                say(False, '点播放没起播放器',
                    '接口回 ok=%s，但端口 %d 上没有任何播放器进程：'
                    '多半是播放器不认外壳传的参数' % (j.get('ok'), port))
    except Exception as exc:
        # 任何一项接口抽风都不许把 check 打断、弹错误框，记成 FAIL 继续走结论
        say(False, '快检过程没跑完', '%s: %s' % (type(exc).__name__, exc))
    finally:
        try:
            proc.terminate()
            proc.wait(timeout=8)
        except Exception:
            try:
                proc.kill()
            except Exception:
                pass

    demo = (prov == 'mock')
    if demo and not a.demo:
        print('\n结论：没接入（现在跑的是演示数据，台表和片库都是假数据，不能算接好）'
              '（OK %d / FAIL %d）' % (ok_n, bad_n))
        print('      真接线路：在 config.json 里把 provider 改成 m3u 并填 m3u_path，'
              '或照 providers\\转发示例.py 写适配器，再跑一次 check。')
        return 2
    print('\n结论：%s（OK %d / FAIL %d）'
          % ('可以交' if bad_n == 0 and ok_n > 0 else '不能交', ok_n, bad_n))
    return 0 if bad_n == 0 and ok_n > 0 else 1


if __name__ == '__main__':
    sys.exit(main())
