"""经典模式进程音频预警监听（PipeWire/PulseAudio 单流回环 + 纯 NumPy FFT 匹配）。

只捕获目标游戏音频流，不混入其他软件声音；不依赖 scipy/librosa，
使用 PipeWire/PulseAudio（pulsectl/pactl + parec）与标准库 wave、numpy。

- 模板目录：仅从用户 configs/sounds/ 加载；不随包分发游戏内录音。
- 命名约定：parry*.wav 对应化解（右键），dodge*.wav 对应闪避（Shift）。
- 若未提供对应 wav 模板或未找到游戏音频流，监听安全降级为空，不阻塞战斗循环。
"""
from __future__ import annotations

import logging
import math
import re
import shutil
import subprocess
import threading
import time
import wave
from collections import deque
from dataclasses import dataclass
from pathlib import Path
from typing import Callable

import numpy as np

logger = logging.getLogger(__name__)

SAMPLE_RATE = 48000
CHANNELS = 2
WINDOW_SECONDS = 0.20
STEP_SECONDS = 0.025
HIGHPASS_HZ = 1800.0
MIN_RMS = 0.015
DEFAULT_PARRY_THRESHOLD = 0.52
DEFAULT_DODGE_THRESHOLD = 0.58
COOLDOWN_SECONDS = 0.55
DEFAULT_AUDIO_TARGETS = ('silverpalaceclient', 'silverpalace', 'wine64-preloader')


@dataclass(frozen=True)
class SoundHit:
    kind: str       # 'parry' | 'dodge'
    score: float
    template: str
    at: float


def highpass_fft(samples: np.ndarray, sample_rate: int = SAMPLE_RATE, cutoff_hz: float = HIGHPASS_HZ) -> np.ndarray:
    """用纯 NumPy FFT 做平滑一阶高通滤波，去除低频背景音乐和打击轰鸣。"""
    arr = np.asarray(samples, dtype=np.float32)
    n = arr.shape[0]
    if n < 8:
        return arr.copy()
    freqs = np.fft.rfftfreq(n, d=1.0 / sample_rate)
    # 2 阶巴特沃斯幅频响应，零相位（等效 filtfilt）
    ratio = freqs / max(cutoff_hz, 1.0)
    gain = (ratio ** 4) / (1.0 + ratio ** 4)
    spec = np.fft.rfft(arr) * gain.astype(np.float32)
    return np.fft.irfft(spec, n=n).astype(np.float32)


def normalize_wave(samples: np.ndarray) -> np.ndarray:
    arr = np.asarray(samples, dtype=np.float32)
    if arr.size == 0:
        return arr
    arr = arr - float(arr.mean())
    std = float(arr.std())
    if std < 1e-7:
        return np.zeros_like(arr)
    return (arr / std).astype(np.float32)


def resample_linear(samples: np.ndarray, src_rate: int, dst_rate: int = SAMPLE_RATE) -> np.ndarray:
    if src_rate == dst_rate or samples.size == 0:
        return np.asarray(samples, dtype=np.float32)
    dst_len = max(1, int(round(samples.shape[0] * dst_rate / src_rate)))
    x_old = np.linspace(0.0, 1.0, samples.shape[0], dtype=np.float32)
    x_new = np.linspace(0.0, 1.0, dst_len, dtype=np.float32)
    return np.interp(x_new, x_old, samples).astype(np.float32)


def load_wav_mono(path: Path, target_rate: int = SAMPLE_RATE) -> np.ndarray:
    """读取 16-bit / 8-bit / 32-bit PCM WAV 并转为单声道 float32。"""
    with wave.open(str(path), 'rb') as wf:
        channels = wf.getnchannels()
        width = wf.getsampwidth()
        rate = wf.getframerate()
        raw = wf.readframes(wf.getnframes())
    if width == 2:
        data = np.frombuffer(raw, dtype='<i2').astype(np.float32) / 32768.0
    elif width == 1:
        data = (np.frombuffer(raw, dtype=np.uint8).astype(np.float32) - 128.0) / 128.0
    elif width == 4:
        data = np.frombuffer(raw, dtype='<i4').astype(np.float32) / 2147483648.0
    else:
        raise ValueError(f'不支持的 WAV 位深: {width * 8} bit ({path.name})')
    if channels > 1:
        data = data.reshape(-1, channels).mean(axis=1)
    return resample_linear(data, rate, target_rate)


