"""离线测试 HeSDK 抽卡记录导入适配器：数据映射、取消、路径缓存、进程反推、无窗口锁。"""
import json
import os
import tempfile
import threading
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from src.gacha import PROBLEMS, he_sdk, sdk_importer
from src.gacha.records import Store


def _session(role_id='100104085', game_root='/fake/game', wine_prefix='/fake/pfx'):
    return he_sdk.LocalSession(
        server_id='1',
        role_id=role_id,
        user_id='42',
        channel_name='email',
        channel_token='secret-channel-token',
        hei_token='secret-hei-token',
        game_version='1.0.0.31',
        hotfix_version='',
        udid='fake-udid',
        game_root=game_root,
        wine_prefix=wine_prefix,
    )


def _make_fake_prefix(base: Path) -> Path:
    pfx = base / 'pfx'
    (pfx / 'drive_c').mkdir(parents=True)
    (pfx / 'system.reg').write_text('', encoding='utf-8')
    return pfx


def _make_fake_game_root(base: Path) -> Path:
    root = base / 'Silver Palace' / 'SilverPalace'
    (root / 'Content' / 'Paks').mkdir(parents=True)
    (root / 'Saved' / 'HeSDK' / 'Data').mkdir(parents=True)
    (root / 'Binaries' / 'Win64').mkdir(parents=True)
    return root


