# -*- coding: utf-8 -*-
"""按网络：同一套外壳，按当前网络自动选线路（2026-12-15 通用版）。

在家（运营商家宽）→ 走「转发示例」+ 家里那份真线：频道表、节目单、回看、点播都在。
换到别的网络 → 自动切到公网清单（m3u），不至于一个台都没有。
标题、副标题跟着当前网络显示运营商字样：家里是「中国电信 IPTV / 家里宽带 · 直连」，
在外面是「中国移动 IPTV / 中国移动」这种。

判定规则（用户定死的一条）：
  1. 让家里真线自己签一次址，**签出任何频道（≥1 台）就算「在家」**；
  2. 一台都签不出来（换网后被 403/503 拒、token 失效、没凭证）才降级公网清单；
  3. 调试可强制：环境变量 IPTV_LINE=家里 / 外面。
  4. 每隔 90 秒可以重新判一次，笔记本换个网不用重开程序，下次取频道自动换线。

为什么不在外面也走真线：运营商按开户宽带出口 IP 鉴权，换网络必被拒，这是红线里
「不异地转发、不共享账号」的同一条，所以外面只能用公开清单。

通用性（不依赖 config 里写死的路径）：
  直播数据服务.py 查找顺序：IPTV_SVC_PY → config.svc_py → exe 同级 → exe/_internal →
    %LOCALAPPDATA%\\IPTV外壳（放一份自己指向的服务即可）
  公网清单.m3u  查找顺序：IPTV_M3U → config.m3u_path → exe 同级 → providers 目录 →
    %LOCALAPPDATA%\\IPTV外壳（放一份自己的清单即可）
  找到就写回环境变量，因此 config 只改 provider 一处，换机器、从无到有都不用改别的。

目录要求：本文件必须和「转发示例.py」「m3u.py」放同一个 providers 目录。
"""
import importlib.util
import json
import os
import sys
import threading
import time
import urllib.request

NAME = '按网络'
DESC = '按当前网络自动选线路：在家走真线，换网自动用公网清单，标题跟着网络显示运营商'

_HERE = os.path.dirname(os.path.abspath(__file__))
_PROBE_TIMEOUT = 10          # 家里线路签址最多等这么久，超时就当不在家
_REJUDGE = 90                # 秒；过了这么久再取数据就重新判一次线路

# 外壳会从本模块里挑这些名字装能力；只把选中线路真正有的函数露出来
_FUNCS = ('channels', 'epg', 'live_playlist', 'epg_day', 'catchup', 'live_variant',
          'seg', 'seg_stream', 'vod_items', 'vod_meta', 'vod_search', 'vod_episodes',
          'vod_playlist', 'vod_check', 'poster', 'token_error', 'token_help')


# ---------------------------------------------------------------- 环境探测

def _exe_dir():
    if getattr(sys, 'frozen', False):
        return os.path.dirname(os.path.abspath(sys.executable))
    return os.path.dirname(os.path.dirname(_HERE))


def _appdata_dir():
    return os.path.join(os.environ.get('LOCALAPPDATA') or '', 'IPTV外壳')


def _expand(p):
    return os.path.expandvars((p or '').strip().strip('"'))


def _cfg_paths():
    """和 m3u / 转发示例 一样的顺序：exe 同级 → IPTV_CONFIG → IPTV_BASE → 包内那份"""
    out = []
    if getattr(sys, 'frozen', False):
        out.append(os.path.join(_exe_dir(), 'config.json'))
    for k in ('IPTV_CONFIG', 'IPTV_BASE'):
        v = os.environ.get(k)
        if v:
            out.append(v if v.lower().endswith('.json') else os.path.join(v, 'config.json'))
    out.append(os.path.join(os.path.dirname(_HERE), 'config.json'))
    return out


def _load_cfg():
    for p in _cfg_paths():
        try:
            with open(p, 'r', encoding='utf-8-sig') as f:
                return json.load(f) or {}
        except Exception:
            continue
    return {}


def _find_svc():
    cfg = _load_cfg()
    cands = []
    for p in (os.environ.get('IPTV_SVC_PY'), cfg.get('svc_py')):
        if p:
            cands.append(_expand(p))
    ed = _exe_dir()
    cands += [os.path.join(ed, '直播数据服务.py'),
              os.path.join(ed, '_internal', '直播数据服务.py'),
              os.path.join(_appdata_dir(), '直播数据服务.py')]
    for c in cands:
        if c and os.path.isfile(c):
            return c
    return ''


