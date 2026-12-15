# -*- coding: utf-8 -*-
"""万能线路适配器：只要手上有「m3u/m3u8 清单 + 可选 xmltv 节目单」就能用。

config.json 里填：
  "provider": "m3u",
  "m3u_path":  "F:\某个\播放清单.m3u",       # 必填
  "xmltv_path":"F:\某个\节目单.xml"          # 可不填

清单里认这些写法（都算可选，没写的自动降级）：
  #EXTINF:-1 tvg-id="cctv1" tvg-name="CCTV-1" group-title="央视",CCTV-1 综合
  http://.../index.m3u8
没有 tvg-id 就用频道名当 id，没有 group-title 归到「未分组」。
"""
import base64
import os
import re
import sys
import urllib.parse
import urllib.request

NAME = 'm3u 清单'
DESC = '直接吃现成的 m3u/xmltv 文件，任何线路都能接'
CAPS = {'live': True, 'vod': True, 'search': True, 'poster': False,
        'episodes': False, 'variant': True, 'seg': True}

_HERE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))

# 线路适配器是按文件单独加载的（不是包），所以同目录的 _meta.py 要手动载一次。
# 左栏的分类算法只有一份，m3u 与「转发示例」共用，免得各写一份、各漏一处。
_META = None


def _meta():
    global _META
    if _META is None:
        import importlib.util as _iu
        p = os.path.join(os.path.dirname(os.path.abspath(__file__)), '_meta.py')
        spec = _iu.spec_from_file_location('iptv_vod_meta', p)
        m = _iu.module_from_spec(spec)
        spec.loader.exec_module(m)
        _META = m
    return _META


def _cfg_paths():
    """配置一样的顺序：exe 同级 → IPTV_CONFIG → IPTV_BASE → 包内那份。
    不看外层那份就会出现「照说明改了 config.json 却一直说没配置」的死结。"""
    out = []
    if getattr(sys, 'frozen', False):
        out.append(os.path.join(os.path.dirname(os.path.abspath(sys.executable)), 'config.json'))
    for k in ('IPTV_CONFIG', 'IPTV_BASE'):
        v = os.environ.get(k)
        if v:
            out.append(v if v.lower().endswith('.json') else os.path.join(v, 'config.json'))
    out.append(os.path.join(_HERE, 'config.json'))
    return out


def _cfg():
    import json
    for p in _cfg_paths():
        try:
            with open(p, encoding='utf-8-sig', errors='ignore') as f:
                return json.load(f)
        except Exception:
            continue
    return {}


def _paths():
    cfg = _cfg()
    m3u = (cfg.get('m3u_path') or os.environ.get('IPTV_M3U') or '').strip()
    xml = (cfg.get('xmltv_path') or os.environ.get('IPTV_XMLTV') or '').strip()
    return m3u, xml


_EXTINF = re.compile(r'^#EXTINF:(-?\d+)(.*),(.*)$')


def _parse():
    m3u, _ = _paths()
    if not m3u or not os.path.isfile(m3u):
        raise RuntimeError('没配置 m3u_path，或文件不存在：%s' % m3u)
    rows, cur = [], None
    with open(m3u, encoding='utf-8-sig', errors='ignore') as f:
        for line in f:
            line = line.strip()
            if not line:
                continue
            if line.startswith('#EXTINF'):
                m = _EXTINF.match(line)
                attrs, title = (m.group(2) if m else ''), (m.group(3) if m else '')
                g = re.search(r'group-title="([^"]*)"', attrs)
                i = re.search(r'tvg-id="([^"]*)"', attrs)
                n = re.search(r'tvg-name="([^"]*)"', attrs)
                lg = re.search(r'tvg-logo="([^"]*)"', attrs)
                name = (n.group(1) if n else '').strip() or title.strip()
                cur = {'code': (i.group(1) if i else '').strip() or name,
                       'name': name, 'group': (g.group(1) if g else '').strip() or '未分组',
                       'num': '', 'logo': (lg.group(1) if lg else '').strip()}
            elif line.startswith('#'):
                continue
            elif cur is not None:
                cur['url'] = line
                rows.append(cur)
                cur = None
    # 相同 tvg-id 不再丢后面的地址：第一条是主源，其余按清单顺序作备用源。
    # 分组只认完全相同的原始频道码，不做模糊台名合并，避免错并不同频道。
    index, out = {}, []
    for r in rows:
        code = r['code']
        if code in index:
            out[index[code]]['sources'].append(r['url'])
            continue
        r['sources'] = [r['url']]
        index[code] = len(out)
        out.append(r)
    return out