class GachaSdkImporterTests(unittest.TestCase):
    def test_mapping_order_and_idempotent_merge(self):
        rows = [
            {'pool_id': '2001', 'item_name': 'UP五星', 'date': '2026-12-20 10:00:09', 'level': 4},
            {'pool_id': '2001', 'item_name': '常驻五星', 'date': '2026-12-20 10:00:09', 'level': 3},
            {'pool_id': '2001', 'item_name': 'UP四星', 'date': '2026-12-20 10:00:09', 'level': 2},
            {'pool_id': '2001', 'item_name': '四星', 'date': '2026-12-20 10:00:09', 'level': 1},
            {'pool_id': '2001', 'item_name': '三星', 'date': '2026-12-20 10:00:09', 'level': 0},
        ]
        pulls = sdk_importer._to_pulls(rows)
        self.assertEqual([p['name'] for p in pulls], ['三星', '四星', 'UP四星', '常驻五星', 'UP五星'])
        self.assertEqual([(p['star'], p['up']) for p in pulls],
                         [(3, False), (4, False), (4, True), (5, False), (5, True)])

        with tempfile.TemporaryDirectory() as tmp:
            store = Store(Path(tmp))
            self.assertEqual(store.add('100104085', pulls), 5)
            self.assertEqual(store.add('100104085', pulls), 0)

    def test_cancel_keeps_completed_pool_and_skips_window_lease(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = Store(Path(tmp))
            stop = threading.Event()
            seen = []

            def fake_fetch(session, pool_id, *, on_page=None, stop=None):
                on_page(1, 1 if pool_id == '2001' else 0)
                if pool_id == '2001':
                    return [{'pool_id': '2001', 'item_name': '三星', 'date': '2026-12-20 10:00:00', 'level': 0}]
                stop.set()
                raise he_sdk.FetchCancelled

            with patch.object(he_sdk, 'load_session', return_value=_session()), \
                    patch.object(he_sdk, 'fetch_pool', side_effect=fake_fetch), \
                    patch.object(he_sdk, '_POOL_INTERVAL_SEC', 0), \
                    patch('src.daily_flow.actions.acquire_window_lease', side_effect=AssertionError('must not acquire lease')):
                result = sdk_importer.run(store, lambda *args: seen.append(args), stop)

            self.assertEqual(result.uid, '100104085')
            self.assertEqual(result.problem, PROBLEMS['stopped'])
            self.assertEqual(result.added, {'2001': 1})
            self.assertEqual(len(store.load('100104085')[0]), 1)
            self.assertTrue(any(p and p.id == '2001' and cnt == 1 for p, _, cnt in seen))

    def test_discover_from_processes_and_cache_lifecycle(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            pfx = _make_fake_prefix(base)
            root = _make_fake_game_root(base)
            proc_root = base / 'proc'
            pdir = proc_root / '12345'
            pdir.mkdir(parents=True)
            (pdir / 'cmdline').write_bytes(
                b'K:\\Game\\SilverPalaceClient-Win64-Shipping.exe\x00-Key=should-never-be-saved\x00'
            )
            os.symlink(str(root / 'Binaries' / 'Win64'), str(pdir / 'cwd'))
            (pdir / 'environ').write_bytes(
                f'WINEPREFIX={pfx}\x00OTHER=1\x00'.encode('utf-8')
            )

            roots, prefixes = he_sdk.discover_from_processes(str(proc_root))
            self.assertEqual(roots, [str(root)])
            self.assertEqual(prefixes, [str(pfx)])

            store = Store(base / 'gacha')
            cache_path = store.folder / sdk_importer.PATH_CACHE_NAME
            fake_session = _session(game_root=str(root), wine_prefix=str(pfx))

            with patch.object(he_sdk, 'discover_from_processes', return_value=(roots, prefixes)) as discover, \
                    patch.object(he_sdk, '_find_game_roots_linux', return_value=[]), \
                    patch.object(he_sdk, '_load_from_root', return_value=fake_session):
                loaded = he_sdk.load_session(cache_path=cache_path)
                self.assertEqual(loaded.role_id, '100104085')
                self.assertEqual(discover.call_count, 1)
                self.assertTrue(cache_path.is_file())
                saved = json.loads(cache_path.read_text('utf-8'))
                self.assertEqual(saved, {'game_root': str(root), 'wine_prefix': str(pfx)})
                self.assertNotIn('token', json.dumps(saved).lower())
                self.assertEqual(store.accounts(), [])

            # Cache hit skips process discovery
            with patch.object(he_sdk, 'discover_from_processes', side_effect=AssertionError('cache should be used')), \
                    patch.object(he_sdk, '_load_from_root', return_value=fake_session):
                loaded = he_sdk.load_session(cache_path=cache_path)
                self.assertEqual(loaded.role_id, '100104085')

            # Stale cache falls back to process discovery
            cache_path.write_text(json.dumps({'game_root': str(base / 'missing'), 'wine_prefix': ''}), encoding='utf-8')
            with patch.object(he_sdk, 'discover_from_processes', return_value=(roots, prefixes)) as discover, \
                    patch.object(he_sdk, '_find_game_roots_linux', return_value=[]), \
                    patch.object(he_sdk, '_load_from_root', return_value=fake_session):
                he_sdk.load_session(cache_path=cache_path)
                self.assertEqual(discover.call_count, 1)

    def test_missing_path_prompts_open_game(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = Store(Path(tmp))
            with patch.dict(os.environ, {}, clear=False):
                os.environ.pop('SILVER_PALACE_GAME', None)
                with patch.object(he_sdk, 'discover_from_processes', return_value=([], [])), \
                        patch.object(he_sdk, '_find_game_roots_linux', return_value=[]):
                    result = sdk_importer.run(store, lambda *_: None, threading.Event())
            self.assertIsNotNone(result.problem)
            self.assertIn('先打开游戏', result.problem[1])

    def test_retry_backoff_honors_stop_event(self):
        stop = threading.Event()

        def fake_get(*args, **kwargs):
            return SimpleNamespace(status_code=429, json=lambda: {'code': -7429, 'desc': 'busy'})

        def cancel_wait(seconds):
            stop.set()
            return True

        with patch.object(he_sdk.requests, 'get', side_effect=fake_get), \
                patch.object(stop, 'wait', side_effect=cancel_wait) as wait_mock:
            with self.assertRaises(he_sdk.FetchCancelled):
                he_sdk._fetch_page('fake-token', 1, '', stop=stop)
        self.assertTrue(wait_mock.called)

    def test_session_repr_hides_tokens(self):
        text = repr(_session())
        self.assertNotIn('secret-channel-token', text)
        self.assertNotIn('secret-hei-token', text)


if __name__ == '__main__':
    unittest.main()
