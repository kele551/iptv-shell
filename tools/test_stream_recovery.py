# -*- coding: utf-8 -*-
"""播放恢复 / M3U 多源的聚焦契约测试。不联网、不起播放器、不写用户配置。"""
import copy
import importlib.util
import os
import sys
import tempfile
import unittest
from unittest import mock

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)
os.environ.setdefault('IPTV_BASE', ROOT)
os.environ.setdefault('IPTV_CONFIG', os.path.join(ROOT, 'config.json'))

import server  # noqa: E402


class RecoveryContractTests(unittest.TestCase):
    def setUp(self):
        self.old_recovery = copy.deepcopy(getattr(server, '_RECOVERY', None))
        self.old_channels = copy.deepcopy(getattr(server, '_cache', None))

    def tearDown(self):
        if self.old_recovery is not None and hasattr(server, '_RECOVERY'):
            server._RECOVERY = self.old_recovery
        if self.old_channels is not None:
            server._cache = self.old_channels

    def _rows(self, count=3):
        return [{
            'code': 'cctv1', 'name': 'CCTV-1', 'group': '央视', 'num': '1',
            'url': 'http://a/cctv1.m3u8',
            'sources': ['http://a/cctv1.m3u8', 'http://b/cctv1.m3u8',
                        'http://c/cctv1.m3u8'][:count],
        }]

    def _prepare(self, count=3, url='/ch/cctv1.m3u8'):
        with mock.patch.object(server, 'ensure_channels', return_value=self._rows(count)):
            return server._recovery_prepare(url, 'CCTV-1', 'mpv')

    def test_stale_generation_never_reloads_new_channel(self):
        old_gen = self._prepare()
        self._prepare(url='/ch/cctv2.m3u8')
        calls = []
        with mock.patch.object(server, 'mpv_play',
                               side_effect=lambda *a, **kw: calls.append((a, kw)) or (True, '')), \
             mock.patch.object(server, '_rlog_log', return_value=None):
            server._recovery_run(old_gen, 'stalled')
        self.assertEqual([], calls)

    def test_failover_tries_each_source_once_and_stops_after_accept(self):
        gen = self._prepare(count=3)
        calls = []

        def fake_play(url, title='', recovery=False):
            calls.append((url, title, recovery))
            return ('src=2' in url), ('源 1 故障' if 'src=1' in url else '')

        with mock.patch.object(server, 'mpv_play', side_effect=fake_play), \
             mock.patch.object(server, '_rlog_log', return_value=None), \
             mock.patch.object(server.time, 'sleep', return_value=None):
            server._recovery_run(gen, 'stalled')
        self.assertEqual(['src=1', 'src=2'], [u.split('?')[-1] for u, _t, _r in calls])
        self.assertTrue(all(r for _u, _t, r in calls))
        self.assertEqual(2, server._RECOVERY['src'])
        self.assertEqual('connecting', server._RECOVERY['state'])
        self.assertFalse(server._RECOVERY['busy'])

    def test_single_source_retries_stop_after_exhaustion(self):
        gen = self._prepare(count=1)
        calls = []
        with mock.patch.object(server, 'mpv_play', return_value=(False, '坏源')) as play, \
             mock.patch.object(server, '_rlog_log', return_value=None), \
             mock.patch.object(server.time, 'sleep', return_value=None):
            play.side_effect = lambda *a, **kw: calls.append(a[0]) or (False, '坏源')
            server._recovery_run(gen, 'buffer')
        self.assertEqual(['/ch/cctv1.m3u8'] * 3, calls)
        self.assertEqual('failed', server._RECOVERY['state'])
        self.assertEqual(3, server._RECOVERY['retry'])
        self.assertFalse(server._RECOVERY['busy'])

    def test_pause_cache_progress_starvation_and_stall_are_distinct(self):
        st = server._recovery_new_state()
        base = {
            'time-pos': 1.0, 'pause': False, 'paused-for-cache': False,
            'cache-buffering-state': 100.0, 'eof-reached': False, 'core-idle': False,
            'demuxer-cache-state': {'cache-end': 8.0, 'cache-duration': 7.0,
                                    'fw-bytes': 1000},
        }
        self.assertEqual('', server._recovery_eval(st, base, 1.0))
        paused = dict(base, pause=True)
        self.assertEqual('', server._recovery_eval(st, paused, 20.0))
        growing = dict(base, **{'demuxer-cache-state': {
            'cache-end': 14.0, 'cache-duration': 7.0, 'fw-bytes': 5000}})
        self.assertEqual('', server._recovery_eval(st, growing, 21.0))
        starving = dict(base, **{
            'paused-for-cache': True, 'cache-buffering-state': 0.0,
            'demuxer-cache-state': {'cache-end': 14.0, 'cache-duration': 0.0,
                                    'fw-bytes': 5000}})
        self.assertEqual('', server._recovery_eval(st, starving, 22.0))
        self.assertEqual('buffer', server._recovery_eval(st, starving, 27.0))

        st2 = server._recovery_new_state()
        self.assertEqual('', server._recovery_eval(st2, base, 1.0))
        frozen = dict(base, **{'demuxer-cache-state': {
            'cache-end': 8.0, 'cache-duration': 0.0, 'fw-bytes': 1000}})
        self.assertEqual('stalled', server._recovery_eval(st2, frozen, 11.1))

    def test_unarmed_source_times_out_but_pause_still_suppresses(self):
        st = server._recovery_new_state()
        dead = {'time-pos': None, 'pause': False, 'paused-for-cache': False,
                'cache-buffering-state': None, 'eof-reached': False, 'core-idle': True,
                'demuxer-cache-state': {}}
        self.assertEqual('', server._recovery_eval(st, dead, 1.0))
        self.assertEqual('stalled', server._recovery_eval(st, dead, 16.1))
        st2 = server._recovery_new_state()
        self.assertEqual('', server._recovery_eval(st2, dict(dead, pause=True), 1.0))
        self.assertEqual('', server._recovery_eval(st2, dict(dead, pause=True), 30.0))

    def test_source_url_replaces_only_source_index(self):
        u = '/ch/cctv1.m3u8?i=4&src=1'
        self.assertEqual('/ch/cctv1.m3u8?i=4&src=2', server._recovery_source_url(u, 2))
        self.assertEqual('/ch/cctv1.m3u8?i=4', server._recovery_source_url(u, 0))