def save_wav_mono(path: Path, samples: np.ndarray, sample_rate: int = SAMPLE_RATE) -> Path:
    """保存单声道 16-bit PCM WAV，供实机采样沉淀预警模板。"""
    path.parent.mkdir(parents=True, exist_ok=True)
    clipped = np.clip(np.asarray(samples, dtype=np.float32), -1.0, 1.0)
    pcm = (clipped * 32767.0).astype('<i2')
    with wave.open(str(path), 'wb') as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(sample_rate)
        wf.writeframes(pcm.tobytes())
    return path


def correlate_peak(stream_norm: np.ndarray, template_norm: np.ndarray) -> float:
    """归一化 FFT 互相关峰值（0..1 区间为主，完全一致时为 1.0）。"""
    n_stream = stream_norm.shape[0]
    n_tpl = template_norm.shape[0]
    if n_stream < n_tpl or n_tpl < 8:
        return 0.0
    fft_len = 1 << int(math.ceil(math.log2(n_stream + n_tpl - 1)))
    fa = np.fft.rfft(stream_norm, n=fft_len)
    fb = np.fft.rfft(template_norm[::-1], n=fft_len)
    corr = np.fft.irfft(fa * fb, n=fft_len)
    valid = corr[n_tpl - 1:n_stream]
    if valid.size == 0:
        return 0.0
    return float(np.max(np.abs(valid))) / float(n_tpl)


class SoundMatcher:
    """离线/在线共用的音频预警匹配器。"""

    def __init__(
        self,
        *,
        sample_rate: int = SAMPLE_RATE,
        parry_threshold: float = DEFAULT_PARRY_THRESHOLD,
        dodge_threshold: float = DEFAULT_DODGE_THRESHOLD,
        min_rms: float = MIN_RMS,
    ):
        self.sample_rate = sample_rate
        self.parry_threshold = parry_threshold
        self.dodge_threshold = dodge_threshold
        self.min_rms = min_rms
        self.templates: dict[str, list[tuple[str, np.ndarray]]] = {'parry': [], 'dodge': []}

    def add_template(self, kind: str, name: str, samples: np.ndarray) -> None:
        if kind not in self.templates:
            raise ValueError(f'未知音效类型: {kind}')
        filtered = highpass_fft(samples, self.sample_rate)
        norm = normalize_wave(filtered)
        if np.any(norm):
            self.templates[kind].append((name, norm))

    def load_directory(self, folder: Path) -> int:
        """从目录加载 parry*.wav 和 dodge*.wav。返回加载数量。"""
        if not folder or not folder.is_dir():
            return 0
        loaded = 0
        for kind in ('parry', 'dodge'):
            for wav_file in sorted(folder.glob(f'{kind}*.wav')):
                try:
                    samples = load_wav_mono(wav_file, self.sample_rate)
                    self.add_template(kind, wav_file.stem, samples)
                    loaded += 1
                except Exception as exc:
                    logger.warning('跳过无效音效模板 %s: %s', wav_file, exc)
        return loaded

    @property
    def ready(self) -> bool:
        return bool(self.templates['parry'] or self.templates['dodge'])

    def match(self, window: np.ndarray, now: float | None = None) -> SoundHit | None:
        arr = np.asarray(window, dtype=np.float32)
        if arr.size < 32:
            return None
        rms = float(np.sqrt(np.mean(arr * arr)))
        if rms < self.min_rms:
            return None
        norm_stream = normalize_wave(highpass_fft(arr, self.sample_rate))
        if not np.any(norm_stream):
            return None

        best: SoundHit | None = None
        stamp = time.monotonic() if now is None else now
        for kind, threshold in (('parry', self.parry_threshold), ('dodge', self.dodge_threshold)):
            for name, tpl in self.templates[kind]:
                score = correlate_peak(norm_stream, tpl)
                if score >= threshold and (best is None or score > best.score):
                    best = SoundHit(kind=kind, score=score, template=name, at=stamp)
        return best


def default_sound_dirs(root: Path | None = None) -> tuple[Path, ...]:
    base = root or Path(__file__).resolve().parents[2]
    return (base / 'configs' / 'sounds',)


def _match_sink_props(props: dict[str, str], pid: int = 0, targets: tuple[str, ...] = DEFAULT_AUDIO_TARGETS) -> bool:
    if pid > 0 and str(props.get('application.process.id', '')).strip() == str(pid):
        return True
    haystacks = tuple(
        str(props.get(key, '')).lower()
        for key in ('application.name', 'application.process.binary', 'node.name', 'media.name')
    )
    return any(t in field for t in targets if t for field in haystacks)


