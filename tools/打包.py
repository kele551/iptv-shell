# -*- coding: utf-8 -*-
"""复刻 tools/打包免安装包.ps1 全流程，用 Python 执行以避开 PS5.1 UTF-8 BOM 坑。"""
import os, sys, re, json, shutil, hashlib, zipfile, subprocess, time

ROOT = r'F:\AgentWorkspace\projects\IPTV外壳模板'
PKG = os.path.join(ROOT, 'builds', 'exe', 'IPTV-Shell')
INT = os.path.join(PKG, '_internal')
PY = sys.executable
BAK = r'F:\WorkBuddy\_backup_iptv4k_diag_20261130'

def log(*a):
    print(*a, flush=True)

def sha(p):
    with open(p, 'rb') as f:
        return hashlib.sha256(f.read()).hexdigest()

# ---- 升级源清单 + Ed25519 签名（2026-12-17 定）--------------------------------
# 为什么挂在打包里：清单里的 zip.sha256/size 就是本次打包产物，改了包不重签 = 客户端验签被拒、
# 看板「签名」列变 ✕。所以「刷新清单 → 重签 → 自验证」固定是打包的最后一步，不许漏。
# 只改了清单文案（不发新包）时，单跑：python tools/打包.py --sign-only
VJ_SRC = os.path.join(ROOT, 'version.json')
VJ_SITE = os.path.join(ROOT, 'docs', 'version.json')
SIG_SITE = os.path.join(ROOT, 'docs', 'version.json.sig')
SIGN_KEY = r'F:\AgentWorkspace\secrets\raw\iptvshell-ed25519.key'
ZIP_URL = 'https://github.com/kele551/iptv-shell/releases/latest/download/iptv-shell-Windows.zip'


def refresh_and_sign_manifest(zip_path):
    """用本次 zip 的真实 sha256/大小刷新清单，再对清单原始字节重签，并用内置公钥自验。"""
    with open(VJ_SRC, encoding='utf-8') as f:
        man = json.load(f)
    z = man.setdefault('zip', {})
    z['url'] = z.get('url') or ZIP_URL
    z['size'] = os.path.getsize(zip_path)
    z['sha256'] = sha(zip_path)
    txt = json.dumps(man, ensure_ascii=False, indent=2) + '\n'
    raw = txt.encode('utf-8')
    for p in (VJ_SRC, VJ_SITE):
        with open(p, 'w', encoding='utf-8', newline='\n') as f:
            f.write(txt)

    sys.path.insert(0, ROOT)
    import _ed25519
    seed = bytes.fromhex(open(SIGN_KEY, encoding='utf-8').read().strip())
    sig = _ed25519.signature(raw, seed)
    hp = open(os.path.join(ROOT, 'hotpatch_shell.py'), encoding='utf-8').read()
    pub = re.search(r"""PUBKEY_HEX\s*=\s*['"]([0-9a-fA-F]{64})['"]""", hp).group(1)
    if not _ed25519.checkvalid(sig, raw, bytes.fromhex(pub)):
        sys.exit('升级源重签失败：签名验不过（私钥与程序内置公钥不配对）')
    for p in (SIG_SITE,):
        with open(p, 'w', encoding='utf-8', newline='') as f:
            f.write(sig.hex())
    log('升级源已刷新并重签：zip %d 字节 sha256=%s…' % (z['size'], z['sha256'][:16]))
    log('签名：docs/version.json.sig（%d 个十六进制字符）' % (len(sig.hex())))


if '--sign-only' in sys.argv:
    _zp0 = os.path.join(ROOT, 'builds', 'exe', 'iptv-shell-Windows.zip')
    if not os.path.exists(_zp0):
        sys.exit('没有现成 zip，无法只重签；先正常打包一次')
    refresh_and_sign_manifest(_zp0)
    sys.exit(0)

# 0. 打包前对照证据
old_srv = os.path.join(INT, 'server.py')
old_has = 'def diagnose_source' in open(old_srv, encoding='utf-8').read() if os.path.exists(old_srv) else 'NO_OLD_PKG'
log('打包前 旧包含诊断口 diagnose_source:', old_has)

