"""サーバー（ギルド）ごとの読み上げセッション。

1サーバーにつき1つの :class:`GuildSession` が、ボイスクライアント・
読み上げキュー・ワーカータスク・AFKタイマーを保持する。
話者・速度はメッセージごとに呼び出し側（``settings.resolve_voice``）が決めて ``enqueue`` に渡す。

メッセージは ``text.split_for_synthesis`` で文単位のかたまりに分けてから合成する（長文でも最初の文から
すぐに再生を始められる）。ワーカーは、再生前のかたまりが最大 ``PREFETCH_CHUNKS`` 個になるよう、メッセージを
またいで次のかたまりの合成を並行に始め（``tts.synthesize_async``）、かたまりを必ずキュー投入順に1つずつ再生する。
スキップはメッセージ単位（残りのかたまりもまとめて飛ばす）。スキップすると合成中のタスクも取り消す。

混雑時の早読み: ``enqueue(..., speedup=True)`` で積んだメッセージは、合成を始める時点で、合成を始めていない
メッセージ（そのメッセージ自身を含む）が3件以上なら1.25倍、6件以上なら1.5倍の速度にする（上限2.0倍）。
"""

from __future__ import annotations

import asyncio
import contextlib
import io
import logging
import math
import os
import shutil
import statistics
import time
from collections import deque
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any, Protocol

from .text import split_for_synthesis
from .tts import TTSEngine, UnreadableTextError, synthesize_async

logger = logging.getLogger(__name__)

AFK_NOTICE = "自動切断しました"
SYNTH_FAILED_NOTICE = "読み上げに失敗しました"
# 1サーバーあたり、再生前に先行して合成しておくかたまりの最大数（= 同時に合成する最大数）
PREFETCH_CHUNKS = 3
# 混雑時の早読み: (合成を始めていないメッセージの数, 速度の倍率) を多い順に
BACKLOG_STEPS = ((6, 1.5), (3, 1.25))
BACKLOG_MAX_SPEED = 2.0


def backlog_speed(speed: float, pending: int) -> float:
    """混雑しているほど速く読む。``pending`` は合成を始めていないメッセージの数（これから読むものを含む）。

    倍率を掛けた結果は 2.0 倍で頭打ちにする（元の速度より遅くはしない）。
    """
    for threshold, multiplier in BACKLOG_STEPS:
        if pending >= threshold:
            return max(speed, min(BACKLOG_MAX_SPEED, speed * multiplier))
    return speed


class VoiceClientLike(Protocol):
    def play(self, source: Any, *, after: Callable[[Exception | None], Any] | None = None) -> None: ...
    def is_playing(self) -> bool: ...
    def stop(self) -> None: ...
    async def disconnect(self, *, force: bool = False) -> None: ...


class MessageableLike(Protocol):
    async def send(self, content: str) -> Any: ...


SourceFactory = Callable[[bytes], Any]


class SynthesisStats:
    """音声合成の成否の記録（全サーバー共通。y.status で表示する）。時刻は UNIX 時刻。"""

    def __init__(self, clock: Callable[[], float] = time.time) -> None:
        self._clock = clock
        self.last_success: float | None = None
        self.last_error: float | None = None
        self.errors = 0

    def success(self) -> None:
        self.last_success = self._clock()

    def failure(self) -> None:
        self.last_error = self._clock()
        self.errors += 1

    @property
    def healthy(self) -> bool:
        """失敗したことがない、または最後の失敗のあとに成功していれば True。"""
        if self.last_error is None:
            return True
        return self.last_success is not None and self.last_success >= self.last_error


# 読み上げの開始までの時間を、サーバーごとに直近この件数だけ覚えておく
LATENCY_SAMPLES = 100


@dataclass(frozen=True)
class LatencySummary:
    """読み上げの開始までの時間（秒）の集計。"""

    count: int
    median: float
    p95: float


def percentile(sorted_values: list[float], fraction: float) -> float:
    """昇順に並べた値の、最近傍順位法による百分位数（``fraction`` は 0〜1）。空なら ValueError。"""
    if not sorted_values:
        raise ValueError("値がありません")
    rank = max(1, math.ceil(fraction * len(sorted_values)))
    return sorted_values[min(rank, len(sorted_values)) - 1]


