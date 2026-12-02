# -*- coding: utf-8 -*-
"""mpv 卡顿对比：同一台同一时段，两套参数各放 25 秒，读 IPC 真实丢帧数据。
全程 --mute=yes，不出声。
用法: python bench_mpv.py <m3u8地址> <标签>
"""
import json, os, subprocess, sys, time

EXE = r"D:\Program Files (x86)\Yaoplayer\Yaoplayer.exe"


def run(url, tag, extra, secs=25):
    pipe = r"\\.\pipe\mpv-bench-" + tag
    args = [EXE, url, '--force-window=yes', '--keep-open=yes',
            '--input-ipc-server=' + pipe, '--no-terminal', '--mute=yes'] + extra
    p = subprocess.Popen(args, close_fds=True)
    time.sleep(6)
    samples = []
    t_end = time.time() + secs
    while time.time() < t_end:
        snap = {}
        for prop in ('frame-drop-count', 'decoder-frame-drop-count',
                     'vo-delayed-frame-count', 'estimated-vf-fps', 'container-fps',
                     'cache-buffering-state', 'hwdec-current', 'video-codec'):
            v = get_prop(pipe, prop)
            snap[prop] = v
        samples.append(snap)
        time.sleep(3)
    try:
        send(pipe, {'command': ['quit']})
    except Exception:
        pass
    time.sleep(1.5)
    if p.poll() is None:
        p.kill()
    first, last = samples[0], samples[-1]
    def d(k):
        try:
            return float(last.get(k) or 0) - float(first.get(k) or 0)
        except Exception:
            return None
    print('[%s] %d 个采样' % (tag, len(samples)))
    print('  丢帧增量: frame=%s decoder=%s vo_delayed=%s' % (d('frame-drop-count'), d('decoder-frame-drop-count'), d('vo-delayed-frame-count')))
    print('  末尾: vf-fps=%s container-fps=%s cache=%s hwdec=%s codec=%s'
          % (last.get('estimated-vf-fps'), last.get('container-fps'),
             last.get('cache-buffering-state'), last.get('hwdec-current'), last.get('video-codec')))


def send(pipe, obj):
    with open(pipe, 'wb') as f:
        f.write((json.dumps(obj) + '\n').encode('utf-8'))
    return True


def get_prop(pipe, prop, timeout=1.2):
    try:
        with open(pipe, 'r+b', buffering=0) as f:
            f.write((json.dumps({'command': ['get_property', prop], 'request_id': 1}) + '\n').encode())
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
                        try:
                            m = json.loads(line.decode('utf-8', 'replace'))
                        except Exception:
                            continue
                        if m.get('request_id') == 1 or 'error' in m:
                            return m.get('data') if m.get('error') == 'success' else None
                time.sleep(0.03)
    except Exception:
        return None
    return None


if __name__ == '__main__':
    url = sys.argv[1]
    mode = sys.argv[2] if len(sys.argv) > 2 else 'base'
    if mode == 'base':
        extra = []
    elif mode == 'cache':
        extra = ['--cache=yes', '--demuxer-readahead-secs=20', '--demuxer-max-bytes=256MiB']
    elif mode == 'full':
        extra = ['--cache=yes', '--demuxer-readahead-secs=20', '--demuxer-max-bytes=256MiB',
                 '--hwdec=d3d11va', '--video-sync=audio', '--deband=no', '--vf=',
                 '--glsl-shaders=', '--scale=bilinear', '--cscale=bilinear', '--dscale=bilinear',
                 '--hdr-compute-peak=no', '--tone-mapping=linear']
    else:
        extra = mode.split('|')
    run(url, mode, extra)

