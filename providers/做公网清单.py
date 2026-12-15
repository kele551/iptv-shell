# -*- coding: utf-8 -*-
"""合并公网中文清单 → 名字统一成中文 → 去广告 → **直连（不走系统代理）** 验活 → 出兜底 m3u。

为什么要强制直连：本机常年挂着代理（比如「一键连日本」），走代理验活等于测「从境外能不能播」，
国内台会被误判成不能用，用户看到的就成了「只剩几个英文台」。兜底清单是给「不在家」的场景用的，
但出口还得走本机自己的宽带，所以全程 ProxyHandler({}) 直连。

2026-12-15 改（用户反馈「连日本后变英文、央视频道好多不显示」）：
  1. 台名一律中文：CCTV1 / CCTV-1 / cctv1 → CCTV-1 综合（1~17 全表 + 5+）；
  2. 多源合并后**按 CCTV 编号补齐**，只要有一条能播就进清单，不再因为英文名去重把央视整批丢掉；
  3. 同一台优先 IPv4 源（IPv6 在部分宽带/路由器上不通，表现为「台在、点开黑屏」）。

用法：python 做公网清单.py     → 在本文件同目录生成「公网清单.m3u」
（放进 providers 目录或安装目录，按网络线路会自动找到它）
"""
import os
import re
import time
import urllib.parse
import urllib.request
from concurrent.futures import ThreadPoolExecutor

OUT_DIR = os.path.dirname(os.path.abspath(__file__))
SOURCES = [
    # 中文名最全（央视 1~17），走 jsdelivr 镜像更快；域名源不通时还有下面的直连备用
    'https://cdn.jsdelivr.net/gh/fanmingming/live@main/tv/m3u/ipv6.m3u',
    'https://live.fanmingming.cn/tv/m3u/ipv6.m3u',
    'https://cdn.jsdelivr.net/gh/Kimentanm/aptv@master/m3u/iptv.m3u',          # IPv4 为主
    'https://cdn.jsdelivr.net/gh/vbskycn/iptv@master/tv/iptv4.m3u',            # 卫视/地方台多
    'https://iptv-org.github.io/iptv/countries/cn.m3u',
    'https://raw.githubusercontent.com/suxuang/myIPTV/main/ipv4.m3u',          # 大合集（1200+ 条，央视候选最多）
    'https://raw.githubusercontent.com/YueChan/Live/main/IPTV.m3u',
]
UA = ('Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 '
      '(KHTML, like Gecko) Chrome/120.0 Safari/537.36')
# 取流 UA：外壳那边（m3u.py 的 UA）与验活这里必须是同一个，否则「验得出、播不了」。
# 央视那批（aptv 的 CCTV1~17）只认 AptvPlayer-UA，换成浏览器 UA 直接 404。
PLAY_UA = 'AptvPlayer-UA'
BAD = re.compile(r'博彩|彩票|赌|娱乐城|皇冠|太阳城|澳彩|六合|时时彩|色情|成人|午夜|福利|约炮', re.I)
# 只留国内台：境外中文台/宗教台/海外版一律不进清单（合规 + 用户家里看的是国内台）
KEEP = re.compile(
    r'CCTV|卫视|CETV|CGTN|云南|曲靖|'
    r'anhui|fujian|gansu|guangdong|guangxi|guizhou|hainan|hebei|heilongjiang|henan|'
    r'hubei|hunan|jiangsu|jiangxi|jilin|liaoning|nei monggol|ningxia|qinghai|shaanxi|'
    r'shandong|shanghai|shanxi|sichuan|tianjin|xinjiang|xizang|yunnan|zhejiang|beijing|'
    r'chongqing|harbin|lanzhou|dongguan|guangzhou|xiamen|chifeng|anshun|chuxiong|yichang|'
    r'siping|tonghua|chaozhou|baicheng|qingdao|qtv|jingmen|hebi|jining|linyi|nantong|wuxi|'
    r'安徽|福建|甘肃|广东|广西|贵州|海南|河北|黑龙江|河南|湖北|湖南|江苏|江西|吉林|辽宁|'
    r'内蒙古|宁夏|青海|陕西|山东|上海|山西|四川|天津|新疆|西藏|浙江|北京|重庆|哈尔滨|'
    r'兰州|东莞|广州|厦门|赤峰|安顺|楚雄|宜昌|四平|通化|潮州|白城|青岛|荆门|鹤壁|济宁|'
    r'临沂|南通|无锡|苏州|南京|杭州|武汉|长沙|成都|西安|昆明|南宁|福州|南昌|合肥|太原|'
    r'石家庄|沈阳|长春|呼和浩特|乌鲁木齐|拉萨|银川|西宁|海口',
    re.I)