class LatencyStats:
    """メッセージの受信から読み上げ（再生）の開始までの時間の記録（全サーバー共通の入れ物、y.status で表示）。

    サーバーごとに直近 ``maxlen`` 件だけを持つ（本文などは持たない）。時刻は ``clock``（既定は単調時計）で測る。
    """

    def __init__(self, maxlen: int = LATENCY_SAMPLES, clock: Callable[[], float] = time.monotonic) -> None:
        self.maxlen = maxlen
        self.clock = clock
        self._samples: dict[int, deque[float]] = {}

    def record(self, guild_id: int, seconds: float) -> None:
        samples = self._samples.get(guild_id)
        if samples is None:
            samples = self._samples[guild_id] = deque(maxlen=self.maxlen)
        samples.append(max(0.0, seconds))

    def forget(self, guild_id: int) -> None:
        self._samples.pop(guild_id, None)

    def summary(self, guild_id: int | None = None) -> LatencySummary | None:
        """``guild_id`` のサーバー（None なら全サーバー）の集計。記録が無ければ None。"""
        if guild_id is None:
            values = [v for samples in self._samples.values() for v in samples]
        else:
            values = list(self._samples.get(guild_id, ()))
        if not values:
            return None
        values.sort()
        return LatencySummary(len(values), statistics.median(values), percentile(values, 0.95))


def find_ffmpeg() -> str:
    """ffmpeg の実行ファイル: ./lib/ffmpeg.exe → ./ffmpeg.exe → PATH 上の ffmpeg の順に探す。

    どこにも見つからなければ ``"ffmpeg"`` を返す（:func:`ffmpeg_available` で確かめられる）。
    """
    for candidate in ("./lib/ffmpeg.exe", "./ffmpeg.exe"):
        if os.path.isfile(candidate):
            return candidate
    return shutil.which("ffmpeg") or "ffmpeg"


def ffmpeg_available(path: str) -> bool:
    """``path`` の ffmpeg が実際に存在するか（ファイルとして、または PATH 上に）。"""
    return os.path.isfile(path) or shutil.which(path) is not None


def ffmpeg_source_factory(ffmpeg_path: str) -> SourceFactory:
    """WAV のバイト列から FFmpegPCMAudio を作るファクトリを返す（一時ファイルは使わない）。"""
    import discord

    def factory(wav: bytes) -> Any:
        return discord.FFmpegPCMAudio(io.BytesIO(wav), pipe=True, executable=ffmpeg_path)

    return factory


@dataclass(eq=False)
class _Message:
    """読み上げキューの1メッセージ。合成・再生はかたまり（chunks）ごとに行い、スキップはメッセージ単位。"""

    chunks: list[str]
    speaker: str
    speed: float
    epoch: int
    speedup: bool = False  # 混雑時の早読みの対象か
    pitch: float = 0.0  # 声の高さ（TTSEngine の pitch）
    # メッセージを受け取った時刻（LatencyStats.clock）。最初のかたまりの再生を始めたら None にする
    received_at: float | None = None
    next_chunk: int = 0  # 次に合成を始めるかたまりの位置
    skipped: bool = False
    failure_notified: bool = False


@dataclass(eq=False)
class _Job:
    """1かたまりの合成タスク。"""

    message: _Message
    task: asyncio.Task[bytes]


def _consume_result(task: asyncio.Task[bytes]) -> None:
    # 捨てたタスクの例外で「Task exception was never retrieved」が出ないようにする
    if not task.cancelled():
        task.exception()