def _find_m3u():
    cfg = _load_cfg()
    ed = _exe_dir()
    cands = [_expand(os.environ.get('IPTV_M3U')),
             _expand(cfg.get('m3u_path')),
             os.path.join(ed, '公网清单.m3u'),
             os.path.join(_HERE, '公网清单.m3u'),
             os.path.join(_appdata_dir(), '公网清单.m3u')]
    for c in cands:
        if c and os.path.isfile(c):
            return c
    return ''


def _operator():
    """当前出口是哪个运营商；连不上就不写，界面退回「当前网络」。
    2026-12-18：境外出口（日本 / 美国…）也认出来，标题显示「日本 IPTV」而不是光秃秃「IPTV」。"""
    try:
        op = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        req = urllib.request.Request('https://myip.ipip.net',
                                     headers={'User-Agent': 'Mozilla/5.0'})
        txt = op.open(req, timeout=3).read().decode('utf-8', 'ignore')
    except Exception:
        return ''
    # 返回形如：当前 IP：1.2.3.4  来自于：云南 曲靖 电信
    for key, full in (('电信', '中国电信'), ('移动', '中国移动'), ('联通', '中国联通'),
                      ('广电', '中国广电'), ('铁通', '中国铁通'), ('教育网', '教育网')):
        if key in txt:
            return full
    # 没有国内运营商字样 → 多半是境外出口，取「来自于：」后面的地名（日本、美国…）
    for sep in ('来自于：', '来自于:'):
        if sep in txt:
            parts = txt.split(sep, 1)[1].split()
            if parts and parts[0] not in ('中国', 'China'):
                return parts[0]
            break
    return ''


# ---------------------------------------------------------------- 选线路

def _load(fn, modname):
    p = os.path.join(_HERE, fn)
    if not os.path.isfile(p):
        raise RuntimeError('providers 目录里找不到 %s' % fn)
    spec = importlib.util.spec_from_file_location(modname, p)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _home_ok(home):
    box = {}

    def run():
        # 2026-12-15：真线依赖自己的账号文件，换机器/换网时那一层会抛 SystemExit（不是 Exception），
        # 以前逃到子线程外变成 thread-crash 报错；这里一律按「不在家」处理，只当作降级理由。
        try:
            box['n'] = len(home.channels() or [])
        except BaseException as e:
            box['err'] = '%s: %s' % (type(e).__name__, str(e)[:160])

    t = threading.Thread(target=run, daemon=True)
    t.start()
    t.join(_PROBE_TIMEOUT)
    if t.is_alive():
        return False, '家里线路 %d 秒没应答' % _PROBE_TIMEOUT
    n = box.get('n', 0)
    if n >= 1:
        return True, '家里线路可用 %d 台' % n
    return False, '家里线路签不出频道（%s）' % (box.get('err') or '0 台')


def _pick():
    """返回 (模块, 线路名, 判定说明)"""
    m3u_path = _find_m3u()
    if m3u_path:
        os.environ['IPTV_M3U'] = m3u_path

    force = (os.environ.get('IPTV_LINE') or '').strip()
    if force in ('家里', '外面'):
        if force == '家里':
            return _load('转发示例.py', 'iptv_line_home'), '家里', 'IPTV_LINE 强制指定家里线路'
        return _load('m3u.py', 'iptv_line_out'), '外面', 'IPTV_LINE 强制指定公网清单'

    svc = _find_svc()
    if not svc:
        return _load('m3u.py', 'iptv_line_out'), '外面', '本机没有真线凭证，用公网清单'
    os.environ['IPTV_SVC_PY'] = svc

    try:
        home = _load('转发示例.py', 'iptv_line_home')
    except BaseException as e:
        return _load('m3u.py', 'iptv_line_out'), '外面', '家里线路加载失败：%s' % str(e)[:120]

    ok, why = _home_ok(home)
    if ok:
        return home, '家里', why
    out = _load('m3u.py', 'iptv_line_out')
    return out, '外面', why


_STATE = {'mod': None, 'line': '', 'why': '', 'at': 0.0}
_LOCK = threading.Lock()


def _direct_env():
    """公网清单走直连：本机常挂着代理（比如「一键连日本」），让国内台走代理会被拒/卡死，
    表现就是「只剩几个英文台、央视全没了」。置 NO_PROXY 后取流不再经过系统代理。"""
    os.environ['NO_PROXY'] = '*'
    os.environ['no_proxy'] = '*'