def channels():
    rows = _parse()
    for k, r in enumerate(rows, 1):
        r['num'] = '%03d' % k
        # 频道码要塞进 URL，字符之外的一律替换掉
        r['code'] = re.sub(r'[^A-Za-z0-9_\-.]', '_', r['code'])[:64] or ('ch%d' % k)
    return rows


def epg():
    _, xml = _paths()
    if not xml or not os.path.isfile(xml):
        return {}
    import xml.etree.ElementTree as ET
    root = ET.parse(xml).getroot()
    out = {}
    for ch in root.findall('channel'):
        cid = ch.get('id') or ''
        for prog in root.findall('programme'):
            if prog.get('channel') != cid:
                continue
            st = (prog.get('start') or '')[:14]
            sp = (prog.get('stop') or '')[:14]
            if len(st) < 12 or len(sp) < 12:
                continue
            t = prog.findtext('title') or ''
            out.setdefault(cid, {'list': []})['list'].append(
                {'s': st[8:12], 'e': sp[8:12], 'n': t})
        lst = (out.get(cid) or {}).get('list') or []
        lst.sort(key=lambda x: x['s'])
        if lst:
            import time
            hhmm = time.strftime('%H%M')
            cur = next((p for p in lst if p['s'] <= hhmm < p['e']), None)
            idx = lst.index(cur) if cur else 0
            out[cid].update({
                'cur': cur['n'] if cur else '', 'cur_start': cur['s'] if cur else '',
                'cur_end': cur['e'] if cur else '',
                'next': lst[idx + 1]['n'] if idx + 1 < len(lst) else '',
                'next_start': lst[idx + 1]['s'] if idx + 1 < len(lst) else '',
            })
    return out


def live_playlist(code, host):
    """单台清单。

    公网源要经外壳取（2026-12-15）：m3u8 台一律给「分片清单」，段地址写成
    http://<host>/seg?u=...，由外壳带 UA、直连去取；否则播放器自己拉会 404/被代理拦，
    表现就是“台在、点开黑屏”。非 HLS 台仍然给原始地址，播放器直连照旧。
    """
    row = next((r for r in channels() if r['code'] == code), None)
    if not row:
        raise KeyError(code)
    if '.m3u8' in (row['url'] or '').lower():
        try:
            body = live_variant(code, 0, host)
            if host:
                body = body.replace('/seg?u=', 'http://%s/seg?u=' % host)
            return body
        except Exception:
            pass
    return '#EXTM3U\n#EXTINF:-1,%s\n%s\n' % (row['name'], row['url'])


# ---------------------------------------------------------------- 点播（可选）
# 想让这条线路也有「点播」，就在 config.json 再填一份点播清单：
#   "vod_m3u": "F:\\某个\\点播清单.m3u"
# 每一条 = 一部片（#EXTINF 的标题当片名，group-title 当分类），地址可以是 m3u8 或 mp4。
# 不填也不影响：点播页签照样在，只是显示「这条线路没有点播片库」。

def _vod_path():
    cfg = _cfg()
    return (cfg.get('vod_m3u') or os.environ.get('IPTV_VOD') or '').strip()


_VOD = {'path': '', 'mtime': 0.0, 'rows': []}