class M3USourceContractTests(unittest.TestCase):
    def test_frozen_shell_loads_provider_from_patch_dir(self):
        with tempfile.TemporaryDirectory(dir=os.environ.get('TEMP'),
                                         ignore_cleanup_errors=True) as d:
            pdir = os.path.join(d, 'providers')
            os.makedirs(pdir)
            with open(os.path.join(pdir, 'm3u.py'), 'w', encoding='utf-8') as f:
                f.write("TITLE='PATCHED_PROVIDER'\ndef channels():\n    return []\n")
            with mock.patch.dict(os.environ, {'IPTV_PATCH_DIR': d}), \
                 mock.patch.object(server.sys, 'frozen', True, create=True):
                prov = server.Provider('m3u')
            self.assertEqual('PATCHED_PROVIDER', prov.title)

    def _load_provider(self, path):
        spec = importlib.util.spec_from_file_location('provider_m3u_recovery_test', path)
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        return mod

    def test_duplicate_tvg_id_is_preserved_as_ordered_sources(self):
        with tempfile.TemporaryDirectory(dir=os.environ.get('TEMP'),
                                         ignore_cleanup_errors=True) as d:
            p = os.path.join(d, 'sources.m3u')
            with open(p, 'w', encoding='utf-8') as f:
                f.write('#EXTM3U\n'
                        '#EXTINF:-1 tvg-id="cctv1" tvg-name="CCTV-1",CCTV-1\n'
                        'http://a/cctv1.m3u8\n'
                        '#EXTINF:-1 tvg-id="cctv1" tvg-name="CCTV-1 备用",CCTV-1 备用\n'
                        'http://b/cctv1.m3u8\n')
            mod = self._load_provider(os.path.join(ROOT, 'providers', 'm3u.py'))
            with mock.patch.dict(os.environ, {'IPTV_M3U': p}):
                rows = mod.channels()
                self.assertEqual(1, len(rows))
                self.assertEqual(['http://a/cctv1.m3u8', 'http://b/cctv1.m3u8'],
                                 rows[0]['sources'])
                prov = server.Provider('m3u')
                with mock.patch.object(server, 'ensure_channels', return_value=rows):
                    playlist = prov.live_playlist('cctv1', '127.0.0.1', src=1)
                self.assertIn('http://b/cctv1.m3u8', playlist)
                self.assertNotIn('http://a/cctv1.m3u8', playlist)


if __name__ == '__main__':
    unittest.main(verbosity=2)
