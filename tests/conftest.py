"""Pytest rules for Linux development.

- Skips slow upstream vine pixel-matching and exhaustive combat suites by
  default unless OK_SP_SLOW_TESTS=1 is set or the user explicitly passes those
  paths.
- Skips Windows-only tests (child_session, win32/hwnd/UIA, Windows CLI routing,
  update_notice) on non-Windows platforms.
- Caches PixelFeatures.find_feature results by ROI/template digest to speed up
  the synthetic vine suites when explicitly run.
"""
from collections import OrderedDict
import hashlib
import os
from pathlib import Path
import sys
from types import SimpleNamespace as NS

SLOW_VINE_TESTS = frozenset({
    'test_vine_discard.py',
    'test_vine_duplicate.py',
    'test_vine_prompt.py',
    'test_vine_raised.py',
    'test_vine_raised_live.py',
    'test_vine_receipt.py',
    'test_vine_redeal.py',
    'test_vine_ten_cards.py',
    'test_vine_timeout.py',
})

SLOW_EXHAUSTIVE_TESTS = frozenset({
    'test_combat_page.py',
})

WINDOWS_CHILD_PREFIX = 'test_child_'
WINDOWS_ONLY_FILES = frozenset({
    'child_agent_e2e.py',
    'test_daily_scopes.py',
    'test_launcher_start.py',
    'test_main_cli_routing.py',
    'test_native_resize_contract.py',
    'test_start_queue.py',
    'test_update_notice.py',
    'test_wrong_ratio.py',
})

_CACHE_LIMIT = 8192
_MATCH_CACHE: OrderedDict[tuple, tuple] = OrderedDict()
_MAT_SIGS: dict[int, bytes] = {}
_CACHE_INSTALLED = False


def _explicit_targets(config) -> set[str]:
    targets = set()
    for arg in config.args:
        path_part = str(arg).split('::', 1)[0]
        targets.add(Path(path_part).name)
    return targets


def pytest_ignore_collect(collection_path, config):
    name = Path(str(collection_path)).name
    explicit = _explicit_targets(config)
    if name in explicit:
        return False
    if sys.platform != 'win32' and (name.startswith(WINDOWS_CHILD_PREFIX) or name in WINDOWS_ONLY_FILES):
        return True
    if os.getenv('OK_SP_SLOW_TESTS') != '1' and (name in SLOW_VINE_TESTS or name in SLOW_EXHAUSTIVE_TESTS):
        return True
    return False


def _install_pixel_feature_cache():
    global _CACHE_INSTALLED
    if _CACHE_INSTALLED or os.getenv('OK_SP_DISABLE_TEST_CACHE') == '1':
        return
    try:
        import cv2
        import numpy as np
        from tests import test_vine_discard as tvd
    except Exception:
        return
    if getattr(tvd.PixelFeatures.find_feature, '_oksp_cached', False):
        _CACHE_INSTALLED = True
        return

    def cached_find_feature(self, frame, name, threshold=0, x=0, y=0, to_x=1, to_y=1, limit=2, **kw):
        left, top = round(x * 1920), round(y * 1080)
        right, bottom = round(to_x * 1920), round(to_y * 1080)
        mat = self.feature_dict[name].mat
        roi = np.ascontiguousarray(frame[top:bottom, left:right, :3])
        mat_id = id(mat)
        entry = _MAT_SIGS.get(mat_id)
        if entry is None or entry[0] is not mat:
            mat_sig = hashlib.blake2b(np.ascontiguousarray(mat).tobytes(), digest_size=8).digest()
            if len(_MAT_SIGS) >= 512:
                _MAT_SIGS.clear()
            _MAT_SIGS[mat_id] = (mat, mat_sig)
        else:
            mat_sig = entry[1]
        roi_sig = hashlib.blake2b(roi.tobytes(), digest_size=16).digest()
        key = (name, mat_sig, roi_sig, left, top, roi.shape, threshold, limit)
        cached = _MATCH_CACHE.get(key)
        if cached is not None:
            _MATCH_CACHE.move_to_end(key)
            return list(cached)
        scores = cv2.matchTemplate(roi, mat, cv2.TM_CCOEFF_NORMED)
        np.nan_to_num(scores, copy=False, nan=0, posinf=0, neginf=0)
        found = []
        h, w = mat.shape[:2]
        for _ in range(limit):
            _, best, _, (i, j) = cv2.minMaxLoc(scores)
            if best < threshold:
                break
            cx, cy = left + i + w / 2, top + j + h / 2
            found.append(NS(x=left + i, y=top + j, width=w, height=h, confidence=best, center=lambda c=(cx, cy): c))
            scores[max(0, j - h + 1):j + h, max(0, i - w + 1):i + w] = -1
        result = tuple(found)
        _MATCH_CACHE[key] = result
        if len(_MATCH_CACHE) > _CACHE_LIMIT:
            _MATCH_CACHE.popitem(last=False)
        return list(result)

    cached_find_feature._oksp_cached = True  # type: ignore[attr-defined]
    tvd.PixelFeatures.find_feature = cached_find_feature
    _CACHE_INSTALLED = True


def pytest_configure(config):
    _install_pixel_feature_cache()