def _find_sink_input_pactl(pid: int = 0, targets: tuple[str, ...] = DEFAULT_AUDIO_TARGETS) -> int | None:
    if not shutil.which('pactl'):
        return None
    try:
        out = subprocess.check_output(['pactl', 'list', 'sink-inputs'], text=True, stderr=subprocess.DEVNULL, timeout=2.0)
    except Exception:
        return None
    current_idx: int | None = None
    props: dict[str, str] = {}
    for line in out.splitlines():
        m = re.match(r'^Sink Input #(\d+)', line)
        if m:
            if current_idx is not None and _match_sink_props(props, pid, targets):
                return current_idx
            current_idx = int(m.group(1))
            props = {}
            continue
        pm = re.match(r'^\s+([\w.-]+)\s*=\s*"(.*)"\s*$', line)
        if pm and current_idx is not None:
            props[pm.group(1)] = pm.group(2)
    if current_idx is not None and _match_sink_props(props, pid, targets):
        return current_idx
    return None


def find_game_sink_input(pid: int = 0, targets: tuple[str, ...] = DEFAULT_AUDIO_TARGETS) -> int | None:
    """定位游戏在 PipeWire/PulseAudio 中的 sink-input 索引。"""
    norm_targets = tuple(str(t).lower() for t in targets if t)
    try:
        import pulsectl
        with pulsectl.Pulse('ok-sp-sound-alert') as pulse:
            for si in pulse.sink_input_list():
                if _match_sink_props(si.proplist or {}, pid, norm_targets):
                    return int(si.index)
        return None
    except Exception:
        return _find_sink_input_pactl(pid, norm_targets)