DROP = re.compile(r'CCTV-4 America|CCTV-4 Europe|CCTV\+|NTD|VoA|Peace TV|CGNTV|God Stands|'
                  r'DAAI|Angel TV|Lotus TV|TVBS|RTHK|Taiwan|BRICS', re.I)
TAGS = re.compile(r'[\[\(（【][^\]\)）】]*[\]\)）】]')

# 央视 1~17 的中文全名（用户要的是「CCTV-1 综合」这种，不是 CCTV1 / CCTV-1）
CCTV_CN = {
    1: '综合', 2: '财经', 3: '综艺', 4: '中文国际', 5: '体育', 6: '电影', 7: '国防军事',
    8: '电视剧', 9: '纪录', 10: '科教', 11: '戏曲', 12: '社会与法', 13: '新闻', 14: '少儿',
    15: '音乐', 16: '奥林匹克', 17: '农业农村',
}

# 源站只给英文名的台，统一翻成中文（用户 2026-12-15：「怎么全是英文」）
NAME_CN = {
    'cctvbilliards': 'CCTV-央视台球', 'cctvcultureofquality': 'CCTV-文化精品',
    'cctvgolftennis': 'CCTV-高尔夫网球', 'cctvhealth': 'CCTV-卫生健康',
    'cctvnostalgiatheater': 'CCTV-怀旧剧场', 'cctvstormfootball': 'CCTV-风云足球',
    'cctvstormmusic': 'CCTV-风云音乐', 'cctvstormtheater': 'CCTV-风云剧场',
    'cctvthefirsttheater': 'CCTV-第一剧场', 'cctvweapontechnology': 'CCTV-兵器科技',
    'cctvwomensfashion': 'CCTV-女性时尚', 'cctvworldgeography': 'CCTV-世界地理',
    'anhuitv': '安徽电视台', 'anshuncomprehensivenewschannel': '安顺综合新闻频道',
    'baichengtv': '白城电视台', 'cetv3': '中国教育3台', 'cgtn': '中国国际电视台 CGTN',
    'chaozhoupublicchannel': '潮州公共频道', 'chifengcomprehensivenewschanel': '赤峰综合新闻频道',
    'chuxiongnewschannel': '楚雄新闻频道', 'dongguancomprehensivenewschannel': '东莞综合新闻频道',
    'fujianchildrenschannel': '福建少儿频道', 'fujianstraitstv': '福建海峡卫视',
    'guangzhoutv': "广州电视台", 'harbincomprehensivenewschannel': '哈尔滨综合新闻频道',
    'harbinmoviechannel': '哈尔滨影视频道', 'hebeitv': '河北电视台',
    'hunaneconomychannel': '湖南经视频道', 'hunanentertainmentchannel': '湖南娱乐频道',
    'jilincitychannel': '吉林市频道', 'jilinlifestylechannel': '吉林生活频道',
    'jilinmoviechannel': '吉林影视频道', 'jilinruralchannel': '吉林乡村频道',
    'jingmencomprehensivenewschannel': '荆门综合新闻频道',
    'lanzhoucomprehensivenewschannel': '兰州综合新闻频道',
    'lanzhouculturetourismchannel': '兰州文旅频道', 'qtv2': '青岛2台', 'qtv5': '青岛5台',
    'sipingtv': '四平电视台', 'tonghuatv': '通化电视台', 'xiamenstartvchina': '厦门卫视',
    'xinjiangtv5': '新疆5套', 'xinjiangtv8': '新疆8套',
    'xizangtvchinese': '西藏卫视（汉语）', 'xizangtvtibetan': '西藏藏语卫视',
    'yichangsanxiageneralchannel': '宜昌三峡综合频道',
    'yichangsanxiatravellifechannel': '宜昌三峡旅游生活频道',
    'zhejianginternationalchannel': '浙江国际频道',
}

# 强制直连：不让 urllib 读系统代理
DIRECT = urllib.request.build_opener(urllib.request.ProxyHandler({}))


def fetch(url):
    req = urllib.request.Request(url, headers={'User-Agent': UA})
    with urllib.request.urlopen(req, timeout=30) as r:
        return r.read().decode('utf-8', 'ignore')


def parse(text):
    rows, cur = [], None
    for line in text.splitlines():
        line = line.strip()
        if not line:
            continue
        if line.startswith('#EXTINF'):
            m = re.match(r'^#EXTINF:(-?\d+)(.*),(.*)$', line)
            attrs, title = (m.group(2) if m else ''), (m.group(3) if m else '')
            g = re.search(r'group-title="([^"]*)"', attrs)
            n = re.search(r'tvg-name="([^"]*)"', attrs)
            raw = (n.group(1).strip() if n else '') or title.strip()
            cur = {'raw': raw, 'group': (g.group(1).strip() if g else ''), 'title': title.strip()}
        elif line.startswith('#'):
            continue
        elif cur is not None:
            cur['url'] = line
            rows.append(cur)
            cur = None
    return rows