# 0a. 把旧构建目录移走（重命名，非删除），避免 PyInstaller --clean 批量删除触发安全拦截。
#     移到临时目录，打包成功后由收尾脚本送回收站。
stamp = time.strftime('%Y%m%d_%H%M%S')
old_pkg_side = PKG + '.old_' + stamp
old_build_side = os.path.join(ROOT, 'builds', 'build') + '.old_' + stamp
MOVE_LOG = os.path.join(ROOT, 'builds', '_old_dirs.txt')
moved = []
for src, dst in [(PKG, old_pkg_side), (os.path.join(ROOT, 'builds', 'build'), old_build_side)]:
    if os.path.exists(src):
        # 目标若已存在则加序号，绝不覆盖
        n = 0
        d = dst
        while os.path.exists(d):
            n += 1
            d = dst + '_' + str(n)
        os.rename(src, d)
        moved.append(d)
        log('旧目录已移走:', os.path.basename(d))
with open(MOVE_LOG, 'a', encoding='utf-8') as f:
    for d in moved:
        f.write(d + '\n')

# 0b. 备份旧 zip（回滚用）
zip_old = os.path.join(ROOT, 'builds', 'exe', 'iptv-shell-Windows.zip')
if os.path.exists(zip_old):
    os.makedirs(BAK, exist_ok=True)
    shutil.copy2(zip_old, os.path.join(BAK, 'iptv-shell-Windows.zip.before-pkg'))
    log('旧 zip 已备份到', BAK)

# 1. PyInstaller（参数严格照 PS 脚本）
args = [
    PY, '-m', 'PyInstaller', '--noconfirm', '--clean', '--onedir', '--noconsole',
    '--name', 'IPTV-Shell',
    '--icon', os.path.join(ROOT, 'assets', 'icon.ico'),
    '--distpath', os.path.join(ROOT, 'builds', 'exe'),
    '--workpath', os.path.join(ROOT, 'builds', 'build'),
    '--specpath', os.path.join(ROOT, 'builds', 'build'),
    '--add-data', ROOT + r'\web;web',
    '--add-data', ROOT + r'\providers;providers',
    '--add-data', ROOT + r'\tools;tools',
    '--add-data', ROOT + r'\data;data',
    '--add-data', os.path.join(ROOT, 'server.py') + ';.',
    # 2026-12-02 热更通道：launch.py / server.py 运行时动态 import，作为数据文件随包落地
    '--add-data', os.path.join(ROOT, 'hotpatch_shell.py') + ';.',
    '--add-data', os.path.join(ROOT, '_ed25519.py') + ';.',
    '--add-data', os.path.join(ROOT, '运行日志.py') + ';.',
    '--add-data', os.path.join(ROOT, '错误上报.py') + ';.',
    '--add-data', os.path.join(ROOT, 'README.md') + ';.',
    '--add-data', os.path.join(ROOT, '智能体接入指南.md') + ';.',
    # provider 的 /seg 并行取片用了 concurrent.futures，PyInstaller 静态扫不到，必须显式声明
    '--hidden-import', 'concurrent.futures',
    '--hidden-import', 'concurrent',
    # 结构化运行日志：server.py 用 `from 运行日志 import`，PyInstaller 静态扫不到中文模块名，
    # 只 --add-data 放到 _internal 是数据文件、不进 PYZ，frozen 下 import 失败走 no-op，
    # 结果错误摘要/诊断记录从不落盘（2026-11-30 实测正式 exe PID 结构化日志 0 条）。
    # 必须显式 hidden-import 编进 PYZ，import 才能成功。
    '--hidden-import', '运行日志',
    # 可选错误上报：server.py 用 `import 错误上报`（中文模块名），同样必须显式 hidden-import
    # 编进 PYZ，frozen 下才能 import 到真模块而不是 stub。
    '--hidden-import', '错误上报',
    os.path.join(ROOT, 'launch.py'),
]
log('PyInstaller 开始（Python', PY, '）...')
r = subprocess.run(args, cwd=ROOT, capture_output=True, text=True,
                   encoding='utf-8', errors='replace')
log('PyInstaller rc =', r.returncode)
if r.returncode != 0:
    log('--- stdout tail ---'); log(r.stdout[-3000:])
    log('--- stderr tail ---'); log(r.stderr[-3000:])
    sys.exit(1)

exe = os.path.join(PKG, 'IPTV-Shell.exe')
assert os.path.exists(exe), 'exe 没生成'
log('exe 生成:', os.path.getsize(exe), '字节')

