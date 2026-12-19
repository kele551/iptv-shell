#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""IPTV 外壳模板 · 通用服务（纯标准库，一个文件跑起来）

它只做四件事：
  1. 起一个本机 HTTP 服务（默认 8905），提供网页外壳 + m3u/xmltv + JSON 接口
  2. 从 providers/<线路名>.py 取数据（线路适配器就是「数据流接入点」）
  3. 缓存 + 后台刷新，页面永远是秒开
  4. 点一下把播放地址交给本机 MPV

换线路只改 config.json 里的 "provider"，不用碰这个文件，也不用改网页。

用法：
  python server.py                 # 前台跑
  python server.py --port 8906     # 换端口
  python server.py --provider mock # 换线路
"""
import base64
import glob
import hashlib
import importlib.util
import json
import os
import random
import re
import shutil
import socket
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

# ── 出站代理策略（2026-12-19）────────────────────────────────────────────
# 症状：一开机全台 503（边下边发/整片取回退都 503），播放器起来又秒退。
# 实测同一上游 http://61.166.125.16:78/：直连 HTTP 200，走系统代理 HTTP 503。
# 运营商真线是公网/专线地址，经 v2rayN 之类转出去必被拒；EPG 那条路早就禁了代理，
# 但外壳自己取片（边下边发 / 整段取回退）用的是 urllib 默认 opener，会吃系统代理。
# 这里装一个按目标主机判断的 opener：运营商与内网/回环一律直连，其余仍按系统代理。
_DIRECT_HOST_PREFIXES = (
    '127.', 'localhost', '0.0.0.0', '::1',
    '10.', '192.168.', '169.254.',
    '172.16.', '172.17.', '172.18.', '172.19.', '172.20.', '172.21.', '172.22.',
    '172.23.', '172.24.', '172.25.', '172.26.', '172.27.', '172.28.', '172.29.',
    '172.30.', '172.31.',
    '61.166.',      # 云南电信 IPTV（EPG + 取流）
    '222.172.',     # 同一套系统常见出口
    '116.52.', '116.53.',   # 云南电信流媒体段（实测取流地址落在这里）
)


def _host_direct(host: str) -> bool:
    h = (host or '').strip().lower()
    if h.startswith('['):
        h = h.split(']')[0].lstrip('[')
    h = h.split(':')[0]
    for pre in _DIRECT_HOST_PREFIXES:
        if h == pre or h.startswith(pre):
            return True
    return False


class _LineProxyHandler(urllib.request.ProxyHandler):
    """运营商/内网直连，其余沿用系统代理（不改公网清单的老行为）。"""

    def proxy_open(self, req, proxy, type):
        if _host_direct(getattr(req, 'host', '')):
            return None          # 不 set_proxy，交给 HTTPHandler 直连
        return urllib.request.ProxyHandler.proxy_open(self, req, proxy, type)


urllib.request.install_opener(urllib.request.build_opener(_LineProxyHandler()))
# 取流那几处 100% 是运营商侧（实测 116.52.233.90:30080），一律直连，不靠 IP 段猜。
_DIRECT_OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}))



def _resolve_base():
    """资源根：web/ providers/ data/ tools/ 所在目录。

    免安装 exe（PyInstaller onefile）运行时，先找 exe 同级目录（要有 web/ 与
    providers/ 才算完整），这样用户可以把线路文件放在 exe 旁边直接换；
    同级不完整才退回包内解压出来的 _MEIPASS。源码态就是本文件所在目录。
    """
    env = os.environ.get('IPTV_BASE')
    if env and os.path.isdir(env):
        return os.path.abspath(env)
    if getattr(sys, 'frozen', False):
        exe_dir = os.path.dirname(os.path.abspath(sys.executable))
        has_web = os.path.isdir(os.path.join(exe_dir, 'web'))
        has_prov = os.path.isdir(os.path.join(exe_dir, 'providers'))
        if has_web and has_prov:
            return exe_dir
        return getattr(sys, '_MEIPASS', exe_dir)
    return os.path.dirname(os.path.abspath(__file__))


def _resolve_config(base):
    """配置：exe 同级放 config.json 就优先用它（换线路 / 换端口不用重新打包）"""
    if getattr(sys, 'frozen', False):
        side = os.path.join(os.path.dirname(os.path.abspath(sys.executable)), 'config.json')
        if os.path.isfile(side):
            return side
    env = os.environ.get('IPTV_CONFIG')
    if env and os.path.isfile(env):
        return os.path.abspath(env)
    return os.path.join(base, 'config.json')


BASE = _resolve_base()
CONFIG_PATH = _resolve_config(BASE)
WEB_DIR = os.path.join(BASE, 'web')

START_TS = time.time()


def _build_id():
    """版本/build id（社区诊断指南：启动日志必须带版本，否则报障不知道是哪一版）。
    打包脚本会把最近 git tag 写进包内 build.txt；源码态读不到就标源码态。"""
    try:
        p = os.path.join(BASE, 'build.txt')
        if os.path.isfile(p):
            v = open(p, encoding='utf-8').read().strip()
            if v:
                return v
    except Exception:
        pass
    return '源码态'


BUILD_ID = _build_id()


def _patch_seq():
    """当前生效的热更补丁序号（没有就是 0）。热更通道装不上时也只回 0，不抛错。

    补丁落在用户可写目录（%LOCALAPPDATA%\\IPTV外壳\\patch），安装目录只作兜底。
    """
    cands = []
    pd = (os.environ.get('IPTV_PATCH_DIR') or '').strip()
    if not pd:
        _la = os.environ.get('LOCALAPPDATA') or os.path.join(
            os.path.expanduser('~'), 'AppData', 'Local')
        pd = os.path.join(_la, 'IPTV外壳', 'patch')
    cands.append(os.path.join(pd, '.hotpatch-shell', 'current.json'))
    cands.append(os.path.join(BASE, '.hotpatch-shell', 'current.json'))
    for p in cands:
        try:
            with open(p, encoding='utf-8') as f:
                return int(json.load(f).get('seq') or 0)
        except Exception:                          # noqa: BLE001
            continue
    return 0


# 站内小图标（32x32），省得浏览器每次白拿一个 404
FAVICON_PNG = base64.b64decode(
    'iVBORw0KGgoAAAANSUhEUgAAACAAAAAgCAYAAABzenr0AAAHdklEQVR4nIVXfYxcVRX/3fs+Z2Z3'
    'diotCNs2GFsbA6SAa4yaQCSmSyvaSgNq12qrJEoDpMZEJBpijIl/KJFgU5DFtPxhDCRYiZhIJdoK'
    'SY0YscZEgbWNoYVSdme78/G+773m3PvemzczS3yzb+fNffeec+7v/M7HZQCglLIYY6LT6axtNGr3'
    'SCF2Syk2MSgPYIwxmkX/FD1AKRrVj/l49VLDc/UfixljC5zxZ/phfKjZbC4WOlnxEPaWZh1/8lHL'
    'ct4HZMiShAwbEU6ymbaAPow+jOWqCv1qaB4ZwziD7TgAbAiRnk2j4O7aROt5rZvmhuGlTzp2/bhl'
    'cxaHgWCccy2aZFSFaoUasVwH0885RGNXdZ5UUimppFerWyKTKo2CbbXJ1guEwGVp0j9t2950mkSC'
    'c8sitXoxoz2WG6kYsvo1aoiRoc3OXcIhpRCO51tZGp93XLGVJ1HvPsdtTCdxKDjnllLS7JqsljK/'
    'xZA76FnSrd/RtzGYflfnkUFGecEVQotbSRQKrTOy77M553dCpopxzkr35Uo8zwUY+Q6ATJBlmX7r'
    'eLUhog1WCc0dmsc5176nD/HFMJdDQZIRzOjEnSyN+zEAt4BLfyvAsm28feFtXHxnUYuenr4Ka9a0'
    '9C5ffW1hsNOcA/S73qhjw4b1cL0GRBogywQsyxqKGi1eSW0ggIRlSaCEFBWozGVZNma378LLf30F'
    'SZpi7gt3YH7+Mdx770EcOfoLTE5OQEhZIQjguDY2rF+P2z/7aRz4+l2YaE4giaJC2VCQ0C45t8DH'
    'aMWgF5Df+0EIz/Nh2w7CMNKvT/35ZTiuq8PKtm39TK7yfY+gxcLCGXz3wR9g2627cOY//4Xj+RBC'
    'VHhRISkU+BizNURmTMOn490801XzfePVAnop0W4vY3GpjeX2MhzXwfrpq/D3f/wTe+b2o7PSAQUW'
    'zdf3yH65CZLcrCEvrBJSudWMCEa8FALkvru/9lX87NGHcf+3voG676HT6eK9V1yOv71yGocPPw7H'
    'rSMT2UBqRbQ9RGa1SkIpFOffURii2+1hqjmFbq+Hwz/9MfbMzZUp+LZPbcOu2+cQxTGmWi0ce/a3'
    'OHjwABzbzlHILch9wcfwH1gzloopvB555CF8/KMfwdkzr2PLBzZjz547EIUdhP0O+t02bvzQh7Hz'
    'MzuwstJFrebj3Pk38cYb52C7ns4XZbLKZdvjWx4HIBNCh+D84/M4+acX8cT8Ifzq2LM4cfIlCCHB'
    'GQdsBpWZucQBIjEpS5MEvV5/ZK+GC2RKObpaNBRFp0jL3W4XTz31S+y4bTcuX7cOD/3oh4iiCEJk'
    'mumcMdiWhX+/9romLY15noep5iQxpswzJkMapbzQzMZjZFD59C3hOA4ak2tx7tx57L/rAKTM0Jho'
    'odZooVZvwq838etjx/Dcc79Da6qJoB/g6qs3YsPGjUiTeLxoMe0CtWqZHU21BHMQBOh3F/HFvfvw'
    '7fu/iVOn/oKfPHxI5wpa/9abF3Di5Is6i5Kxne5F7J37HFyvjjDoaHRG0bYLxVodkXMoEnKmcoYk'
    'STAzM4Mnjx7FtdddiwceeBDPH/8DHMfO/clg2xaazaZeQ8QjMu7/ypeRxP1ceV7OCxMUJaKSbKYG'
    'DPvAXOTPlZUOZm+dRXv5Em66eRZ/PPES1q1bC8/34Xu+9jVlwncWl9But/GlvZ/HkSOPgTOlk9WA'
    'fDnC2h3s/0RBWXCgd0eF6ImfPwnbcTE50dCG3XD9dWYaVU/fw+ZNm7Bz5w7ccssnILK4rIzVZkaD'
    'rIsjMwYMrBrufgqodI9AjOUca1otvHXhog6tmZnr8fvjv4HMUuMqm2A25TsOu5p0OkQHrC4r54AD'
    'QKW3G1S2KgeqhCQUCiN1rZcZ0jQ1U7IMSoYaXqtSAQv2D9o3gwbJtHVOz3vX1chXNha5QP2bdsZN'
    '0tHG542H2ZJhemngSDYtMnExyqvkIxIVygkNKsFxHCOOYkQR9S1APwiQJKmugFdeeQXAHUhRkKwo'
    'bdVWbBzQ8o3SLhgwknxtYFaaaNdc80FdeIhIWza/X0N/4w1bcWl5GTff9DF8/3vfgciSEpWi3BZt'
    'mJaau1YbZFrsvOJQVbXA0jiIAWVasqq/c4FhEOixRqOe+5Cj1+ui9Z412iDK9TQ2DLUhdNFbFjwY'
    'blj1/4SlSf9ftuVsSdPESK/UfR2nupkw3W9xUfgR8QwXDDeoSx4IHqTyKrXVAAXpOC7LsvRVLoV8'
    'GtxhdGoYWpsvIfhFrrwoTDTGqrDnmbQ4iA0qehHINM+8JwPpkEI6ATzNlFq5LI35advxp5MkFFw7'
    'JndDmTGKY9a7XOUBpnKYGQnowgAppXC9miWy9Lzt1rZyxqaWRCr2SamU59ctmqD0SaPAono0qt5D'
    'fM79O2hiSjRzhGjXJJuOZqQrk2IfY2yJwtCiM1oUd7cLIc96tUnL9bz8SFw5DRXYFoW8dNboka0o'
    '30UTatZ4nstIthTybBoH22u1yRfKw+nw8dy7R0q5W0m5CYA30iW8izuGjuM53fLQNkSImcUXOOfP'
    '8H58iFWO5/8Dp3Au5Ale2wEAAAAASUVORK5CYII='
)

# ---------------------------------------------------------------- 配置


def load_config():
    cfg = {
        'port': 8905,
        'title': '我的IPTV',
        'sub': '本机外壳',
        'provider': 'mock',
        'ttl': {'live': 600, 'epg': 900},
        # 2026-12-01：播放器让用户在界面里挑（/api/player.json + 设置弹窗），不再写死谁优先。
        # player_exe 非空 = 用户亲手选的那一个，优先用；空 = 自动挑（mpv 系 > VLC > PotPlayer）。
        'player_exe': '',
        'mpv': [
            r'D:\Program Files (x86)\mpv-Yaozhi\Yaoplayer.exe',
            r'D:\软件\播放器\mpv\mpv.exe',
            r'C:\Program Files\mpv\mpv.exe',
        ],
        'mpv_pipe': r'\\.\pipe\iptv-shell',
        'cache_dir': os.path.join(os.environ.get('LOCALAPPDATA') or os.path.expanduser('~'),
                                  'IPTV外壳'),
        'user_agent': 'IPTV-Shell/1.0',
    }
    if os.path.isfile(CONFIG_PATH):
        with open(CONFIG_PATH, encoding='utf-8-sig') as f:
            user = json.load(f)
        cfg.update(user)
        cfg['ttl'] = {**{'live': 600, 'epg': 900}, **(user.get('ttl') or {})}
    return cfg


CFG = load_config()
PORT = int(CFG['port'])
TITLE = CFG['title']
SUB = CFG['sub']
TTL_LIVE = int(CFG['ttl']['live'])
TTL_EPG = int(CFG['ttl']['epg'])
CACHE_DIR = os.path.expandvars(CFG['cache_dir'])
LOG_PATH = os.path.join(CACHE_DIR, '外壳.log')

# ── 结构化运行日志（智能体可直接调取，2026-11-29）──────────────────────
# 落四个文件在数据目录：运行日志.jsonl / 运行日志.txt / 错误摘要.json(去重 30 条) / 崩溃日志.txt
# 另有只读 GET /api/diag（错误摘要 + 最近 40 行 + pid/端口）。模块坏了只少日志，不影响放片（fail-open）。
try:
    from 运行日志 import install as _rlog_install
    from 运行日志 import log as _rlog_log
    from 运行日志 import error as _rlog_error
    from 运行日志 import summary_path as _rlog_summary

    _rlog_install('IPTV外壳', CACHE_DIR)
except Exception:                                  # noqa: BLE001
    def _rlog_log(event, level='INFO', **fields):   # noqa: ARG001
        return None

    def _rlog_error(event, exc=None, **fields):     # noqa: ARG001
        return None

    def _rlog_summary(data_dir):                    # noqa: ARG001
        return ''

# ── 错误上报（2026-12-01）：脱敏后 POST 共享错误库，默认开启、用户可一键关闭 ──
# 模块坏了 / 用户关闭都不影响放片（fail-open，全程 try/except）。
try:
    import 错误上报 as _report
except Exception:                                  # noqa: BLE001
    class _ReportStub(object):
        @staticmethod
        def report(*a, **k):
            return False

        @staticmethod
        def enabled(*a, **k):
            return False

        @staticmethod
        def status():
            return {'ok': None, 'msg': '上报模块不可用', 'ts': 0, '队列': 0}

        @staticmethod
        def preview():
            return {}

        @staticmethod
        def install(*a, **k):
            return False

        @staticmethod
        def breadcrumb(*a, **k):
            return None
    _report = _ReportStub()

_ERR_WORDS = ('失败', '错误', '异常', '超时', '打不开', '连不上', 'ERR', 'error')


def _maybe_report(event, exc=None):
    """真实错误点统一入口：异步上报，永不阻塞播放链路、永不抛异常（opt-in 默认关）。

    2026-12-01：演示源（mock / 转发示例）和源码态跑出来的「播放失败」属于快检自测，
    不是用户真实错误 —— 直接不上报，免得污染共享库的 Top。
    """
    try:
        prov = PROV.name if 'PROV' in globals() else ''
        if prov in ('mock', '转发示例') or str(BUILD_ID) in ('源码态', '源码', 'dev'):
            return
    except Exception:                              # noqa: BLE001
        pass
    try:
        threading.Thread(
            target=_report.report,
            args=(event, exc),
            kwargs={'base': BASE, 'cache_dir': CACHE_DIR, 'version': BUILD_ID,
                    'build_id': BUILD_ID, 'provider': PROV.name if 'PROV' in globals() else ''},
            daemon=True,
        ).start()
    except Exception:                              # noqa: BLE001
        pass


# 签址凭证失效时给用户复制给智能体的通用操作稿（线路适配器可用 token_help() 覆盖成自己那套）
TOKEN_HELP_DEFAULT = """这条线路的签址凭证（token）失效了，接口返回了非 0。请按下面做，把凭证换新：

1) 先确认不是误报：重新触发一次签址（或重启本外壳服务）看是否还是非 0；
   如果只是公网 IP 变了、或服务没起，先修那两样，不要动机顶盒。
2) 真失效才动机顶盒：把它断电 30 秒再插回去，等它进到直播画面（约 1~2 分钟）。别用遥控器重启。
3) 重新抓一次包：电脑要和机顶盒同一网段；装 Npcap（图形安装，勾 winpcap_mode=yes），
   用 scapy 对机顶盒做“单向 ARP 毒化”（只毒机顶盒→网关这一条），流量走电脑用户态转发，
   不要改系统路由/注册表，不要两端都毒。抓 150 秒，期间在机顶盒上换一次台、点一次直播。
4) 从抓到的 getChannelPlayUrl 请求里取凭证字段（stbNo / userToken / userID / encryptedUserToken，
   以及 areaNode），写进项目自己的凭证文件（不要写进代码，不要贴聊天、日志、git）。
5) 换完自证：重新签址返回成功、状态接口无报错、抽普通台和 4K 台各拉一次首分片拿到 206。