def clean_name(raw):
    s = TAGS.sub(' ', raw)
    s = re.sub(r'\s+', ' ', s).strip(' -_|')
    s = re.sub(r'(?i)\b(\d{3,4}[pi]|HD|SD|UHD|FHD)\b', '', s).strip(' -_|')
    return re.sub(r'\s+', ' ', s)


def zh_name(raw):
    """把各种写法的央视名统一成「CCTV-N 中文名」；其余台保持中文原名。"""
    s = clean_name(raw)
    u = s.upper().replace(' ', '')
    m = re.match(r'^CCTV-?(\d{1,2})(\+)?', u)
    if m:
        num, plus = int(m.group(1)), bool(m.group(2))
        if plus:
            return 'CCTV-5+ 体育赛事'
        cn = CCTV_CN.get(num)
        return ('CCTV-%d %s' % (num, cn)) if cn else ('CCTV-%d' % num)
    if u in ('CCTV8K', 'CCTV-8K'):
        return 'CCTV-8K'
    if re.match(r'^CCTV\d?K$', u):
        return 'CCTV-8K' if '8' in u else s
    key = re.sub(r'[^a-z0-9]', '', s.lower())
    if key in NAME_CN:
        return NAME_CN[key]
    return s


def rank(name):
    u = name.upper().replace(' ', '')
    m = re.match(r'^CCTV-(\d{1,2})', u)
    if m:
        return (0, int(m.group(1)), 0 if '+' not in u else 1, name)
    if u.startswith('CCTV-5+') or 'CCTV5+' in u:
        return (0, 5, 1, name)
    if 'CCTV' in u:
        return (0, 90, 0, name)
    if '卫视' in name:
        return (1, 0, 0, name)
    if '云南' in name or '曲靖' in name:
        return (2, 0, 0, name)
    return (3, 0, 0, name)


def is_v4(url):
    """粗判：URL 里没有 IPv6 字面量就当 IPv4/域名源（优先它）。"""
    return not re.search(r'\[[0-9a-fA-F:]+\]|//[0-9a-fA-F]{0,4}:[0-9a-fA-F]{0,4}:', url)


def _open(u, timeout=8, rng=None):
    h = {'User-Agent': PLAY_UA, 'Accept': '*/*'}
    if rng:
        h['Range'] = rng
    return DIRECT.open(urllib.request.Request(u, headers=h), timeout=timeout)


def _seg_ok(u, timeout=8):
    """分片得真能取回字节：200/206 且不少于 200 字节。"""
    try:
        with _open(u, timeout, 'bytes=0-1023') as r:
            if r.status not in (200, 206):
                return False
            return len(r.read(2048)) >= 200
    except Exception:
        return False


def probe(row):
    """深度验活：清单能下钻（主清单→变体清单），最后一片真能取回数据。

    2026-12-15 加严的原因：只看「清单 200」会放过一批空壳源（央视那批 master 200、
    变体 404），结果台在列表里、点开就黑屏 —— 正是用户说的「央视频道好多不显示」。
    """
    u = row['url']
    if not u.lower().startswith('http'):
        return None
    t0 = time.time()
    try:
        with _open(u, 8) as r:
            if r.status not in (200, 206):
                return None
            ct = (r.headers.get('Content-Type') or '').lower()
            body = r.read(65536)
    except Exception:
        return None
    if body[:1] == b'\x47' or 'mp2t' in ct:      # 直接一条 TS 流
        row['ctype'] = ct or 'video/mp2t'
        return row
    txt = body.decode('utf-8', 'ignore')
    if not (txt.lstrip()[:7] == '#EXTM3U' or 'mpegurl' in ct or '.m3u8' in u.lower()):
        return None
    base = u
    if '#EXT-X-STREAM-INF' in txt:
        sub, seen = '', False
        for line in txt.splitlines():
            s = line.strip()
            if s.startswith('#EXT-X-STREAM-INF'):
                seen = True
                continue
            if seen and s and not s.startswith('#'):
                sub = urllib.parse.urljoin(u, s)
                break
        if not sub:
            return None
        try:
            with _open(sub, 8) as r:
                if r.status != 200:
                    return None
                txt = r.read(65536).decode('utf-8', 'ignore')
        except Exception:
            return None
        base = sub
    segs = [x.strip() for x in txt.splitlines()
            if x.strip() and not x.startswith('#')]
    if not segs:
        return None
    if not _seg_ok(urllib.parse.urljoin(base, segs[-1])):
        return None
    row['ctype'] = 'application/vnd.apple.mpegurl'
    row['ms'] = int((time.time() - t0) * 1000)
    return row