# 1b. 写 build.txt：启动日志/诊断现场自报版本（社区诊断指南：报障先看是哪一版）
#     来源优先级：① 最近 v* git tag → ② 最近 commit message 里的 vX.Y.Z → ③ 打包日期。
#     绝不硬编码版本号（会漂移）；本机部署不改版本号，显示基线版本+构建日期。
def _git(*a):
    try:
        return subprocess.run(['git', *a], cwd=ROOT, capture_output=True,
                              text=True, timeout=10).stdout.strip()
    except Exception:
        return ''

tag = _git('describe', '--tags', '--abbrev=0')
if not tag.startswith('v'):
    m = re.search(r'v\d+\.\d+\.\d+', _git('log', '-8', '--format=%s'))
    tag = m.group(0) if m else ''
day = time.strftime('%Y%m%d')
build_id = (tag + ' (' + day + ')') if tag else ('build-' + day)
with open(os.path.join(INT, 'build.txt'), 'w', encoding='utf-8') as f:
    f.write(build_id)
log('build.txt =', build_id)

# 2. 后处理：示例配置 / 图标 / 删包内真实 config
shutil.copy2(os.path.join(ROOT, 'config.json'), os.path.join(PKG, 'config.example.json'))
cfg_in_pkg = os.path.join(PKG, 'config.json')
if os.path.exists(cfg_in_pkg):
    os.remove(cfg_in_pkg)
shutil.copy2(os.path.join(ROOT, 'assets', 'icon.ico'), os.path.join(PKG, 'IPTV外壳.ico'))
# 一键升级：脚本随包放在 exe 同级，用户以后双击「升级.bat」就能自己升（不覆盖 config.json）
for _n in ('升级.bat', 'upgrade.ps1'):
    _sp = os.path.join(ROOT, _n)
    if os.path.exists(_sp):
        shutil.copy2(_sp, os.path.join(PKG, _n))
assert os.path.exists(os.path.join(PKG, '升级.bat')), '包内缺 升级.bat'
assert os.path.exists(os.path.join(PKG, 'upgrade.ps1')), '包内缺 upgrade.ps1'

# 3. 包内断言（新诊断口必须进包）
srv = open(os.path.join(INT, 'server.py'), encoding='utf-8').read()
chk = open(os.path.join(INT, 'tools', '模板快检.py'), encoding='utf-8').read()
for kw in ['def diagnose_source', '/api/diagnose', '/api/health', 'def _quality_sample_once']:
    assert kw in srv, '包内 server.py 缺 %s' % kw
assert '诊断维修口' in chk, '包内 快检缺诊断维修口检查项'
assert "n.startswith('yaoplayer')" in srv, '包内 server.py 非新版本'
assert 'def vod_check' in srv, '包内缺播放前检查'
assert '不预判' in srv, '包内仍在播放前拦截'
web = open(os.path.join(INT, 'web', 'index.html'), encoding='utf-8').read()
assert '这片源放不了' not in web, '包内界面仍有预标注'
fwd = open(os.path.join(INT, 'providers', '转发示例.py'), encoding='utf-8').read()
assert 'copyrightDRM' in fwd and 'def vod_check' in fwd, '包内 provider 缺 DRM/编码识别'
# 2026-12-02 热更通道：模块与验签实现必须进包，主程序与启动器必须接上
for _f in ('hotpatch_shell.py', '_ed25519.py'):
    assert os.path.exists(os.path.join(INT, _f)), '包内缺 %s（热更通道不完整）' % _f
assert 'hotpatch_shell' in srv and 'patchSeq' in srv, '包内 server.py 没接热更通道 / 没有 patchSeq'
_launch = open(os.path.join(ROOT, 'launch.py'), encoding='utf-8').read()
assert 'hotpatch_shell.boot()' in _launch, 'launch.py 没在加载 server 前 boot 热更通道'
# hidden-import 验证：concurrent.futures 被 PyInstaller 编进 exe 内嵌 PYZ（不是独立目录）
from PyInstaller.archive.readers import CArchiveReader, ZlibArchiveReader
import tempfile
_ca = CArchiveReader(exe)
_pyz = os.path.join(tempfile.gettempdir(), '_iptv_pyz_check.pyz')
with open(_pyz, 'wb') as _pf:
    _pf.write(_ca.extract('PYZ.pyz'))