def _vod_rows():
    p = _vod_path()
    if not p or not os.path.isfile(p):
        return []
    try:
        mt = os.path.getmtime(p)
    except Exception:
        mt = 0.0
    if _VOD['path'] == p and _VOD['mtime'] == mt:
        return _VOD['rows']
    rows, cur = [], None
    with open(p, encoding='utf-8-sig', errors='ignore') as f:
        for line in f:
            line = line.strip()
            if not line:
                continue
            if line.startswith('#EXTINF'):
                m = _EXTINF.match(line)
                title = (m.group(3) if m else '').strip()
                attrs = m.group(2) if m else ''
                g = re.search(r'group-title="([^"]*)"', attrs)
                cur = {'name': title or '未命名',
                       'cat': (g.group(1) if g else '').strip() or '未分类'}
            elif line.startswith('#'):
                continue
            elif cur is not None:
                cur['url'] = line
                rows.append(cur)
                cur = None
    out = []
    for i, r in enumerate(rows, 1):
        if not r.get('url'):
            continue
        out.append({'pid': 'v%05d' % i, 'cid': 'c%05d' % i, 'name': r['name'],
                    'cat': r['cat'], 'sub': r['cat'], 'type': r['cat'], 'url': r['url']})
    _VOD.update({'path': p, 'mtime': mt, 'rows': out})
    return out


def _pick(kw):
    rows = _vod_rows()
    cat = kw.get('cat') or ''
    t = kw.get('type') or ''
    tag = kw.get('tag') or ''
    q = (kw.get('kw') or '').strip()
    if cat:
        rows = [r for r in rows if r['cat'] == cat]
    if t and t != '全部':
        rows = [r for r in rows if r['cat'] == t]
    if tag:
        rows = [r for r in rows if tag in (r['name'] + r['cat'])]
    if q:
        rows = [r for r in rows if q in r['name']]
    return rows


def vod_items(cat=None, kw=None, offset=0, limit=0, type=None, yb=None, fk=False,
              sort=None, tag=None):
    rows = _pick({'cat': cat, 'kw': kw, 'type': type, 'tag': tag})
    total = len(rows)
    off = max(0, int(offset or 0))
    lim = int(limit or 0)
    part = rows[off:off + lim] if lim > 0 else rows[off:]
    return total, [{'pid': r['pid'], 'cid': r['cid'], 'name': r['name'],
                    'cat': r['cat'], 'sub': r['sub'], 'type': r['type'],
                    'img': '', 'year': '', 'res': '', 'desc': ''} for r in part]


def vod_meta():
    rows = _vod_rows()
    groups = {}
    for r in rows:
        groups[r['cat']] = groups.get(r['cat'], 0) + 1
    types, bands, tags = _meta().build_meta(rows)
    return {'total': len(rows), 'groups': groups,
            'types': types, 'bands': bands, 'tags': tags,
            'subs': dict(groups), 'sample': [], 'building': False,
            'note': '' if rows else '这条线路没有点播片库（可在 config.json 填 vod_m3u）'}


def vod_search(kw, limit=60):
    rows = _pick({'kw': kw})
    part = rows[:max(1, int(limit or 60))]
    return len(rows), [{'pid': r['pid'], 'cid': r['cid'], 'name': r['name'],
                        'cat': r['cat'], 'img': '', 'desc': ''} for r in part]


def vod_playlist(pid, cid, host):
    for r in _vod_rows():
        if r['pid'] == pid and r['cid'] == cid:
            return '#EXTM3U\n#EXTINF:-1,%s\n%s\n' % (r['name'], r['url']), 1
    raise KeyError('%s/%s' % (pid, cid))



# ---------------------------------------------------------------- 分片代理（2026-12-15）
# 为什么要代理：公网源里有一批（央视 1~17）只认特定 UA，播放器自己取必 404；
# 而且挂了代理时播放器走系统代理会被国内源拒。这里让外壳代取：清单换成分片地址，
# 分片由 /seg 带 UA、走直连去取（按网络线路已经置了 NO_PROXY）。
UA = 'AptvPlayer-UA'
_PL_TTL = 3.0
_PL_CACHE = {}