def _ensure(force=False):
    """到点就重新判一次线路，换网不用重开程序。"""
    with _LOCK:
        fresh = _STATE['mod'] is not None and (not force) and (time.time() - _STATE['at'] < _REJUDGE)
        if fresh:
            return _STATE['mod']
        mod, line, why = _pick()
        if line != '家里':
            _direct_env()
        _STATE.update(mod=mod, line=line, why=why, at=time.time())
        return mod


def _bind():
    """把选中线路的函数挂到本模块上；换线后重新挂。"""
    mod = _STATE['mod']
    for n in _FUNCS:
        f = getattr(mod, n, None)
        if callable(f):
            globals()[n] = f
        elif n in globals():
            del globals()[n]
    # seg_stream 要单独处理：外层一看「有这个函数」就去调，线路没实现就每片刷一条警告。
    # 线路没这能力就把壳收起来，外壳按「没有」直接整段取片，不报错、不刷日志。
    _w = globals().get('_SEG_WRAP')
    if _w is not None:
        if callable(getattr(mod, 'seg_stream', None)):
            globals()['seg_stream'] = _w
        else:
            globals().pop('seg_stream', None)


def _call(name, *a, **kw):
    mod = _ensure()
    fn = getattr(mod, name, None)
    if not callable(fn):
        raise RuntimeError('当前线路（%s）没有实现 %s' % (_STATE['line'], name))
    try:
        return fn(*a, **kw)
    except Exception:
        # 线路突然用不了（换网、掉线）→ 立刻重判一次再试
        _ensure(force=True)
        _bind()
        fn = getattr(_STATE['mod'], name, None)
        if not callable(fn):
            raise
        return fn(*a, **kw)


_ensure()
_bind()

# 标题跟着网络走：家里走电信真线，外面显示当前出口运营商
if _STATE['line'] == '家里':
    TITLE = '中国电信 IPTV'
    SUB = '家里宽带 · 直连'
else:
    _OP = _operator()
    TITLE = (_OP + ' IPTV') if _OP else 'IPTV'
    SUB = (_OP + ' · 公网直连') if _OP else '公网清单 · 直连'

# 能力以选中线路自己声明的为准；没声明就交给外壳按「函数在不在」推断
CAPS = dict(getattr(_STATE['mod'], 'CAPS', {}) or {})


def channels():
    return _call('channels')


def epg():
    return _call('epg')


def live_playlist(*a, **kw):
    return _call('live_playlist', *a, **kw)


def live_variant(*a, **kw):
    return _call('live_variant', *a, **kw)


def epg_day(*a, **kw):
    return _call('epg_day', *a, **kw)


def catchup(*a, **kw):
    return _call('catchup', *a, **kw)


def seg(*a, **kw):
    return _call('seg', *a, **kw)


def seg_stream(*a, **kw):
    return _call('seg_stream', *a, **kw)


_SEG_WRAP = seg_stream       # 换线时按线路有没有这个能力决定挂不挂（见 _bind）


def _svc():
    """外壳「边下边发」要借真线的解码函数 + UA：把当前线路的 _svc 原样递上去。
    2026-12-15：少了这一层，外壳报「线路没暴露 _svc」→ 每片都退整段取回，
    首帧从 1 秒拖到十几秒，日志还刷「边下边发：解地址失败」。"""
    mod = _ensure()
    f = getattr(mod, '_svc', None)
    if not callable(f):
        raise RuntimeError('当前线路（%s）没有外部服务，只能整段取片' % _STATE['line'])
    return f()


def vod_items(*a, **kw):
    return _call('vod_items', *a, **kw)


def vod_meta(*a, **kw):
    return _call('vod_meta', *a, **kw)


def vod_search(*a, **kw):
    return _call('vod_search', *a, **kw)


def vod_episodes(*a, **kw):
    return _call('vod_episodes', *a, **kw)


def vod_playlist(*a, **kw):
    return _call('vod_playlist', *a, **kw)


def vod_check(*a, **kw):
    return _call('vod_check', *a, **kw)


def poster(*a, **kw):
    return _call('poster', *a, **kw)


def token_error(*a, **kw):
    return _call('token_error', *a, **kw)


def token_help(*a, **kw):
    return _call('token_help', *a, **kw)


def status_extra():
    d = {'按网络': _STATE['line'], '判定': _STATE['why']}
    f = getattr(_STATE['mod'], 'status_extra', None)
    if callable(f):
        try:
            d.update(f() or {})
        except Exception:
            pass
    return d


_bind()      # 上面这些包装函数定义完再挂一次，线路没有的能力就收起来（不进界面、不刷日志）