_zr = ZlibArchiveReader(_pyz)
assert 'concurrent.futures' in _zr.toc, 'exe 内嵌 PYZ 缺 concurrent.futures（--hidden-import 漏了，启动会崩）'
assert '运行日志' in _zr.toc, 'exe 内嵌 PYZ 缺 运行日志（frozen 下 import 失败，错误摘要/诊断记录不落盘）'
assert '错误上报' in _zr.toc, 'exe 内嵌 PYZ 缺 错误上报（frozen 下 import 失败，opt-in 上报走 stub）'
os.remove(_pyz)
log('exe 内嵌 PYZ 含 concurrent.futures + 运行日志: PASS')
wsha_src = sha(os.path.join(ROOT, 'web', 'index.html'))
wsha_pkg = sha(os.path.join(INT, 'web', 'index.html'))
assert wsha_src == wsha_pkg, '包内 web/index.html 与源码哈希不一致'
log('包内断言全通过; web SHA256 =', wsha_src)

# 4. 删维护脚本（不进对外包）——打包.py 自身含 F:\AgentWorkspace 本机路径，也必须在隐私闸门扫描前删掉
for f in ['发版前快检.py', '打包免安装包.ps1', '打包.py']:
    p = os.path.join(INT, 'tools', f)
    if os.path.exists(p):
        os.remove(p)

# 5. 隐私闸门
assert not os.path.exists(os.path.join(INT, 'providers', 'yunnan_dx.py')), '包内出现本机适配器'
# 错误上报的真配置/模板绝不进包：公共 key 已内置在 错误上报.py 源码（可公开、RLS 只写不可读），
# local.json 只用于用户自行关闭或覆盖；真实配置不进包。
for _f in ('错误上报.local.json', '错误上报.local.example.json'):
    assert not os.path.exists(os.path.join(INT, _f)), '包内出现错误上报配置 %s（红线：凭据/配置不进包）' % _f
pat = re.compile(r'yunnan_dx|yunnan_svc|曲靖天邑|云南电信|云南IPTV|F:\\AgentWorkspace')
hits = []
for dp, dn, fn in os.walk(PKG):
    for f in fn:
        if os.path.splitext(f)[1].lower() in ('.py', '.md', '.json', '.html', '.txt'):
            p = os.path.join(dp, f)
            try:
                t = open(p, encoding='utf-8', errors='ignore').read()
            except Exception:
                continue
            for i, line in enumerate(t.splitlines(), 1):
                if pat.search(line):
                    hits.append((os.path.relpath(p, PKG), i, line.strip()))
if hits:
    for h in hits[:20]:
        log('隐私命中:', h)
    sys.exit('隐私闸门 FAIL')
log('隐私闸门 PASS')

# 6. 压 zip（结构: IPTV-Shell/ + 使用说明.txt + IPTV外壳.cmd，对齐 Compress-Archive）
zp = os.path.join(ROOT, 'builds', 'exe', 'iptv-shell-Windows.zip')
if os.path.exists(zp):
    os.remove(zp)
with zipfile.ZipFile(zp, 'w', zipfile.ZIP_DEFLATED, compresslevel=9) as z:
    for dp, dn, fn in os.walk(PKG):
        for f in fn:
            full = os.path.join(dp, f)
            rel = os.path.relpath(full, PKG).replace('\\', '/')
            z.write(full, 'IPTV-Shell/' + rel)
    z.write(os.path.join(ROOT, 'builds', 'exe', '使用说明.txt'), '使用说明.txt')
    z.write(os.path.join(ROOT, 'builds', 'exe', 'IPTV外壳.cmd'), 'IPTV外壳.cmd')
    # 一键升级脚本放在压缩包根目录，解压后一眼能看到（脚本会自己找同级的 IPTV-Shell 目录）
    z.write(os.path.join(ROOT, '升级.bat'), '升级.bat')
    z.write(os.path.join(ROOT, 'upgrade.ps1'), 'upgrade.ps1')
zdocs = os.path.join(ROOT, 'docs', 'download', 'iptv-shell-Windows.zip')
shutil.copy2(zp, zdocs)
log('zip 字节 =', os.path.getsize(zp))
log('docs/download zip 字节 =', os.path.getsize(zdocs))

# 7. 包内 server.py 与源码逐字节一致
ssrc = sha(os.path.join(ROOT, 'server.py'))
spkg = sha(os.path.join(INT, 'server.py'))
log('server.py 源码 SHA =', ssrc)
log('server.py 包内 SHA =', spkg)
assert ssrc == spkg, '包内 server.py 与源码不一致'

# 8. 升级源清单刷新 + 重签（漏了这一步：看板「签名」列是 ✕，客户端也会拒绝升级）
refresh_and_sign_manifest(zp)

log('=== PACKAGE DONE ===')