def _speed_kbs(u, nbytes=524288, timeout=20):
    """拉片测速（KB/s）：只读前 512KB，够判断「能不能流畅播」。"""
    try:
        with _open(u, 20) as r:
            if r.status not in (200, 206):
                return 0
            body = r.read(65536)
    except Exception:
        return 0
    if body[:1] == b'\x47':
        return 9999                      # 直接是 TS 流，已经拿到数据，算快
    txt = body.decode('utf-8', 'ignore')
    seg = u
    if txt.lstrip()[:7] == '#EXTM3U':
        lines = [x.strip() for x in txt.splitlines() if x.strip() and not x.startswith('#')]
        if not lines:
            return 0
        seg = urllib.parse.urljoin(u, lines[-1])
    t0 = time.time()
    got = 0
    try:
        with _open(seg, timeout) as r:
            while got < nbytes:
                b = r.read(65536)
                if not b:
                    break
                got += len(b)
    except Exception:
        pass
    dt = max(time.time() - t0, 0.01)
    return int(got / 1024 / dt)


def main():
    os.makedirs(OUT_DIR, exist_ok=True)
    all_rows = []
    for src in SOURCES:
        try:
            rows = parse(fetch(src))
            print('%-46s %d 条' % (src.rsplit('/', 1)[-1], len(rows)))
            all_rows.extend(rows)
        except Exception as e:
            print('%s 取不到：%s' % (src.rsplit('/', 1)[-1], e))

    cand, seen = [], set()
    for r in all_rows:
        if not r.get('raw') or not r.get('url'):
            continue
        nm = zh_name(r['raw'])
        if not nm or BAD.search(r['raw']) or BAD.search(nm):
            continue
        if DROP.search(nm) or not KEEP.search(nm):
            continue
        r['name'] = nm
        key = (nm, r['url'])
        if key in seen:
            continue
        seen.add(key)
        cand.append(r)
    print('候选 %d 条，直连验活…' % len(cand))

    alive = []
    def probe2(row):
        r = probe(row)
        if r:
            return r
        time.sleep(0.4)
        return probe(row)      # 一次失败可能是源站抽风，隔一下再试一次

    with ThreadPoolExecutor(max_workers=24) as ex:
        for res in ex.map(probe2, cand):
            if res:
                alive.append(res)
    print('直连可用 %d' % len(alive))

    # 同一个台名保留「优先级最高 + 优先 IPv4」的那条源
    best = {}
    for r in alive:
        p = (0 if is_v4(r['url']) else 1, len(r['url']))
        k = r['name']
        if k not in best or p < best[k][0]:
            best[k] = (p, r)
    # 量一把真吞吐（2026-12-15）：只看「片能取到」还不够，有的公开源整片只有 90KB/s，
    # 点开就是一直转圈。按 512KB 实测速度排序，太慢的（<80KB/s）不进清单。
    def speed(v):
        try:
            return _speed_kbs(v[1]['url'])
        except Exception:
            return 0

    items = list(best.values())
    with ThreadPoolExecutor(max_workers=8) as ex:
        for v, k in zip(items, ex.map(speed, items)):
            v[1]['kbs'] = k
    all_pick = [v[1] for v in items]
    picks = [r for r in all_pick if r.get('kbs', 0) >= 80]
    print('吞吐够用 %d / %d（<80KB/s 剔除 %d 条）'
          % (len(picks), len(all_pick), len(all_pick) - len(picks)))

    picks = sorted(picks, key=lambda r: (rank(r['name']), -r.get('kbs', 0)))

    cctv_have = {int(m.group(1)) for r in picks
                 for m in [re.match(r'^CCTV-(\d{1,2})', r['name'])] if m}
    missing = [n for n in range(1, 18) if n not in cctv_have]
    if missing:
        print('！央视缺号（源站本身没有或都不可用）：' + '、'.join('CCTV-%d' % n for n in missing))

    lines = ['#EXTM3U']
    for i, r in enumerate(picks, 1):
        nm = r['name']
        u = nm.upper()
        grp = '央视' if 'CCTV' in u else ('卫视' if '卫视' in nm else
                                          ('云南' if ('云南' in nm or '曲靖' in nm) else '地方台'))
        lines.append('#EXTINF:-1 tvg-id="pub%03d" tvg-name="%s" group-title="%s",%s' % (i, nm, grp, nm))
        lines.append(r['url'])
    out = os.path.join(OUT_DIR, '公网清单.m3u')
    with open(out, 'w', encoding='utf-8', newline='\n') as f:
        f.write('\n'.join(lines) + '\n')
    print('已写出 %s（%d 台，央视 %d 个）' % (out, len(picks), len(cctv_have)))
    for r in picks:
        print('  -', r['name'])


main()