def _b64(u):
    return base64.urlsafe_b64encode(u.encode('utf-8')).decode('ascii').rstrip('=')


def _unb64(s):
    return base64.urlsafe_b64decode(s + '=' * (-len(s) % 4)).decode('utf-8', 'ignore')


def dec(u):
    """外壳 /seg?u=<b64> 里那一串换回原始地址；不是 b64 就原样返回。"""
    if isinstance(u, str) and u and not u.lower().startswith('http'):
        try:
            return _unb64(u)
        except Exception:
            return u
    return u


def _direct_open(url, timeout=12, rng=None):
    op = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    h = {'User-Agent': UA, 'Accept': '*/*'}
    if rng:
        h['Range'] = rng
    return op.open(urllib.request.Request(url, headers=h), timeout=timeout)


def _is_hls(url, body):
    return body.lstrip()[:7] == '#EXTM3U' or '.m3u8' in (url or '').lower()


def live_variant(code, idx, host):
    """分片清单：上游 m3u8 的每一片改写成 /seg?u=<b64>，交给外壳带 UA 直连取。"""
    row = next((r for r in channels() if r['code'] == code), None)
    if not row:
        raise KeyError(code)
    url = row['url']
    try:
        with _direct_open(url, timeout=12) as r:
            body = r.read().decode('utf-8', 'ignore')
    except Exception:
        body = ''
    if not _is_hls(url, body):
        # 不是 HLS（直接一条 TS/FLV 流）：交给播放器照老样子直连，别硬包成 m3u8
        return '#EXTM3U\n#EXTINF:-1,%s\n%s\n' % (row['name'], url)
    # 主清单（#EXT-X-STREAM-INF）要先下钻到变体清单，再改分片；
    # 否则播放器会把「子清单地址」当分片来取，取回来是清单，直接黑屏。
    base = url
    if '#EXT-X-STREAM-INF' in body:
        sub = ''
        seen = False
        for line in body.splitlines():
            s = line.strip()
            if s.startswith('#EXT-X-STREAM-INF'):
                seen = True
                continue
            if seen and s and not s.startswith('#'):
                sub = urllib.parse.urljoin(url, s)
                break
        if sub:
            try:
                with _direct_open(sub, timeout=12) as r:
                    body = r.read().decode('utf-8', 'ignore')
                base = sub
            except Exception:
                pass
    out = []
    for line in body.splitlines():
        s = line.strip()
        if not s:
            continue
        if s.startswith('#'):
            out.append(s)
            continue
        out.append('/seg?u=' + _b64(urllib.parse.urljoin(base, s)))
    if not out or not out[0].startswith('#EXTM3U'):
        out.insert(0, '#EXTM3U')
    return '\n'.join(out) + '\n'


def seg_stream(u, rng=None):
    """分片流式转发：外壳 /seg 优先用这条，边下边发。

    有些公开源不认 Range（带 Range 直接 404），所以带 Range 失败就退回整片取，
    别让「播放器要 Range」把整台卡死。
    """
    url = dec(u)
    try:
        r = _direct_open(url, timeout=30, rng=rng)
    except Exception:
        if not rng:
            raise
        r = _direct_open(url, timeout=30, rng=None)
    hd = {'Content-Type': r.headers.get('Content-Type') or 'video/mp2t',
          'Content-Length': r.headers.get('Content-Length'),
          'Content-Range': r.headers.get('Content-Range')}
    return r.status, hd, r


def seg(u, rng=None):
    """取一片：带 UA 直连取回，Range 原样转给上游。"""
    url = dec(u)
    with _direct_open(url, timeout=30, rng=rng) as r:
        body = r.read()
        return r.status, body, r.headers


class _Svc:
    """给外壳「边下边发 / 分片取流」用的最小接口。"""
    UA = UA
    dec = staticmethod(dec)


def _svc():
    return _Svc