class ProcessAudioCapture:
    """Linux PipeWire/PulseAudio 单应用音频流回环捕获（parec --monitor-stream）。"""

    def __init__(
        self,
        pid: int,
        on_chunk: Callable[[np.ndarray], None],
        *,
        sample_rate: int = SAMPLE_RATE,
        targets: tuple[str, ...] = DEFAULT_AUDIO_TARGETS,
    ):
        self.pid = int(pid)
        self.on_chunk = on_chunk
        self.sample_rate = sample_rate
        self.targets = targets
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self._proc: subprocess.Popen | None = None
        self._proc_lock = threading.Lock()
        self.sink_input: int | None = None
        self.error: Exception | None = None

    def start(self) -> bool:
        if not shutil.which('parec'):
            return False
        sink_input = find_game_sink_input(self.pid, self.targets)
        if sink_input is None:
            logger.debug('未找到匹配的游戏音频流，经典音频预警暂未启用')
            return False
        self.sink_input = sink_input
        self._stop.clear()
        self._thread = threading.Thread(target=self._run, name='SPProcessAudio', daemon=True)
        self._thread.start()
        return True

    def stop(self) -> None:
        self._stop.set()
        with self._proc_lock:
            proc = self._proc
            self._proc = None
        if proc is not None:
            try:
                proc.terminate()
                proc.wait(timeout=1.0)
            except Exception:
                try:
                    proc.kill()
                except Exception:
                    pass
        if self._thread and self._thread.is_alive():
            self._thread.join(timeout=1.5)
        self._thread = None

    def _run(self) -> None:
        chunk_samples = max(128, int(round(self.sample_rate * STEP_SECONDS)))
        chunk_bytes = chunk_samples * 4
        cmd = [
            'parec',
            f'--monitor-stream={self.sink_input}',
            '--raw',
            '--format=float32le',
            f'--rate={self.sample_rate}',
            '--channels=1',
            '--latency-msec=25',
        ]
        proc: subprocess.Popen | None = None
        try:
            proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
            with self._proc_lock:
                if self._stop.is_set():
                    proc.terminate()
                    return
                self._proc = proc
            stdout = proc.stdout
            assert stdout is not None
            buf = bytearray()
            while not self._stop.is_set():
                data = stdout.read(chunk_bytes - len(buf))
                if not data:
                    break
                buf.extend(data)
                if len(buf) >= chunk_bytes:
                    usable = (len(buf) // 4) * 4
                    arr = np.frombuffer(memoryview(buf)[:usable], dtype='<f4').copy()
                    del buf[:usable]
                    if arr.size:
                        self.on_chunk(arr)
        except Exception as exc:
            self.error = exc
            logger.debug('Linux 进程音频监听退出: %s', exc)
        finally:
            with self._proc_lock:
                if self._proc is proc:
                    self._proc = None
            if proc is not None:
                try:
                    if proc.poll() is None:
                        proc.terminate()
                        proc.wait(timeout=0.5)
                except Exception:
                    try:
                        proc.kill()
                    except Exception:
                        pass


class SoundAlertListener:
    """后台监听游戏进程音频，缓存最近一次化解/闪避命中，供战斗循环轮询读取。"""

    def __init__(
        self,
        matcher: SoundMatcher | None = None,
        *,
        sound_dirs: tuple[Path, ...] | None = None,
        window_seconds: float = WINDOW_SECONDS,
        cooldown: float = COOLDOWN_SECONDS,
        ring_seconds: float = 2.0,
    ):
        self.matcher = matcher or SoundMatcher()
        if matcher is None:
            for folder in (default_sound_dirs() if sound_dirs is None else sound_dirs):
                self.matcher.load_directory(folder)
        self.window_samples = int(round(self.matcher.sample_rate * window_seconds))
        self.ring_samples = int(round(self.matcher.sample_rate * max(ring_seconds, window_seconds)))
        self.cooldown = cooldown
        self._lock = threading.Lock()
        self._ring: deque[np.ndarray] = deque()
        self._ring_len = 0
        self._capture: ProcessAudioCapture | None = None
        self._generation = 0
        self._last_hit: SoundHit | None = None
        self._last_fire_at: dict[str, float] = {'parry': -1e9, 'dodge': -1e9}

    @property
    def ready(self) -> bool:
        return self.matcher.ready

    def start(self, pid: int = 0) -> bool:
        self.stop()
        if not self.ready:
            return False
        self._capture = ProcessAudioCapture(pid, self.feed, sample_rate=self.matcher.sample_rate)
        return self._capture.start()

    def stop(self) -> None:
        if self._capture is not None:
            self._capture.stop()
            self._capture = None
        self.reset()

    def feed(self, chunk: np.ndarray, now: float | None = None) -> SoundHit | None:
        """注入音频分片（线上由 WASAPI 回调，离线单测可直接调用）。"""
        arr = np.asarray(chunk, dtype=np.float32).reshape(-1)
        if arr.size == 0:
            return None
        stamp = time.monotonic() if now is None else now
        with self._lock:
            generation = self._generation
            self._ring.append(arr)
            self._ring_len += arr.size
            while self._ring_len - self._ring[0].size >= self.ring_samples:
                self._ring_len -= self._ring.popleft().size
            if self._ring_len < self.window_samples or not self.matcher.ready:
                return None
            window = self._tail_locked(self.window_samples)
        hit = self.matcher.match(window, now=stamp)
        if hit is None:
            return None
        with self._lock:
            if generation != self._generation or hit.at - self._last_fire_at[hit.kind] < self.cooldown:
                return None
            self._last_fire_at[hit.kind] = hit.at
            self._last_hit = hit
            return hit

    def _tail_locked(self, count: int) -> np.ndarray:
        if self._ring_len == 0:
            return np.zeros(0, dtype=np.float32)
        joined = np.concatenate(tuple(self._ring)) if len(self._ring) > 1 else self._ring[0]
        return joined[-count:] if joined.shape[0] > count else joined

    def recent_audio(self, seconds: float = 0.4) -> np.ndarray:
        """取出最近 N 秒音频，用于实机一键采样保存模板。"""
        count = int(round(self.matcher.sample_rate * seconds))
        with self._lock:
            return self._tail_locked(count).copy()

    def poll(self, now: float | None = None, *, max_age: float = 0.18, consume: bool = False) -> SoundHit | None:
        """读取有效期内最近一次音效命中；consume=True 时原子消费。"""
        stamp = time.monotonic() if now is None else now
        with self._lock:
            hit = self._last_hit
            if hit is None or not 0 <= stamp - hit.at <= max_age:
                return None
            if consume:
                self._last_hit = None
            return hit

    def clear(self, hit: SoundHit | None = None) -> None:
        with self._lock:
            if hit is None or self._last_hit is hit:
                self._last_hit = None

    def reset(self) -> None:
        with self._lock:
            self._generation += 1
            self._ring.clear()
            self._ring_len = 0
            self._last_hit = None
            self._last_fire_at = {'parry': -1e9, 'dodge': -1e9}