class GuildSession:
    def __init__(
        self,
        guild_id: int,
        engine: TTSEngine,
        *,
        afk_time: float,
        source_factory: SourceFactory,
        prefetch_chunks: int = PREFETCH_CHUNKS,
        stats: SynthesisStats | None = None,
        latency: LatencyStats | None = None,
    ) -> None:
        self.guild_id = guild_id
        self.stats = stats
        self.latency = latency
        self.engine = engine
        self.afk_time = afk_time
        self.prefetch_chunks = prefetch_chunks
        self.voice_client: VoiceClientLike | None = None
        self.text_channel: MessageableLike | None = None
        self._source_factory = source_factory
        # まだ合成を始めていないかたまりが残っているメッセージ（投入順）
        self._messages: deque[_Message] = deque()
        # 合成中・合成済みで、まだ再生を始めていないかたまり（再生順）。長さは prefetch_chunks まで
        self._pipeline: deque[_Job] = deque()
        # 再生中のかたまりのメッセージ
        self._playing: _Message | None = None
        # skip_all で世代を進め、古い世代のメッセージは再生しない
        self._epoch = 0
        self._wakeup = asyncio.Event()
        self._worker: asyncio.Task[None] | None = None
        self._afk_task: asyncio.Task[None] | None = None
        # start と close を直列にする（切断の途中で接続し直したセッションを、遅れて切断しないように）
        self._lifecycle = asyncio.Lock()
        # AFK タイマーで自動切断したときに呼ばれる（自動接続の再接続を少し待つために使う）
        self.on_auto_close: Callable[[], None] | None = None

    # --- 状態 ---
    @property
    def is_connected(self) -> bool:
        return self.voice_client is not None

    @property
    def pending(self) -> int:
        """合成を始めていないかたまりが残っているメッセージの数（スキップしたものは数えない）。"""
        return sum(1 for message in self._messages if self._is_live(message))

    @property
    def is_busy(self) -> bool:
        """合成待ち・合成中・再生中のいずれかなら True。"""
        voice_client = self.voice_client
        playing = voice_client is not None and voice_client.is_playing()
        return playing or self._playing is not None or bool(self._pipeline) or bool(self._messages)

    # --- 接続・切断 ---
    async def start(self, voice_client: VoiceClientLike, text_channel: MessageableLike) -> None:
        """接続（または移動）直後に呼ぶ。ワーカーを起動し、AFKタイマーを張る。

        切断（``close``）の途中なら、それが終わってから始める。
        """
        async with self._lifecycle:
            self.voice_client = voice_client
            self.text_channel = text_channel
            if self._worker is None or self._worker.done():
                self._worker = asyncio.create_task(self._run_worker(), name=f"yomi-kai-worker-{self.guild_id}")
            self._reset_afk_timer()

    async def close(self, notice: str | None = None) -> None:
        """ワーカー停止・合成中のタスクの取り消し・キュー破棄・再生停止・切断をまとめて行う。複数回呼んでも安全。"""
        async with self._lifecycle:
            await self._close(notice)

    async def _close(self, notice: str | None) -> None:
        voice_client, text_channel = self.voice_client, self.text_channel
        self.voice_client = None
        self.text_channel = None

        afk_task, self._afk_task = self._afk_task, None
        if afk_task is not None and afk_task is not asyncio.current_task():
            afk_task.cancel()

        worker, self._worker = self._worker, None
        if worker is not None and worker is not asyncio.current_task():
            worker.cancel()
            # asyncio.wait はワーカー側の例外を送出しない（close 自体のキャンセルは伝播する）
            await asyncio.wait([worker])
        self._cancel_pipeline()

        dropped = len(self._messages)
        self._messages.clear()
        if dropped:
            logger.info("未読み上げのメッセージ%d件を破棄しました (guild=%s)", dropped, self.guild_id)

        if voice_client is None:
            return

        try:
            if voice_client.is_playing():
                voice_client.stop()
        except Exception:
            logger.exception("再生の停止に失敗しました (guild=%s)", self.guild_id)
        try:
            await voice_client.disconnect(force=True)
        except Exception:
            logger.exception("ボイスチャンネルからの切断に失敗しました (guild=%s)", self.guild_id)

        if notice:
            logger.info(notice)
            if text_channel is not None:
                try:
                    await text_channel.send(notice)
                except Exception:
                    logger.exception("切断通知の送信に失敗しました (guild=%s)", self.guild_id)

    # --- 読み上げ ---
    def enqueue(
        self,
        text: str,
        speaker: str,
        speed: float = 1.0,
        *,
        speedup: bool = False,
        received_at: float | None = None,
        pitch: float = 0.0,
    ) -> bool:
        """読み上げキューに追加する（合成用のかたまりに分ける）。未接続なら何もせず False。AFKタイマーを張り直す。

        ``speedup=True`` なら混雑時の早読み（``backlog_speed``）の対象にする。
        ``received_at``（``latency.clock`` の時刻）を渡すと、再生を始めたときに受信からの時間を記録する。
        """
        if not self.is_connected:
            return False
        chunks = split_for_synthesis(text)
        if not chunks:
            # 読める文字がない（「ー」「？」だけなど）。合成しても失敗するだけなので何も読まない
            return True
        self._messages.append(
            _Message(chunks, speaker, speed, self._epoch, speedup, pitch=pitch, received_at=received_at)
        )
        self._wakeup.set()
        self._reset_afk_timer()
        return True

    def _live_messages(self) -> list[_Message]:
        """スキップされていないメッセージ（再生中 → 合成中・合成済み → 合成待ちの順、重複なし）。"""
        candidates = [] if self._playing is None else [self._playing]
        candidates += [job.message for job in self._pipeline]
        candidates += self._messages
        live = [message for message in candidates if self._is_live(message)]
        return list({id(message): message for message in live}.values())

    def _current_message(self) -> _Message | None:
        """いま再生中、または次に再生する（合成を待っている）メッセージ。"""
        live = self._live_messages()
        return live[0] if live else None

    def skip(self) -> bool:
        """いま読み上げている（または合成中の）メッセージの残りをすべて飛ばして次へ進む。対象がなければ False。"""
        message = self._current_message()
        if message is None:
            return False
        message.skipped = True
        for job in self._pipeline:
            if job.message is message:
                job.task.cancel()
        voice_client = self.voice_client
        if self._playing is message and voice_client is not None and voice_client.is_playing():
            voice_client.stop()  # after コールバック経由でワーカーが次へ進む
        return True

    def skip_all(self) -> int:
        """再生中・合成中・未再生のものをすべて読み上げ中止する。中止したメッセージの数を返す。"""
        dropped = len(self._live_messages())

        self._epoch += 1  # 合成中・合成済みのかたまりは再生前に世代で弾く
        self._messages.clear()
        for job in self._pipeline:
            job.task.cancel()
        voice_client = self.voice_client
        if voice_client is not None and voice_client.is_playing():
            voice_client.stop()
        return dropped

    def _is_live(self, message: _Message) -> bool:
        return not message.skipped and message.epoch == self._epoch

    async def _synthesize(self, text: str, speaker: str, speed: float, pitch: float = 0.0) -> bytes:
        return await synthesize_async(self.engine, text, speaker, speed, pitch)

    def _fill_pipeline(self) -> None:
        """再生前のかたまりが prefetch_chunks 個になるまで、次のかたまりの合成を始める（メッセージをまたぐ）。"""
        while len(self._pipeline) < self.prefetch_chunks and self._messages:
            message = self._messages[0]
            if not self._is_live(message) or message.next_chunk >= len(message.chunks):
                self._messages.popleft()
                continue
            if message.next_chunk == 0 and message.speedup:
                # 速度はメッセージの読み始めに決め、残りのかたまりも同じ速度で読む
                message.speed = backlog_speed(message.speed, self.pending)
            text = message.chunks[message.next_chunk]
            message.next_chunk += 1
            task = asyncio.create_task(self._synthesize(text, message.speaker, message.speed, message.pitch))
            task.add_done_callback(_consume_result)
            self._pipeline.append(_Job(message, task))

    def _cancel_pipeline(self) -> None:
        for job in self._pipeline:
            job.task.cancel()
        self._pipeline.clear()
        self._playing = None

    async def _run_worker(self) -> None:
        try:
            while True:
                try:
                    await self._step()
                except Exception:
                    # 1件の失敗でワーカーが止まると、以降の読み上げも AFK の自動切断も止まってしまう
                    logger.exception("読み上げの処理中にエラーが発生しました (guild=%s)", self.guild_id)
                    await asyncio.sleep(0)
        finally:
            self._cancel_pipeline()

    async def _step(self) -> None:
        """次のかたまりを1つ処理する（再生するものがなければ、キューに積まれるまで待つ）。"""
        self._fill_pipeline()
        if not self._pipeline:
            self._wakeup.clear()
            await self._wakeup.wait()
            return

        job = self._pipeline[0]
        await asyncio.wait([job.task])  # タスクの失敗・取り消しはここでは送出されない
        self._pipeline.popleft()
        message = job.message
        if not self._is_live(message) or job.task.cancelled():
            return
        error = job.task.exception()
        if isinstance(error, UnreadableTextError):
            # 読める音がないかたまり（記号・長音記号だけなど）。不具合ではないので通知せずに飛ばす
            logger.warning("読める文字がないため、かたまりを飛ばしました (guild=%s): %s", self.guild_id, error)
            return
        if self.stats is not None:
            if error is None:
                self.stats.success()
            else:
                self.stats.failure()
        if error is not None:
            message.received_at = None  # 失敗したメッセージは読み上げの開始までの時間に数えない
            logger.error("音声合成に失敗しました (guild=%s)", self.guild_id, exc_info=error)
            if not message.failure_notified:  # 1メッセージにつき1回だけ通知する
                message.failure_notified = True
                await self._notify(SYNTH_FAILED_NOTICE)
            return

        self._playing = message
        try:
            self._fill_pipeline()  # 再生中に次のかたまりを合成しておく
            await self._play(job.task.result())
        finally:
            self._playing = None

    async def _play(self, wav: bytes) -> None:
        voice_client = self.voice_client
        message = self._playing  # 読み上げの開始までの時間を記録するメッセージ（_step が設定する）
        if voice_client is None:
            return
        loop = asyncio.get_running_loop()
        finished = asyncio.Event()

        def after(error: Exception | None) -> None:
            # 音声スレッドから呼ばれるので、イベントループ側に処理を戻す
            if error:
                logger.error("再生中にエラーが発生しました: %s", error)
            with contextlib.suppress(RuntimeError):  # ループ終了後に呼ばれた場合
                loop.call_soon_threadsafe(finished.set)

        source = None
        try:
            # FFmpeg プロセスは再生直前にだけ生成する（ffmpeg が無いなどで起動できなければここで失敗する）
            source = self._source_factory(wav)
            voice_client.play(source, after=after)
        except Exception:
            logger.exception("再生の開始に失敗しました (guild=%s)", self.guild_id)
            if message is not None:
                message.received_at = None  # 再生できなかったメッセージは数えない
            cleanup = getattr(source, "cleanup", None)
            if cleanup is not None:
                cleanup()
            return
        if message is not None:
            self._record_latency(message)
        await finished.wait()

    def _record_latency(self, message: _Message) -> None:
        """メッセージの最初のかたまりの再生を始めたときに、受信からの時間を記録する。"""
        received_at, message.received_at = message.received_at, None
        if received_at is None or self.latency is None:
            return
        elapsed = self.latency.clock() - received_at
        self.latency.record(self.guild_id, elapsed)
        logger.debug("受信から読み上げの開始まで %.0fms (guild=%s)", elapsed * 1000, self.guild_id)

    async def _notify(self, content: str) -> None:
        if self.text_channel is None:
            return
        try:
            await self.text_channel.send(content)
        except Exception:
            logger.exception("メッセージの送信に失敗しました (guild=%s)", self.guild_id)

    # --- AFK ---
    def _reset_afk_timer(self) -> None:
        if self._afk_task is not None:
            self._afk_task.cancel()
        self._afk_task = asyncio.create_task(self._afk_timer(), name=f"yomi-kai-afk-{self.guild_id}")

    async def _afk_timer(self) -> None:
        # 読み上げ中は切断せず、終わってからさらに AFK_TIME 待つ
        await asyncio.sleep(self.afk_time)
        while self.is_busy:
            await asyncio.sleep(self.afk_time)
        if self.on_auto_close is not None:
            self.on_auto_close()
        await self.close(notice=AFK_NOTICE)