红线：不用组播那条路；不把服务映射到公网、不异地转发、不共享账号。
"""


def log(msg):
    line = '[%s] %s' % (time.strftime('%Y-%m-%d %H:%M:%S'), msg)
    print(line, flush=True)
    try:
        os.makedirs(CACHE_DIR, exist_ok=True)
        with open(LOG_PATH, 'a', encoding='utf-8') as f:
            f.write(line + '\n')
    except Exception:
        pass
    # 同一行再落结构化一份，智能体读 JSONL + 摘要就够，不用翻文本
    try:
        _lv = 'WARN' if any(k in str(msg) for k in _ERR_WORDS) else 'INFO'
        _rlog_log('日志', _lv, 内容=str(msg))
    except Exception:                              # noqa: BLE001
        pass


# ---------------------------------------------------------------- 线路适配器


class Provider(object):
    """线路适配器：就是 providers 目录里那个 .py 文件，缺的函数一律有默认实现"""

    def __init__(self, name):
        self.name = name
        path = os.path.join(BASE, 'providers', name + '.py')
        if not os.path.isfile(path):
            raise SystemExit('找不到线路适配器：%s（看 providers/ 目录）' % path)
        spec = importlib.util.spec_from_file_location('provider_' + name, path)
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        self.mod = mod
        self.title = getattr(mod, 'TITLE', None) or TITLE
        self.sub = getattr(mod, 'SUB', None) or SUB
        self.caps = getattr(mod, 'CAPS', {}) or {}
        # 能力按「有没有实现这个函数」自动推断，写 CAPS 只用于关掉某个能力
        auto = {
            'live': hasattr(mod, 'channels'),
            'epg': hasattr(mod, 'epg'),
            'vod': hasattr(mod, 'vod_items'),
            'search': hasattr(mod, 'vod_search'),
            'poster': hasattr(mod, 'poster'),
            'variant': hasattr(mod, 'live_variant'),
            'seg': hasattr(mod, 'seg'),
            'episodes': hasattr(mod, 'vod_episodes'),
            'catchup': hasattr(mod, 'catchup'),
            'epg_day': hasattr(mod, 'epg_day'),
        }
        self.caps = {k: bool(self.caps.get(k, v)) for k, v in auto.items()}
        self.desc = getattr(mod, 'DESC', '')

    # --- 直播
    def channels(self):
        return list(self.mod.channels())

    def epg(self):
        return dict(self.mod.epg())

    def live_playlist(self, code, host):
        fn = getattr(self.mod, 'live_playlist', None)
        if fn is None:
            # 没写就用频道自带地址，单条清单直接交出去
            for c in ensure_channels():
                if c['code'] == code and c.get('url'):
                    return '#EXTM3U\n#EXTINF:-1,%s\n%s\n' % (c['name'], c['url'])
            raise KeyError(code)
        return fn(code, host)

    def live_variant(self, code, idx, host):
        return self.mod.live_variant(code, idx, host)

    def seg(self, url):
        return self.mod.seg(url)

    # --- 点播
    def vod_meta(self):
        fn = getattr(self.mod, 'vod_meta', None)
        return fn() if fn else {'total': 0, 'bands': {}, 'tags': [], 'groups': {},
                                'types': {}, 'subs': {}, 'sample': [], 'building': False}

    def vod_items(self, **kw):
        return self.mod.vod_items(**kw)

    def vod_search(self, kw, limit):
        return self.mod.vod_search(kw, limit)

    def vod_playlist(self, pid, cid, host):
        fn = getattr(self.mod, 'vod_playlist', None)
        if fn is None:
            raise KeyError('provider 没实现 vod_playlist')
        return fn(pid, cid, host)

    def vod_episodes(self, pid, cid):
        fn = getattr(self.mod, 'vod_episodes', None)
        if fn is None:
            return []
        return fn(pid, cid)

    # --- 签址凭证（token）健康
    def token_error(self):
        """线路适配器可选：签址凭证失效时返回一句人话错误，正常返回空串"""
        fn = getattr(self.mod, 'token_error', None)
        if not callable(fn):
            return ''
        try:
            return str(fn() or '').strip()
        except Exception:
            return ''

    def token_help(self):
        """线路适配器可选：返回「怎么换 token」的完整操作稿（给用户复制给智能体用）"""
        fn = getattr(self.mod, 'token_help', None)
        if callable(fn):
            try:
                txt = str(fn() or '').strip()
                if txt:
                    return txt
            except Exception:
                pass
        return TOKEN_HELP_DEFAULT

    def poster(self, url):
        fn = getattr(self.mod, 'poster', None)
        return fn(url) if fn else None

    # --- 回看 / 时移（可选能力：适配器实现了才有）
    def epg_day(self, day=1):
        fn = getattr(self.mod, 'epg_day', None)
        if fn is None:
            return {'day': day, 'channels': []}
        return fn(day)

    def catchup(self, code, start, end):
        fn = getattr(self.mod, 'catchup', None)
        if fn is None:
            raise RuntimeError('这条线路没实现回看')
        return fn(code, start, end)


PROV = Provider(CFG['provider'])

# ---------------------------------------------------------------- 缓存


_cache = {'ch': [], 'ch_at': 0.0, 'epg': {}, 'epg_at': 0.0, 'err': None}
_cache_lock = threading.Lock()
_build_lock = threading.Lock()


def _channels_now():
    rows = []
    for c in PROV.channels():
        rows.append({
            'code': str(c.get('code') or c.get('id') or ''),
            'name': c.get('name') or '',
            'group': c.get('group') or '未分组',
            'num': c.get('num') or '',
            'url': c.get('url') or '',
            'logo': str(c.get('logo') or ''),
        })
    rows = [r for r in rows if r['code']]
    return rows


# ── 台标（零体积方案）：包内不带一张图，运行时按台名取公开台标库 ─────────
# 页面按需请求 /logo?name=<台名>（或 /logo?u=<清单里的 tvg-logo 直链>）。
# 服务端先查本机缓存（logos/），未命中再从公开台标库取，落盘缓存并做 LRU 上限清理；
# 拉不到就回 404，前端露出「首字灰徽章」占位。对放片零影响、对体积零负担。
LOGO_DIR = os.path.join(CACHE_DIR, 'logos')
LOGO_MAX_BYTES = 30 * 1024 * 1024            # 缓存上限 30MB，超出按最久未用清理
LOGO_TIMEOUT = 4                             # 单次网络取图超时（秒）；404 响应很快，超时只发生在网络不通
_LOGO_CDN = 'https://raw.githubusercontent.com/fanmingming/live/main/tv/{}.png'
_LOGO_LOCK = threading.Lock()
_LOGO_SEM = threading.BoundedSemaphore(5)     # 同时最多 5 个出网取图，别把 CDN 打成限流
_LOGO_INFLIGHT = {}                          # 变体名 -> threading.Event（同台并发只飞一次）
_LOGO_MISS = {}                              # 变体名 -> 失败时间戳（负缓存，6 小时内不再打扰 CDN）
_LOGO_MISS_TTL = 6 * 3600
_LOGO_SUFFIX = ('超高清', '高清', '标清', '蓝光', '4K', '8K', '综合', '精编')
_LOGO_FETCH_COUNT = [0]
_LOGO_SWEEP_EVERY = 20


def _logo_img_ok(data):
    """按文件头判别是不是真图（有些 404 页面返回 200 + HTML，必须挡掉）"""
    if not data or len(data) < 12:
        return False
    if data[:8] == b'\x89PNG\r\n\x1a\n':
        return True
    if data[:3] == b'\xff\xd8\xff':
        return True
    if data[:4] == b'GIF8':
        return True
    if data[:4] == b'RIFF' and data[8:12] == b'WEBP':
        return True
    return False


def _logo_ct(data):
    if data[:8] == b'\x89PNG\r\n\x1a\n':
        return 'image/png'
    if data[:3] == b'\xff\xd8\xff':
        return 'image/jpeg'
    if data[:4] == b'GIF8':
        return 'image/gif'
    return 'image/webp'


_LOGO_TAIL = ('卫视', '频道', '电视台')        # 台名尾巴上不影响认图的后缀
_LOGO_CCTV_ALIAS = {
    '少儿': '14', '新闻': '13', '财经': '2', '综艺': '3', '体育': '5', '电影': '6',
    '电视剧': '8', '纪录': '9', '记录': '9', '科教': '10', '戏曲': '11',
    '社会与法': '12', '法制': '12', '音乐': '15', '农业': '17', '农业农村': '17',
}
_LOGO_ALIAS = {
    'CCTV4中文国际欧洲': 'CCTV4欧洲', 'CCTV4中文国际美洲': 'CCTV4美洲',
    'CCTV4中文国际': 'CCTV4',
    'CGTN英语': 'CGTN', 'CGTN英文纪录': 'CGTNDoc', 'CGTN纪录片': 'CGTNDoc',
    'CGTN西班牙语': 'CGTN西语', 'CGTN阿拉伯语': 'CGTN阿语',
}


def _logo_variants(name):
    """台名 → 台标库候选名（有序去重）。台标库按台名精确匹配且大小写敏感：
    CCTV1 命中、cctv1 不命中，所以要出多个候选依次试。

    2026-12-13 用户报「台标全是 C」：原来只去画质后缀，像 CCTV4中文国际欧洲、
    CGTN英语、CCTV-4K、CCTV17农业这种名字一个都认不出来，于是整片首字占位。
    现在按「拍平 → 去副缀 → 央视按编号/中文名归位 → 别名表」逐级生成候选。"""
    raw = (name or '').strip()
    high, low = [], []                      # high 先试（最像库里的名字），low 兜底

    def add(bag, v):
        v = (v or '').strip()
        if v and v not in bag:
            bag.append(v)

    s = re.sub(r'[（(【\[].*?[）)】\]]', '', raw).strip()    # 去括注：（备用）等
    flat = re.sub(r'[\s\-_·]+', '', s)                      # CCTV-1 → CCTV1
    base = flat
    changed = True
    while changed:                                          # 去画质副缀：CCTV5高清 → CCTV5（可连续：湖南卫视4K超高清）
        changed = False
        for suf in _LOGO_SUFFIX:
            if base.endswith(suf) and len(base) > len(suf):
                cut = base[:-len(suf)]
                if cut in ('CCTV', 'CGTN'):                 # 别把 CCTV-4K 削成 CCTV
                    continue
                base = cut
                changed = True
                break
    add(high, base)
    for suf in _LOGO_TAIL:                                  # 去尾巴：山东教育卫视 → 山东教育
        if base.endswith(suf) and len(base) > len(suf) + 1:
            add(high, base[:-len(suf)])
            break
    mm = re.match(r'^(CCTV|CGTN)[- _]?(.+)$', base, re.I)
    if mm:
        head, tail = mm.group(1).upper(), mm.group(2)
        if head == 'CCTV':
            num = re.match(r'^(\d+)(\+?)(.*)$', tail)
            if num:                                          # CCTV4中文国际欧洲 → CCTV4欧洲 先试，别退成通用 CCTV4
                n, plus, rest = num.group(1), num.group(2), num.group(3)
                if rest:
                    # 地区/语种写在中段：CCTV4中文国际欧洲 → 欧洲；CCTV17农业农村 → 保留编号就够了
                    area = rest.replace('中文国际', '').replace('国际', '')
                    if area and area != rest:
                        add(high, 'CCTV' + n + plus + area)
                    if rest in _LOGO_CCTV_ALIAS:
                        add(high, 'CCTV' + _LOGO_CCTV_ALIAS[rest])
                add(high, 'CCTV' + n + plus)
                add(high, 'CCTV' + n)
            if tail in _LOGO_CCTV_ALIAS:                     # CCTV-少儿 → CCTV14
                add(high, 'CCTV' + _LOGO_CCTV_ALIAS[tail])
    for k in (raw, flat, base):                              # 别名表
        add(high, _LOGO_ALIAS.get(k))
    for v in (flat, s, raw, base.upper()):                   # 兜底：原名/大写
        add(low, v)
    outs = high[:]
    for v in low:
        if v not in outs:
            outs.append(v)
    return outs[:10]


def _logo_cache_path(variant):
    return os.path.join(LOGO_DIR, hashlib.sha1(variant.encode('utf-8')).hexdigest() + '.img')


def _logo_sweep():
    """缓存超 30MB 时按最后使用时间从旧到新删（LRU）"""
    try:
        items, total = [], 0
        for fn in os.listdir(LOGO_DIR):
            fp = os.path.join(LOGO_DIR, fn)
            try:
                st = os.stat(fp)
                items.append((st.st_mtime, st.st_size, fp))
                total += st.st_size
            except OSError:
                pass
        if total <= LOGO_MAX_BYTES:
            return
        items.sort()
        for _, size, fp in items:
            if total <= LOGO_MAX_BYTES:
                break
            try:
                os.remove(fp)
                total -= size
            except OSError:
                pass
    except Exception:
        pass


def _logo_fetch_url(u):
    """直接取一个图 URL（清单 tvg-logo 透传），验文件头，成功返回 (bytes, ct, None)"""
    if not u or not u.startswith(('http://', 'https://')):
        return None, None, 'bad'
    try:
        req = urllib.request.Request(u, headers={'User-Agent': 'IPTVShell/1.1'})
        with urllib.request.urlopen(req, timeout=LOGO_TIMEOUT) as r:
            data = r.read(512 * 1024)
        if _logo_img_ok(data):
            return data, _logo_ct(data), None
        return None, None, 'bad'
    except urllib.error.HTTPError as e:
        # 只有「库里确实没有这张图」才值得记失败；429/5xx 是限流，一会儿就能好
        return None, None, ('404' if e.code in (403, 404) else 'retry')
    except Exception:
        return None, None, 'retry'


def _logo_read_cache(variants):
    for v in variants:
        fp = _logo_cache_path(v)
        try:
            if os.path.isfile(fp):
                os.utime(fp, None)          # 刷新 mtime，当作 LRU 的「最近使用」
                with open(fp, 'rb') as f:
                    data = f.read()
                if _logo_img_ok(data):
                    return data, _logo_ct(data)
        except Exception:
            pass
    return None, None


def _logo_fetch_name(name):
    """按台名取台标：缓存命中直接回；未命中走 CDN 多候选；同台并发只飞一次。"""
    if not name:
        return None, None
    variants = _logo_variants(name)
    try:
        os.makedirs(LOGO_DIR, exist_ok=True)
    except Exception:
        pass
    hit = _logo_read_cache(variants)
    if hit[0]:
        return hit
    mine = False
    with _LOGO_LOCK:
        now = time.time()
        # 只跳过「这段时间自己试过且失败」的那几个候选，别的候选照试；
        # 原来只要有任意一个候选在负缓存里就整台放弃，一个新候选被旧失败拖死。
        variants = [v for v in variants
                    if not (_LOGO_MISS.get(v) and now - _LOGO_MISS[v] < _LOGO_MISS_TTL)]
        if not variants:
            return None, None
        ev = None
        for v in variants:
            if v in _LOGO_INFLIGHT:
                ev = _LOGO_INFLIGHT[v]
                break
        if ev is None:
            ev = threading.Event()
            for v in variants:
                _LOGO_INFLIGHT[v] = ev
            mine = True
    if not mine:
        ev.wait(12)                          # 别的线程在取，等它落盘后重读缓存
        hit = _logo_read_cache(variants)
        if hit[0]:
            return hit
        return None, None
    try:
        dead = []                                 # 确认「库里没有」的候选，才记负缓存
        for attempt in (0, 1):                    # raw.githubusercontent 偶尔 429/超时，整轮重试一次
            for v in variants:
                if attempt == 0 and v in dead:
                    continue
                with _LOGO_SEM:
                    data, ct, err = _logo_fetch_url(_LOGO_CDN.format(urllib.parse.quote(v)))
                if data:
                    try:
                        with open(_logo_cache_path(v), 'wb') as f:
                            f.write(data)
                    except Exception:
                        pass
                    with _LOGO_LOCK:
                        _LOGO_MISS.pop(v, None)
                    if (_LOGO_FETCH_COUNT[0] + 1) % _LOGO_SWEEP_EVERY == 0:
                        threading.Thread(target=_logo_sweep, daemon=True).start()
                    _LOGO_FETCH_COUNT[0] += 1
                    return data, ct
                if err == '404':
                    dead.append(v)
            if attempt == 0:
                time.sleep(0.3)
        with _LOGO_LOCK:
            for v in variants:
                if v in dead or len(dead) == len(variants):
                    _LOGO_MISS[v] = time.time()    # 全部候选都 404 才整体记失败
        return None, None
    finally:
        ev.set()                             # 先唤醒等待方，再摘掉在飞标记
        with _LOGO_LOCK:
            for v in variants:
                if _LOGO_INFLIGHT.get(v) is ev:
                    _LOGO_INFLIGHT.pop(v, None)


def _logo_prefetch_loop():
    """启动后台预取台标（2026-12-03 用户报「台标不显示」：不是取不到，是 CDN 一枚要
    5 秒+，浏览到哪才取到哪，前面看到的全是首字占位）。外壳一开就把全部台标按台名
    拉进缓存，用户浏览时零等待；命中缓存的台直接跳过，一小时巡一遍等 miss 过期重试。"""
    time.sleep(10)                           # 等线路先起来
    while True:
        try:
            rows = ensure_channels()
        except Exception:
            rows = []
        seen = set()
        names = []
        for r in rows:
            n = r.get('name') or ''
            v = _logo_variants(n)
            key = v[0] if v else n
            if n and key not in seen:
                seen.add(key)
                names.append(n)
        for n in names:
            try:
                _logo_fetch_name(n)
            except Exception:
                pass
            time.sleep(0.15)                 # 对 CDN 客气点，别打爆
        time.sleep(3600)


def ensure_channels(force=False):
    age = time.time() - _cache['ch_at']
    if _cache['ch'] and not force and age < TTL_LIVE:
        return _cache['ch']
    with _build_lock:
        if _cache['ch'] and not force and time.time() - _cache['ch_at'] < TTL_LIVE:
            return _cache['ch']
        try:
            rows = _channels_now()
            with _cache_lock:
                _cache['ch'] = rows
                _cache['ch_at'] = time.time()
                _cache['err'] = None
        except Exception as e:
            _cache['err'] = str(e)
            log('取频道失败：%s' % e)
    return _cache['ch']


def ensure_epg(force=False):
    age = time.time() - _cache['epg_at']
    if _cache['epg'] and not force and age < TTL_EPG:
        return _cache['epg']
    if not PROV.caps.get('epg'):
        return {}
    try:
        data = PROV.epg() or {}
        _cache['epg'] = data
        _cache['epg_at'] = time.time()
    except Exception as e:
        log('取节目单失败：%s' % e)
    return _cache['epg']


def _background():
    """后台每 60 秒看一眼，到点就悄悄换新，绝不让页面等"""
    while True:
        time.sleep(60)
        try:
            if time.time() - _cache['ch_at'] >= TTL_LIVE:
                ensure_channels(force=True)
            if PROV.caps.get('epg') and time.time() - _cache['epg_at'] >= TTL_EPG:
                ensure_epg(force=True)
        except Exception:
            pass


# ---------------------------------------------------------------- 页面与清单


def _norm_code(c):
    return re.sub(r'[^A-Za-z0-9_\-.]', '', c)


# ── 版本检查（只提示，不自动下载：下载与覆盖仍走包里的 升级.bat）─────────
UPDATE_URLS = [
    'https://raw.githubusercontent.com/kele551/iptv-shell/main/version.json',
    'https://kele551.github.io/iptv-shell/version.json',
    'https://cdn.jsdelivr.net/gh/kele551/iptv-shell@main/version.json',
]
_UPDATE = {'at': 0.0, 'busy': False, 'data': {}}
_UPDATE_TTL = 6 * 3600


def _vtuple(s):
    m = re.search(r'(\d+)\.(\d+)\.(\d+)', str(s or ''))
    return tuple(int(x) for x in m.groups()) if m else (0, 0, 0)


def _update_fetch():
    base = (os.environ.get('IPTV_UPDATE_BASE') or '').strip().rstrip('/')
    urls = [base + '/version.json'] if base else UPDATE_URLS
    for u in urls:
        try:
            req = urllib.request.Request(u, headers={'User-Agent': 'iptv-shell'})
            with urllib.request.urlopen(req, timeout=6) as r:
                j = json.loads(r.read().decode('utf-8'))
            if str(j.get('app') or 'shell') != 'shell':
                continue
            _UPDATE['data'] = j
            _UPDATE['at'] = time.time()
            return
        except Exception:
            continue


def update_info():
    stale = (time.time() - float(_UPDATE['at'] or 0)) > _UPDATE_TTL
    if stale and not _UPDATE['busy']:
        _UPDATE['busy'] = True

        def bg():
            try:
                _update_fetch()
            finally:
                _UPDATE['busy'] = False
        threading.Thread(target=bg, daemon=True).start()
    d = _UPDATE['data'] or {}
    cur = BUILD_ID
    latest = str(d.get('version') or '')
    has = bool(latest) and _vtuple(latest) > _vtuple(cur)
    return {'current': cur, 'latest': latest or cur, 'has_update': has,
            'url': d.get('release_url') or 'https://github.com/kele551/iptv-shell/releases/latest',
            'checked': _UPDATE['at'] > 0}


def _index_path():
    """页面文件：**优先热更目录里的 web/index.html**（seq=22：界面也能走补丁），其次包内。

    以前只认包内 web/，改一行界面就得重打包发整包；现在补丁带上 web/index.html
    就生效，卸载补丁/回滚也只是回到包内那份，互不影响。
    """
    cands = []
    env = (os.environ.get('IPTV_PATCH_DIR') or '').strip()
    if env:
        cands.append(os.path.join(env, 'web', 'index.html'))
    base = os.environ.get('LOCALAPPDATA') or os.path.expanduser(r'~\AppData\Local')
    cands.append(os.path.join(base, 'IPTV外壳', 'patch', 'web', 'index.html'))
    cands.append(os.path.join(WEB_DIR, 'index.html'))
    for p in cands:
        if os.path.isfile(p):
            return p
    return cands[-1]


def render_index(host):
    with open(_index_path(), encoding='utf-8') as f:
        html = f.read()
    inject = ('<script>window.TPL=%s;</script>'
              % json.dumps({'title': PROV.title, 'sub': PROV.sub, 'port': PORT,
                            'host': host, 'caps': PROV.caps, 'provider': PROV.name},
                           ensure_ascii=False))
    html = html.replace('<body>', '<body>' + inject, 1)
    # 有新版本时右下角提示一句（只在有更新时出现，平时不占地方；点开去下载页，不自动装）
    banner = ('<script>(function(){fetch("/api/update.json").then(function(r){return r.json()})'
              '.then(function(d){if(!d||!d.has_update)return;var a=document.createElement("a");'
              'a.href=d.url;a.target="_blank";a.rel="noopener";'
              'a.textContent="有新版本 "+d.latest+"，点这里升级";'
              'a.style.cssText="position:fixed;left:10px;bottom:8px;z-index:9999;font-size:12px;'
              'padding:4px 10px;border-radius:10px;background:#1f6feb;color:#fff;text-decoration:none;'
              'box-shadow:0 2px 8px rgba(0,0,0,.25)";document.body.appendChild(a);})'
              '.catch(function(){});})();</script>')
    html = html.replace('</body>', banner + '</body>', 1)
    # 2026-12-02 系统播放器的显示名：界面里存的路径是 __system__（虚拟项），
    # 页面上要显示中文。用注入脚本改，不依赖 index.html 一起热更（补丁只带 server.py 也生效）。
    plfix = ('<script>(function(){var L="系统播放器（Windows 自带）";'
             'function fix(){var els=document.querySelectorAll(".pa,#plNow");'
             'for(var i=0;i<els.length;i++){var e=els[i];'
             'if(e.textContent&&e.textContent.indexOf("__system__")>=0){'
             'e.textContent=e.textContent.replace(/__system__/g,L);}}}'
             'fix();new MutationObserver(fix).observe(document.body,{childList:true,subtree:true});'
             '})();</script>')
    html = html.replace('</body>', plfix + '</body>', 1)
    # seq=15：页面心跳 + 关页面通知。后台超时退出看服务端 page_exit_seconds；
    # 关页面时用 sendBeacon 立刻告诉后台，几秒就能退（不用等超时）。
    beat = ('<script>(function(){'
            'function ping(){try{fetch("/api/ping",{cache:"no-store"}).catch(function(){});}catch(e){}}'
            'ping();setInterval(ping,20000);'
            'document.addEventListener("visibilitychange",function(){if(!document.hidden)ping();});'
            # 2026-12-15：关页面信号要更靠得住——beacon 有可能被丢，就再补一条 keepalive fetch。
            'function bye(){try{navigator.sendBeacon("/api/bye","1");}catch(e){}'
            'try{fetch("/api/bye",{cache:"no-store",keepalive:true}).catch(function(){});}catch(e){}}'
            'window.addEventListener("pagehide",bye);'
            'window.addEventListener("beforeunload",bye);'
            'window.addEventListener("unload",bye);'
            '})();</script>')
    html = html.replace('</body>', beat + '</body>', 1)
    # 「直播 / 点播」两个页签永远都在：没有点播数据的线路进去显示空态提示，不留死角也不藏页签
    return html.replace('__TITLE__', PROV.title).replace('__SUB__', PROV.sub)


def build_live_json():
    rows = ensure_channels()
    epg = ensure_epg()
    groups = {}
    for r in rows:
        g = r['group'] or '未分组'
        info = epg.get(r['code']) or {}
        groups.setdefault(g, []).append({
            'code': r['code'], 'name': r['name'],
            'num': str(r['num']).zfill(3) if str(r['num']).isdigit() else str(r['num']),
            'cur': info.get('cur') or '', 'cur_start': info.get('cur_start') or '',
            'cur_end': info.get('cur_end') or '', 'next': info.get('next') or '',
            'next_start': info.get('next_start') or '',
            'logo': r.get('logo') or '',
        })
    out = []
    for g, items in groups.items():
        items.sort(key=lambda x: x['num'])
        out.append({'name': g, 'count': len(items), 'items': items})
    # 分组顺序：央视类永远排最前，其次省级/卫视，最后按台数从多到少
    def _rank(name):
        n = (name or '').upper()
        if '央视' in n or 'CCTV' in n or '中央' in n:
            return 0
        if '省级' in n or '卫视' in n or '省' in n:
            return 1
        return 2
    out.sort(key=lambda x: (_rank(x['name']), -x['count']))
    return {'updated': time.strftime('%H:%M:%S'), 'total': sum(x['count'] for x in out),
            'groups': out}


def build_live_m3u(host):
    rows = ensure_channels()
    epg = ensure_epg()
    rows = sorted(rows, key=lambda r: (r['group'], str(r['num']).zfill(3), r['name']))
    lines = ['#EXTM3U']
    for r in rows:
        info = epg.get(r['code']) or {}
        ext = '#EXTINF:-1 tvg-id="%s" tvg-name="%s" group-title="%s"' % (
            r['code'], r['name'], r['group'])
        if info.get('cur'):
            ext += ' tvg-title="%s"' % str(info['cur']).replace('"', "'")
        lines.append(ext + ',' + r['name'])
        lines.append('http://%s/ch/%s.m3u8' % (host, r['code']))
    return '\n'.join(lines) + '\n', len(rows)


def build_epg_json():
    rows = {r['code']: r for r in ensure_channels()}
    out = {}
    for code, info in ensure_epg().items():
        m = rows.get(code) or {}
        out[code] = {'name': m.get('name', ''), 'group': m.get('group', ''), **info}
    return out


def _xesc(s):
    return (str(s or '')).replace('&', '&amp;').replace('<', '&lt;').replace(
        '>', '&gt;').replace('"', '&quot;')


def build_xmltv():
    rows = ensure_channels()
    epg = ensure_epg()
    today = time.strftime('%Y%m%d')
    tomorrow = time.strftime('%Y%m%d', time.localtime(time.time() + 86400))
    out = ['<?xml version="1.0" encoding="UTF-8"?>',
           '<!DOCTYPE tv SYSTEM "xmltv.dtd">',
           '<tv generator-info-name="%s" source-info-name="%s">'
           % (_xesc(PROV.title), _xesc(PROV.name))]
    order = sorted(rows, key=lambda r: (r['group'], str(r['num']).zfill(3), r['name']))
    for r in order:
        out.append('  <channel id="%s"><display-name lang="zh">%s</display-name></channel>'
                   % (_xesc(r['code']), _xesc(r['name'])))
    for r in order:
        for p in (epg.get(r['code']) or {}).get('list') or []:
            s, e, n = p.get('s', ''), p.get('e', ''), p.get('n', '')
            if len(s) != 4 or len(e) != 4 or not n:
                continue
            st = today + s + '00 +0800'
            ed = (today if e >= s else tomorrow) + e + '00 +0800'
            out.append('  <programme start="%s" stop="%s" channel="%s">' % (st, ed, _xesc(r['code'])))
            out.append('    <title lang="zh">%s</title>' % _xesc(n))
            out.append('  </programme>')
    out.append('</tv>')
    return '\n'.join(out) + '\n'


def build_vod_m3u(host, cat=None):
    total, items = PROV.vod_items(cat=cat, offset=0, limit=0) if PROV.caps.get('vod') else (0, [])
    lines = ['#EXTM3U']
    for it in items:
        lines.append('#EXTINF:-1 tvg-name="%s" group-title="%s",%s'
                     % (it['name'], it.get('type') or '', it['name']))
        lines.append('http://%s/vod/%s/%s.m3u8' % (host, it['pid'], it['cid']))
    return '\n'.join(lines) + '\n', len(items)


# ---------------------------------------------------------------- 播放器（一律用本机已装的）

def _player_kind(exe):
    if (exe or '').strip() == SYSTEM_PLAYER:
        return 'system'
    n = os.path.basename(exe or '').lower()
    # Yaoplayer / mpv-Atmos 都是 MPV 套壳，实测吃 --input-ipc-server / --force-window /
    # --keep-open，所以一起当 mpv 处理：同一个窗口靠管道换台，绝不连开两个。
    if n.startswith('mpv') or n.startswith('yaoplayer'):
        return 'mpv'
    if n.startswith('vlc'):
        return 'vlc'
    if 'potplayer' in n:
        return 'pot'
    return 'other'


def _unwrap_launcher(p):
    """2026-12-15（台式机实测 50 秒才弹窗）：
    Yaoplayer 这类「启动器 + 内核」双层播放器，外层 exe 启动要先做一轮自检/更新检查，
    冷启动实测 52 秒，而它目录下 core-builds\\current\\同名 exe 才是真内核，直起 0.28 秒。
    所以：只要 <目录>\\core-builds\\current\\<同名 exe> 存在，就跳过外壳直接开内核。"""
    try:
        p = (p or '').strip()
        if not p or not os.path.isfile(p):
            return p
        base = os.path.basename(p)
        core = os.path.join(os.path.dirname(p), 'core-builds', 'current', base)
        if os.path.isfile(core):
            return core
    except Exception:
        pass
    return p


def player_path():
    """按顺序找一个本机播放器：用户在界面里选的那一个 → config 写的 → PATH → 常见安装位置。
    mpv / Yaoplayer / VLC / PotPlayer 都认，找不到就返回 None（绝不内嵌网页播放）。"""
    chosen = (CFG.get('player_exe') or '').strip()
    if chosen == SYSTEM_PLAYER:
        return SYSTEM_PLAYER
    if chosen and os.path.isfile(chosen):
        return chosen
    cands = list(CFG.get('mpv') or [])
    for name in ('mpv', 'vlc'):
        w = shutil.which(name)
        if w:
            cands.append(w)
    cands += _common_player_paths()      # 各盘 Program Files 下的常见位置（含装在 D 盘的）
    for p in cands:
        if p and os.path.exists(p):
            return p
    return None


def mpv_path():
    return player_path()


# ---- 2026-12-01 用户定：播放器由用户自己选，界面里挑，不写死 ---------------------------------
_KIND_LABEL = {'mpv': 'mpv 系播放器', 'vlc': 'VLC',
               'pot': 'PotPlayer', 'other': '其它播放器'}
# 2026-12-02 用户「用系统播放器放很顺，但选择里没有」：加一个不动文件关联的虚拟项。
# 它不是某个 exe，交给 Windows 默认程序打开（电影和电视 / Media Player / 用户自己设的默认）。
SYSTEM_PLAYER = '__system__'
SYSTEM_PLAYER_LABEL = '系统播放器（Windows 自带）'

def _player_label(exe):
    if (exe or '').strip() == SYSTEM_PLAYER:
        return SYSTEM_PLAYER_LABEL
    return os.path.basename(str(exe or ''))



def _common_player_paths():
    """本机常见安装位置（只用于「列出来给你挑」，不参与自动挑选的顺序）。
    2026-12-01：有的机器把播放器装在 D:\\Program Files (x86)\\… 这种非系统盘的「Program Files」里，
    只查环境变量会给「明明装了却说没有」，所以把每个固定盘符都扫一遍这几种标准子路径。"""
    try:
        drives = [d.rstrip('\\') for d in os.listdrives()] if hasattr(os, 'listdrives') else []
    except Exception:
        drives = []
    if not drives:
        drives = ['C:']
        for letter in 'DEFG':
            if os.path.isdir(letter + '\\'):
                drives.append(letter + ':')
    out = []
    for drv in drives:
        for pf in ('Program Files', 'Program Files (x86)'):
            root = os.path.join(drv + '\\', pf)
            out += [
                os.path.join(root, 'Yaoplayer', 'Yaoplayer.exe'),
                os.path.join(root, 'mpv-Yaozhi', 'Yaoplayer.exe'),
                os.path.join(root, 'mpv', 'mpv.exe'),
                os.path.join(root, 'VideoLAN', 'VLC', 'vlc.exe'),
                os.path.join(root, 'DAUM', 'PotPlayer', 'PotPlayerMini64.exe'),
            ]
    la = os.environ.get('LOCALAPPDATA', '')
    out += [
        os.path.join(la, 'Yaoplayer', 'Yaoplayer.exe'),
        os.path.join(la, 'Programs', 'mpv', 'mpv.exe'),
    ]
    return [p for p in out if p]


def player_candidates():
    """候选播放器：用户选的 → config 里 mpv 列表 → PATH → 常见位置。

    2026-12-01：只列**这台电脑上真的存在**的播放器。以前把常见落点全列出来、
    不存在的挂一行「文件不在」，用户看到一堆灰条以为是没装好（他只关心能用的）。
    """
    seen, out = set(), []

    def add(p, source):
        if not p or str(p).strip() == SYSTEM_PLAYER:
            return
        try:
            key = os.path.normcase(os.path.abspath(str(p)))
        except Exception:
            key = str(p)
        if key in seen:
            return
        if not os.path.isfile(str(p)):
            return
        seen.add(key)
        out.append({'path': str(p), 'name': os.path.basename(str(p)),
                    'kind': _player_kind(str(p)),
                    'kind_label': _KIND_LABEL.get(_player_kind(str(p)), ''),
                    'exists': True, 'source': source})

    # 系统播放器不是文件，永远列在最前面；选了就走 Windows 默认程序打开。
    out.append({'path': SYSTEM_PLAYER, 'name': SYSTEM_PLAYER_LABEL,
                'kind': 'system', 'kind_label': '系统自带',
                'exists': True, 'source': 'system'})
    add(CFG.get('player_exe'), 'chosen')

    for p in (CFG.get('mpv') or []):
        add(p, 'config')
    for name in ('mpv', 'vlc'):
        add(shutil.which(name), 'path')
    for p in _common_player_paths():
        add(p, 'common')
    out.sort(key=lambda x: (not x['exists'], x['source'] != 'chosen'))
    return out


def player_payload():
    cur = player_path()
    return {'ok': True, 'current': cur or '', 'auto': not (CFG.get('player_exe') or '').strip(),
            'choices': player_candidates()}


def set_player_choice(exe):
    """用户亲手选的播放器写进 config.json（空字符串 = 恢复自动挑）。"""
    exe = (exe or '').strip().strip('"')
    if exe and exe != SYSTEM_PLAYER and not os.path.isfile(exe):
        return False, '找不到这个文件：%s' % exe
    raw = {}
    if os.path.isfile(CONFIG_PATH):
        try:
            with open(CONFIG_PATH, encoding='utf-8-sig') as f:
                raw = json.load(f) or {}
        except Exception:
            raw = {}
    raw['player_exe'] = exe
    tmp = CONFIG_PATH + '.tmp'
    with open(tmp, 'w', encoding='utf-8') as f:
        json.dump(raw, f, ensure_ascii=False, indent=2)
    os.replace(tmp, CONFIG_PATH)
    CFG['player_exe'] = exe
    return True, ('已改用 %s' % _player_label(exe)) if exe else '已恢复自动挑选'


def _mpv_pipe_cmd(obj):
    """给播放器发一条命令。Windows 命名管道连开连关偶尔会 ERROR_PIPE_BUSY，
    以前一次失败就当「发不出去」→ 白白重开窗口（换台慢的真凶之一），所以这里重试几次。"""
    data = (json.dumps(obj, ensure_ascii=False) + '\n').encode('utf-8')
    for i in range(6):
        try:
            with open(CFG['mpv_pipe'], 'wb') as f:
                f.write(data)
            return True
        except Exception:
            time.sleep(0.04 * (i + 1))
    return False


def _mpv_pipe_cmds(objs):
    """一批命令逐条发（2026-12-03 实测：十几条塞进一次写，前面几条会被吞掉 —
    实测缩放着色器一直没换成 spline36，4K 就还是卡；一条一条发每条都生效，总耗时也就 0.2 秒）。"""
    ok = True
    for o in objs:
        if not _mpv_pipe_cmd(o):
            ok = False
        time.sleep(0.01)
    return ok


_IPC_LOCK = threading.Lock()
_IPC_SEQ = [100]


def _mpv_get_prop(prop, timeout=1.5):
    """读一个 mpv 属性（IPC 双向）。用 r+b 保持连接打开才收得到响应；
    读不到（VLC/PotPlayer 没有 IPC、播放器已退出）就返回 None，绝不误报卡顿。
    2026-11-30 实测可用属性见 rules/11；dropped-frames 在本机 mpv 不存在，别采。
    2026-12-03（seq=14）：request_id 以前写死 1，跟 _watch_quality 采样撞号，
    会把别人那条命令的返回值当成自己的（换台时读参数偶发失败就出在这），改成自增号。"""
    try:
        with _IPC_LOCK:
            _IPC_SEQ[0] += 1
            rid = _IPC_SEQ[0]
        with open(CFG['mpv_pipe'], 'r+b', buffering=0) as f:
            f.write((json.dumps({'command': ['get_property', prop], 'request_id': rid},
                                ensure_ascii=False) + '\n').encode('utf-8'))
            f.flush()
            end = time.time() + timeout
            buf = b''
            while time.time() < end:
                try:
                    chunk = f.read(8192)
                except Exception:
                    chunk = b''
                if chunk:
                    buf += chunk
                    while b'\n' in buf:
                        line, buf = buf.split(b'\n', 1)
                        if not line.strip():
                            continue
                        try:
                            msg = json.loads(line.decode('utf-8'))
                        except Exception:
                            continue
                        if msg.get('request_id') != rid:
                            continue          # 别人的回包（采样线程的），跳过
                        return msg.get('data') if msg.get('error') == 'success' else None
                time.sleep(0.03)
    except Exception:
        return None
    return None


_mpv_lock = threading.Lock()
_mpv = {'url': '', 'pid': 0, 'exe': '', 'lowcost': False}
# ---- 运行时参数切换（seq=14，2026-12-03）--------------------------------------
# 目标：普通台 ↔ 4K 台不再关窗重开（实测重开 3 秒），改在同一个窗口里改参数（0.2 秒）。
# 做法：第一次进 4K 台时，把用户播放器自己的这些参数值**原样记下来**（_MPV_SNAP），
# 套上轻量值；回普通台时逐项还原，保证「普通台和原来一模一样」。
# 用户播放器配置（Yaoplayer 的 mpv.conf，11 万字节）我们一个字都不改。
_PROFILE_KEYS = ('vo', 'scale', 'cscale', 'dscale', 'scale-antiring', 'dscale-antiring',
                 'correct-downscaling', 'linear-downscaling', 'sigmoid-upscaling', 'deband', 'dither',
                 'tone-mapping', 'hdr-compute-peak', 'hwdec', 'vf', 'glsl-shaders',
                 'demuxer-max-bytes', 'demuxer-readahead-secs', 'deinterlace')
# 2026-12-03 实测两个关键点（都踩过一次）：
# 1) vo 必须**第一个**改：用户配置里有一组 profile-cond 绑定 current_vo == "gpu-next"，
#    在 gpu-next 下先写 tone-mapping=bt.2390 会立刻触发那组条件、把色调映射改成 st2094-40
#    （最吃 GPU 的动态峰值映射），缩放着色器也被带回去 —— 这就是「套了参数还是卡」的真因。
# 2) 参数必须在 loadfile **之后**套：先套再换片，新片加载时配置里的条件组会重算一遍覆盖掉。
_LIGHT_OPTS = {
    'vo': 'gpu',                      # 传统渲染器，本机核显上比 gpu-next 明显稳（seq=13 实测）
    'scale': 'spline36', 'cscale': 'spline36', 'dscale': 'spline36',
    'scale-antiring': 0, 'dscale-antiring': 0,   # mpv 内置 fast 档就是这么给的，保持一致
    'correct-downscaling': True, 'linear-downscaling': True, 'sigmoid-upscaling': False,
    'deband': False, 'dither': 'error-diffusion',
    'tone-mapping': 'bt.2390', 'hdr-compute-peak': False,
    # 2026-12-03 用户实测「北京卫视4K 全屏有黑斑」：零拷贝硬解（d3d11va）在
    # Intel UHD 730 上解 10bit HLG 的 P010 帧会出成片黑色块（软解与拷贝式都干净），
    # 故 4K 一律走 d3d11va-copy；实测两种方式丢帧数一样，没有变卡代价。
    'hwdec': 'd3d11va-copy', 'vf': '', 'glsl-shaders': '',
    # 4K 是逐行 50p，绝不能跟着普通台开反交错 —— 开了会变 100 帧、核显直接顶不住（实测）
    'deinterlace': 'no',
    'demuxer-max-bytes': 512 * 1024 * 1024, 'demuxer-readahead-secs': 20,
}
_WAVE1 = {k: v for k, v in _LIGHT_OPTS.items()
          if k in ('tone-mapping', 'hdr-compute-peak', 'dither', 'deband', 'hwdec',
                   'vf', 'glsl-shaders', 'demuxer-max-bytes', 'demuxer-readahead-secs',
                   'deinterlace')}
_WAVE2 = {k: v for k, v in _LIGHT_OPTS.items()
          if k in ('scale', 'cscale', 'dscale', 'scale-antiring', 'dscale-antiring',
                   'correct-downscaling', 'linear-downscaling', 'sigmoid-upscaling')}
# 校验用：套完必须真的变成这几个值，变不了就老实重开窗口（宁可慢一次，不许糊卡）
_LIGHT_EXPECT = {'vo': 'gpu', 'scale': 'spline36', 'dither': 'error-diffusion',
                 'tone-mapping': 'bt.2390', 'deinterlace': 'no'}
_MPV_SNAP = {}


def _light_guard():
    """4K 播放期间的轻量参数看门狗（seq=17）。
    实测：参数套上后，片子中途一变（HDR profile 重新评估 / 换片残留）`scale` 会被冲回 lanczos，
    卡感立刻回来。所以 4K 在放的时候每 2 秒核一次，谁被冲掉就把谁补回去。"""
    while _mpv.get('lowcost'):
        time.sleep(2.0)
        if not _mpv.get('lowcost') or not _ours_alive():
            return
        bad = []
        for k, want in _LIGHT_EXPECT.items():
            if _norm(_mpv_get_prop('options/' + k)) != _norm(want):
                bad.append(k)
        if not bad:
            continue
        log('诊断：4K 参数被冲回（%s），补上' % '、'.join(bad))
        if 'scale' in bad:
            _mpv_pipe_cmds([{'command': ['set_property', k, _prop_val(v)]} for k, v in _WAVE2.items()])
        for k in bad:
            if k in _WAVE2:
                continue
            _mpv_pipe_cmd({'command': ['set_property', k, _prop_val(_LIGHT_OPTS[k])]})
        _mpv_pipe_cmd({'command': ['set_property', 'video-sync', 'display-vdrop']})


def _start_light_guard():
    if getattr(_start_light_guard, 'running', False):
        return
    _start_light_guard.running = True
    threading.Thread(target=_light_guard, daemon=True).start()


def _enforce_light(timeout=6.0):
    """4K 起播后「加固」轻量参数（seq=17）。
    为什么不能只靠命令行：用户 mpv.conf 里有多组 profile-cond，片子一加载就会重算，
    实测把 `scale` 冲回 `lanczos`（4K 每秒丢 27 帧，用户就是这时候说「还是卡」）；
    `tone-mapping` 有时也会被换成 st2094-40。命令行挡不住，只能在画面出来后用 IPC 改。"""
    end = time.time() + timeout
    while time.time() < end:
        w = _mpv_get_prop('video-params/w')
        if w and int(w) >= 3800:
            break
        time.sleep(0.1)
    for _ in range(3):
        _mpv_pipe_cmd({'command': ['set_property', 'vo', _LIGHT_OPTS['vo']]})
        _mpv_pipe_cmds([{'command': ['set_property', k, _prop_val(v)]} for k, v in _WAVE1.items()])
        _mpv_pipe_cmds([{'command': ['set_property', k, _prop_val(v)]} for k, v in _WAVE2.items()])
        _mpv_pipe_cmd({'command': ['set_property', 'video-sync', 'display-vdrop']})
        time.sleep(0.45)
        bad = []
        for k, want in _LIGHT_EXPECT.items():
            got = _mpv_get_prop('options/' + k)
            if _norm(got) != _norm(want):
                bad.append('%s=%s(要%s)' % (k, _norm(got), _norm(want)))
        if not bad:
            log('诊断：4K 参数加固完成（vo=gpu/scale=spline36/tone=bt.2390）')
            return True
        log('诊断：4K 参数没站住（%s），再加固一次' % '、'.join(bad))
    log('诊断：4K 参数加固失败，画面可能仍偏卡（用户 mpv.conf 的条件组太强）')
    return False


def _wait_new_file(lowcost, timeout=1.0):
    """loadfile 之后等新片真解码出来再套参数：4K 等画面变 3840 宽，回普通台等画面不再是 3840。
    等不到也别死等（超时就套，宁可参数早一点也不耽误换台）。"""
    end = time.time() + timeout
    while time.time() < end:
        w = _mpv_get_prop('video-params/w')
        if w:
            if lowcost and int(w) >= 3800:
                return True
            if not lowcost and int(w) < 3800:
                return True
        time.sleep(0.05)
    return False


def _snapshot_profile():
    """换片**之前**记下用户播放器当前这套参数（这时候放的还是老频道，值才是用户自己的）。
    读不全就返回 False，调用方老实重开窗口。"""
    if _MPV_SNAP:
        return True
    snap = {}
    for k in _PROFILE_KEYS:
        v = _mpv_get_prop('options/' + k)
        if v is None:
            log('诊断：读不到 options/%s，运行时不认，退回重开' % k)
            return False
        snap[k] = v
    _MPV_SNAP.update(snap)
    log('诊断：已记下用户原参数 vo=%s scale=%s dither=%s' % (snap.get('vo'), snap.get('scale'), snap.get('dither')))
    return True


def _prop_val(v):
    # 写回时把 Python 值转成 mpv 认的写法：True/False 要 yes/no，列表要逗号串
    if isinstance(v, bool):
        return 'yes' if v else 'no'
    if isinstance(v, dict):
        return str(v.get('name') or '')
    if isinstance(v, list):
        return ','.join(str(x) for x in v)
    return v


def _norm(v):
    """回读值归一：hwdec/vf 回读是列表、vo 回读是 {name,enabled,params} 结构，
    和写入的字符串比不了，统一成字符串再比，否则校验永远不过、白白重开窗口。"""
    if isinstance(v, dict):
        return str(v.get('name') or '')
    if isinstance(v, bool):
        # deinterlace / deband 这类开关回读是 True/False，写入的是 yes/no，不归一就永远判「没站住」
        return 'yes' if v else 'no'
    if isinstance(v, list):
        # vo / hwdec 回读有时是「装着一个 {name,...} 的列表」，取名字；纯字符串列表就拼起来
        if v and isinstance(v[0], dict):
            return ','.join(str(x.get('name') or '') for x in v)
        return ','.join(str(x) for x in v).strip(',')
    return v


def _switch_profile(lowcost):
    """同一个窗口里切「普通台 / 4K 台」这套参数（**必须在 loadfile 之后调**）。
    套完回读校验，真变成轻量档才返回 True；变不了返回 False（调用方退回重开窗口）。"""
    if not lowcost:
        cmds = []
        if _MPV_SNAP:
            # 先把渲染器切回去，再还各项参数（顺序反了会被用户配置里绑 vo 的条件组覆盖）
            if _MPV_SNAP.get('vo'):
                _mpv_pipe_cmd({'command': ['set_property', 'vo', _norm(_MPV_SNAP['vo'])]})
                time.sleep(0.05)
            cmds += [{'command': ['set_property', k, _prop_val(v)]}
                     for k, v in _MPV_SNAP.items() if k != 'vo']
            cmds.append({'command': ['set_property', 'video-sync', 'display-resample']})
            _mpv_pipe_cmds(cmds)
            ok = True
            for k, want in (('vo', _MPV_SNAP.get('vo')), ('scale', _MPV_SNAP.get('scale')),
                            ('dither', _MPV_SNAP.get('dither'))):
                if want is None:
                    continue
                got = _mpv_get_prop('options/' + k)
                if _norm(got) != _norm(want):
                    log('诊断：还原 %s 没成功（%s≠%s），重开窗口拿回用户配置' % (k, got, want))
                    ok = False
                    break
            if ok:
                _MPV_SNAP.clear()
            return ok
        if _mpv.get('lowcost'):
            # 这套轻量参数是「带命令行重开」时套上的，没记下用户原值 → 还原不了，
            # 交给调用方重开窗口把用户自己的配置拿回来（宁可慢一次，不能让人一直看降级画面）
            return False
        # 没记下用户原参数（窗口是 4K 轻量档起的 / 之前没抓到快照）：光改同步不够，
        # hwdec、反交错、缩放还停在 4K 那套，普通台照样卡（2026-12-03 实测：切回 CCTV-1
        # 还是零拷贝解码+不反交错，15 秒丢 53 帧）。统一退回重开窗口，用命令行把普通台
        # 那套参数带回来 —— 宁可慢一次，不许让人看卡画面。
        return False
    # 进 4K 分两波套，顺序是踩出来的：
    #   第一波（渲染器 + 色调映射 + 抖动 + 硬解 + 缓冲）——这一波会触发用户配置里的条件组重算；
    #   等它算完再套第二波（缩放/降采样）——缩放不在任何条件组的判定里，放最后才不会被冲回 lanczos。
    # 另外写属性必须用**裸名字**（scale 而不是 options/scale），options/ 前缀的写法实测会被拒。
    _mpv_pipe_cmd({'command': ['set_property', 'vo', _LIGHT_OPTS['vo']]})
    _mpv_pipe_cmds([{'command': ['set_property', k, _prop_val(v)]} for k, v in _WAVE1.items()])
    time.sleep(0.35)
    _mpv_pipe_cmds([{'command': ['set_property', k, _prop_val(v)]} for k, v in _WAVE2.items()])
    _mpv_pipe_cmd({'command': ['set_property', 'video-sync', 'display-vdrop']})
    for _try in range(3):
        time.sleep(0.30)
        bad = []
        for k, want in _LIGHT_EXPECT.items():
            got = _mpv_get_prop('options/' + k)
            if _norm(got) != _norm(want):
                bad.append('%s=%s(要%s)' % (k, _norm(got), _norm(want)))
        if not bad:
            return True
        log('诊断：轻量参数没站住（%s），再套一次' % '、'.join(bad))
        _mpv_pipe_cmd({'command': ['set_property', 'vo', _LIGHT_OPTS['vo']]})
        _mpv_pipe_cmds([{'command': ['set_property', k, _prop_val(v)]} for k, v in _WAVE1.items()])
        time.sleep(0.25)
        _mpv_pipe_cmds([{'command': ['set_property', k, _prop_val(v)]} for k, v in _WAVE2.items()])
    return False
# ---- 页面心跳：关掉页面后台自动退出（seq=15，2026-12-03 用户定）-----------------
# 用户原话「加入关闭页面，后台就退出系统」。口气定死三条：
#   ① 页面每 20 秒打一次 /api/ping；关页面/刷新时用 sendBeacon 发 /api/bye（最快几秒就退）。
#   ② **播放器窗口还在放就先不退**：很多人把网页当遥控器，关掉页面继续看电视，
#      一刀切退出会把人正在看的画面掐掉。播放器关了、页面也没了，才退。
#   ③ 退出前先关自己开的播放器，再调 _report.shutdown()（规则：自己 os._exit 前必须收掉上报）。
# 超时时长 config.json 里 "page_exit_seconds" 可改，写 0 = 关掉这个功能。
_PAGE = {'last': 0.0, 'seen': False, 'bye': 0.0}


def _page_exit_seconds():
    # 快检 / 诊断 / 演练要长时间盯服务，设 IPTV_NO_PAGE_EXIT=1 就关掉这套自动退出，
    # 否则「没人开页面」会把正在被测的进程判死（不是放宽功能，是给测试一个开关）。
    if os.environ.get('IPTV_NO_PAGE_EXIT') == '1':
        return 0
    try:
        v = int(CFG.get('page_exit_seconds', 75))
    except Exception:
        v = 75
    return max(0, v)


def _page_ping():
    # 页面还活着，就把「关页面信号」清掉：否则关过页、后来又重新打开，
    # 一停播放器就会按旧的 bye 时间把人正看着的页面也退掉。
    _PAGE['last'] = time.time()
    _PAGE['seen'] = True
    _PAGE['bye'] = 0.0


def _page_bye():
    # 2026-12-15 用户重申「关闭页面，必须退出后台」：这里留一行日志，
    # 以后能一眼看出「信号到底有没有到后台」——以前不留痕，退没退全靠猜。
    log('收到页面关闭信号（2 秒内退出后台）')
    _PAGE['last'] = time.time()
    _PAGE['seen'] = True
    _PAGE['bye'] = time.time()


def _exit_no_page(reason):
    log('页面都关了，后台退出：%s' % reason)
    try:
        _kill_ours()               # 不留孤儿播放器窗口
    except Exception:
        pass
    try:
        _report.shutdown()
    except Exception:
        pass
    os._exit(0)


def _page_watch_loop():
    """每秒看一眼：页面关了 → 后台连播放器一起退（2026-12-03 用户定「关页面就退出」）。"""
    while True:
        try:
            secs = _page_exit_seconds()
            if secs and _PAGE['seen']:
                now = time.time()
                if _PAGE['bye'] and now - _PAGE['bye'] > 2:
                    # 2 秒不是犹豫，是留给「刷新页面」：刷新会先发 bye，紧接着新页面会 ping 回来。
                    _exit_no_page('收到关页面信号')
                elif now - _PAGE['last'] > secs:
                    _exit_no_page('%d 秒没收到页面心跳' % int(now - _PAGE['last']))
        except Exception:
            pass
        time.sleep(1)   # 1 秒一看：关页面后基本一两秒就退，别让用户觉得「点了没反应」


# 播放流畅度采样状态（2026-11-30）：只在 mpv 系有 IPC 时填，VLC/PotPlayer 永远为空
_QLOCK = threading.Lock()
_QUALITY = {'last': None, 'samples': 0, 'title': '', 'at': 0.0, 'kind': '', 'gen': 0,
            'lowfps_streak': 0, 'cache_seen_ok': False}

# 播放器有没有回来拉过某条流（路径 -> 最后时间/状态码）。用来判断「真放出来了没有」。
_FETCH = {}
_FETCH_STREAM = ('/live/', '/vod/', '/play/', '/tr/')
# 直连清单短缓存（seq=14）：换台瞬间播放器会连拉两三次清单，
# 每次都去运营商重新签址要多等 0.5~1 秒；1.5 秒内直接复用。
_DPL = {}
_DPL_T = [0.0]


def _ours_alive():
    """本服务起的那个播放器还活着吗（只认自己记下的 PID，不碰用户自己开的）"""
    pid = _mpv.get('pid')
    if not pid:
        return False
    try:
        # 不用 text=True：Windows tasklist 输出中文列名是 GBK，frozen 下 locale 解码遇
        # 0xd0 会崩 subprocess 的 _readerthread 线程（实测反复记 thread-crash）。
        # 拿 bytes 自己容错解码，只匹配 PID 数字，中文列名是啥都无所谓。
        r = subprocess.run(['C:\\Windows\\System32\\tasklist.exe', '/FI', 'PID eq %d' % pid,
                            '/FO', 'CSV', '/NH'], capture_output=True, timeout=10,
                           creationflags=0x08000000)
        out = (r.stdout or b'').decode('utf-8', 'replace') if isinstance(r.stdout, bytes) else (r.stdout or '')
        return ('"%d"' % pid) in out
    except Exception:
        return False


def _pipe_pid():
    """管道那头是哪个 mpv 内核（mpv 自己的 pid 属性）。管道被别的残留窗口占着时，读到的不是我们的。"""
    v = _mpv_get_prop('pid')
    return v if isinstance(v, int) and v > 0 else None


def _remember_core(tries=8):
    """记下管道那头的内核 pid（壳进程的 pid 和它不一样，判断复用只认这个）。"""
    for _ in range(tries):
        pid = _pipe_pid()
        if pid:
            _mpv['core'] = pid
            return pid
        time.sleep(0.25)
    _mpv['core'] = 0
    return None


def _kill_ours():
    pid = _mpv.get('pid')
    if pid:
        try:
            subprocess.run(['C:\\Windows\\System32\\taskkill.exe', '/PID', str(pid), '/T', '/F'],
                           capture_output=True, timeout=10, creationflags=0x08000000)
        except Exception:
            pass
    _mpv['pid'] = 0
    _mpv['core'] = 0
    _mpv['url'] = ''
    _mpv['lowcost'] = False
    with _QLOCK:
        _QUALITY['last'] = None
        _QUALITY['samples'] = 0


# ---------------------------------------------------------------- 4K 降负（2026-11-30，2026-12-02 实测改口径）
# 4K 台（HEVC 10bit / HLG / 50fps）在核显机上，卡的根因是**渲染**，不是解码、也不是取片
# （实测 decoder-frame-drop-count 一直是 0，frame-drop-count 每秒掉 5 帧）。
# 2026-12-02 在本机 Intel UHD 730 + 2560×1440 上逐项实测（北京卫视4K 50fps，每档 25 秒）：
#   默认（Yaoplayer 自带 vo=gpu-next + HQ 渲染组）  约 146 帧/25秒  ← 用户看到的卡
#   profile=fast 但仍 gpu-next                    约 39 帧
#   profile=fast + vo=gpu（传统渲染器）            0~24 帧         ← 采用这套
#   hwdec=no（CPU 解码）                          160 帧（更差，别用）
# 社区出处：mpv 官方 options 文档（demuxer 缓存/硬件解码）、hooke007/mpv_PlayKit 性能页
# （高负载项要关）、Streamlink 常见问题（mpv --cache=yes --demuxer-max-bytes）。
# 只注入命令行参数，**绝不改用户播放器配置文件**；VLC / PotPlayer 完全不受影响。
_LOWCOST_ARGS = [
    '--profile=fast',          # 最轻的渲染组：缩放/抖动全降级（换来不卡）
    '--vo=gpu',                # 传统渲染器，本机核显上比 gpu-next 明显稳
    # 2026-12-03 用户报「北京卫视4K 全屏还有黑斑」：真机截图取证后定位到 **D3D11 全屏呈现**
    # —— 同一个窗口窗口化时干净，一进全屏就整片黑块（换 Vulkan 呈现后全屏干净）。
    # 这是 Intel 核显 + D3D11 flip/MPO 合成路径的毛病，跟解码无关，改解码设置治不了。
    # 所以 4K 窗口一律走 Vulkan 呈现（只有 4K 走，普通台不变）；机器不支持 Vulkan 时
    # 下面起播会退一步去掉这个参数再开，绝不让 4K 直接播不出来。
    '--gpu-api=vulkan',
    '--hwdec=d3d11va-copy',    # 2026-12-03：4K 10bit 不能用零拷贝（d3d11va）——本机 Intel UHD 730
                               # 上整片出黑块（用户报的「全屏黑斑」），截图取证后确认。
                               # 换成拷贝式后画面干净，实测丢帧数与零拷贝一致（没有变卡）。
    '--video-sync=display-vdrop',   # 2026-12-03 晚：4K 台「口型对不上」复测定案。audio 模式实测
                               # avsync 60 秒从 0.99 漂到 2.17 秒（用户看的就是音画不同步）；
                               # desync / display-resample 早年已否（漂 2 秒 / 0.4→1.55）。
                               # display-vdrop（普通台 seq=9 同款）实测 avsync 锁死 0.008~0.018；
                               # 流时钟斜率 1.000，排除源头时钟偏差，是同步语义问题。
    '--cache=yes',             # 4K 分片 28 MB 一片，缓冲给足，别在网络抖一下时也去丢帧
    '--demuxer-readahead-secs=20',
    '--demuxer-max-bytes=512MiB',
    '--deband=no',             # 关去色带（省 GPU；HDR 转换靠下面的 dither 补）
    # 2026-12-02 抓到真凶：本机 mpv 0.42 的 --dither 只认 fruit/ordered/error-diffusion/no，
    # 原来写的 `--dither=yes` 是**非法值、解析即退出**，4K 台因此一直走「参数被拒→裸开」的
    # 退路，等于什么降负/映射都没生效，用户看到的就是「4K 又糊又卡」。改成合法值。
    '--dither=error-diffusion',
    '--vf=',                   # 关滤镜
    '--glsl-shaders=',         # 关着色器（Yaoplayer 的超分/补帧也在这里被让开）
    '--scale=spline36',        # 2026-12-02 用户反馈「清晰度不如之前」：bilinear 太软，
    '--cscale=spline36',       # spline36 是常用性价比档，比 lanczos 轻、比 bilinear 锐；
    '--dscale=spline36',       # 4K 台是 3840x2160 降到 2560x1440，主要吃 dscale
    '--correct-downscaling=yes',   # 4K→1440p 降采样在线性光里做才不糊不锯齿（实测 0 丢帧）
    '--linear-downscaling=yes',
    '--sigmoid-upscaling=no',
    '--hdr-compute-peak=no',   # 关 HLG/HDR 逐帧峰值检测（最吃 GPU 的一项）
    '--tone-mapping=bt.2390',  # 之前用 linear 图省事，实测 4K 台是 BT.2020 / HLG 的 HDR 源，
                               # linear 映射会发灰、暗部没层次，用户看着就是"不清晰"；改 bt.2390。
]


def _is_4k_title(title):
    """台名 / 片名含 4K / 超高清 / UHD 即判为 4K（大小写不敏感）。"""
    s = (title or '').upper()
    return any(k in s for k in ('4K', '超高清', 'UHD'))


def _spawn(exe, args):
    p = subprocess.Popen(args, close_fds=True,
                         creationflags=0x08000000 if os.name == 'nt' else 0)
    _mpv['pid'] = p.pid
    _mpv['exe'] = exe
    return p


# ---------------------------------------------------------------- 播放流畅度采样（2026-11-30）
# 用户问「诊断接口能不能记录播放卡顿」。原来只记「出不出画面」的二进制结果，
# 卡不卡完全没证据。这里通过 mpv IPC 定时读真实播放质量属性，把卡顿变成可查数据。
# 约束：
#   - 只 mpv 系有 IPC；VLC/PotPlayer 无 IPC → 采不到就明说「不支持」，绝不误报卡顿
#   - 不改用户播放器配置、不装第三方库、零联网、零积分
#   - 属性名按本机 mpv 实测（2026-11-30）：decoder-frame-drop-count / vo-delayed-frame-count /
#     estimated-vf-fps / container-fps / cache-buffering-state / demuxer-cache-state /
#     video-codec / hwdec-current / video-out-params 都可读；dropped-frames 不存在，别采
_SAMPLE_INTERVAL = 3.0       # 秒，采样间隔
_SAMPLE_MAX = 40             # 最多连续采样次数（约 2 分钟），之后停，避免无限后台线程
_STALL_WARN_EVERY = 3        # 连续判卡多少次记一次 WARN，防刷屏


def _as_num(v, default=0.0):
    try:
        return float(v)
    except Exception:
        return default


def _quality_sample_once():
    """读一次播放质量属性，更新全局 _QUALITY。返回本次快照 dict 或 None（采不到）。"""
    # 属性清单按 mpv 官方 stats.lua + ExoPlayer PlaybackStats 社区口径筛选，再经本机实测：
    # frame-drop-count(总丢帧)/decoder-frame-drop-count/vo-delayed-frame-count 可读；
    # mistimed-frame-count/avsync/vsync-* 本机 VO 不暴露（stats.lua 也注明只 opengl VO 有），不采。
    props = ('frame-drop-count', 'decoder-frame-drop-count', 'vo-delayed-frame-count',
             'estimated-vf-fps', 'container-fps', 'cache-buffering-state',
             'video-codec', 'hwdec-current', 'video-out-params')
    vals = {}
    for p in props:
        vals[p] = _mpv_get_prop(p)
    if vals['frame-drop-count'] is None and vals['estimated-vf-fps'] is None:
        return None     # IPC 没通（播放器退了 / 非 mpv），本次不采

    # 总丢帧优先（社区核心指标），解码丢帧兜底
    drop = _as_num(vals['frame-drop-count'] if vals['frame-drop-count'] is not None
                   else vals['decoder-frame-drop-count'])
    dec_drop = _as_num(vals['decoder-frame-drop-count'])
    delayed = _as_num(vals['vo-delayed-frame-count'])
    vfps = _as_num(vals['estimated-vf-fps'])
    cfps = _as_num(vals['container-fps'])
    cache = _as_num(vals.get('cache-buffering-state'), 100.0)

    with _QLOCK:
        prev = _QUALITY.get('last') or {}
        prev_drop = _as_num(prev.get('drop_total'))
        drop_delta = max(0.0, drop - prev_drop)
        # 帧率比：实际输出 fps / 标称 fps；标称缺失时按 1.0 不算卡
        ratio = (vfps / cfps) if cfps > 0 else 1.0
        # 卡顿判据（2026-11-30 实测校准）：
        #   硬指标——丢帧在涨 / 缓冲欠载(<20%)，立即判卡；
        #   软指标——帧率掉到标称 85% 以下，必须连续 2 次才算（起步阶段 estimated-vf-fps
        #   本来就不稳，实测 CCTV-1 缓冲 100% 起步瞬时 20/25=80%，单次判卡是误报）。
        low_fps = bool(cfps > 0 and ratio < 0.85)   # 与 mpv 官方 timing_warning_th=0.85 一致
        streak = int(_QUALITY.get('lowfps_streak') or 0)
        streak = streak + 1 if low_fps else 0
        _QUALITY['lowfps_streak'] = streak
        # 缓冲欠载按 ExoPlayer rebuffer 口径：见过一次正常缓冲后再次低于 20% 才算卡，
        # 排除起播填充期的低缓冲误报
        seen_ok = bool(_QUALITY.get('cache_seen_ok')) or cache >= 50
        _QUALITY['cache_seen_ok'] = seen_ok
        rebuffer = bool(seen_ok and cache < 20)
        stalled = bool(drop_delta >= 1 or rebuffer or streak >= 2)
        snap = {
            'ts': time.strftime('%Y-%m-%d %H:%M:%S'),
            'title': _QUALITY.get('title', ''),
            'drop_total': drop,
            'drop_delta': drop_delta,
            'dec_drop': dec_drop,
            'delayed': delayed,
            'vfps': round(vfps, 2),
            'cfps': round(cfps, 2),
            'fps_ratio': round(ratio, 3),
            'cache': round(cache, 1),
            'codec': str(vals.get('video-codec') or '')[:80],
            'hwdec': str(vals.get('hwdec-current') or '')[:40],
            'res': ('%sx%s' % (vals['video-out-params'].get('w'),
                               vals['video-out-params'].get('h'))
                    if isinstance(vals.get('video-out-params'), dict) else ''),
            'stalled': stalled,
        }
        _QUALITY['last'] = snap
        _QUALITY['samples'] = int(_QUALITY.get('samples') or 0) + 1
        n = _QUALITY['samples']
        # 连续判卡才记 WARN，且每 N 次记一次，避免把瞬时抖动当故障刷屏
        if stalled and n % _STALL_WARN_EVERY == 0:
            _rlog_log('播放卡顿', 级别='WARN',
                      台名=snap['title'], 总丢帧=int(drop), 丢帧增量=int(drop_delta),
                      解码丢帧=int(dec_drop), 帧率比=snap['fps_ratio'], 缓冲=snap['cache'],
                      编码=snap['codec'][:40], 硬解=snap['hwdec'])
        return snap


def _watch_quality(pid, title, kind):
    """起播后持续采样流畅度（后台线程）。只 mpv 系有意义；进程不在了/换台了就停。
    gen 代数防止旧台采样线程回头覆盖新台的状态。"""
    if kind != 'mpv':
        return
    with _QLOCK:
        _QUALITY['gen'] = int(_QUALITY.get('gen') or 0) + 1
        gen = _QUALITY['gen']
        _QUALITY.update(last=None, samples=0, title=title or '', at=time.time(), kind=kind,
                        lowfps_streak=0, cache_seen_ok=False)

    def run():
        # 等首帧出来再采，避免采到还没开始解码的空窗
        time.sleep(4.0)
        for _ in range(_SAMPLE_MAX):
            with _QLOCK:
                stale = _QUALITY.get('gen') != gen
            if stale or _mpv.get('pid') != pid or not _ours_alive():
                break
            try:
                _quality_sample_once()
            except Exception:
                pass
            time.sleep(_SAMPLE_INTERVAL)
    threading.Thread(target=run, daemon=True).start()


def _title_playlist(url, title):
    """非 mpv 的播放器（Yaoplayer / VLC / PotPlayer…）不给 mpv 那套参数，
    改成写一个小 m3u 清单喂给它：窗口标题直接就是台名，不再是频道编号。
    只保留最近一个，别在缓存目录里堆垃圾。"""
    name = re.sub(r'[\\/:*?"<>|\s]+', '_', (title or '播放')).strip('_')[:40] or '播放'
    d = os.path.expandvars(CFG.get('cache_dir') or os.path.join(
        os.environ.get('LOCALAPPDATA', os.path.expanduser('~')), 'IPTV外壳'))
    try:
        os.makedirs(d, exist_ok=True)
        for old in glob.glob(os.path.join(d, '正在播放-*.m3u')):
            try:
                os.remove(old)
            except Exception:
                pass
        p = os.path.join(d, '正在播放-%s.m3u' % name)
        with open(p, 'w', encoding='utf-8') as f:
            f.write('#EXTM3U\n#EXTINF:-1,%s\n%s\n' % (title or name, url))
        return p
    except Exception:
        return None


def _kill_stray():
    """只收拾本服务起的那个窗口，别误伤用户自己开的 MPV"""
    pat = '*127.0.0.1:%d/*' % PORT
    ps = ("Get-CimInstance Win32_Process | Where-Object { "
          "($_.Name -eq 'mpv.exe' -or $_.Name -eq 'Yaoplayer.exe') -and "
          "$_.CommandLine -like '%s' } | ForEach-Object { Stop-Process -Id $_.ProcessId -Force }"
          % pat)
    try:
        subprocess.run(['C:\\Windows\\System32\\WindowsPowerShell\\v1.0\\powershell.exe',
                        '-NoProfile', '-Command', ps], capture_output=True, timeout=15,
                       creationflags=0x08000000)
    except Exception:
        pass


_PLAY_ERR_MIN = 400


def _fetch_rec(u_rel):
    """取「这条流被拉过没有」的记录。seq=13 起 mpv 直接拉 /live/<code>.ts（连续流），
    不再拉 /ch/<code>/v.m3u8，所以按台号再兜一次，否则会把正常播放记成「没来拉流」。"""
    rec = _FETCH.get(u_rel) or {}
    if rec:
        return rec
    m = re.match(r'^/ch/([A-Za-z0-9_\-]+)/v\.m3u8', u_rel or '')
    if m:
        return (_FETCH.get('/ch/%s/d.m3u8' % m.group(1))
                or _FETCH.get('/live/%s.ts' % m.group(1)) or {})
    return {}


def _watch_play(pid, title, u_rel, t0, wait=20.0):
    """起播后盯一眼：播放器到底有没有去拉我们这条流、我们回了几百。
    没拉 = 没画面；拉回来 4xx/5xx = 源本身放不了；进程自己退出也记一笔。
    只记账（进 /api/diag 的 errors），不改界面、不拦播放。

    2026-12-02：20 秒没拉流不再直接记错误 —— 再等 25 秒（合计 45 秒），
    播放器窗口还活着就只写一行普通日志（冷启动、用户没点播放都属于这种），
    窗口已经关了 或 源回 4xx 才记「播放失败」。原先会把开程序时的冷启动
    误记成播放失败，诊断里全是红。
    """
    def run():
        time.sleep(wait)
        rec = _fetch_rec(u_rel)
        ts = float(rec.get('ts') or 0)
        if ts < t0:
            time.sleep(25)                  # 冷启动常见十几秒，再给一轮
            rec = _fetch_rec(u_rel)
            ts = float(rec.get('ts') or 0)
        code = int(rec.get('code') or 0)
        alive = bool(pid) and _mpv.get('pid') == pid and _ours_alive()
        reason = ''
        if ts < t0:
            if alive:
                # 窗口还在、只是没来拉流：可能是还在缓冲，也可能是用户没真在看 —— 不记错误
                log('播放未出画面（播放器窗口在，45 秒内没来拉流，按冷启动处理，不记错误）')
                return
            reason = '播放器 45 秒内没来拉流，且窗口已经关了'
        elif code >= _PLAY_ERR_MIN:
            reason = '拉了流，但源返回 %d' % code
        elif not alive:
            reason = '播放器 45 秒内自己退出'
        if reason:
            _rlog_error('播放失败', 片名=title or '', 地址=u_rel, 返回码=code or '-', 原因=reason)
            _maybe_report('播放失败')      # opt-in 时上报（脱敏后只发类型，不发片名/地址）
    threading.Thread(target=run, daemon=True).start()


_SYS_PLAYER_EXES = ('Video.UI.exe', 'Microsoft.Media.Player.exe', 'wmplayer.exe',
                    'MediaPlayer.exe', 'MoviesTV.exe')


def _sys_player_pid(since_ts, marker=''):
    """系统默认播放器是 Windows 按文件关联起的进程，拿不到 PID ——
    起完之后找「命令行里带我们这份清单文件名、且启动时间不早于发起时刻」的那个进程，
    认成我们的窗口（只用于换台时收旧窗；找不到就返回 0，退化成不跟踪，不误杀别人）。"""
    try:
        m = re.sub(r"['\"]", '', str(marker or ''))
        if m:
            cond = "($_.CommandLine -and $_.CommandLine -like '*%s*')" % m
        else:
            cond = "($_.Name -match 'PotPlayer|mpv|vlc|wmplayer|Video.UI|Media.Player')"
        script = ("Get-CimInstance Win32_Process | Where-Object { %s } | "
                  "Select-Object ProcessId,CreationDate | ConvertTo-Json -Compress" % cond)
        ps = subprocess.run(['C:\\Windows\\System32\\WindowsPowerShell\\v1.0\\powershell.exe',
                             '-NoProfile', '-Command', script],
                            capture_output=True, timeout=15, creationflags=0x08000000)
        raw = (ps.stdout or b'').decode('utf-8', 'replace') if isinstance(ps.stdout, bytes) else (ps.stdout or '')
        raw = raw.strip()
        if not raw:
            return 0
        data = json.loads(raw)
        if isinstance(data, dict):
            data = [data]
        best, best_ts = 0, 0.0
        for it in data:
            ts = _cim_ts(it.get('CreationDate'))
            if ts and ts >= since_ts - 5 and ts > best_ts:
                best_ts, best = ts, int(it.get('ProcessId') or 0)
        return best
    except Exception:
        return 0


def _cim_ts(v):
    """进程启动时间：ConvertTo-Json 给的是 /Date(1796204400992)/（毫秒），
    直接取 CIM 对象时是 20261202173000.123456+480 这种串 —— 两种都认，换 epoch 秒。"""
    try:
        t = str(v or '').strip()
        m = re.match(r'/Date\((-?\d+)', t)
        if m:
            return int(m.group(1)) / 1000.0
        if len(t) < 14:
            return 0.0
        return time.mktime(time.strptime(t[:14], '%Y%m%d%H%M%S'))
    except Exception:
        return 0.0


def _wmplayer_path():
    """Windows 自带播放器（Windows Media Player）。本机实测它是独立 exe，
    能直接把 m3u 清单吃掉，换台时按 PID 收旧窗最干净。"""
    for p in (os.path.join(os.environ.get('ProgramFiles', r'C:\Program Files'),
                           'Windows Media Player', 'wmplayer.exe'),
              os.path.join(os.environ.get('ProgramFiles(x86)', r'C:\Program Files (x86)'),
                           'Windows Media Player', 'wmplayer.exe')):
        if os.path.isfile(p):
            return p
    return ''


def _play_with_system(url, title=''):
    """系统播放器（Windows 自带）：优先 Windows Media Player，没装才退回「按文件关联打开」。
    只喂小 m3u 清单：窗口标题就是台名；换台前先收掉我们上次起的那个窗口，仍然只有一个。
    没有 IPC，采不到流畅度数据 —— 诊断里如实说「系统播放器不支持采样」，不误报卡顿。"""
    with _mpv_lock:
        try:
            src = _title_playlist(url, title) if title else None
            _kill_ours()
            t0 = time.time()
            pid = 0
            wmp = _wmplayer_path()
            if wmp and src:
                try:
                    p = subprocess.Popen([wmp, src], close_fds=True,
                                         creationflags=0x08000000)
                    pid = int(p.pid)
                except Exception:
                    pid = 0
            if not pid:
                if src:
                    os.startfile(src)          # noqa: 只在 Windows 上有
                else:
                    os.startfile(url)
                pid = _sys_player_pid(t0, os.path.basename(src) if src else '')
            _mpv['pid'] = pid
            _mpv['exe'] = SYSTEM_PLAYER
            _mpv['url'] = url
            _mpv['lowcost'] = False
            with _QLOCK:
                _QUALITY.update(last=None, samples=0, title='', kind='system',
                                gen=int(_QUALITY.get('gen') or 0) + 1)
            if pid:
                _watch_play(pid, title, _rel_of(url), t0)   # 有 PID 才盯，避免误记
                log('系统播放器: 已交出去播放（PID %d，%s）%s'
                    % (pid, 'Windows Media Player' if wmp else '按文件关联',
                       (' -> ' + (title or '')) if title else ''))
            else:
                log('系统播放器: 已交给 Windows 自带播放器（没拿到 PID，换台时按进程名收旧窗）')
            return True, ''
        except Exception as e:
            return False, str(e)


def _rel_of(url):
    try:
        u = urllib.parse.urlparse(str(url))
        return u.path + (('?' + u.query) if u.query else '')
    except Exception:
        return str(url)


def _drop_newest_segment(body):
    """把 live 清单里最新的那一片摘掉再交给播放器（2026-12-02 实测）。

    运营商 HLS 是先挂 URL、再往里写：新分片一出现就被播放器拉，拿到的是**还在长**的半个片
    （实测同一个地址 0 秒取 2.40 MB、3 秒后同一地址变 2.85 MB，差的正好 1 秒画面），
    表现就是每十几秒顿一下。摘掉最新一片，播放器永远落后一片（≈6 秒，电视本来也有延迟），
    换来不再吃到半片。
    """
    lines = body.splitlines()
    starts = []                       # 每一片的起始行号（#EXTINF 那一行）
    for i, ln in enumerate(lines):
        if ln.startswith('#EXTINF'):
            starts.append(i)
    if len(starts) < 2:
        return body                   # 只有一片（点播/回看）不动
    cut = starts[-1]
    # 把紧贴在这一片前面的 DISCONTINUITY / PROGRAM-DATE-TIME 一起摘掉
    while cut > 0 and (lines[cut - 1].startswith('#EXT-X-DISCONTINUITY')
                       or lines[cut - 1].startswith('#EXT-X-PROGRAM-DATE-TIME')):
        cut -= 1
    return '\n'.join(lines[:cut]) + '\n'


def _seg_stream_generic(u, rng=None):
    """通用流式取片：给没实现 seg_stream 的线路包用（安装目录里的 providers 补丁换不掉）。

    只借 provider 的 _svc() 拿「解码函数 + UA」，剩下由外壳自己 urlopen 边下边发。
    返回 (状态码, 头字典, 可 read 的对象)；任何环节不满足就抛异常，由调用方退回整段取。
    rng 是播放器发来的 Range（清单里带 EXT-X-BYTERANGE 时 ffmpeg 一定会发），
    原样转给上游并把 Content-Range 回给播放器——不回就会变成「未知长度、读到断开」，
    实测这是每秒一次小顿挫的来源。
    """
    mod = getattr(PROV, 'mod', None) or PROV
    f = getattr(mod, '_svc', None)
    if not callable(f):
        raise RuntimeError('线路没暴露 _svc')
    s = f()
    dec = getattr(s, 'dec', None)
    url = dec(u) if callable(dec) else u
    if not str(url).lower().startswith('http'):
        raise RuntimeError('解不出上游地址')
    h = {'Accept-Encoding': 'identity'}
    ua = getattr(s, 'UA', '')
    if ua:
        h['User-Agent'] = ua
    if rng:
        h['Range'] = rng
    r = _DIRECT_OPENER.open(urllib.request.Request(url, headers=h), timeout=30)
    hd = {'Content-Type': r.headers.get('Content-Type') or 'video/mp2t',
          'Content-Length': r.headers.get('Content-Length'),
          'Content-Range': r.headers.get('Content-Range')}
    return r.status, hd, r


# ---------------------------------------------------------------- 分片整流（2026-12-02）
# 实测根因（有数据，不是猜的）：运营商 HLS 是「先把地址挂进清单、再往里写文件」。
#   同一个地址：刚出现时 2 504 348 字节（4.98 秒画面），20 秒后同一地址变 3 005 180 字节（5.99 秒）。
#   播放器（mpv / VLC 都一样）清单一出就去拉最新那一片，正好拿到半个片，少的恰好约 1 秒，
#   表现就是「每 1~2 分钟定住一下」。电视不卡是因为机顶盒走组播，根本不碰这套边写边读。
# 对策：外壳自己把分片拿全（明显短于近期完整片就等一会儿重取），再整片交给播放器；
#      同时缓存最近几片 —— 播放器重试、拖拽、多连接都只打一次上游。
# 这一段不依赖线路包（安装目录里的 providers 补丁换不掉），所以写在 server.py 里。
_SEGBUF = {}                      # /seg 的 u 参数 -> (时间戳, 字节, 类型)
_SEGBUF_FLIGHT = {}               # u -> Event，同一片并发只取一次
_SEGBUF_LOCK = threading.Lock()
_SEGBUF_MAXB = max(64, int(CFG.get('buffer_max_mb') or 96)) * 1024 * 1024   # 4K 一片 28 MB；seq=20 起可配
_SEGEXP = {}                      # 上游片目录 -> 最近几片的完整大小
_SEGEXP_LOCK = threading.Lock()
_SEGSIZE = {}                     # /seg 的 u 参数 -> 清单里声明的字节数（EXT-X-BYTERANGE，最准）
_SEGSIZE_LOCK = threading.Lock()
_SEG_SHORT = {'n': 0, 'last': ''}  # 诊断用：修过几片短片


def _serve_progressive(handler, u, rng=None):
    """没缓存的分片**边下边发**（seq=21，2026-12-03）。

    实测同一片（CCTV-1，4.3 MB）：
      · 整片取回再发：首帧 5.7 秒（要等 4.3 MB 全部到齐，还要过一次写作中的短片检查）；
      · 边下边发：首字节 0.1～0.3 秒，首帧 1 秒内；
      · 直连运营商（不经外壳）：0.77 秒 —— 说明慢在「等整片」，不在解码。
    下完顺手整片存进缓存，后面重试/拖拽直接命中。
    只处理 bytes=0- （运营商清单 EXT-X-BYTERANGE 都是 @0）；其它区间返回 False 走老路。
    """
    start = 0
    if rng:
        mm = re.match(r'bytes=(\d*)-(\d*)', rng)
        if mm and mm.group(1):
            start = int(mm.group(1))
        if start:
            return False
    try:
        url, ua = _seg_upstream(u)
    except Exception as e:
        log('边下边发：解地址失败 %s' % e)
        return False
    h = {'Accept-Encoding': 'identity'}
    if ua:
        h['User-Agent'] = ua
    try:
        r = _DIRECT_OPENER.open(urllib.request.Request(url, headers=h), timeout=30)
    except Exception as e:
        log('边下边发：连上游失败，退整片取 %s' % e)
        return False
    try:
        ctype = r.headers.get('Content-Type') or 'video/mp2t'
        # 故意**不发 Content-Length**：运营商经常「地址先挂进清单、文件还在写」，
        # 发了长度就等于向播放器承诺「就这么多」，尾巴补不进去。改由我们读到真结尾
        # （清单声明的字节数）再断开，播放器读到 EOF 就是整片。
        handler.send_response(200)
        handler.send_header('Content-Type', ctype)
        handler.send_header('Accept-Ranges', 'bytes')
        handler.send_header('Access-Control-Allow-Origin', '*')
        handler.send_header('Cache-Control', 'no-store')
        handler.send_header('Connection', 'close')
        handler.end_headers()
        want = _seg_declared(u)          # 清单声明的整片大小（EXT-X-BYTERANGE）
        buf = []
        got = 0
        aborted = False

        def pump(rr):
            """把 rr 里的字节边收边发，返回是否被播放器中断"""
            nonlocal got
            while True:
                try:
                    b = rr.read(65536)
                except Exception:
                    return True
                if not b:
                    return False
                got += len(b)
                buf.append(b)
                try:
                    handler.wfile.write(b)
                except Exception:
                    return True      # 播放器换台/关窗主动断开，属正常

        aborted = pump(r)
        # 上游先松手（片还没写完）：用 Range 只补尾巴，继续往同一条连接里发，
        # 最多再等 3 秒 —— 既不拖慢首帧，又不会把半片当整片交出去。
        t0 = time.time()
        tries = 0
        while (not aborted) and want and got < want and tries < 8 and time.time() - t0 < 3.0:
            tries += 1
            hh = dict(h)
            hh['Range'] = 'bytes=%d-' % got
            try:
                r2 = _DIRECT_OPENER.open(urllib.request.Request(url, headers=hh), timeout=10)
            except Exception:
                break
            try:
                if getattr(r2, 'status', 200) == 206:
                    aborted = pump(r2)
                else:
                    # 上游不认 Range：整片重来，只取尾巴那段（不重复发给播放器）
                    rest = r2.read()
                    if len(rest) > got:
                        tail = rest[got:]
                        if tail:
                            got += len(tail)
                            buf.append(tail)
                            try:
                                handler.wfile.write(tail)
                            except Exception:
                                aborted = True
            finally:
                try:
                    r2.close()
                except Exception:
                    pass
            if aborted or got >= want:
                break
            time.sleep(0.25)
        data = b''.join(buf)
        complete = (want is None) or (got >= want * 0.995)
        if data and complete and not aborted:
            with _SEGBUF_LOCK:
                _SEGBUF[u] = (time.time(), data, ctype)
                _segbuf_trim()
        elif aborted:
            # 播放器提前断开：后台把它下完，别让下一片又从头来
            threading.Thread(target=lambda: _seg_ready_safe(u), daemon=True).start()
        return True
    finally:
        try:
            r.close()
        except Exception:
            pass


def _seg_ready_safe(u):
    try:
        _seg_ready(u)
    except Exception:
        pass


def _seg_upstream(u):
    """把 /seg 的 u 参数解成上游绝对地址 + UA（线路包只提供 dec，不参与取片）"""
    mod = getattr(PROV, 'mod', None) or PROV
    f = getattr(mod, '_svc', None)
    s = f() if callable(f) else mod
    dec = getattr(s, 'dec', None)
    url = dec(u) if callable(dec) else u
    if not str(url).lower().startswith('http'):
        raise RuntimeError('解不出上游地址')
    return url, getattr(s, 'UA', '')


def _seg_expect(url):
    """近期同目录完整片的大小（中位数以上），拿不到就 None（不做长度判断）"""
    d = url.rsplit('/', 1)[0]
    with _SEGEXP_LOCK:
        arr = list(_SEGEXP.get(d) or [])
    if len(arr) < 2:
        return None
    arr.sort()
    return arr[len(arr) // 2:][0]


def _seg_declared(u):
    """清单里对这一片声明的字节数（EXT-X-BYTERANGE）。只作参考：实测它对不齐，
    有的片声明 3 006 496 实际 3 052 932，有的反过来，拿它当尺子会把好片当短片。"""
    with _SEGSIZE_LOCK:
        return _SEGSIZE.get(u)


def _seg_note_sizes(body):
    """从我们自己生成的清单里记下「每片声明多大」，只用于诊断，不参与判断。"""
    last = None
    for ln in (body or '').splitlines():
        ln = ln.strip()
        if ln.startswith('#EXT-X-BYTERANGE'):
            try:
                last = int(ln.split(':', 1)[1].split('@')[0].split(',')[0])
            except Exception:
                last = None
            continue
        if ln.startswith('#') or not ln:
            continue
        if last:
            try:
                qs = urllib.parse.parse_qs(urllib.parse.urlparse(ln).query)
                key = (qs.get('u') or [''])[0]
                if key:
                    with _SEGSIZE_LOCK:
                        _SEGSIZE[key] = last
                        if len(_SEGSIZE) > 400:
                            for k in list(_SEGSIZE)[:200]:
                                _SEGSIZE.pop(k, None)
            except Exception:
                pass
        last = None


def _ts_span(d):
    """扫 TS 里带 PES 头的包的 PTS，算这一片有多长（秒）。实测 3 MB 只要 1 毫秒。

    这是判断「片写完没写完」唯一靠谱的尺子：写了一半的片一定是「短」的
    （实测 4.98 秒 vs 完整 5.99 秒），而字节数会因变码率上下浮动、清单里声明的字节数也对不齐。
    """
    n = len(d)
    if n < 400:
        return None
    pkt = 188
    first = last = None
    i = 0
    while i + pkt <= n:
        if d[i] != 0x47 or not (d[i + 1] & 0x40):
            i += 1
            continue
        j = i + 4
        if d[i + 3] & 0x20:
            j += 1 + d[i + 4]
        if d[j:j + 3] == b'\x00\x00\x01' and j + 13 < n:
            f = d[j + 7]
            if f & 0x80:
                p = (((d[j + 9] >> 1) & 7) << 30 | d[j + 10] << 22
                     | (d[j + 11] >> 1) << 15 | d[j + 12] << 7 | d[j + 13] >> 1)
                if first is None:
                    first = p
                last = p
        i += pkt
    if first is None or last is None or last == first:
        return None
    return (last - first) / 90000.0


def _seg_expect_dur(url):
    d = url.rsplit('/', 1)[0]
    with _SEGEXP_LOCK:
        arr = list(_SEGEXP.get(d) or [])
    if not arr:
        return None
    arr.sort()
    return arr[len(arr) // 2]


def _seg_full(url, ua, budget=6.0):
    """整片取回，并确认「片是写完的」：时长明显短于近期完整片就等 0.4 秒重取
    （重取挂随机参数绕开边缘缓存，实测同一地址有时一次就拿到完整片）。返回 (字节, 类型)。"""
    h = {'Accept-Encoding': 'identity'}
    if ua:
        h['User-Agent'] = ua
    t0, best, bestdur, ctype, n = time.time(), b'', None, 'video/mp2t', 0
    while True:
        n += 1
        # seq=21（2026-12-03）：以前「短了就整片重下」，一片 4.3 MB 要下两遍 = 2×2.9 秒，
        # 这就是首帧 5.7 秒的另一半原因。现在第二次只用 Range 补尾巴，耗时 ≈1.05 倍。
        rg = 'bytes=%d-' % len(best) if (n > 1 and best) else None
        uu = url
        if n > 1 and not best:
            uu = url + ('&' if '?' in url else '?') + '_r=%d' % random.randint(10 ** 6, 10 ** 7)
        hh = dict(h)
        if rg:
            hh['Range'] = rg
        try:
            r = _DIRECT_OPENER.open(urllib.request.Request(uu, headers=hh), timeout=30)
            b = r.read()
            if rg and getattr(r, 'status', 200) == 206:
                b = best + b
            ctype = r.headers.get('Content-Type') or ctype
        except Exception:
            b = b''
        if len(b) > len(best):
            best, bestdur = b, _ts_span(b)
        exp = _seg_expect_dur(url)
        ok = bool(best) and (bestdur is None
                             or (exp and bestdur >= exp * 0.93)
                             or (not exp and bestdur >= 3.0))
        if ok:
            break
        if n >= 10 or time.time() - t0 > budget:
            break
        time.sleep(0.4)
    if ok and bestdur:
        d = url.rsplit('/', 1)[0]
        with _SEGEXP_LOCK:
            arr = _SEGEXP.setdefault(d, [])
            arr.append(bestdur)
            del arr[:-6]
    elif ok is False and best:
        # 修不回来（上游就是短）：记一次进诊断，但照样交出去，别让播放器干等
        _SEG_SHORT['n'] += 1
        _SEG_SHORT['last'] = '%s %.2f 秒' % (url.rsplit('/', 1)[-1].split('?')[0],
                                            bestdur if bestdur else -1)
    return best, ctype


def _segbuf_trim():
    tot = sum(len(v[1]) for v in _SEGBUF.values())
    if tot <= _SEGBUF_MAXB:
        return
    for k in sorted(_SEGBUF, key=lambda k: _SEGBUF[k][0]):
        if tot <= _SEGBUF_MAXB * 0.7:
            break
        tot -= len(_SEGBUF[k][1])
        _SEGBUF.pop(k, None)


def _seg_ready(u):
    """拿到一整片（先用缓存，没有再取）。同片并发只让一个线程去上游。返回 (字节, 类型)。"""
    with _SEGBUF_LOCK:
        it = _SEGBUF.get(u)
        if it:
            return it[1], it[2]
        ev = _SEGBUF_FLIGHT.get(u)
        leader = ev is None
        if leader:
            ev = threading.Event()
            _SEGBUF_FLIGHT[u] = ev
    if not leader:
        ev.wait(20)
        with _SEGBUF_LOCK:
            it = _SEGBUF.get(u)
        if it:
            return it[1], it[2]
        raise RuntimeError('同片取片失败')
    try:
        url, ua = _seg_upstream(u)
        data, ctype = _seg_full(url, ua)
        if not data:
            raise RuntimeError('空片')
        with _SEGBUF_LOCK:
            _SEGBUF[u] = (time.time(), data, ctype)
            _segbuf_trim()
        return data, ctype
    finally:
        if leader:
            with _SEGBUF_LOCK:
                _SEGBUF_FLIGHT.pop(u, None)
            ev.set()


_WARM_LOCK = threading.Lock()
_WARM = set()


_WARM_N = max(1, int(CFG.get('buffer_segments') or 6))
_WARM_PAR = max(1, int(CFG.get('buffer_parallel') or 4))


def _warm_segments(body, n=None):
    """清单发出去后，把后面几片**并发**预取进缓存（seq=20）。

    实测（2026-12-03，云南电信 116.52.233.90:30080）：
      · 单连接 1.37~1.62 MB/s（≈12 Mbps），CCTV-1 高清一片 4.3 MB 要 2.6~3.2 秒；
      · 4 路并发 5.09 MB/s（≈40 Mbps）。
    也就是说单连接只够刚好喂 7 Mbps 的高清、一点余量都没有（这就是「普通台也卡」），
    4K 一片 28 MB 单连接要 19 秒，永远追不上码率。
    并发预取 = 用多条连接把上游的「单连接限速」绕开，属于正常多连接，不动任何账号信息。
    """
    if n is None:
        n = _WARM_N
    pat = re.compile(r'/seg\?u=([^"\'\s&]+)')
    us = [m.group(1) for m in pat.finditer(body or '')][:n]
    if not us:
        return

    todo = []
    with _WARM_LOCK:
        for u in us:
            if u in _WARM:
                continue
            todo.append(u)
        _WARM.update(todo)
        if len(_WARM) > 512:
            _WARM.clear()
            _WARM.update(todo)
    if not todo:
        return

    def fetch_one(u):
        try:
            _seg_ready(u)
        except Exception:
            pass

    def run():
        # 分批并发：一批 _WARM_PAR 条连接，批与批之间不等待
        for i in range(0, len(todo), _WARM_PAR):
            batch = todo[i:i + _WARM_PAR]
            ths = [threading.Thread(target=fetch_one, args=(u,), daemon=True) for u in batch]
            for t in ths:
                t.start()
            for t in ths:
                t.join()

    threading.Thread(target=run, daemon=True).start()


# ── 频道健康度（seq=22）──────────────────────────────────────────────
# 目的：不用靠猜「哪个台别碰」。每换一次台记一次实测，失败也记，
# 页面上直接把「易卡 / 慢」标在台名旁边；判据全部来自实测，不写死感觉。
_STAT = {}
_STAT_LOCK = threading.Lock()
_STAT_DIRTY = [0.0]
_STAT_FILE = '频道健康度.json'


def _local_dir(*parts):
    base = os.environ.get('LOCALAPPDATA') or os.path.expanduser(r'~\AppData\Local')
    d = os.path.join(base, 'IPTV外壳', *parts)
    try:
        os.makedirs(d, exist_ok=True)
    except Exception:
        pass
    return d


def _stat_path():
    return os.path.join(_local_dir(), _STAT_FILE)


def _stat_load():
    try:
        with open(_stat_path(), 'r', encoding='utf-8') as f:
            d = json.load(f)
        if isinstance(d, dict):
            with _STAT_LOCK:
                _STAT.update({k: v for k, v in d.items() if isinstance(v, dict)})
    except Exception:
        pass


def _stat_of(code):
    with _STAT_LOCK:
        return dict(_STAT.get(code) or {})


def _stat_line():
    """当前线路标识（按网络版里 title 会跟网络变，天然把不同网络的样本分开）。"""
    try:
        return str(getattr(PROV, 'title', '') or CFG.get('provider') or '')
    except Exception:
        return ''


_STAT_KEEP = 10                 # 每台只留最近 10 次实测
_STAT_MAX_AGE = 14 * 86400      # 超过 14 天的样本自动作废


def _stat_recent(it):
    """取「当前线路 + 14 天内」的样本 [(ts, 秒)]；秒 <=0 表示那次失败。"""
    if not it or (it.get('line') and it.get('line') != _stat_line()):
        return []
    now = time.time()
    out = []
    for s in (it.get('recent') or []):
        try:
            ts, sec = float(s[0]), float(s[1])
        except Exception:
            continue
        if now - ts <= _STAT_MAX_AGE:
            out.append((ts, sec))
    return out


def _stat_level(it):
    """只认最近样本（2026-12-15 用户反馈「不慢的台被标成慢」）：
       bad ：最近失败 ≥2 次，或最近 ≥3 次成功平均 ≥6 秒
       slow：最近 ≥3 次成功平均 ≥4.5 秒
       样本不足 3 次一律不标——以前拿累计平均、1 次冷启动就贴「慢」，全是误报。"""
    rec = _stat_recent(it)
    fails = len([s for s in rec if s[1] <= 0])
    secs = [s[1] for s in rec if s[1] > 0]
    if fails >= 2:
        return 'bad'
    if len(secs) >= 3:
        avg = sum(secs) / len(secs)
        if avg >= 6.0:
            return 'bad'
        if avg >= 4.5:
            return 'slow'
    return ''


def _stat_avg(it):
    secs = [s[1] for s in _stat_recent(it) if s[1] > 0]
    return round(sum(secs) / len(secs), 1) if secs else 0.0


def _stat_bump(code, ok=True, secs=None, name=''):
    if not code:
        return
    try:
        line = _stat_line()
        with _STAT_LOCK:
            it = _STAT.get(code) or {}
            if it.get('line') and it.get('line') != line:
                it = {}                                  # 换线路了，旧样本不作数
            it['name'] = name or it.get('name') or ''
            it['line'] = line
            rec = list(it.get('recent') or [])
            rec.append([round(time.time()), round(float(secs), 2) if (ok and secs) else -1.0])
            it['recent'] = rec[-_STAT_KEEP:]
            it['at'] = time.strftime('%Y-%m-%d %H:%M:%S')
            _STAT[code] = it
        _STAT_DIRTY[0] = time.time()
    except Exception:
        pass


def _stat_flush_loop():
    while True:
        time.sleep(10)
        if not _STAT_DIRTY[0]:
            continue
        _STAT_DIRTY[0] = 0.0
        try:
            with _STAT_LOCK:
                snap = json.dumps(_STAT, ensure_ascii=False, indent=1)
            p = _stat_path()
            tmp = p + '.new'
            with open(tmp, 'w', encoding='utf-8') as f:
                f.write(snap)
            os.replace(tmp, p)
        except Exception:
            pass


def _code_of(u):
    m = re.search(r'/ch/([A-Za-z0-9_\-]+)(?:\.m3u8|/)', u or '')
    return m.group(1) if m else ''


def _name_of(code):
    try:
        for r in ensure_channels():
            if r.get('code') == code:
                return r.get('name') or ''
    except Exception:
        pass
    return ''


# ── 相邻频道预热（seq=22）────────────────────────────────────────────
# 用户多半按上下键顺着换台，提前把一个台的片备好，换台 2.8 秒能掉到 1 秒多。
# 三条克制：只备下一个台、只备两片、60 秒内不重复；4K 不备（一片 28 MB，抢带宽不划算）；
# 当前正在播 4K 也不备；带「易卡」标记的台不备（别把时间浪费在烂台上）。
_WARM_NB_T = {}


def _warm_neighbors(code, host):
    if CFG.get('warm_next') is False or not PROV.caps.get('seg'):
        return

    def work():
        try:
            time.sleep(4)                      # 先让当前台把首帧拉起来，别抢它的带宽
            rows = ensure_channels()
            if not rows:
                return
            idx = next((i for i, r in enumerate(rows) if r.get('code') == code), -1)
            if idx < 0:
                return
            cur = rows[idx].get('name') or ''
            if '4K' in cur.upper() or '超高清' in cur:
                return
            nxt = rows[(idx + 1) % len(rows)]
            code2 = nxt.get('code') or ''
            name2 = nxt.get('name') or ''
            if not code2 or code2 == code:
                return
            if '4K' in name2.upper() or '超高清' in name2:
                return
            if _stat_level(_stat_of(code2)) == 'bad':
                return
            now = time.time()
            if now - float(_WARM_NB_T.get(code2) or 0) < 60:
                return
            _WARM_NB_T[code2] = now
            body = PROV.live_variant(code2, 0, host)
            try:
                body = _drop_newest_segment(_drop_newest_segment(body))
            except Exception:
                pass
            us = re.findall(r'/seg\?u=([^"\'\s&]+)', body or '')[:2]
            if us:
                log('预热下一个台：%s（%d 片）' % (name2, len(us)))
            for u in us:
                try:
                    _seg_ready(u)
                except Exception:
                    pass
        except Exception:
            pass

    threading.Thread(target=work, daemon=True, name='warmnext').start()


# ── 录制（seq=22）─────────────────────────────────────────────────────
# 录的就是本机代理出来的分片：不重编码、不额外多开一路拉流、录到的是原始 TS。
# 只录「已经写完」的片（和播放一样退两片），所以开头不会录进半片花屏。
_REC = {'on': False, 'code': '', 'name': '', 'path': '', 'bytes': 0, 'segs': 0,
        't0': 0.0, 'err': '', 'stop': False, 'max_min': 0}
_REC_LOCK = threading.Lock()


def _rec_safe(s):
    return re.sub(r'[\\/:*?"<>|\s]+', '_', str(s or '频道'))[:40]


def _known_videos_dir():
    """系统「视频」文件夹的真实位置（用户可能已经把它挪到别的盘）。

    读注册表 User Shell Folders 的 My Video —— 这是资源管理器自己认的值，
    比硬拼 %USERPROFILE%\\Videos 靠谱：本机这一项就指到 F:\\Videos。
    """
    try:
        import winreg
        k = winreg.OpenKey(winreg.HKEY_CURRENT_USER,
                           r'Software\Microsoft\Windows\CurrentVersion\Explorer\User Shell Folders')
        try:
            v, _ = winreg.QueryValueEx(k, 'My Video')
        finally:
            k.Close()
        return os.path.expandvars(str(v))
    except Exception:
        return os.path.join(os.path.expanduser('~'), 'Videos')


def _rec_dir():
    """录制保存位置（seq=23 改）：默认放系统的「视频」文件夹，不再塞 AppData。

    2026-12-03 用户定：录出来是给人看的视频文件，就该和其它视频放一起，
    重装/清 AppData 也不该把录像带走。想换地方就在 config.json 写 rec_dir
    （支持 %USERPROFILE% 这类环境变量）；写不出来就退回老位置，录制不能因此失败。
    """
    raw = str(CFG.get('rec_dir') or '').strip()
    if raw:
        d = os.path.expandvars(os.path.expanduser(raw))
    else:
        d = os.path.join(_known_videos_dir(), 'IPTV录制')
    try:
        os.makedirs(d, exist_ok=True)
    except Exception:
        d = _local_dir('录制')
    return d


def _rec_status():
    with _REC_LOCK:
        it = dict(_REC)
    it['secs'] = round(max(0.0, time.time() - it['t0']), 1) if it.get('on') else 0.0
    it['mb'] = round((it.get('bytes') or 0) / 1048576.0, 1)
    it['dir'] = os.path.dirname(it.get('path') or '') or _rec_dir()
    it.pop('stop', None)
    return it


def _rec_start(code, name=''):
    with _REC_LOCK:
        if _REC.get('on'):
            return False, '已经在录了：' + str(_REC.get('name') or _REC.get('code'))
        if not PROV.caps.get('seg'):
            return False, '这条线路不支持录制（没有分片代理）'
        name = name or _name_of(code) or code
        fn = '%s_%s.ts' % (_rec_safe(name), time.strftime('%Y%m%d_%H%M%S'))
        path = os.path.join(_rec_dir(), fn)
        _REC.update({'on': True, 'code': code, 'name': name, 'path': path, 'bytes': 0,
                     'segs': 0, 't0': time.time(), 'err': '', 'stop': False,
                     'max_min': int(CFG.get('rec_max_min') or 180)})
    threading.Thread(target=_rec_worker, args=(code, name, path), daemon=True, name='rec').start()
    log('开始录制：%s -> %s' % (name, path))
    return True, path


def _rec_stop():
    with _REC_LOCK:
        if not _REC.get('on'):
            return False, '现在没在录'
        _REC['stop'] = True
    return True, '正在收尾'


def _rec_worker(code, name, path):
    host = '127.0.0.1:%d' % PORT
    seen = set()
    f = None
    try:
        f = open(path, 'wb')
        while True:
            with _REC_LOCK:
                stop = _REC.get('stop')
                mm = int(_REC.get('max_min') or 0)
                over = bool(mm) and (time.time() - float(_REC.get('t0') or 0)) > mm * 60
            if stop or over:
                break
            try:
                body = PROV.live_variant(code, 0, host)
                body = _drop_newest_segment(_drop_newest_segment(body))
                for u in re.findall(r'/seg\?u=([^"\'\s&]+)', body or ''):
                    if u in seen:
                        continue
                    seen.add(u)
                    try:
                        url, ua = _seg_upstream(u)
                        data, _ct = _seg_full(url, ua)
                    except Exception:
                        continue
                    if not data:
                        continue
                    f.write(data)
                    with _REC_LOCK:
                        _REC['bytes'] = int(_REC.get('bytes') or 0) + len(data)
                        _REC['segs'] = int(_REC.get('segs') or 0) + 1
                f.flush()
            except Exception as e:
                with _REC_LOCK:
                    _REC['err'] = str(e)[:200]
            time.sleep(1.0)
    except Exception as e:
        with _REC_LOCK:
            _REC['err'] = '录制中断：%s' % str(e)[:200]
    finally:
        try:
            if f:
                f.close()
        except Exception:
            pass
        with _REC_LOCK:
            done = dict(_REC)
            _REC.update({'on': False, 'stop': False, 'code': '', 'name': '', 'path': '',
                         'bytes': 0, 'segs': 0, 't0': 0.0})
        log('录制结束：%s（%.1f MB / %d 片）%s' % (done.get('name') or '',
                                              (done.get('bytes') or 0) / 1048576.0,
                                              done.get('segs') or 0, done.get('path') or ''))


_stat_load()
threading.Thread(target=_stat_flush_loop, daemon=True, name='chstat').start()


# ── 本地时移（seq=22）：边播边把分片按顺序落盘，回头就从盘上取 ──
# 为什么自己做而不让播放器拖：mpv 对 HLS 直播只能"暂停",往回拖要自己给历史分片。
# 只给正在看的那一个台开缓冲（多开会白占硬盘），切片原样存 TS，不重编码。
_TS_MIN = max(3, int(CFG.get('timeshift_min') or 30))
_TS_MAX_MB = max(200, int(CFG.get('timeshift_max_mb') or 4000))
_TS_LOCK = threading.Lock()
_TS = {'on': False, 'code': '', 'name': '', 'dir': '', 'items': [], 'bytes': 0,
       'delay': 0, 'paused': False, 'idle': 0.0, 'seq': 0, 'gen': 0}


def _ts_begin(code, name):
    with _TS_LOCK:
        if _TS['on'] and _TS['code'] == code:
            _TS['idle'] = 0.0
            return
        old = _TS['dir']
        gen = int(_TS.get('gen') or 0) + 1
        _TS.update({'on': True, 'code': code, 'name': name or '', 'items': [], 'bytes': 0,
                    'delay': 0, 'paused': False, 'idle': 0.0,
                    'dir': os.path.join(_local_dir('时移'), code), 'gen': gen,
                    'seq': int(time.time()) % 100000})
    if old and os.path.isdir(old):
        shutil.rmtree(old, ignore_errors=True)
    try:
        os.makedirs(_TS['dir'], exist_ok=True)
    except Exception:
        pass
    threading.Thread(target=_ts_worker, args=(code, gen), daemon=True, name='timeshift').start()
    log('时移缓冲开始：%s（留 %d 分钟 / 上限 %d MB）' % (name or code, _TS_MIN, _TS_MAX_MB))


def _ts_worker(code, gen):
    host = '127.0.0.1:%d' % PORT
    seen = set()
    last_new = time.time()
    idx = _TS['seq']
    while True:
        with _TS_LOCK:
            if (not _TS['on']) or _TS['code'] != code or int(_TS.get('gen') or 0) != gen:
                return
        try:
            body = PROV.live_variant(code, 0, host)
            body = _drop_newest_segment(_drop_newest_segment(body))
            for u in re.findall(r'/seg\?u=([^"\'\s&]+)', body or ''):
                if u in seen:
                    continue
                seen.add(u)
                try:
                    # 走共享分片缓存：播放器正在拉的片直接命中/等同一次下载，
                    # 时移不额外多吃一条带宽（2026-12-03 实测：独立再取会和播放抢带宽，缓冲反而掉队）。
                    data, _ct = _seg_ready(u)
                except Exception:
                    continue
                if not data:
                    continue
                idx += 1
                fn = '%d.ts' % idx
                full = os.path.join(_TS['dir'], fn)
                try:
                    with open(full, 'wb') as f:
                        f.write(data)
                except Exception:
                    continue
                with _TS_LOCK:
                    if int(_TS.get('gen') or 0) != gen:
                        return
                    _TS['items'].append({'i': idx, 'f': fn, 't': time.time(), 'n': len(data)})
                    _TS['bytes'] = int(_TS.get('bytes') or 0) + len(data)
                last_new = time.time()
        except Exception:
            pass
        # 掐头：超时长的、超体积的，从最老的删
        drop = []
        with _TS_LOCK:
            now = time.time()
            items = _TS['items']
            while items and (now - items[0]['t']) > _TS_MIN * 60:
                drop.append(items.pop(0))
            total = sum(x['n'] for x in items)
            while items and total > _TS_MAX_MB * 1048576:
                x = items.pop(0)
                total -= x['n']
                drop.append(x)
            _TS['bytes'] = total
            _TS['idle'] = now - last_new
            if _TS['idle'] > 180:
                _TS['on'] = False
                log('时移缓冲结束：%s' % code)
                return
        for x in drop:
            try:
                os.remove(os.path.join(_TS['dir'], x['f']))
            except Exception:
                pass
        time.sleep(0.15)


def _ts_playlist(code, delay):
    """按「晚 delay 秒」拼一份滑动清单：选墙钟上已经过去的分片，序号只增不减。"""
    with _TS_LOCK:
        items = [dict(x) for x in _TS['items']] if _TS['code'] == code else []
    if not items:
        return None
    tgt = time.time() - max(0, delay)
    sel = [x for x in items if x['t'] <= tgt][-4:]
    if len(sel) < 2:
        sel = items[-4:]
    out = ['#EXTM3U', '#EXT-X-VERSION:3', '#EXT-X-TARGETDURATION:4',
           '#EXT-X-MEDIA-SEQUENCE:%d' % sel[0]['i']]
    for x in sel:
        out.append('#EXTINF:%.3f,' % 3.0)
        out.append('/ts/seg/%s/%d.ts' % (code, x['i']))
    return '\n'.join(out) + '\n'


def _ts_back(sec):
    with _TS_LOCK:
        if not _TS['on']:
            return False, '这个台还没开始缓冲，先播起来再后退', None
        code = _TS['code']
        name = _TS['name']
        oldest = (_TS['items'][0]['t'] if _TS['items'] else time.time())
        have = int(max(0, time.time() - oldest))
        if have < 6:
            return False, '刚开播，缓冲还不够（%d 秒）' % have, None
        _TS['delay'] = min(int(_TS.get('delay') or 0) + int(sec), have)
        d = int(_TS['delay'])
    return True, '已后退 %d 秒（共晚 %d 秒，可用 %d 秒）' % (int(sec), d, have), \
        {'path': '/ts/%s.m3u8?d=%d' % (code, d), 'title': name, 'delay': d}


def _ts_live():
    with _TS_LOCK:
        if not _TS['code']:
            return False, '还没选台', None
        code = _TS['code']
        name = _TS['name']
        _TS['delay'] = 0
    return True, '已回到直播', {'path': '/ch/%s/v.m3u8' % code, 'title': name, 'delay': 0}


def _ts_pause(on=None):
    with _TS_LOCK:
        cur = bool(_TS.get('paused'))
        want = (not cur) if on is None else bool(on)
    ok = _mpv_pipe_cmd({'command': ['set_property', 'pause', 'yes' if want else 'no']})
    if not ok:
        return False, '播放器没响应（可能没在播）', None
    with _TS_LOCK:
        _TS['paused'] = want
    return True, ('已暂停' if want else '继续播放'), {'paused': want}


def _unwrap_segments(body):
    """把清单里的 /seg?u=<b64> 换回运营商原始地址（seq=13 直连模式用）。
    参考 akiralereal/iptv 的「标准版」：服务器只给清单，分片让播放器直连 CDN。
    我们这一路实测：走本机代转 3 MB 一片要 2.6 秒、首帧 8~10 秒；
    直连运营商同样的片首帧 0.5 秒，播放器还能自己并行预取。"""
    out = []
    for line in (body or '').splitlines():
        s = line.strip()
        if s.startswith('http') and '/seg?u=' in s:
            m = re.search(r'/seg\?u=([^&\s]+)', s)
            try:
                url, _ua = _seg_upstream(m.group(1))
                if url.startswith('http'):
                    out.append(url)
                    continue
            except Exception:
                pass
        out.append(line)
    return '\n'.join(out) + ('\n' if body else '')


def _as_direct(u):
    """播放器要的地址换成直连清单（只对支持分片代理的线路、只对 mpv 系）。

    seq=21（2026-12-03）改了默认值：
      · config.json 不写 direct 时**默认走本机代转**（边下边发 + 并发预取）；
      · 想回老行为就显式写 "direct": true。
    理由（实测，不是偏好）：运营商按单连接限速 1.5 MB/s（≈12 Mbps），
      普通高清 7.2 Mbps 刚好卡在边缘、4K 40 Mbps 根本喂不动；
      多连接并发实测 5～8 MB/s，4K 才跑得起来。
    代转首帧反而更快（边下边发 0.9 秒 vs 直连 0.77 秒，差 0.1 秒可以忽略）。
    """
    if os.environ.get('IPTV_DIRECT', '1') == '0' or CFG.get('direct') is not True:
        return None
    m = re.match(r'^https?://[^/]+/ch/([A-Za-z0-9_\-]+)/v\.m3u8(?:\?i=(\d+))?', u or '')
    if not m or not PROV.caps.get('seg'):
        return None
    return 'http://127.0.0.1:%d/ch/%s/d.m3u8?i=%s' % (PORT, m.group(1), m.group(2) or '0')


def _as_live_ts(u):
    """把 /ch/<code>/v.m3u8 换成一条连续的 TS 流地址（seq=13）。
    公网那条「不卡」的源就是一条一直推的流；HLS 分片每条都要等「片写完 + 请求一次」，
    实测首帧 9.2 秒 vs 连续流 0.6 秒。只对 mpv 系用，别的播放器照旧喂清单。"""
    if os.environ.get('IPTV_LIVE_TS', '1') == '0':
        return None
    m = re.match(r'^https?://[^/]+/ch/([A-Za-z0-9_\-]+)/v\.m3u8(?:\?i=(\d+))?', u or '')
    if not m or not PROV.caps.get('seg'):
        return None
    return 'http://127.0.0.1:%d/live/%s.ts?i=%s' % (PORT, m.group(1), m.group(2) or '0')


def _wait_alive(p, secs=2.0):
    """等播放器进程起来（原来死等 1.3 秒，机器快时纯浪费）。活着立刻返回。"""
    t0 = time.time()
    while time.time() - t0 < secs:
        if p.poll() is not None:
            return False          # 已经退出了，说明参数不对
        time.sleep(0.15)
        if p.poll() is None and time.time() - t0 >= 0.45:
            return True
    return p.poll() is None


def _first_frame_wait(pid, t0, limit=40.0):
    """等这个播放器真出画面（IPC 的 time-pos 动起来），返回秒数；等不到返回 -1。"""
    while time.time() - t0 < limit:
        if _mpv.get('pid') != pid:
            return -1             # 期间又换台了，这次不算
        try:
            tp = _mpv_get_prop('time-pos')
        except Exception:
            tp = None
        if tp and tp > 0.05:
            return time.time() - t0
        time.sleep(0.2)
    return -1


def _play_async(u, t, t0):
    """seq=14：后台起播放器，不阻塞界面；顺手把每段耗时记进日志。"""
    url = 'http://127.0.0.1:%d%s' % (PORT, u)
    if re.match(r'^/ch/[A-Za-z0-9_\-]+/v\.m3u8', u or ''):
        _ts_begin(_code_of(u), t or '')
    try:
        ok, err = mpv_play(url, t)
    except Exception as e:
        ok, err = False, str(e)
    _report.breadcrumb('play:ok' if ok else 'play:fail', ok)
    if not ok:
        _stat_bump(_code_of(u), False, None, t or '')
        _rlog_error('播放失败', 片名=t or '', 地址=u, 原因=err or '播放器没起来')
        _maybe_report('播放失败')
        return
    t_start = time.time() - t0
    pid = _mpv.get('pid')
    log('交给 MPV：%s %s（启动 %.1f 秒）' % (t or u, u, t_start))
    ff = _first_frame_wait(pid, t0)
    code_u = _code_of(u)
    if ff > 0:
        _stat_bump(code_u, True, ff, t or '')
        log('换台耗时：%s 出画面 %.1f 秒（其中起播放器 %.1f 秒）' % (t or u, ff, t_start))
        _rlog_log('换台耗时', 台名=t or '', 总耗时=round(ff, 1), 起播放器=round(t_start, 1))
    else:
        _stat_bump(code_u, False, None, t or '')
        log('换台耗时：%s 40 秒内没测到画面（起播放器 %.1f 秒）' % (t or u, t_start))
    _watch_play(pid, t, u, t0)


def mpv_play(url, title=''):
    # 2026-12-15：界面/config 里照旧认用户选的 Yaoplayer.exe，只在实际启动时跳过外层启动器
    # （启动器冷启动 52 秒；同目录 core-builds\current\Yaoplayer.exe 是真内核，1.3 秒出窗口）。
    # 注意：内核自己目录里没有 portable_config，直接起会「窗口一闪/黑屏」（实测 6 秒内退出、
    # IPC 都连不上）；必须把外层那套配置目录用 --config-dir 指过去，才是 gpu-next 正常出画面。
    _chosen = player_path()
    exe = _unwrap_launcher(_chosen)
    _extra = []
    if exe and _chosen and os.path.normcase(exe) != os.path.normcase(_chosen):
        _cfg = os.path.join(os.path.dirname(_chosen), 'portable_config')
        if os.path.isdir(_cfg):
            _extra = ['--config-dir=' + _cfg]
    if not exe:
        return False, ('没找到本机播放器：装一个 mpv 或 VLC（推荐 VLC，官网直装），'
                       '或把任意播放器 exe 的完整路径填进 config.json 的 mpv 列表')
    kind = _player_kind(exe)
    if kind == 'system':
        return _play_with_system(url, title)
    # 4K 降负只对 mpv 系（含 Yaoplayer 套壳）生效：VLC / PotPlayer 不认这些参数，绝不带。
    lowcost = bool(kind == 'mpv' and _is_4k_title(title))
    with _mpv_lock:
        try:
            # 不管哪种播放器，都只留一个窗口：能复用的复用，不能复用的先关自己那个
            src = _title_playlist(url, title) if title else url
            if kind == 'mpv':
                src = _as_direct(url) or src
                # seq=14（2026-12-03）：普通台和 4K 台合并到**同一个窗口**，参数改走运行时。
                # 以前 4K/普通两套命令行参数，只能关旧窗口重开，实测重开要 3 秒（用户体感 10 秒）；
                # mpv 的 options/* 运行时能读能写，于是先记下用户播放器原来的值，进 4K 套轻量参数，
                # 回普通台再原样还原，全程 loadfile 换台（实测 0.2~0.3 秒）。
                if _ours_alive():
                    log('诊断：播放器在（pid=%s），尝试运行时切参数' % _mpv.get('pid'))
                else:
                    log('诊断：播放器不在（pid=%s）→ 重开' % _mpv.get('pid'))
                # 只探一次活（tasklist 一次约 0.2 秒，探两次既慢又可能前后不一致）
                _alive = _ours_alive()
                _owner = _pipe_pid() if _alive else None
                _mine = _mpv.get('core') or _mpv.get('pid')
                if _alive and _owner and _mine and _owner != _mine:
                    # 2026-12-03 实测：Yaoplayer 是「壳 + 内核」两个进程，壳的 pid 和管道的
                    # pid 天生不同。所以只和记下来的**内核** pid 比；真不是同一个才认定被
                    # 别的残留窗口占着（以前测试/崩溃留下的内核没退）。
                    log('诊断：管道属于另一个播放器（%s≠%s），先清掉它' % (_owner, _mpv.get('pid')))
                    try:
                        subprocess.run(['C:\\Windows\\System32\\taskkill.exe', '/PID', str(_owner),
                                        '/T', '/F'], capture_output=True, timeout=10,
                                       creationflags=0x08000000)
                    except Exception:
                        pass
                    _alive = False
                    _mpv['pid'] = 0
                # 换台要动的只有「普通 / 4K 两套参数」：换片前先记下用户老频道那套值，
                # 换片**之后**再套（顺序反了会被用户配置里的条件组覆盖，实测踩过）。
                # seq=21（2026-12-03，用户实测第二轮）：4K ↔ 4K 之间也会出色斑。
                # 只要涉及 4K（进 4K、出 4K、4K 换 4K），一律重开窗口 ——
                # 复用窗口时 GPU 管线/解码器没被彻底重建，色斑就留在画面上；
                # 普通台之间仍然 loadfile 复用（那才是换台最快的那条路）。
                _same = not _alive or (not lowcost and not _mpv.get('lowcost'))
                _snap_ok = True
                if _alive and not _same and lowcost:
                    _snap_ok = _snapshot_profile()
                    if not _snap_ok:
                        log('诊断：读不到用户原参数 → 重开')
                # seq=21（2026-12-03）：普通台 ↔ 4K 台 之间不复用窗口，直接重开。
                # 用户实测：4K 切普通台后屏幕带一片色斑（GPU 管线/解码器状态没清干净），
                # 复用窗口 + 运行时改参数改不掉这个；重开一次多 1.7 秒，但画面绝对干净。
                # 普通台之间仍然是 loadfile 复用（那才是换台最快的那条路）。
                if _alive and _same and _mpv_pipe_cmd({'command': ['loadfile', src or url]}):
                    if not _same:
                        _wait_new_file(lowcost, 2.0)
                        if not _switch_profile(lowcost):
                            log('诊断：这套参数运行时不认 → 重开')
                            _kill_ours()
                            _MPV_SNAP.clear()
                        else:
                            if title:
                                _mpv_pipe_cmd({'command': ['set_property', 'title', title]})
                            _mpv['url'] = url
                            _mpv['lowcost'] = lowcost
                            _watch_quality(_mpv.get('pid'), title, kind)   # 换台重开一轮流畅度采样
                            if lowcost:
                                # 进 4K 后再加固一次：新片加载时条件组会再算，参数会被冲回去
                                threading.Thread(target=_enforce_light, daemon=True).start()
                                _start_light_guard()
                            return True, ''
                    else:
                        if title:
                            _mpv_pipe_cmd({'command': ['set_property', 'title', title]})
                        _mpv['url'] = url
                        _watch_quality(_mpv.get('pid'), title, kind)
                        return True, ''
                _kill_ours()
                _MPV_SNAP.clear()
                args = [src or url, '--force-window=yes', '--keep-open=yes',
                        '--input-ipc-server=' + CFG['mpv_pipe'], '--no-terminal']
                if _extra:
                    args.extend(_extra)     # 内核直起时补上外层播放器的配置目录（不然黑屏）
                if title:
                    args.append('--title=' + title)
                if lowcost:
                    # 冷启动直接开在 4K 台：走 seq=13 已验证的那套命令行参数（vo=gpu + 轻量档），
                    # 别让新窗口先用 Yaoplayer 重型默认跑几秒再改（那样开头就是卡的）。
                    # 这样起的窗口没记下用户原参数，之后切回普通台会重开一次把配置拿回来。
                    args.extend(_LOWCOST_ARGS)
                else:
                    # seq=9：普通台改「按显示器时钟走、落后就丢帧」。
                    # 实测同一份录下来的 5 片做 A/B（20 秒窗口，都是静音）：
                    #   默认(audio)      0.1s 步长 127 次、0.2s 碎步 12 次
                    #   display-vdrop    0.1s 步长 135 次、0.2s 碎步 2 次
                    # 运营商分片每段都带 DISCONTINUITY、时间戳断，默认同步会被音频时钟
                    # 反复纠正，碎步就是用户说的「不跟电视一样顺」；丢帧式同步把碎步抹平。
                    # 2026-12-02 实测：加 --cache-pause-initial 反而更糟（开头出现 2 秒停顿、
                    # 首帧从 3.0 秒拖到 3.3~5.9 秒），故不加，只保留同步方式。
                    # seq=18（2026-12-03，照开源社区做法改）：
                    #   ① 运营商的高清台大量是 1080i50（隔行），mpv 默认不反交错 → 出来的就是
                    #      「25 帧一串一顿」，用户说「不像电视」。社区（ynoTV / mpv 配置库）一致用
                    #      deinterlace=auto，隔行片子自动上 bwdif → 变 50 帧逐行，才是电视那种顺。
                    #   ② 同步从 display-vdrop 换成 display-resample：vdrop 是「不够就丢帧」，
                    #      25 帧喂 60Hz 显示器本身就有 2.4 个刷新周期的不均匀节拍（抖）；
                    #      display-resample 按显示器时钟重采样，节拍均匀，社区公认最顺。
                    #   ③ 2026-12-03 实测（CCTV-1，真机）：硬件零拷贝解码（d3d11va）+ 1080i50 时
                    #      播放器根本顶不到 50 帧（estimated-vf-fps 33、每秒丢 11 帧），换成
                    #      hwdec=auto-copy 后立刻 50.0 帧、丢帧 1 且不再增长 —— 这就是「卡」的根。
                    #      拷贝式解码多一次回拷，但 1080p 完全吃得住，换来电视一样的 50 帧。
                    args.extend(['--video-sync=display-resample', '--deinterlace=yes',
                                 '--hwdec=auto-copy',
                                 # ④ 口号是「像看电视一样流畅」，流畅优先于清晰度：
                                 #    普通台统一用中档缩放（spline36 仍是高质量档），色度双线性、
                                 #    关去色带，把算力全留给 50 帧反交错输出。实测 50.0 帧、0 丢帧。
                                 '--scale=spline36', '--cscale=bilinear', '--dscale=bilinear',
                                 '--deband=no'])
                    # seq=12：普通台也给一点缓冲（原来只有 4K 给）。上游偶尔要等半片写完
                    # （外壳会把片拿全再发，最多等 1~2 秒），缓冲不够就会顶到播放头上。
                    args.extend(['--cache=yes', '--cache-secs=15',
                                 '--demuxer-readahead-secs=10', '--demuxer-max-bytes=128MiB'])
                if os.environ.get('IPTV_MUTE') == '1':
                    # 快检 / 演练专用：窗口照起（能证明画面出来），但一点声音都不出
                    args.append('--mute=yes')
                p = _spawn(exe, [exe] + args)
                _mpv['lowcost'] = lowcost
                alive = _wait_alive(p, 2.4)
                _remember_core()
                # 2026-12-03：4K 用 Vulkan 呈现治全屏黑斑；万一这台机器没有 Vulkan
                # （进程直接退出），把这一条去掉再开一次，别让 4K 变成播不出来。
                if p.poll() is not None and lowcost and '--gpu-api=vulkan' in args:
                    log('4K 播放器没接住 Vulkan，退 d3d11 再开一次（全屏可能仍有黑斑）')
                    _rlog_log('播放器降级', 级别='WARN', 台名=title or '',
                              原因='本机播放器不支持 Vulkan 呈现，已退回 d3d11（4K 全屏可能有黑斑）')
                    args = [a for a in args if a != '--gpu-api=vulkan']
                    p = _spawn(exe, [exe] + args)
                    _wait_alive(p, 2.4)
                    _remember_core()
                if p.poll() is not None:
                    # 2026-12-02：以前这里直接「只喂清单」裸开，等于参数全丢、还静默不报，
                    # 4K 台就是这么糊+卡了整整一版（--dither=yes 非法值把播放器顶掉）。
                    # 现在退一套「最小但一定合法」的参数，并记进诊断，别再无声降级。
                    log('播放器不吃降负参数（4K=%s），退安全最小集' % lowcost)
                    _rlog_log('播放器降级', 级别='WARN', 台名=title or '',
                              原因='参数被播放器拒绝，已退安全最小集（%s）' % (args[-6:] if lowcost else ''))
                    safe = [src or url, '--force-window=yes', '--keep-open=yes',
                            '--input-ipc-server=' + CFG['mpv_pipe'], '--no-terminal',
                            '--vo=gpu', '--hwdec=d3d11va-copy', '--cache=yes',
                            '--demuxer-readahead-secs=20', '--demuxer-max-bytes=256MiB',
                            '--scale=spline36', '--dscale=spline36', '--tone-mapping=bt.2390']
                    if _extra:
                        safe.extend(_extra)
                    if title:
                        safe.append('--title=' + title)
                    if os.environ.get('IPTV_MUTE') == '1':
                        safe.append('--mute=yes')
                    p = _spawn(exe, [exe] + safe)
                    _wait_alive(p, 2.4)
                    _remember_core()
                    if p.poll() is None:
                        _watch_quality(p.pid, title, kind)
                else:
                    _watch_quality(p.pid, title, kind)
                    if lowcost:
                        # 命令行这套就是轻量档，但**没记下用户原参数**，标记一下：
                        # 切回普通台时好老实重开一次（_switch_profile 会返回 False）
                        _MPV_SNAP.clear()
                        _mpv['lowcost'] = True
                        # seq=17：命令行参数挡不住用户 mpv.conf 里的 profile-cond —— 片子一加载，
                        # 条件组就把 scale 冲回 lanczos（实测 4K 每秒丢 27 帧就是这么来的）。
                        # 所以画面出来后再用 IPC 硬改一遍并回读校验。
                        threading.Thread(target=_enforce_light, daemon=True).start()
                        _start_light_guard()
            else:
                # VLC / PotPlayer 等：先关掉自己上次开的，再开新的，永远只一个（无 IPC，不采样）
                _kill_ours()
                _kill_stray()
                _spawn(exe, [exe, src or url])
            _mpv['url'] = url if kind == 'mpv' else ''
            if kind != 'mpv':
                with _QLOCK:
                    _QUALITY.update(last=None, samples=0, title='', kind=kind, gen=int(_QUALITY.get('gen') or 0) + 1)
            return True, ''
        except Exception as e:
            return False, str(e)


# ---------------------------------------------------------------- 全量可播性巡检（2026-11-30）
# 用户定：「诊断的信息包括所有可以播放的视频都需要诊断」。
# 三层覆盖，规模决定做法（本机实测：124 个直播台 + 24627 个点播）：
#   ① 直播：124 台全量，后台低并发只探清单头，不拉分片，不碰用户播放器；
#   ② 点播：24627 部不能逐条签名（会打爆运营商接口、触发风控让全部台签址失效），
#           改为「用户点播时实时 vod_check（已有）+ 后台分散抽样巡检」；
#   ③ 实时播放质量：当前播的那一个，mpv IPC 采样（见上）。
# 巡检结果落 _HEALTH 缓存，/api/health 与 /api/diag 只读缓存，绝不阻塞页面、绝不打爆源站。
_HEALTH = {
    'live': {'total': 0, 'checked': 0, 'ok': 0, 'bad': [], 'at': 0.0, 'running': False},
    'vod': {'total': 0, 'checked': 0, 'ok': 0, 'bad': [], 'at': 0.0, 'running': False},
}
_HEALTH_LOCK = threading.Lock()
_HEALTH_INTERVAL = 1800.0        # 30 分钟一轮
_HEALTH_LIVE_GAP = 0.12          # 每台之间歇一下，低并发不冲击运营商
_HEALTH_VOD_SAMPLE = 12          # 每轮点播抽样数（分散取样，绝不是全量签名）


def _health_probe_live(code):
    """探一个直播台能不能签出清单。只 GET m3u8 头，不还分片。
    True=能签出清单；False=签址/清单坏了。判不出来一律 True，不误杀。"""
    try:
        body = PROV.live_playlist(str(code), '127.0.0.1')
        if isinstance(body, tuple):           # 有些适配器返回 (text, count)
            body = body[0]
        text = body.decode('utf-8', 'ignore') if isinstance(body, bytes) else str(body or '')
        # #EXTM3U 且里面有 http 地址（分片或子清单）就算能签出；空/报错算坏
        if '#EXTM3U' in text and 'http' in text:
            return True, ''
        return False, ('签址返回空清单' if text.strip() else '没拿到清单')
    except Exception:
        # 运营商偶发抖动不算坏台（判不出来当能播），只有明确空清单才记坏
        return True, ''


def _health_probe_vod(item):
    """复用现成的 vod_check（DRM + 编码检测，判不出来当能放，不误杀）。"""
    try:
        r = vod_check(str(item.get('pid', '')), str(item.get('cid', '')))
        if isinstance(r, dict) and r.get('ok') is False:
            return False, (r.get('code') or '问题') + ':' + (r.get('msg') or '')[:80]
        return True, ''
    except Exception:
        return True, ''     # 探不出来不当坏片


def _health_run():
    """后台巡检一轮（低并发、可中断）。直播全量 + 点播抽样。"""
    with _HEALTH_LOCK:
        if _HEALTH['live']['running']:
            return
        _HEALTH['live']['running'] = True

    # ① 直播全量
    chans = list(_cache['ch'] or [])
    live_res = {'total': len(chans), 'checked': 0, 'ok': 0, 'bad': [], 'at': time.time(), 'running': True}
    with _HEALTH_LOCK:
        _HEALTH['live'] = live_res
    for c in chans:
        good, why = _health_probe_live(c.get('code'))
        with _HEALTH_LOCK:
            live_res['checked'] += 1
            if good:
                live_res['ok'] += 1
            else:
                live_res['bad'].append({'name': c.get('name') or c.get('code'), 'why': why})
        time.sleep(_HEALTH_LIVE_GAP)
    with _HEALTH_LOCK:
        live_res['running'] = False
        live_res['at'] = time.time()

    # ② 点播抽样（分散取，绝不逐条签名全部 24627 部）
    if PROV.caps.get('vod'):
        with _HEALTH_LOCK:
            _HEALTH['vod']['running'] = True
        items = []
        try:
            st, body, _ = _http_get_cached_vod_items()   # 复用列表接口，拿一批样本
            items = body or []
        except Exception:
            items = []
        total = 0
        try:
            meta = PROV.vod_meta()
            total = int((meta or {}).get('total') or 0)
        except Exception:
            pass
        vod_res = {'total': total, 'checked': 0, 'ok': 0, 'bad': [], 'at': time.time(), 'running': True}
        with _HEALTH_LOCK:
            _HEALTH['vod'] = vod_res
        for it in items[:_HEALTH_VOD_SAMPLE]:
            good, why = _health_probe_vod(it)
            with _HEALTH_LOCK:
                vod_res['checked'] += 1
                if good:
                    vod_res['ok'] += 1
                else:
                    vod_res['bad'].append({'name': str(it.get('name') or '')[:40], 'why': why})
            time.sleep(_HEALTH_LIVE_GAP)
        with _HEALTH_LOCK:
            vod_res['running'] = False
            vod_res['at'] = time.time()


def _http_get_cached_vod_items():
    """从点播片库取一批分散样本（limit=样本数），给巡检用，不影响页面。"""
    try:
        got = PROV.vod_items(limit=_HEALTH_VOD_SAMPLE * 3)
        rows = got[1] if isinstance(got, tuple) and len(got) > 1 else (got or [])
        if isinstance(rows, dict):                 # 兜住返回 {"items": [...]} 的适配器
            rows = rows.get('items') or []
        rows = list(rows or [])
        # 均匀取样：跨整个列表等间隔挑，不集中在一类
        if len(rows) > _HEALTH_VOD_SAMPLE:
            step = len(rows) // _HEALTH_VOD_SAMPLE
            rows = rows[::step][:_HEALTH_VOD_SAMPLE]
        return 200, rows, ''
    except Exception:
        return 0, [], ''


def _health_loop():
    """启动后先跑一轮，之后每 30 分钟一轮。"""
    while True:
        try:
            _health_run()
        except Exception:
            with _HEALTH_LOCK:
                _HEALTH['live']['running'] = False
                _HEALTH['vod']['running'] = False
        time.sleep(_HEALTH_INTERVAL)


def health_snapshot():
    """给 /api/health 和 /api/diag 的只读快照（加锁拷贝，不阻塞）。"""
    with _HEALTH_LOCK:
        return {
            'live': {**_HEALTH['live'], 'bad': list(_HEALTH['live']['bad'][:20])},
            'vod': {**_HEALTH['vod'], 'bad': list(_HEALTH['vod']['bad'][:20])},
            '说明': ('直播全量巡检；点播 %d 部不能逐条签名（会打爆运营商接口），'
                     '采用用户点播时实时检查 + 后台分散抽样；实时流畅度只覆盖当前播放的那一个。'
                     % int(_HEALTH['vod']['total'] or 0)),
        }


# --------------------------------------------------------- 诊断自述（先说我干什么，再报哪一环）
# 2026-11-29 用户定：诊断要以「这程序主要是干什么的」为切入点，别一上来堆报错。
# 智能体调 /api/diag 先看到 what + 分环节 checks，就知道是线路坏了、节目单没了、
# 播放器没装，还是片子真放不出来；errors 只是其中一块。
DIAG_WHAT = ('IPTV外壳：把频道整理成台表+节目单、点播做成海报墙，把地址交给本机播放器。'
             '诊断不挑播放器——探的是视频源本身，mpv / VLC / PotPlayer / 盒子都用同一套结论：'
             '① 诊断任意地址 /api/diagnose?u=<地址>（清单→DRM→编码→分片可达，给维修建议）；'
             '② 所有能播视频健康总览 /api/health（直播全量 + 点播抽样）；'
             '③ 流畅度采样只是 mpv 系的附加项（掉帧/帧率/缓冲），别的播放器没有这项，但不影响①②；'
             '④ 诊断报「可自修」时调 /api/autofix 重签地址+刷新节目单并自证（纯本地、不碰播放器配置）；'
             '⑤ 错误上报默认开启（只发脱敏的错误类型/版本/线路/天级时间到共享库，不发地址/路径/片名/IP），放 错误上报.local.json 设 启用=false 即可关闭。')


def _play_fail_stats():
    """从错误摘要里挑出「播放失败」，算条数与最近几条（诊断第一眼要看的就是这个）"""
    items, hit = [], []
    try:
        p = _rlog_summary(CACHE_DIR)
        if p and os.path.isfile(p):
            with open(p, encoding='utf-8') as f:
                items = json.load(f) or []
    except Exception:
        items = []
    if isinstance(items, dict):
        items = items.get('errors') or items.get('items') or []
    for it in items if isinstance(items, list) else []:
        if '播放失败' in (it.get('event') or ''):
            hit.append({'msg': (it.get('msg') or '')[:160], 'count': int(it.get('count') or 1),
                        'last': it.get('last') or ''})
    total = sum(h['count'] for h in hit) if hit else 0
    return total, hit[:5]


def build_diag():
    checks = []

    def chk(ok, name, detail=''):
        checks.append({'ok': bool(ok), 'name': name, 'detail': str(detail)[:200]})

    # ① 线路 + 频道表（没台表 = 外壳是空壳）
    chs = _cache['ch'] or []
    named = [c for c in chs if c.get('name') and not re.fullmatch(r'\d{12,}', c['name'])]
    chk(bool(chs), '频道表', '%d 台，名字正常 %d 台' % (len(chs), len(named)))
    if not chs:
        chk(False, '取频道', _cache.get('err') or '还没取到（看 tail 的「取频道失败」）')
    # ② 节目单
    if PROV.caps.get('epg'):
        chk(bool(_cache['epg']), '节目单', '%d 台有节目单' % len(_cache['epg'] or {}))
    # ③ 点播
    chk(True, '点播', '有（海报墙 / 详情 / 集数）' if PROV.caps.get('vod') else '这条线路没有点播')
    # ④ 签址凭证（IPTV 独有的一环，坏了所有台都打不开）
    te = ''
    try:
        te = PROV.token_error() or ''
    except Exception:
        te = ''
    chk(not te, '签址凭证', te[:120] or '正常')
    # ⑤ 播放器
    exe = player_path()
    chk(bool(exe), '本机播放器',
        ('%s（%s）' % (_player_label(exe), _player_kind(exe))) if exe else '没找到 mpv / VLC / PotPlayer')
    chk(True, '播放窗口', ('开着，正在放 %s' % _mpv.get('url')) if _ours_alive() else '当前没开')
    # ⑥ 播放失败（真放不出来的记账）
    total, recent = _play_fail_stats()
    chk(True, '播放失败记录', ('%d 次，最近：%s' % (total, recent[0]['msg'][:100])) if recent
        else '暂时没有（真放不出来才会记）')
    # ⑥-b 播放流畅度（2026-11-30 新增：卡不卡的真实证据）
    with _QLOCK:
        q = dict(_QUALITY.get('last') or {})
        q_kind = _QUALITY.get('kind', '')
        q_samples = int(_QUALITY.get('samples') or 0)
        q_title = _QUALITY.get('title', '')
    if not q:
        if q_kind and q_kind != 'mpv':
            chk(True, '流畅度(仅mpv附加)',
                '当前是 %s，无 IPC，不采流畅度；源健康照查 /api/diagnose，不受影响' % q_kind)
        elif not _ours_alive():
            chk(True, '流畅度(仅mpv附加)', '当前没在放，mpv 起播 4 秒后才采；源健康随时可查')
        else:
            chk(True, '流畅度(仅mpv附加)', 'mpv 已开，等待首帧后采样（附加项，非诊断主体）')
    else:
        stall_txt = '卡' if q.get('stalled') else '流畅'
        detail = ('%s · %s · 丢帧+%s · 帧率%s/%s(%.0f%%) · 缓冲%s%% · %s · %s %s'
                  % (stall_txt, q_title[:14], int(q.get('drop_delta') or 0),
                     q.get('vfps'), q.get('cfps'), 100 * _as_num(q.get('fps_ratio')),
                     q.get('cache'), q.get('hwdec') or '?', q.get('res') or '?',
                     q.get('codec', '')[:24]))
        chk(True, '流畅度(仅mpv附加)', detail)
    # ⑦ 全量可播性（所有能播放的视频：直播全量 + 点播抽样，2026-11-30 新增）
    hs = health_snapshot()
    lv, vd = hs['live'], hs['vod']
    if lv['running'] or not lv['checked']:
        chk(True, '全量可播性', '后台巡检中（直播 %d 台）…稍后读 /api/health' % lv['total'])
    else:
        lv_bad = len(lv['bad'])
        detail = ('直播 %d/%d 能播' % (lv['ok'], lv['checked'])
                  + ('，%d 台坏：%s' % (lv_bad, '、'.join(x['name'] for x in lv['bad'][:3]))
                     if lv_bad else '（全好）'))
        if PROV.caps.get('vod'):
            detail += '；点播抽样 %d/%d 能播' % (vd['ok'], vd['checked'])
        chk(lv_bad == 0, '全量可播性', detail)
    # ⑧ 缓存新鲜度（台表/节目单多久没换新）
    chk(True, '缓存', '台表 %d 秒前 / 节目单 %d 秒前' % (int(time.time() - _cache['ch_at']),
                                                     int(time.time() - _cache['epg_at'])))
    bad = [c for c in checks if not c['ok']]
    return {
        'app': 'IPTV外壳',
        'build': BUILD_ID,
        'what': DIAG_WHAT,
        'line': PROV.name,
        'port': PORT,
        'pid': os.getpid(),
        'caps': PROV.caps,
        'checks': checks,
        'verdict': ('能用' if not bad else '有问题：' + '、'.join(c['name'] for c in bad)),
        'play_fail_total': total,
        'play_fail_recent': recent,
        'play_quality': ({'状态': '卡' if q.get('stalled') else '流畅', **q} if q else
                         {'状态': '未采样', '播放器': q_kind, '样本数': q_samples}),
        'health': hs,
    }


# --------------------------------------------------------- 播放可用性检查（DRM / 非标编码）
# 2026-11-23 用户报「这两部电视剧不显示画面、会跳集、快进不了」：实测是片源带版权加密
# （#EXT-X-KEY:METHOD=AES-128 / KEYFORMAT="copyrightDRM"）或源站用了非标准 H.264（SPS 非法）。
# 播放器拿到放不了，会黑屏跑到头再自动跳下一集，看着就像「跳集 + 快进不了」。
# 这里在交给播放器之前先判一次：放不了就直接回原因，绝不起黑屏窗口。
_DRM_KEY = re.compile(r'#EXT-X-KEY[^\r\n]*METHOD=(?!NONE)', re.I)
_bad_cache = {}
_bad_lock = threading.Lock()
BAD_TTL = 900


def _plain_seconds(text):
    """算第一个加密段之前有多少秒明文：DRM 片常常开头几段是明文，
    播到加密段才黑屏。提示里带这个秒数，才不会把「开头能放」的片子说成「整部放不了」。"""
    plain, enc, last = 0.0, False, 0.0
    for line in (text or '').splitlines():
        line = line.strip()
        if not line:
            continue
        if line.startswith('#EXT-X-KEY'):
            m = re.search(r'METHOD=([A-Za-z0-9\-]+)', line, re.I)
            if m and (m.group(1) or '').upper() != 'NONE':
                enc = True
            continue
        if line.startswith('#EXTINF'):
            m = re.search(r'#EXTINF:([0-9.]+)', line)
            last = float(m.group(1)) if m else 0.0
            continue
        if line.startswith('#'):
            continue
        if not enc:
            plain += last
    return plain


def vod_check(pid, cid):
    key = (str(pid), str(cid))
    with _bad_lock:
        ent = _bad_cache.get(key)
        if ent and time.time() - ent['at'] < BAD_TTL:
            return ent['res']
    res = None
    # 注意：要问线路适配器模块本身（PROV.mod），外壳的 Provider 包装类只转发固定几个函数
    f = getattr(getattr(PROV, 'mod', None), 'vod_check', None)
    if callable(f):
        try:
            got = f(str(pid), str(cid))
            if isinstance(got, dict):
                res = got
        except Exception as e:
            log('播放检查失败 %s/%s: %s' % (pid, cid, e))
    if res is None:
        try:
            body, _n = PROV.vod_playlist(str(pid), str(cid), '127.0.0.1')
            if _DRM_KEY.search(body or '') or 'KEYFORMAT="copyrightDRM"' in (body or ''):
                plain = _plain_seconds(body)
                if plain >= 5:
                    msg = ('只有开头约 %d 秒能放，之后是版权方加密（DRM），播放器到那里就会黑屏、跳集；'
                           '想看全片请到官方 App / 机顶盒。' % int(plain))
                else:
                    msg = '这部片的源站带版权加密（DRM），本机播放器解不了，不是外壳的问题。'
                res = {'ok': False, 'code': 'drm', 'msg': msg}
        except Exception:
            res = None
    if res is None:
        res = {'ok': True, 'code': '', 'msg': ''}
    with _bad_lock:
        _bad_cache[key] = {'at': time.time(), 'res': res}
        while len(_bad_cache) > 300:
            _bad_cache.pop(next(iter(_bad_cache)))
    return res


def diagnose_source(u, host='127.0.0.1'):
    """统一「诊断维修口」：只探测视频源，跟用户拿什么播放器播完全无关（2026-11-30 用户定）。
    任何人、任何播放器（mpv / VLC / PotPlayer / 盒子）都能用这个结论。
    检查链：地址合法性 → 签出清单 → DRM/加密 → 首分片可达 → 分辨率/帧率/4K 负载提示。
    返回 dict：{ok, 结论, 问题, 建议, 源信息}，全是人话。判不出来一律往「能播」靠，不误杀。"""
    import urllib.error
    out = {'ok': True, '结论': '能播', '问题': [], '建议': [], '源信息': {},
           '可自修': False, '自修动作': ''}
    info = out['源信息']
    body = ''
    kind = 'unknown'

    def add_bad(problem, advice):
        out['ok'] = False
        out['结论'] = '可能放不了'
        out['问题'].append(problem)
        out['建议'].append(advice)
        # 2026-11-30 用户定「诊断接口要记录错误信息」：探到的真问题落进错误摘要，
        # 下次 /api/diag 能看到；只在真判坏时记 WARN，高码率等建议类不记（不污染）。
        try:
            _rlog_log('诊断源异常', 级别='WARN', 地址=u[:120], 类型=kind, 原因=str(problem)[:200])
            _maybe_report('诊断源异常')   # opt-in 时上报（脱敏后只发类型，不发地址）
        except Exception:
            pass

    try:
        m = re.match(r'^/ch/([A-Za-z0-9_\-]+)\.m3u8$', u)
        if m:
            kind = 'live'
            got = PROV.live_playlist(m.group(1), host)
            body = got[0] if isinstance(got, tuple) else got
            info['台'] = m.group(1)
        else:
            tgt = play_target(u)          # /vod/... 或 /vod/ep/... → (pid, cid)
            if tgt:
                kind = 'vod'
                chk = vod_check(tgt[0], tgt[1])
                if isinstance(chk, dict) and chk.get('ok') is False:
                    add_bad(chk.get('msg') or '这片子源站带版权限制',
                            '这类片子请用官方 App / 机顶盒看；不是播放器或外壳的问题。')
                got = PROV.vod_playlist(tgt[0], tgt[1], host)
                body = got[0] if isinstance(got, tuple) else got
                info['片子'] = '%s/%s' % tgt
            elif u.startswith('/catchup/'):
                kind = 'catchup'
                # 回看要具体时段，这里只提示用户从节目单点，不主动签
                info['回看'] = u
    except Exception as e:
        es = str(e)
        # 台号不在台表里（异常串里带着那个 code）≠ 凭证失效，别再误导向换凭证
        code_hint = (re.match(r'^/ch/([A-Za-z0-9_\-]+)\.m3u8$', u) or [None, ''])[1]
        if code_hint and code_hint in es:
            add_bad('台表里没有这个台：%s' % code_hint,
                    '这个台号不在当前线路的频道表里；从台表点一个真实频道再诊断，或刷新台表。')
        else:
            add_bad('签清单失败：%s' % es[:80],
                    '多半是签址凭证失效或公网 IP 变了；可点自动修复重签，或用 token 操作稿换凭证。')
            # 安全自修：签址问题可本地重签自证，不动用户配置、不联网外发
            out['可自修'] = True
            out['自修动作'] = '重签频道地址'
        out['类型'] = kind
        return out

    text = body.decode('utf-8', 'ignore') if isinstance(body, bytes) else str(body or '')
    info['类型'] = kind
    if not text.strip():
        add_bad('清单是空的', '这条线路没签出地址，可点自动修复重签后再试。')
        out['可自修'] = True
        out['自修动作'] = '重签频道地址'
        return out

    # 清单层：DRM / 分辨率 / 帧率
    if re.search(r'#EXT-X-KEY[^\r\n]*METHOD=(?!NONE)', text, re.I) or 'KEYFORMAT="copyrightDRM"' in text:
        plain = _plain_seconds(text)
        add_bad(('版权加密片，开头约 %d 秒能放、之后黑屏' % int(plain)) if plain >= 5 else '版权加密片，播放器解不了',
                '用官方 App / 机顶盒看；跟播放器无关。')
    res = re.search(r'RESOLUTION=(\d+)x(\d+)', text)
    fr = re.search(r'FRAME-RATE=([\d.]+)', text)

    # 首分片可达性：从清单里取第一条 http 地址，发 Range 请求看能不能拿到字节。
    # 清单若是多级嵌套（master→variant，首条是 v.m3u8），再跟一层拿分辨率和真正分片。
    seg_url = None
    for ln in text.splitlines():
        ln = ln.strip()
        if ln.startswith('http'):
            seg_url = ln
            break
    if seg_url and ('m3u8' in seg_url.split('?')[0]):
        try:
            req = urllib.request.Request(seg_url, headers={'User-Agent': 'IPTVShell/diag'})
            with urllib.request.urlopen(req, timeout=12) as r:
                nested = r.read(256 * 1024).decode('utf-8', 'ignore')
            if not res:
                res = re.search(r'RESOLUTION=(\d+)x(\d+)', nested)
            if not fr:
                fr = re.search(r'FRAME-RATE=([\d.]+)', nested)
            for ln in nested.splitlines():
                ln = ln.strip()
                if ln.startswith('http'):
                    seg_url = ln        # 换成真正的分片地址
                    break
        except Exception:
            pass

    if res:
        w, h = int(res.group(1)), int(res.group(2))
        info['分辨率'] = '%dx%d' % (w, h)
    # 4K 台清单常只给 BANDWIDTH 不给 RESOLUTION：用码率判高负载（通用，不依赖台名）
    bw = re.search(r'BANDWIDTH=(\d+)', text)
    high_bitrate = bool(bw and int(bw.group(1)) >= 15000000)
    is_4k = high_bitrate or (res and (int(res.group(1)) >= 3840 or int(res.group(2)) >= 2160))
    if bw:
        info['码率'] = '%.1f Mbps' % (int(bw.group(1)) / 1000000.0)
    if is_4k:
        info['负载'] = '高码率/4K'
        out['建议'].append('这条流码率高（多为 4K）：卡顿通常是解码/渲染负载，属播放器与显卡范畴，'
                         '与源站取片无关；可换硬解播放器或低码率档。')
    if fr:
        info['帧率'] = fr.group(1)

    if seg_url:
        info['首分片'] = seg_url.split('?')[0].split('/')[-1][:40]
        try:
            req = urllib.request.Request(seg_url, headers={
                'Range': 'bytes=0-1023', 'User-Agent': 'IPTVShell/diag'})
            with urllib.request.urlopen(req, timeout=12) as r:
                head = r.read(1024)
                info['分片状态'] = r.status
                info['分片字节'] = len(head)
                if r.status >= 400:
                    add_bad('首分片返回 HTTP %d' % r.status,
                            '源站分片不可达，可能签址过期或线路坏了；换凭证或换线路。')
        except urllib.error.HTTPError as he:
            add_bad('首分片 HTTP %d' % he.code, '源站拒绝访问，签址可能过期；换凭证重试。')
        except Exception:
            # 网络抖动判不出来，往能播靠，不误杀
            info['分片状态'] = '探测超时（不计为坏）'
    else:
        # 清单里没有直链 http，可能是相对路径或套了一层 master，判不出来不误杀
        info['分片'] = '清单为相对路径/多级，跳过首分片探测'

    if not out['问题']:
        out['结论'] = '源正常，能播'
    return out


def play_target(u):
    """/play 的地址如果是点播，算出要检查的那一集（成剧先看第 1 集）"""
    m = re.match(r'^/vod/ep/([A-Za-z0-9_\-]+)/([A-Za-z0-9_\-]+)\.m3u8$', u)
    if m:
        return m.group(1), m.group(2)
    m = re.match(r'^/vod/([A-Za-z0-9_\-]+)/([A-Za-z0-9_\-]+)\.m3u8$', u)
    if not m:
        return None
    pid, cid = m.group(1), m.group(2)
    if PROV.caps.get('episodes'):
        try:
            eps = PROV.vod_episodes(pid, cid) or []
        except Exception:
            eps = []
        if eps:
            return str(eps[0]['pid']), str(eps[0]['cid'])
    return pid, cid


# ---------------------------------------------------------------- HTTP


def host_of(h):
    h = (h or '').strip()
    return h or ('127.0.0.1:%d' % PORT)


# ==== 天气定位（2026-12-19）：服务端直连查「真实网络位置」，绕开系统代理 ====
# 【为什么】页面 fetch 走系统代理，开代理时问到的 IP 归属是代理出口（东京），不是用户所在地。
# 这里用 ProxyHandler({}) 显式不带代理直连，拿到的是本机真实出口。
_GEO_CACHE = {'t': 0.0, 'v': {}}


def _geo_direct(url, timeout=5, encoding='utf-8'):
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    req = urllib.request.Request(url, headers={'User-Agent': 'IPTVShell/1.0'})
    with opener.open(req, timeout=timeout) as r:
        return r.read().decode(encoding, 'replace')


def _geo_city_name():
    """中文城市名：ipip（偶尔超时）→ pconline（GBK，快且稳）。"""
    try:
        txt = _geo_direct('https://myip.ipip.net', 4)
        if '来自于' in txt:
            seg = txt.split('来自于', 1)[1].lstrip('：: ').split()
            if len(seg) >= 3:
                return seg[2]
    except Exception:
        pass
    try:
        j = json.loads(_geo_direct('https://whois.pconline.com.cn/ipJson.jsp?json=true',
                                   6, 'gbk').strip())
        return (j.get('city') or '').strip()
    except Exception:
        pass
    return ''


def _geo_city_coords(name):
    """市名 → (lat, lon)：photon 免钥匙、直连可用、认中文；只接受中国的命中。"""
    if not name:
        return None
    try:
        import urllib.parse as _up
        u = 'https://photon.komoot.io/api/?limit=3&q=' + _up.quote(name)
        j = json.loads(_geo_direct(u, 8))
        for f in (j.get('features') or []):
            p = f.get('properties') or {}
            if (p.get('countrycode') or '').upper() != 'CN':
                continue
            g = ((f.get('geometry') or {}).get('coordinates') or [])
            if len(g) >= 2:
                return float(g[1]), float(g[0])
    except Exception:
        pass
    return None


def weather_geo():
    """回 {'city','lat','lon','cc','precise'}：真实网络位置。

    【2026-12-19 修「天气和本地差太多」】GeoIP 对电信 IPv6 常只到省会，
    所以先取中文市名，再按市名查经纬度，查到 precise=True。6 小时缓存。
    """
    now = time.time()
    if _GEO_CACHE['v'] and now - _GEO_CACHE['t'] < 21600:
        return _GEO_CACHE['v']
    city = _geo_city_name()
    ip_ll, cc = None, ''
    for url in ('https://ipwho.is/', 'https://api.ip.sb/geoip'):
        try:
            j = json.loads(_geo_direct(url))
            lat, lon = j.get('latitude'), j.get('longitude')
            if lat is None:
                continue
            ip_ll = (float(lat), float(lon))
            cc = (j.get('country_code') or '').upper()
            if not city:
                city = j.get('city') or ''
            break
        except Exception:
            continue
    ll = _geo_city_coords(city)
    precise = ll is not None
    if ll is None:
        ll = ip_ll
    if ll is None:
        return {}
    out = {'city': city, 'lat': ll[0], 'lon': ll[1], 'cc': cc or 'CN',
           'precise': precise}
    _GEO_CACHE.update({'t': now, 'v': out})
    return out


class Handler(BaseHTTPRequestHandler):
    server_version = 'IPTVShell/1.0'

    def log_message(self, fmt, *args):
        pass

    def _send(self, code, body, ctype='text/plain; charset=utf-8', extra=None):
        k = self.path.partition('?')[0]
        if k in _FETCH:
            _FETCH[k]['code'] = code
        data = body.encode('utf-8') if isinstance(body, str) else body
        self.send_response(code)
        self.send_header('Content-Type', ctype)
        self.send_header('Content-Length', str(len(data)))
        self.send_header('Access-Control-Allow-Origin', '*')
        self.send_header('Cache-Control', 'no-store')
        self.send_header('Pragma', 'no-cache')
        self.send_header('Expires', '0')
        for k, v in (extra or {}).items():
            self.send_header(k, v)
        self.end_headers()
        try:
            self.wfile.write(data)
        except Exception:
            pass

    def _json(self, obj, code=200, indent=None):
        self._send(code, json.dumps(obj, ensure_ascii=False, indent=indent),
                   'application/json; charset=utf-8')

    # ------------------------------------------------------------ 连续流（seq=13）
    # 2026-12-02 用户拿出公网 CCTV-2 对照：「色彩好、也不卡顿」。查明那条源是
    # **一条一直推的连续流**（fMP4/TS 单连接），不是 HLS 分片——播放器一次连上读到尾，
    # 不存在「片刚挂进清单、文件还在写」和「每片一次请求」这两件拖慢的事。
    # 实测同一条 IPTV 源：走 HLS 首帧 9.2 秒、走连续流首帧 0.6 秒（静音、同一播放器参数）。
    # 所以这里把分片在我们这侧按顺序拼回一条不断的 TS，播放器看到的就是公网那种流。
    # 仍然只用「取全了再发」的那一片（_seg_ready），不会把半片拼进去。
    def _live_ts(self, code, idx):
        pat = re.compile(r'/seg\?u=([^"\'\s&]+)')
        from concurrent.futures import ThreadPoolExecutor
        pool = ThreadPoolExecutor(max_workers=3)
        fut, t_sub, order, seen = {}, {}, [], set()
        started = False
        self.send_response(200)
        self.send_header('Content-Type', 'video/mp2t')
        self.send_header('Cache-Control', 'no-store')
        self.send_header('Pragma', 'no-cache')
        self.send_header('Access-Control-Allow-Origin', '*')
        self.send_header('Connection', 'close')
        self.end_headers()
        deadline = time.time() + 8 * 3600
        idle_since = time.time()
        try:
            while time.time() < deadline:
                try:
                    body = PROV.live_variant(code, idx, host='127.0.0.1:%d' % PORT)
                except Exception:
                    body = ''
                urls = [m.group(1) for m in pat.finditer(body or '')]
                new = [u for u in urls if u not in seen]
                if not started and len(new) >= 3:
                    # 首连从倒数第 4 片起：前几片早已写完，能立刻出画面，又不至于落后太多
                    new = new[-4:]
                    started = True
                # 后面 3 片并行预取（不是等写的时候才去拿），才追得上实时
                for u in new:
                    if len(order) + len([1 for f in fut.values() if not f.done()]) > 6:
                        break
                    seen.add(u)
                    order.append(u)
                    t_sub[u] = time.time()
                    fut[u] = pool.submit(_seg_ready, u)
                # 按顺序写：队首好了就发；卡太久（8 秒）就丢这一片，别把整条堵死
                while order:
                    u = order[0]
                    f = fut.get(u)
                    if f is None:
                        order.pop(0)
                        continue
                    if not f.done():
                        if time.time() - t_sub.get(u, 0) > 15:
                            order.pop(0)
                            log('连续流：跳过一片（等了 15 秒没拿到）')
                        break
                    order.pop(0)
                    try:
                        data, _ct = f.result(timeout=1)
                    except Exception:
                        continue
                    try:
                        self.wfile.write(data)
                        self.wfile.flush()
                    except Exception:
                        return                # 播放器换台/关窗，正常断开
                    idle_since = time.time()
                time.sleep(0.12 if order else 0.35)
                if time.time() - idle_since > 120:
                    return                    # 两分钟没有新画面：这条线死了，收工
        finally:
            try:
                pool.shutdown(wait=False)
            except Exception:
                pass


    def do_POST(self):
        """页面关闭时 navigator.sendBeacon 只能用 POST，所以这两条得单独收一下。"""
        path = self.path.partition('?')[0]
        try:
            try:
                n = int(self.headers.get('Content-Length') or 0)
                if 0 < n < 4096:
                    self.rfile.read(n)          # beacon 的 body 是 "1"，读掉免得连接脏
            except Exception:
                pass
            if path == '/api/bye':
                _page_bye()
                self._json({'ok': True})
                return
            if path == '/api/ping':
                _page_ping()
                self._json({'ok': True, 'exit_after': _page_exit_seconds()})
                return
            self._send(404, 'not found')
        except Exception:
            pass

    def do_GET(self):
        host = host_of(self.headers.get('Host'))
        path, _, qs = self.path.partition('?')
        q = urllib.parse.parse_qs(qs)
        if path.startswith(_FETCH_STREAM) or re.match(r'^/ch/[^/]+/d\.m3u8$', path):
            _FETCH[path] = {'ts': time.time(), 'code': 0}
        try:
            if path in ('/', '/ui', '/index.html'):
                self._send(200, render_index(host), 'text/html; charset=utf-8')
                return

            if path == '/favicon.ico':
                self._send(200, FAVICON_PNG, 'image/png',
                           {'Cache-Control': 'public, max-age=2592000'})
                return

            if path == '/api/meta':
                self._json({'provider': PROV.name, 'title': PROV.title, 'sub': PROV.sub,
                            'caps': PROV.caps, 'desc': PROV.desc, 'port': PORT,
                            'version': BUILD_ID, 'patchSeq': _patch_seq(),
                            'contract': '见 智能体接入指南.md'}, indent=2)
                return

            if path == '/api/geo':
                # 头栏天气用：本机直连查真实网络位置（不走代理），6 小时缓存
                self._json(weather_geo())
                return

            if path == '/api/update.json':
                self._json(update_info(), indent=2)
                return

            # seq=15：页面心跳（关掉页面后台自动退出，页面脚本每 20 秒打一次）
            if path == '/api/ping':
                _page_ping()
                self._json({'ok': True, 'exit_after': _page_exit_seconds()})
                return

            if path == '/api/bye':
                _page_bye()
                self._json({'ok': True})
                return

            # 2026-12-15：手动/自测用——让外壳自己用浏览器打开页面，并把结果回给调用方
            if path == '/api/openpage':
                self._json({'ok': True, 'url': _open_page(PORT)})
                return

            if path == '/api/player.json':
                # 2026-12-01：播放器由用户自己选，前端弹窗读这个
                self._json(player_payload(), indent=2)
                return

            if path == '/api/player.set':
                # 与 /refresh、/api/autofix 同一套「GET 动作」口径：?exe=<完整路径> 或 ?exe= 恢复自动
                qs = urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query)
                exe = (qs.get('exe') or [''])[0]
                ok, msg = set_player_choice(exe)
                body = player_payload()
                body.update({'ok': ok, 'msg': msg})
                self._json(body, 200 if ok else 400, indent=2)
                return

            if path == '/status':
                self._json({
                    'provider': PROV.name,
                    'channels': len(_cache['ch']),
                    'epg_age_sec': int(time.time() - _cache['epg_at']) if _cache['epg_at'] else None,
                    'cache_age_sec': int(time.time() - _cache['ch_at']) if _cache['ch_at'] else None,
                    'ttl_sec': TTL_LIVE, 'caps': PROV.caps, 'error': _cache['err'],
                    'token_error': PROV.token_error(),
                    'boot': int(START_TS),
                    'boot_str': time.strftime('%m-%d %H:%M', time.localtime(START_TS)),
                }, indent=2)
                return

            if path == '/api/diag':
                # 只读现场包：错误摘要 + 最近 40 行 + pid/端口/线路
                errors, tail = [], []
                try:
                    sp = _rlog_summary(CACHE_DIR)
                    if sp and os.path.isfile(sp):
                        with open(sp, encoding='utf-8') as f:
                            sm = json.load(f) or {}
                        # 摘要文件本来就是「一个列表」；也兼容写成 {"errors": [...]} 的老格式
                        errors = (sm.get('errors') or sm.get('items') or []) if isinstance(sm, dict) else sm
                except Exception:                  # noqa: BLE001
                    errors = []
                try:
                    with open(os.path.join(CACHE_DIR, '运行日志.txt'),
                              encoding='utf-8', errors='replace') as f:
                        tail = [ln.rstrip('\n') for ln in f.readlines()[-40:]]
                except Exception:                  # noqa: BLE001
                    tail = []
                d = build_diag()                    # 先说「我干什么 + 各环节好不好」，再给原始报错
                d['provider'] = PROV.name
                d['patchSeq'] = _patch_seq()        # 热更补丁序号（0 = 没装过补丁）
                d['errors'] = errors
                d['tail'] = tail
                # 错误上报状态（opt-in）：只显示开没开 + 上次结果，绝不暴露 key/URL
                d['错误上报'] = {'已开启': _report.enabled(BASE, CACHE_DIR),
                                '状态': _report.status(),
                                '预览': _report.preview()}
                self._json(d, indent=2)
                return

            if path == '/api/health':
                # 所有「可以播放的视频」的健康总览（只读缓存，不触发网络、不阻塞页面）
                self._json({'provider': PROV.name, **health_snapshot()}, indent=2)
                return

            if path == '/api/health/refresh':
                # 手动重跑一轮巡检（异步，立即返回）；智能体/用户排障时用
                threading.Thread(target=_health_run, daemon=True).start()
                self._json({'ok': True, 'msg': '已触发全量巡检，稍后读 /api/health'})
                return

            if path == '/api/diagnose':
                # 统一诊断维修口：对任意直播/点播地址探视频源健康，
                # 不挑播放器（mpv / VLC / PotPlayer / 盒子都能用这个结论）。
                u = (q.get('u') or [''])[0]
                if not u.startswith('/') or u.startswith('//'):
                    self._json({'ok': False, 'err': '地址不合法，要形如 /ch/xxx.m3u8 或 /vod/xxx/yyy.m3u8'})
                    return
                self._json(diagnose_source(u, host))
                return

            if path == '/refresh':
                ensure_channels(force=True)
                ensure_epg(force=True)
                self._send(200, 'ok, %d channels' % len(_cache['ch']))
                return

            if path == '/api/autofix':
                # 安全自动修（2026-11-30 用户选「加安全自动修一档」）：
                # 只做两类无害动作——重签频道地址 + 刷新节目单，全程本地、不碰用户配置、
                # 不联网外发、不改播放器。做完全量自证：台表非空、抽一个台能签出清单。
                # 修不了的问题（DRM / 线路坏 / 台号不存在）如实说修不了，绝不假装修好。
                before = len(_cache['ch'] or [])
                try:
                    ensure_channels(force=True)
                    if PROV.caps.get('epg'):
                        ensure_epg(force=True)
                except Exception as e:
                    log('自动修复失败：%s' % e)
                    self._json({'ok': False, 'msg': '自动修复没成功：%s' % str(e)[:120]})
                    return
                after = len(_cache['ch'] or [])
                te = ''
                try:
                    te = PROV.token_error() or ''
                except Exception:
                    pass
                ok = after > 0 and not te
                # 自证：抽第一个台签一次清单，确认真能播
                proof = ''
                if ok and after:
                    try:
                        code = (_cache['ch'][0] or {}).get('code')
                        got = PROV.live_playlist(code, host)
                        body0 = got[0] if isinstance(got, tuple) else got
                        txt = body0.decode('utf-8', 'ignore') if isinstance(body0, bytes) else str(body0 or '')
                        proof = '自证：%s 签出 %d 字节清单' % (code, len(txt)) if txt.strip() else '自证：抽台清单为空'
                        if not txt.strip():
                            ok = False
                    except Exception as e:
                        proof = '自证失败：%s' % str(e)[:100]
                        ok = False
                _rlog_log('自动修复', 级别='INFO' if ok else 'WARN',
                          台表='%d→%d' % (before, after), 结果='成功' if ok else '未成功', 证据=proof[:200])
                if not ok:
                    _maybe_report('自动修复未成功')   # opt-in 时上报
                self._json({'ok': ok, 'msg': ('已重签并自证（%s）' % proof) if ok
                            else ('重签完成但自证没过：%s %s' % (proof, te or '')).strip(),
                            '台表数': after, 'token_error': te or ''})
                return

            if path == '/api/report/test':
                # 手动验证上报链路（仅本机排障用）：用户关了就说关了；否则发一条测试行。
                # 只回报「开没开 / 成功没有」，不回显 key、URL、字段内容。
                if not _report.enabled(BASE, CACHE_DIR):
                    self._json({'ok': False, '已开启': False,
                                'msg': '错误上报已被用户关闭；在 错误上报.local.json 里设 启用=true 开启'})
                    return
                _report.report('上报链路测试', base=BASE, cache_dir=CACHE_DIR,
                               version=BUILD_ID, build_id=BUILD_ID,
                               provider=PROV.name if 'PROV' in globals() else '')
                st = _report.status()
                self._json({'ok': bool(st.get('ok')), '已开启': True, '状态': st})
                return

            if path == '/api/token.help.txt':
                # 页面用它把「怎么换 token」整段给用户复制；带上报错原文，智能体一看就知道是哪条线
                err = PROV.token_error()
                head = ('线路：%s\n报错：%s\n\n' % (PROV.name, err)) if err else ('线路：%s\n\n' % PROV.name)
                self._send(200, head + PROV.token_help())
                return

            if path == '/live.m3u':
                body, n = build_live_m3u(host)
                self._send(200, body, 'application/vnd.apple.mpegurl')
                return

            if path in ('/xmltv', '/epg.xml'):
                self._send(200, build_xmltv(), 'application/xml; charset=utf-8')
                return

            if path == '/epg.json':
                self._json(build_epg_json())
                return

            if path == '/epg':
                code = (q.get('code') or [''])[0]
                info = ensure_epg().get(code) or {}
                self._json(info, indent=2)
                return

            if path == '/api/epg.day.json':
                if not PROV.caps.get('epg_day'):
                    self._json({'day': 0, 'channels': [], 'caps': PROV.caps})
                    return
                day = (q.get('day') or ['1'])[0]
                self._json(PROV.epg_day(day))
                return

            m = re.match(r'^/catchup/([A-Za-z0-9_\-]+)\.m3u8$', path)
            if m:
                start = (q.get('start') or ['0'])[0]
                end = (q.get('end') or ['0'])[0]
                try:
                    body = PROV.catchup(m.group(1), int(float(start)), int(float(end)))
                    self._send(200, body, 'application/vnd.apple.mpegurl')
                except Exception as e:
                    log('回看失败 %s：%s' % (m.group(1), e))
                    self._send(404, '#EXTM3U\n# 回看失败：%s\n' % e)
                return

            if path == '/api/live.json':
                self._json(build_live_json())
                return

            if path == '/api/chstat.json':
                with _STAT_LOCK:
                    snap = {k: dict(v) for k, v in _STAT.items()}
                out = {}
                for k, v in snap.items():
                    v['level'] = _stat_level(v)
                    v['avg'] = _stat_avg(v)
                    v['fail'] = len([s for s in _stat_recent(v) if s[1] <= 0])
                    out[k] = v
                self._json({'channels': out})
                return

            if path == '/api/rec/start':
                code = _norm_code(urllib.parse.unquote((q.get('code') or [''])[0]))
                nm = urllib.parse.unquote((q.get('name') or [''])[0])
                ok, msg = _rec_start(code, nm)
                self._json({'ok': ok, 'msg': msg, 'file': msg if ok else '',
                            'dir': _rec_dir()})
                return

            if path == '/api/rec/stop':
                ok, msg = _rec_stop()
                self._json({'ok': ok, 'msg': msg})
                return

            if path == '/api/rec/status':
                self._json(_rec_status())
                return

            if path == '/api/ts/state':
                with _TS_LOCK:
                    snap = {'on': _TS['on'], 'code': _TS['code'], 'name': _TS['name'],
                            'delay': int(_TS.get('delay') or 0), 'paused': bool(_TS.get('paused')),
                            'segs': len(_TS['items']),
                            'mb': round((_TS.get('bytes') or 0) / 1048576.0, 1),
                            'minutes': _TS_MIN}
                self._json(snap)
                return

            if path == '/api/ts/back':
                try:
                    sec = int(float((q.get('sec') or ['30'])[0]))
                except Exception:
                    sec = 30
                ok, msg, extra = _ts_back(sec)
                out = {'ok': ok, 'msg': msg}
                out.update(extra or {})
                self._json(out)
                return

            if path == '/api/ts/live':
                ok, msg, extra = _ts_live()
                out = {'ok': ok, 'msg': msg}
                out.update(extra or {})
                self._json(out)
                return

            if path == '/api/ts/pause':
                v = (q.get('on') or [''])[0]
                ok, msg, extra = _ts_pause(None if v == '' else v in ('1', 'true', 'yes'))
                out = {'ok': ok, 'msg': msg}
                out.update(extra or {})
                self._json(out)
                return

            m = re.match(r'^/ts/([A-Za-z0-9_\-]+)\.m3u8$', path)
            if m:
                try:
                    delay = int(float((q.get('d') or ['0'])[0]))
                except Exception:
                    delay = 0
                body = _ts_playlist(m.group(1), delay)
                if body:
                    self._send(200, body, 'application/vnd.apple.mpegurl',
                               {'Cache-Control': 'no-store'})
                else:
                    self._send(404, '#EXTM3U\n# 这个台还没缓冲\n')
                return

            m = re.match(r'^/ts/seg/([A-Za-z0-9_\-]+)/(\d+)\.ts$', path)
            if m:
                with _TS_LOCK:
                    dirp = _TS['dir'] if _TS['code'] == m.group(1) else ''
                fp = os.path.join(dirp, m.group(2) + '.ts') if dirp else ''
                data = b''
                if fp and os.path.isfile(fp):
                    try:
                        with open(fp, 'rb') as f:
                            data = f.read()
                    except Exception:
                        data = b''
                self._send(200 if data else 404, data, 'video/mp2t')
                return

            if path == '/poster' and PROV.caps.get('poster'):
                rel = urllib.parse.unquote((q.get('u') or [''])[0])
                data = PROV.poster(rel)
                ct = 'image/jpeg'
                if isinstance(data, tuple):
                    data, ct = data
                if not data:
                    self._send(404, b'', 'image/png')
                else:
                    self._send(200, data, ct, {'Cache-Control': 'public, max-age=604800'})
                return

            if path == '/logo':
                nm = urllib.parse.unquote((q.get('name') or [''])[0]).strip()
                u = urllib.parse.unquote((q.get('u') or [''])[0]).strip()
                data, ct = (None, None)
                if u and u.startswith(('http://', 'https://')):
                    data, ct, _err = _logo_fetch_url(u)
                elif nm:
                    data, ct = _logo_fetch_name(nm)
                if not data:
                    self._send(404, b'', 'image/png')
                else:
                    self._send(200, data, ct or 'image/png',
                               {'Cache-Control': 'public, max-age=604800'})
                return

            if path == '/api/vod.json':
                meta = PROV.vod_meta()
                meta.setdefault('total', 0)
                self._json(meta, indent=1)
                return

            if path == '/api/vod.items.json':
                if not PROV.caps.get('vod'):
                    self._json({'total': 0, 'offset': 0, 'items': []})
                    return
                kw = {
                    'cat': urllib.parse.unquote((q.get('cat') or [''])[0]) or None,
                    'kw': (q.get('kw') or [''])[0] or None,
                    'type': urllib.parse.unquote((q.get('type') or [''])[0]) or None,
                    'offset': int((q.get('offset') or ['0'])[0] or 0),
                    'limit': int((q.get('limit') or ['300'])[0] or 0),
                    'yb': (q.get('yb') or [''])[0] or None,
                    'fk': (q.get('fk') or ['0'])[0] in ('1', 'true', 'yes'),
                    'sort': (q.get('sort') or [''])[0] or None,
                    'tag': urllib.parse.unquote((q.get('tg') or [''])[0]) or None,
                }
                total, items = PROV.vod_items(**kw)
                self._json({'total': total, 'offset': kw['offset'], 'items': items})
                return

            if path == '/api/vod.search' and PROV.caps.get('search'):
                kw = urllib.parse.unquote((q.get('kw') or [''])[0]).strip()
                limit = max(1, min(120, int((q.get('limit') or ['60'])[0] or 60)))
                total, items = PROV.vod_search(kw, limit)
                self._json({'kw': kw, 'total': total, 'items': items})
                return

            if path in ('/vod.m3u', '/vod'):
                cat = urllib.parse.unquote((q.get('cat') or [''])[0]) or None
                body, n = build_vod_m3u(host, cat)
                self._send(200, body, 'application/vnd.apple.mpegurl')
                return

            m = re.match(r'^/vod/([A-Za-z0-9_\-]+)/([A-Za-z0-9_\-]+)\.m3u8$', path)
            if m:
                pid, cid = m.group(1), m.group(2)
                eps = PROV.vod_episodes(pid, cid) if PROV.caps.get('episodes') else []
                if eps:
                    # 只要这条线路认得出“集”，就给集清单（单集也照给，别再去签整部 id）
                    lines = ['#EXTM3U']
                    for e in eps:
                        lines.append('#EXTINF:-1,' + (e.get('name') or '第%s集' % e.get('seq', '')))
                        lines.append('http://%s/vod/ep/%s/%s.m3u8' % (host, e['pid'], e['cid']))
                    self._send(200, '\n'.join(lines) + '\n', 'application/vnd.apple.mpegurl')
                    return
                try:
                    body, n = PROV.vod_playlist(pid, cid, host)
                except Exception:
                    self._send(404, '#EXTM3U\n')
                    return
                self._send(200, body, 'application/vnd.apple.mpegurl')
                return

            m = re.match(r'^/vod/ep/([A-Za-z0-9_\-]+)/([A-Za-z0-9_\-]+)\.m3u8$', path)
            if m:
                try:
                    body, n = PROV.vod_playlist(m.group(1), m.group(2), host)
                except Exception:
                    self._send(404, '#EXTM3U\n')
                    return
                self._send(200, body, 'application/vnd.apple.mpegurl')
                return

            m = re.match(r'^/ch/([A-Za-z0-9_\-]+)\.m3u8$', path)
            if m:
                body = PROV.live_playlist(m.group(1), host)
                self._send(200, body, 'application/vnd.apple.mpegurl')
                return

            m = re.match(r'^/ch/([A-Za-z0-9_\-]+)/v\.m3u8$', path)
            if m and PROV.caps.get('variant'):
                idx = int((q.get('i') or ['0'])[0] or 0)
                body = PROV.live_variant(m.group(1), idx, host)
                # seq=9 取消「摘最新一片」：那份判断当时错了（以为是编码器丢内容）。
                # 2026-12-02 查清：运营商是先把地址挂进清单、文件还在写，早取就是半片。
                # 现在改为「在这张清单里记住每片该多大」，交给 /seg 把片拿全，不再摘片不添延迟。
                try:
                    _seg_note_sizes(body)
                except Exception:
                    pass
                # seq=13：退两片（≈12 秒）。退一片时被请求的那一片常常还在写，
                # /seg 得停下来等它写完（最多 5.5 秒），播放器就是「点开几秒卡一下」。
                # 退两片后播放器要的每一片都已经落完，/seg 可以立刻整片返回。
                try:
                    body = _drop_newest_segment(body)
                    body = _drop_newest_segment(body)
                except Exception:
                    pass
                # 顺手把播放器最先要的那几片**并发**预取进缓存（seq=20：3 片顺序 → 6 片 4 路并发）
                try:
                    _warm_segments(body)
                except Exception:
                    pass
                try:
                    _warm_neighbors(m.group(1), host)
                except Exception:
                    pass
                self._send(200, body, 'application/vnd.apple.mpegurl')
                return

            m = re.match(r'^/ch/([A-Za-z0-9_\-]+)/d\.m3u8$', path)
            if m and PROV.caps.get('seg') and os.environ.get('IPTV_DIRECT', '1') != '0':
                # 直连清单：片地址换回运营商原始签名地址，播放器自己去 CDN 取
                idx = int((q.get('i') or ['0'])[0] or 0)
                key = (m.group(1), idx)
                now = time.time()
                hit = _DPL.get(key)
                if hit and now - hit[0] < 1.5:
                    # seq=14：3 秒内同一台重复要清单直接给（换台时播放器会连拉两三次，
                    # 每次都去向运营商重新签址，光这一项就能多等 0.5~1 秒）
                    self._send(200, hit[1], 'application/vnd.apple.mpegurl')
                    return
                body = PROV.live_variant(m.group(1), idx, host)
                try:
                    body = _drop_newest_segment(_drop_newest_segment(body))
                except Exception:
                    pass
                body = _unwrap_segments(body)
                if now - _DPL_T[0] > 60:
                    _DPL.clear()
                    _DPL_T[0] = now
                _DPL[key] = (now, body)
                self._send(200, body, 'application/vnd.apple.mpegurl')
                return

            if path == '/seg' and PROV.caps.get('seg'):
                u = (q.get('u') or [''])[0]
                if not u:
                    self._send(400, 'bad seg')
                    return
                # 2026-12-02 第三次改口径（前两次都只在「怎么发」上打转，方向错了）：
                # 顿一下的真凶不是发送方式，是**运营商先把地址挂进清单、文件还在往里写**。
                # 实测同一地址刚出现 2 504 348 字节（4.98 秒画面）、20 秒后变 3 005 180 字节
                #（5.99 秒）——播放器清单一出就拉最新那片，拿到的正是半个片，少的约 1 秒，
                # 表现就是每分钟定住一下。所以现在先把片拿全（短就等 0.4 秒重取）再整片发。
                rng = (self.headers.get('Range') or '').strip() or None
                k = self.path.partition('?')[0]
                with _SEGBUF_LOCK:
                    _hit = _SEGBUF.get(u)
                if _hit:
                    data, ctype = _hit[1], _hit[2]
                else:
                    data = None
                    # seq=21（2026-12-03）：没缓存就**边下边发**。
                    # 实测同一片：整片取回要 2.9 秒（4K 28 MB 要十几秒），边下边发首帧 0.3 秒；
                    # 这就是「首次选台等 10 秒、换台等 7～10 秒」的主因。
                    if _serve_progressive(self, u, rng):
                        return
                if data:
                    if k in _FETCH:
                        _FETCH[k]['code'] = 200
                    total = len(data)
                    start, end, code = 0, total - 1, 200
                    if rng:
                        mm = re.match(r'bytes=(\d*)-(\d*)', rng)
                        if mm:
                            a, b = mm.group(1), mm.group(2)
                            if a:
                                start = int(a)
                            if b:
                                end = min(int(b), total - 1)
                            elif not a:
                                start = max(0, total - int(b or 0))
                                end = total - 1
                            code = 206
                    if start > end or start >= total:
                        # 2026-12-02：ffmpeg 读到片尾会再发一次 bytes=<total>- 探一下，
                        # 原来回一个光秃秃的 416（没有 Content-Range），它就得重连重试；
                        # 按 RFC 回 416 + `Content-Range: bytes */total`，它立刻当 EOF。
                        self.send_response(416)
                        self.send_header('Content-Range', 'bytes */%d' % total)
                        self.send_header('Content-Length', '0')
                        self.send_header('Accept-Ranges', 'bytes')
                        self.send_header('Connection', 'close')
                        self.end_headers()
                        return
                    chunk = data[start:end + 1]
                    self.send_response(code)
                    self.send_header('Content-Type', ctype or 'video/mp2t')
                    self.send_header('Content-Length', str(len(chunk)))
                    if code == 206:
                        self.send_header('Content-Range',
                                         'bytes %d-%d/%d' % (start, end, total))
                    self.send_header('Accept-Ranges', 'bytes')
                    self.send_header('Access-Control-Allow-Origin', '*')
                    self.send_header('Cache-Control', 'no-store')
                    self.send_header('Connection', 'close')
                    self.end_headers()
                    try:
                        self.wfile.write(chunk)
                    except Exception:
                        pass
                    return
                # 整流这条路彻底拿不到（网络抽风）才退回流式边下边发：首字节快，但可能吃到半片
                fs = getattr(getattr(PROV, 'mod', None) or PROV, 'seg_stream', None)
                r = None
                if callable(fs):
                    try:
                        try:
                            st, hd, r = fs(u, rng)
                        except TypeError:
                            st, hd, r = fs(u)
                    except Exception as e:
                        log('流式取片失败，整段取回退：%s' % e)
                        r = None
                if r is None:
                    # 老线路包（安装目录里的 providers 不会被补丁替换）也走流式：
                    # 借它的 _svc() 拿到 dec / UA，外壳自己边下边发
                    try:
                        st, hd, r = _seg_stream_generic(u, rng)
                    except Exception as e:
                        log('流式取片(通用)失败，整段取回退：%s' % e)
                        r = None
                if r is None:
                    st, data, hd = PROV.seg(u)
                    self._send(st, data, (hd or {}).get('Content-Type', 'video/mp2t'))
                    return
                k = self.path.partition('?')[0]
                if k in _FETCH:
                    _FETCH[k]['code'] = st or 200
                self.send_response(st or 200)
                self.send_header('Content-Type', (hd or {}).get('Content-Type') or 'video/mp2t')
                # 长度/区间必须原样回：清单带 EXT-X-BYTERANGE 时 ffmpeg 会发 Range，
                # 我们不给 Content-Length 它就当「未知长度」，实测每秒一次小顿挫
                if (hd or {}).get('Content-Length'):
                    self.send_header('Content-Length', str(hd['Content-Length']))
                if (hd or {}).get('Content-Range'):
                    self.send_header('Content-Range', str(hd['Content-Range']))
                self.send_header('Accept-Ranges', 'bytes')
                self.send_header('Access-Control-Allow-Origin', '*')
                self.send_header('Cache-Control', 'no-store')
                self.send_header('Connection', 'close')
                self.end_headers()
                try:
                    while True:
                        b = r.read(65536)
                        if not b:
                            break
                        self.wfile.write(b)
                except Exception:
                    pass          # 播放器换台/关窗主动断开，属正常
                finally:
                    try:
                        r.close()
                    except Exception:
                        pass
                return

            m = re.match(r'^/live/([A-Za-z0-9_\-]+)\.ts$', path)
            if m and PROV.caps.get('seg') and os.environ.get('IPTV_LIVE_TS') == '1':
                # 实验通道，默认关闭：实测把分片拼成一条 TS 虽然首帧快，但每片时间戳不连续，
                # 播放器每到片边界就把时间轴重置一次（实测 avsync 每 6 秒掉到 -0.96 秒），
                # 换台看久了会跳。要开必须先把时间戳重写做出来，别急着上。
                idx = int((q.get('i') or ['0'])[0] or 0)
                self._live_ts(m.group(1), idx)
                return

            if path == '/api/vod.check.json':
                pid = (q.get('pid') or [''])[0]
                cid = (q.get('cid') or [''])[0]
                if not pid or not cid:
                    self._json({'ok': False, 'err': '缺 pid / cid'})
                    return
                self._json(vod_check(pid, cid))
                return

            if path == '/play':
                u = (q.get('u') or [''])[0]
                t = (q.get('t') or [''])[0]
                if not u.startswith('/') or u.startswith('//'):
                    self._json({'ok': False, 'err': '地址不合法'})
                    return
                tgt = play_target(u)
                # 2026-11-23 用户定：不许没验证就给片源下“放不了”的结论。
                # 只记日志，不拦播放；真放不出来由播放器自己表现，外壳不预判。
                if tgt:
                    chk = vod_check(*tgt)
                    if not chk.get('ok'):
                        log('播放前检查提示（不拦）：%s %s' % (t or u, chk.get('msg')))
                        # 只进诊断（WARN），不进界面、不拦播放
                        _report.breadcrumb('vodcheck', False)
                        _rlog_log('播放前检查', 级别='WARN', 片名=t or '',
                                  地址=u, 原因=str(chk.get('msg') or '')[:160])
                t0 = time.time()
                _report.breadcrumb('play:start')
                # seq=14（2026-12-03 用户报「换台等约 10 秒」）：
                # 起播放器要 kill 旧窗口 + 起新窗口，同步做的话界面会跟着卡 1.5~3 秒，
                # 用户体感全算在「换台」上。改成后台线程起，接口立刻回，
                # 并在日志里逐段记耗时（请求→播放器起来→出第一帧），下次再慢有据可查。
                threading.Thread(target=_play_async, args=(u, t, t0), daemon=True).start()
                self._json({'ok': True, 'err': ''})
                return

            self._send(404, 'unknown path: %s' % path)

        except KeyError as e:
            self._send(404, 'not found: %s' % e)
        except Exception as e:
            log('请求失败 %s -> %s' % (path, e))
            # /api/ 一律回 JSON，别回一段纯文本让人解析崩掉（快检和网页都靠它）
            if path.startswith('/api/'):
                self._json({'error': 'provider error: %s' % e, 'items': [], 'total': 0}, 502)
            else:
                self._send(502, 'provider error: %s' % e)


def lan_ip():
    try:
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        s.connect(('223.5.5.5', 80))
        ip = s.getsockname()[0]
        s.close()
        return ip
    except Exception:
        return '127.0.0.1'


def _port_free(port):
    """这个端口能不能绑上（能绑就是空着的）"""
    s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    try:
        s.bind(('0.0.0.0', port))
        return True
    except OSError:
        return False
    finally:
        s.close()


def _probe_self(port, timeout=1.5):
    """端口上已经有一个外壳在跑，就返回它的 /api/meta；否则 None。

    2026-12-15 用户报「打不开」：双击第二次时新进程撞端口直接退出，
    页面没人开 → 看着像没反应。改成「先认人、再决定谁起服务」。
    """
    try:
        with urllib.request.urlopen('http://127.0.0.1:%d/api/meta' % port,
                                   timeout=timeout) as r:
            d = json.loads(r.read().decode('utf-8', 'ignore') or '{}')
    except Exception:
        return None
    return d if isinstance(d, dict) and d.get('title') else None


def _free_port(start, tries=20):
    for p in range(start, start + tries):
        if _port_free(p):
            return p
    return 0


def _default_browser():
    """读系统真正的默认浏览器（2026-12-15 用户定：只用默认的，不许乱跳）
    http/https 的 UserChoice → ProgId → HKCR\\<ProgId>\\shell\\open\\command 里的 exe。
    """
    try:
        import winreg
    except Exception:                              # noqa: BLE001
        return None
    for _proto in ('https', 'http'):
        try:
            _k = winreg.OpenKey(winreg.HKEY_CURRENT_USER,
                                r'SOFTWARE\Microsoft\Windows\Shell\Associations\UrlAssociations'
                                '\\' + _proto + r'\UserChoice')
            _prog = winreg.QueryValueEx(_k, 'ProgId')[0]
            winreg.CloseKey(_k)
        except Exception:                          # noqa: BLE001
            continue
        if not _prog:
            continue
        try:
            _k2 = winreg.OpenKey(winreg.HKEY_CLASSES_ROOT,
                                 _prog + r'\shell\open\command')
            _cmd = winreg.QueryValueEx(_k2, '')[0]
            winreg.CloseKey(_k2)
        except Exception:                          # noqa: BLE001
            continue
        _m = re.match(r'^\s*"([^"]+)"', _cmd or '')
        if not _m:
            _m = re.match(r'^\s*(\S+\.exe)', _cmd or '', re.I)
        if _m and os.path.isfile(_m.group(1)):
            return _m.group(1), _prog
    return None


def _open_page(port):
    """用**系统默认浏览器**打开外壳页面（只在端口真起来之后调）

    2026-12-15 实测与用户定调：
      ① 这台机器上 os.startfile('http://...') / webbrowser.open 都是「不报错也不起浏览器」；
      ② Edge/Chrome 在管理员权限下会以返回码 21 立刻退出，只有非管理员的会话才正常；
      ③ 用户明确要求：只用真正的默认浏览器，不要在几个浏览器之间乱跳。
    所以这里只做三件事：读默认浏览器 → 直起它 → 不行才把地址交回系统 ShellExecute。
    """
    url = 'http://127.0.0.1:%d/' % port
    _def = _default_browser()
    if _def:
        _exe, _prog = _def
        try:
            _p = subprocess.Popen([_exe, url], close_fds=True,
                                  creationflags=0x08000000)   # 0x08000000=不弹黑框
            time.sleep(1.5)
            if _p.poll() is None:
                log('页面用默认浏览器打开：%s（%s，pid=%d）'
                    % (_prog, os.path.basename(_exe), _p.pid))
                return url
            log('默认浏览器 %s 起来就退了（返回码 %s），改为交给系统打开'
                % (os.path.basename(_exe), _p.returncode))
        except Exception as _e:                    # noqa: BLE001
            log('默认浏览器起不来：%r' % (_e,))
    else:
        log('查不到系统默认浏览器，直接交给系统打开')
    try:
        os.startfile(url)
        log('页面交给系统默认浏览器（startfile）')
    except Exception as _e:                        # noqa: BLE001
        log('系统默认浏览器也起不来：%r' % (_e,))
    return url


def _ensure_page(port, wait=2.5):
    """双击后页面必须自己弹出来：等一会儿还没有页面来 ping，就自己开一次。

    2026-12-15 用户反馈「反应有点慢」：原来等 8 秒才开始开页面，体感就是双击后发呆。
    现在只等 2.5 秒（够 launch.py 那边先开的情况），没页面就自己直起浏览器。
    """
    _t0 = time.time()
    while time.time() - _t0 < wait:
        if _PAGE.get('seen'):
            return
        time.sleep(0.3)
    if _PAGE.get('seen'):
        return
    log('启动后 %.1f 秒没等到页面连上来，自己打开一次：%s' % (wait, _open_page(port)))


def main():
    import argparse
    global PORT
    ap = argparse.ArgumentParser()
    ap.add_argument('--port', type=int, default=PORT)
    ap.add_argument('--provider', default=None)
    a = ap.parse_args()
    PORT = a.port

    # ① 端口上已经有外壳在跑：不再起第二个，只把页面指过去（双击第二次不再「没反应」）
    _run = _probe_self(PORT)
    log('启动检查：端口 %d %s' % (PORT, ('已有外壳在跑（%s）' % _run.get('title')) if _run else '空闲或可换'))
    if _run:
        log('已有外壳在 %d 端口运行（%s），这次只打开它的页面，不再起第二个'
            % (PORT, _run.get('title')))
        print('已在运行：%s' % _open_page(PORT))
        return

    # ② 端口被别的程序占了：往后找一个空端口用，别因此起不来
    _open_after_bind = False
    if not _port_free(PORT):
        _alt = _free_port(PORT + 1)
        if not _alt:
            log('端口 %d 被别的程序占用，往后 20 个端口也没空' % PORT)
            print('端口 %d 被别的程序占用，且没有可用端口' % PORT)
            raise SystemExit(2)
        log('端口 %d 被别的程序占用，这次改用 %d' % (PORT, _alt))
        PORT = _alt
        _open_after_bind = True
    if a.provider and a.provider != PROV.name:
        globals()['PROV'] = Provider(a.provider)

    os.makedirs(CACHE_DIR, exist_ok=True)
    try:
        _report.install(BASE, CACHE_DIR, version=BUILD_ID, build_id=BUILD_ID,
                        provider=PROV.name, role='server')
    except Exception:                              # noqa: BLE001
        pass
    # 2026-12-15 用户反馈「半天才出来」：频道表 / 节目单原来在 bind 之前同步拉，
    # 端口要等它们拉完才开始听——页面就干等好几秒。改成先 bind 再后台预热，
    # 页面请求进来时 ensure_channels/ensure_epg 会自己按需补（页面会先出骨架）。
    def _warm():
        try:
            ensure_channels(force=True)
        except Exception as _e:                    # noqa: BLE001
            log('预热频道表失败（不影响起服务）: %r' % (_e,))
        try:
            if PROV.caps.get('epg'):
                ensure_epg(force=True)
        except Exception as _e:                    # noqa: BLE001
            log('预热节目单失败（不影响起服务）: %r' % (_e,))

    threading.Thread(target=_background, daemon=True).start()
    threading.Thread(target=_health_loop, daemon=True).start()   # 全量可播性巡检（低并发）
    threading.Thread(target=_page_watch_loop, daemon=True).start()   # 页面关了自动退出（seq=15）
    threading.Thread(target=_logo_prefetch_loop, daemon=True).start()   # 台标后台预取（seq=25）

    try:
        srv = ThreadingHTTPServer(('0.0.0.0', PORT), Handler)
    except OSError:
        _run = _probe_self(PORT)                   # 刚好被另一个外壳抢先绑上了
        if _run:
            log('端口刚被另一个外壳绑上，直接打开它的页面')
            print('已在运行：%s' % _open_page(PORT))
            return
        raise
    log('外壳已启动：版本=%s  线路=%s  端口=%d  频道=%d  点播=%s'
        % (BUILD_ID, PROV.name, PORT, len(_cache['ch']), '有' if PROV.caps.get('vod') else '无'))
    # 热更通道：端口起来后自证 + 定时查补丁。通道坏了只少热更，绝不影响放片。
    try:
        if BASE not in sys.path:
            sys.path.insert(0, BASE)
        import hotpatch_shell as _hp
        _hp.set_app_version(BUILD_ID)
        _hp.start_watchdog(PORT, '/api/diag')
    except Exception as _e:                        # noqa: BLE001
        log('热更通道没起来（不影响播放）: %r' % (_e,))
    print('本机  http://127.0.0.1:%d/' % PORT)
    print('局域网 http://%s:%d/' % (lan_ip(), PORT))
    if _open_after_bind:                            # 换了端口，页面得我们自己开
        _open_page(PORT)
    else:
        # 正常启动：exe 里 launch.py 那次打开在本机会静默失败，这里补一道
        threading.Thread(target=_ensure_page, args=(PORT,), daemon=True).start()
    threading.Thread(target=_warm, daemon=True).start()   # 频道表/节目单后台预热
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        pass


if __name__ == '__main__':
    main()
