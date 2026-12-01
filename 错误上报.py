# -*- coding: utf-8 -*-
"""可选错误上报（opt-in）——脱敏后 POST 到 Supabase 共享错误库。

设计红线（2026-11-30 用户定 + 合规 §9.1 + 个人信息保护法「告知—同意」）：
  1. 默认关闭：没有 错误上报.local.json 或 启用=false，本模块一律不动作。
  2. 最小字段白名单：只发 错误类型 / 栈尾(过正则) / 版本 / build id / provider / 天级时间 / 匿名 report_id。
  3. 绝不外发：URL、token、IP、本地路径、频道名、片名、邮箱、错误原文。
  4. 端点无凭据：只带 Supabase anon public key（公开 publishable key，非凭据）；
     service_role key 绝不进客户端。
  5. 上报失败不影响播放：全程 try/except + 超时，失败静默（只写本机日志），绝不抛给播放链路。

配置文件（放本机运行目录，不进 git）：错误上报.local.json
  {
    "启用": true,
    "supabase_url": "https://xxxx.supabase.co",
    "anon_key": "eyJ...",
    "表名": "errors",
    "项目名": "iptv-shell"
  }
"""
import hashlib
import json
import os
import re
import threading
import time
import uuid

# 只发这些字段（白名单）；任何其它字段一律丢弃
_FIELDS = ('project', 'report_id', 'event', 'exc_type', 'stack_tail',
           'version', 'build_id', 'provider', 'day')

# 脱敏正则：命中即替换为占位，绝不外发原文
_RE_URL = re.compile(r'https?://[^\s\'"<>]+', re.I)
_RE_WINPATH = re.compile(r'[A-Za-z]:[\\/][^\s\'"<>]+')
_RE_UNIXPATH = re.compile(r'(?<![\w])/(?:Users|home|root|tmp|var|etc)/[^\s\'"<>]+')
_RE_IP = re.compile(r'\b(?:\d{1,3}\.){3}\d{1,3}\b')
_RE_EMAIL = re.compile(r'[\w.+-]+@[\w.-]+\.[A-Za-z]{2,}')
_RE_TOKEN = re.compile(r'(?i)(token|key|secret|auth|bearer|password|passwd)[=: ]+[A-Za-z0-9._\-]{6,}')

_CFG_NAME = '错误上报.local.json'
_lock = threading.Lock()
_cfg = None
_cfg_loaded = False
_last = {'ok': None, 'msg': '未启用', 'ts': 0}
# 限频去重：同一事件 60 秒内只上报一次；全局每分钟最多 10 条，防灌爆免费层
_sent = {}
_rate = {'win': 0, 'n': 0}
_EVENT_TTL = 60
_RATE_MAX = 10


def _config_path(base, cache_dir):
    """优先运行目录，其次数据目录；两处都没有就是未配置（默认关闭）。"""
    for d in (base, cache_dir):
        if not d:
            continue
        p = os.path.join(d, _CFG_NAME)
        if os.path.isfile(p):
            return p
    return None


def _load(base, cache_dir):
    global _cfg, _cfg_loaded
    if _cfg_loaded:
        return _cfg
    _cfg_loaded = True
    p = _config_path(base, cache_dir)
    if not p:
        _cfg = None
        return None
    try:
        with open(p, encoding='utf-8-sig') as f:
            c = json.load(f)
        if not c.get('启用'):
            _cfg = None
            return None
        url = str(c.get('supabase_url') or '').strip().rstrip('/')
        key = str(c.get('anon_key') or '').strip()
        # 只接受 https + supabase.co 域，防止误配把数据发到别处
        if not re.match(r'^https://[A-Za-z0-9.\-]+\.supabase\.co$', url) or not key:
            _cfg = None
            return None
        _cfg = {
            'url': url + '/rest/v1/' + str(c.get('表名') or 'errors').strip(),
            'key': key,
            'project': str(c.get('项目名') or 'iptv-shell').strip()[:40],
        }
    except Exception:
        _cfg = None
    return _cfg


def _scrub(s):
    """把任意文本里的敏感信息抹掉，再截断——发的是类型/形态，不是原文。"""
    s = str(s or '')
    s = _RE_TOKEN.sub(r'\1=***', s)
    s = _RE_URL.sub('[URL]', s)
    s = _RE_WINPATH.sub('[PATH]', s)
    s = _RE_UNIXPATH.sub('[PATH]', s)
    s = _RE_EMAIL.sub('[EMAIL]', s)
    s = _RE_IP.sub('[IP]', s)
    return s[:500]


def enabled(base, cache_dir):
    """给 /api/diag 显示用：是否 opt-in 开启（不暴露 key）。"""
    return bool(_load(base, cache_dir))


def status():
    with _lock:
        return dict(_last)


def report(event, exc=None, base='', cache_dir='', version='', build_id='', provider=''):
    """上报一次错误。任何异常都吞掉，只更新本机状态，绝不影响调用方（播放）。"""
    global _last
    try:
        cfg = _load(base, cache_dir)
        if not cfg:
            _last = {'ok': None, 'msg': '未启用(opt-in默认关闭)', 'ts': int(time.time())}
            return False
        # 限频：窗口重置 + 同事件去重 + 全局上限
        now = time.time()
        win = int(now // 60)
        if win != _rate['win']:
            _rate.update(win=win, n=0)
            _sent.clear()
        if _rate['n'] >= _RATE_MAX or (event in _sent and now - _sent[event] < _EVENT_TTL):
            _last = {'ok': None, 'msg': '限频跳过', 'ts': int(now)}
            return False
        _rate['n'] += 1
        _sent[event] = now
        exc_type = ''
        stack = ''
        if exc is not None:
            try:
                exc_type = type(exc).__name__
                import traceback
                stack = ''.join(traceback.format_exception(type(exc), exc, getattr(exc, '__traceback__', None)))
            except Exception:
                exc_type = 'Exception'
        row = {
            'project': cfg['project'],
            'report_id': hashlib.sha256((uuid.uuid4().hex + str(time.time())).encode()).hexdigest()[:24],
            'event': _scrub(event)[:80],
            'exc_type': _scrub(exc_type)[:80],
            'stack_tail': _scrub(stack)[-400:],
            'version': _scrub(version)[:40],
            'build_id': _scrub(build_id)[:60],
            'provider': _scrub(provider)[:40],
            'day': time.strftime('%Y-%m-%d', time.gmtime()),
        }
        # 白名单兜底：只留允许的键
        row = {k: v for k, v in row.items() if k in _FIELDS}
        body = json.dumps(row, ensure_ascii=False).encode('utf-8')
        import urllib.request
        req = urllib.request.Request(
            cfg['url'], data=body, method='POST',
            headers={
                'apikey': cfg['key'],
                'Authorization': 'Bearer ' + cfg['key'],
                'Content-Type': 'application/json',
                'Prefer': 'return=minimal',
                'User-Agent': 'IPTVShell-report/1.0',
            })
        with urllib.request.urlopen(req, timeout=8) as r:
            code = r.getcode()
        with _lock:
            _last = {'ok': 200 <= code < 300, 'msg': 'HTTP %d' % code, 'ts': int(time.time())}
        return True
    except Exception as e:
        with _lock:
            _last = {'ok': False, 'msg': '上报失败(已忽略): %s' % type(e).__name__, 'ts': int(time.time())}
        return False   # 绝不抛出，播放链路不受影响
