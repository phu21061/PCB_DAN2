package com.watchclock.app.recording

import android.content.Context
import com.watchclock.app.ble.BleConnectionManager
import com.watchclock.app.ble.BleConnectionState
import com.watchclock.app.ble.BleSnapshot
import com.watchclock.app.protocol.CtrlAckPacket
import com.watchclock.app.protocol.CtrlOpcode
import com.watchclock.app.protocol.DecodeErrorCode
import com.watchclock.app.protocol.ProtocolDecodeException
import com.watchclock.app.protocol.SessionMetaPacket
import com.watchclock.app.protocol.StopSummaryPacket
import com.watchclock.app.protocol.StreamIntegrityTracker
import com.watchclock.app.protocol.StreamReassembler
import com.watchclock.app.protocol.WatchClockProtocol
import com.watchclock.app.storage.BinarySessionWriter
import com.watchclock.app.storage.CompletedSessionSummary
import com.watchclock.app.storage.MarkEventRecord
import com.watchclock.app.storage.RecoveredSessionInfo
import com.watchclock.app.storage.SessionQualityEvaluator
import com.watchclock.app.storage.SessionRecordConfig
import com.watchclock.app.storage.SessionStorageRepository
import com.watchclock.app.storage.buildQualityReportMap
import com.watchclock.app.storage.sessionMetaToMap
import com.watchclock.app.storage.stopSummaryToMap
import kotlinx.coroutines.CompletableDeferred
import kotlinx.coroutines.CoroutineDispatcher
import kotlinx.coroutines.CoroutineScope
import kotlinx.coroutines.Dispatchers
import kotlinx.coroutines.Job
import kotlinx.coroutines.SupervisorJob
import kotlinx.coroutines.cancelAndJoin
import kotlinx.coroutines.delay
import kotlinx.coroutines.flow.MutableStateFlow
import kotlinx.coroutines.flow.SharedFlow
import kotlinx.coroutines.flow.StateFlow
import kotlinx.coroutines.flow.asStateFlow
import kotlinx.coroutines.flow.update
import kotlinx.coroutines.launch
import kotlinx.coroutines.withTimeoutOrNull
import java.io.File
import java.text.SimpleDateFormat
import java.util.ArrayDeque
import java.util.Date
import java.util.Locale
import java.util.TimeZone
import java.util.concurrent.ArrayBlockingQueue
import java.util.concurrent.TimeUnit
import java.util.concurrent.atomic.AtomicBoolean
import java.util.concurrent.atomic.AtomicInteger
import java.util.concurrent.atomic.AtomicReference
import kotlin.math.max
import kotlin.math.round

data class ChartImuPoint(
    val sampleIndex: Long,
    val axG: Float,
    val ayG: Float,
    val azG: Float,
    val gxDps: Float,
    val gyDps: Float,
    val gzDps: Float,
)

enum class RecordingState {
    IDLE,
    STARTING,
    RECORDING,
    STOPPING,
}

data class RecordingSnapshot(
    val state: RecordingState = RecordingState.IDLE,
    val config: SessionRecordConfig = SessionRecordConfig(),
    val sessionUuid: String? = null,
    val stem: String? = null,
    val trialId: Int = 0,
    val sessionId: Int = 0,
    val elapsedSec: Double = 0.0,
    val samplesReceived: Int = 0,
    val uniqueSamples: Int = 0,
    val packetsReceived: Int = 0,
    val directPackets: Int = 0,
    val fragmentedPackets: Int = 0,
    val reassemblyErrors: Int = 0,
    val queueDepth: Int = 0,
    val queueCapacity: Int = RecordingSessionController.DEFAULT_QUEUE_CAPACITY,
    val queueHighWatermark: Int = 0,
    val queueOverflowCount: Int = 0,
    val droppedQueueSamples: Int = 0,
    val missingSampleCount: Long = 0L,
    val duplicateSampleCount: Long = 0L,
    val outOfOrderSampleCount: Long = 0L,
    val timestampInvalidSamples: Long = 0L,
    val accClippingSamples: Long = 0L,
    val gyrClippingSamples: Long = 0L,
    val marksCount: Int = 0,
    val chartPoints: List<ChartImuPoint> = emptyList(),
    val lastCompleted: CompletedSessionSummary? = null,
    val recoveredSessions: List<RecoveredSessionInfo> = emptyList(),
    val lastError: String? = null,
)

interface RecordingBleTransport {
    val snapshot: StateFlow<BleSnapshot>
    val ctrlNotifications: SharedFlow<ByteArray>
    val streamNotifications: SharedFlow<ByteArray>
    suspend fun writeCtrlCommand(payload: ByteArray): Result<Unit>
    fun logDiagnostic(message: String)
}

class BleManagerRecordingTransport(
    private val manager: BleConnectionManager,
) : RecordingBleTransport {
    override val snapshot: StateFlow<BleSnapshot> get() = manager.snapshot
    override val ctrlNotifications: SharedFlow<ByteArray> get() = manager.ctrlNotifications
    override val streamNotifications: SharedFlow<ByteArray> get() = manager.streamNotifications
    override suspend fun writeCtrlCommand(payload: ByteArray): Result<Unit> =
        manager.writeCtrlCommand(payload)
    override fun logDiagnostic(message: String) = manager.logDiagnostic(message)
}

interface RecordingForegroundBridge {
    fun onRecordingStarted(sessionUuid: String, labelName: String, durationTargetSec: Double)
    fun onRecordingProgress(stateLabel: String, elapsedSec: Double, samplesReceived: Int, marksCount: Int)
    fun onRecordingCompleted(summary: CompletedSessionSummary, errorMessage: String?)
}

object NoOpRecordingForegroundBridge : RecordingForegroundBridge {
    override fun onRecordingStarted(sessionUuid: String, labelName: String, durationTargetSec: Double) = Unit
    override fun onRecordingProgress(stateLabel: String, elapsedSec: Double, samplesReceived: Int, marksCount: Int) = Unit
    override fun onRecordingCompleted(summary: CompletedSessionSummary, errorMessage: String?) = Unit
}

class AndroidRecordingForegroundBridge(
    private val appContext: Context,
) : RecordingForegroundBridge {
    override fun onRecordingStarted(sessionUuid: String, labelName: String, durationTargetSec: Double) {
        WatchClockRecordingService.start(appContext, labelName, durationTargetSec)
    }

    override fun onRecordingProgress(stateLabel: String, elapsedSec: Double, samplesReceived: Int, marksCount: Int) {
        // Service observes RecordingSessionController.snapshot directly at ~1 Hz while foregrounded.
    }

    override fun onRecordingCompleted(summary: CompletedSessionSummary, errorMessage: String?) {
        WatchClockRecordingService.stopAndNotifyResult(appContext, summary, errorMessage)
    }
}

private sealed interface WriterItem {
    class Batch(val raw148: ByteArray) : WriterItem
    data object EndOfStream : WriterItem
}

/**
 * Single-session BLE IMU offline recording controller (M07.3).
 * Decouples BLE notifications -> Protocol decode -> Bounded ArrayBlockingQueue -> Dedicated File Writer thread.
 * Never alters raw int16 values, never drops silently, and remains independent of Activity lifecycle.
 */
class RecordingSessionController(
    private val transport: RecordingBleTransport,
    private val repository: SessionStorageRepository,
    private val foregroundBridge: RecordingForegroundBridge = NoOpRecordingForegroundBridge,
    ioDispatcher: CoroutineDispatcher = Dispatchers.IO,
    private val queueCapacity: Int = DEFAULT_QUEUE_CAPACITY,
    private val clockNowMs: () -> Long = { System.currentTimeMillis() },
    private val monotonicNowMs: () -> Long = { System.nanoTime() / 1_000_000L },
    private val ackTimeoutMs: Long = DEFAULT_ACK_TIMEOUT_MS,
    private val stopSummaryTimeoutMs: Long = DEFAULT_STOP_SUMMARY_TIMEOUT_MS,
    private val tailDrainDelayMs: Long = DEFAULT_TAIL_DRAIN_DELAY_MS,
    private val tickerIntervalMs: Long = DEFAULT_TICKER_INTERVAL_MS,
    private val beforeBatchWriteHook: ((Int) -> Unit)? = null,
) {
    private val scope = CoroutineScope(SupervisorJob() + ioDispatcher)
    private val stateLock = Any()

    private val _snapshot = MutableStateFlow(RecordingSnapshot(queueCapacity = queueCapacity))
    val snapshot: StateFlow<RecordingSnapshot> = _snapshot.asStateFlow()

    private val chartEnabled = AtomicBoolean(true)
    private var activeSession: ActiveSession? = null
    private var nextSessionId = 200

    fun setChartEnabled(enabled: Boolean) {
        chartEnabled.set(enabled)
        if (!enabled) {
            _snapshot.update { it.copy(chartPoints = emptyList()) }
        }
    }

    private inner class ActiveSession(
        val config: SessionRecordConfig,
        val sessionUuid: String,
        val stem: String,
        val trialId: Int,
        val sessionId: Int,
        val effectiveMtu: Int,
        val startWallIso: String,
        val startMonotonicMs: Long,
        val writer: BinarySessionWriter,
        val reassembler: StreamReassembler,
        val tracker: StreamIntegrityTracker,
        val queue: ArrayBlockingQueue<WriterItem>,
        val writerThread: Thread,
        val ctrlJob: Job,
        val streamJob: Job,
    ) {
        @Volatile var sessionMeta: SessionMetaPacket? = null
        @Volatile var stopSummary: StopSummaryPacket? = null
        @Volatile var lastSeqNum: Long? = null
        val startAckDeferred = CompletableDeferred<CtrlAckPacket>()
        val sessionMetaDeferred = CompletableDeferred<SessionMetaPacket>()
        val stopSummaryDeferred = CompletableDeferred<StopSummaryPacket>()
        val writerIoError = AtomicReference<String?>(null)
        val queueHighWatermark = AtomicInteger(0)
        val queueOverflowCount = AtomicInteger(0)
        val droppedQueueSamples = AtomicInteger(0)
        val marks = ArrayList<MarkEventRecord>()
        val chartBuffer = ArrayDeque<ChartImuPoint>(CHART_MAX_POINTS)
        var tickerJob: Job? = null
        var autoStopJob: Job? = null
        var bleWatchJob: Job? = null
        var stopDeferred: CompletableDeferred<CompletedSessionSummary?>? = null
        var disconnectedUnexpectedly: Boolean = false
        var stoppedEarly: Boolean = false
        var stopReason: String? = null
        val extraReasons = ArrayList<String>()
    }

    fun recoverIncompleteSessions(): List<RecoveredSessionInfo> {
        val list = repository.recoverIncompleteSessions()
        if (list.isNotEmpty()) {
            _snapshot.update { it.copy(recoveredSessions = list) }
            transport.logDiagnostic("M07.3 phục hồi ${list.size} phiên gián đoạn (đánh dấu ERROR)")
        }
        return list
    }

    fun recoverIncompleteSessionsAsync() {
        scope.launch {
            runCatching { recoverIncompleteSessions() }
                .onFailure { t ->
                    transport.logDiagnostic("M07.3 lỗi quét phục hồi: ${t.message}")
                }
        }
    }

    fun dismissRecoveredSessions() {
        _snapshot.update { it.copy(recoveredSessions = emptyList()) }
    }

    suspend fun startRecording(config: SessionRecordConfig): Result<String> {
        val bleSnap = transport.snapshot.value
        if (bleSnap.connectionState != BleConnectionState.READY) {
            val err = "BLE chưa ở trạng thái READY (${bleSnap.connectionState.name})"
            _snapshot.update { it.copy(lastError = err) }
            return Result.failure(IllegalStateException(err))
        }
        if (!bleSnap.endpoints.capabilities.supportsRawStream) {
            val err = "Firmware đang chạy chế độ Inference (không có STREAM RAW để thu dataset)"
            _snapshot.update { it.copy(lastError = err) }
            return Result.failure(IllegalStateException(err))
        }

        val effectiveMtu = bleSnap.mtu.mtuBytes
        val session: ActiveSession
        synchronized(stateLock) {
            if (activeSession != null || _snapshot.value.state != RecordingState.IDLE) {
                val err = "Đang có phiên ghi hoạt động"
                _snapshot.update { it.copy(lastError = err) }
                return Result.failure(IllegalStateException(err))
            }

            val sid = nextSessionId++
            if (nextSessionId > 65000) nextSessionId = 200

            val trialId = repository.nextTrialId()
            val (writer, stem, uuid) = try {
                repository.createWriter(config, trialId)
            } catch (t: Throwable) {
                val err = "Không thể mở file ghi: ${t.message}"
                _snapshot.update { it.copy(lastError = err) }
                return Result.failure(t)
            }

            val startWallIso = formatUtcIso(clockNowMs())
            val startMonotonicMs = monotonicNowMs()
            val queue = ArrayBlockingQueue<WriterItem>(queueCapacity)
            val reassembler = StreamReassembler().apply {
                updateEffectiveMtu(effectiveMtu)
                onSessionChanged(sid)
            }
            val tracker = StreamIntegrityTracker(expectedSessionId = sid)

            lateinit var created: ActiveSession
            val writerThread = Thread(
                {
                    var writtenCount = 0
                    while (true) {
                        val item = try {
                            queue.take()
                        } catch (_: InterruptedException) {
                            break
                        }
                        when (item) {
                            is WriterItem.EndOfStream -> break
                            is WriterItem.Batch -> {
                                if (created.writerIoError.get() != null) continue
                                try {
                                    beforeBatchWriteHook?.invoke(writtenCount)
                                    writer.writeRawBatch(item.raw148)
                                    writtenCount++
                                } catch (t: Throwable) {
                                    created.writerIoError.compareAndSet(null, t.message ?: t.javaClass.simpleName)
                                }
                            }
                        }
                    }
                },
                "WatchClockBinWriter-$sid",
            )

            // Placeholder jobs replaced immediately before leaving synchronized? Better: create parent session first,
            // launch jobs only after stateLock or bind deferred collection via activeSession ref.
            val ctrlJob = scope.launch {
                transport.ctrlNotifications.collect { payload ->
                    val s = activeSession ?: return@collect
                    if (s.sessionId != sid) return@collect
                    runCatching { WatchClockProtocol.decodeCtrlResponse(payload) }.onSuccess { rsp ->
                        when (rsp) {
                            is CtrlAckPacket -> {
                                if (rsp.cmdOpcode == CtrlOpcode.START_SESSION.code &&
                                    (rsp.sessionId == sid || rsp.sessionId == 0)
                                ) {
                                    s.startAckDeferred.complete(rsp)
                                }
                            }
                            is SessionMetaPacket -> {
                                if (rsp.sessionId == sid) {
                                    s.sessionMeta = rsp
                                    s.tracker.applySessionMeta(rsp)
                                    s.sessionMetaDeferred.complete(rsp)
                                }
                            }
                            is StopSummaryPacket -> {
                                if (rsp.sessionId == sid) {
                                    s.stopSummary = rsp
                                    s.stopSummaryDeferred.complete(rsp)
                                }
                            }
                        }
                    }
                }
            }

            val streamJob = scope.launch {
                transport.streamNotifications.collect { payload ->
                    val s = activeSession ?: return@collect
                    if (s.sessionId != sid) return@collect
                    val rawPkt = s.reassembler.feed(payload) ?: return@collect
                    if (rawPkt.size != WatchClockProtocol.IMU_BATCH_PKT_BYTES) {
                        s.tracker.recordMalformedPacket()
                        return@collect
                    }
                    try {
                        val pkt = WatchClockProtocol.decodeBatchPacket(rawPkt, expectedSessionId = null)
                        val accepted = s.tracker.observeBatch(pkt)
                        if (!accepted) return@collect
                        s.lastSeqNum = pkt.seqNum
                        if (chartEnabled.get() && pkt.samples.isNotEmpty()) {
                            val m = s.sessionMeta
                            val accScale = (m?.accelLsbPerG?.takeIf { it > 0 } ?: DEFAULT_CHART_ACC_LSB_PER_G).toFloat()
                            val gyrScale = ((m?.gyroLsbPer1000Dps?.takeIf { it > 0L } ?: DEFAULT_CHART_GYR_LSB_PER_1000DPS).toFloat()) / 1000f
                            val p0 = pkt.samples[0]
                            val pt = ChartImuPoint(
                                sampleIndex = pkt.firstSampleIndex.toLong(),
                                axG = p0.ax / accScale,
                                ayG = p0.ay / accScale,
                                azG = p0.az / accScale,
                                gxDps = p0.gx / gyrScale,
                                gyDps = p0.gy / gyrScale,
                                gzDps = p0.gz / gyrScale,
                            )
                            synchronized(s.chartBuffer) {
                                if (s.chartBuffer.size >= CHART_MAX_POINTS) {
                                    s.chartBuffer.removeFirst()
                                }
                                s.chartBuffer.addLast(pt)
                            }
                        }
                        val enqueued = s.queue.offer(WriterItem.Batch(rawPkt))
                        if (enqueued) {
                            val depth = s.queue.size
                            while (true) {
                                val prev = s.queueHighWatermark.get()
                                if (depth <= prev || s.queueHighWatermark.compareAndSet(prev, depth)) break
                            }
                        } else {
                            s.queueOverflowCount.incrementAndGet()
                            s.droppedQueueSamples.addAndGet(pkt.sampleCount)
                        }
                    } catch (e: ProtocolDecodeException) {
                        if (e.errorCode == DecodeErrorCode.SESSION_MISMATCH) {
                            // unreachable because expectedSessionId = null
                        }
                        s.tracker.recordMalformedPacket()
                    } catch (_: Throwable) {
                        s.tracker.recordMalformedPacket()
                    }
                }
            }

            created = ActiveSession(
                config = config,
                sessionUuid = uuid,
                stem = stem,
                trialId = trialId,
                sessionId = sid,
                effectiveMtu = effectiveMtu,
                startWallIso = startWallIso,
                startMonotonicMs = startMonotonicMs,
                writer = writer,
                reassembler = reassembler,
                tracker = tracker,
                queue = queue,
                writerThread = writerThread,
                ctrlJob = ctrlJob,
                streamJob = streamJob,
            )
            activeSession = created
            session = created

            // Write initial IN_PROGRESS metadata so abrupt app kill preserves discoverable state
            runCatching {
                writer.writeMetadata(
                    buildMetadataMap(
                        session = created,
                        stopWallIso = null,
                        stopMonotonicMs = null,
                        actualElapsedSec = 0.0,
                        signalQuality = "IN_PROGRESS",
                        signalOk = false,
                        usableFor = com.watchclock.app.storage.SessionUsability(false, false, false),
                        errorReasons = emptyList(),
                        integrity = tracker.snapshot(),
                    ),
                )
            }

            writerThread.start()
            _snapshot.update {
                RecordingSnapshot(
                    state = RecordingState.STARTING,
                    config = config,
                    sessionUuid = uuid,
                    stem = stem,
                    trialId = trialId,
                    sessionId = sid,
                    queueCapacity = queueCapacity,
                    lastCompleted = it.lastCompleted,
                    recoveredSessions = it.recoveredSessions,
                    lastError = null,
                )
            }
        }

        // Send START_SESSION command and await ACK (+ optional SESSION_META)
        val writeRes = transport.writeCtrlCommand(
            WatchClockProtocol.encodeStartSession(session.sessionId, config.labelId),
        )
        if (writeRes.isFailure) {
            val err = "Gửi START_SESSION thất bại: ${writeRes.exceptionOrNull()?.message}"
            synchronized(session.extraReasons) { session.extraReasons.add("START_CMD_WRITE_FAILED") }
            abortStartFailure(session, err)
            return Result.failure(IllegalStateException(err))
        }

        val ack = withTimeoutOrNull(ackTimeoutMs) { session.startAckDeferred.await() }
        if (ack == null && session.sessionMeta == null) {
            val err = "Hết thời gian chờ CMD_ACK START_SESSION (${ackTimeoutMs}ms)"
            synchronized(session.extraReasons) { session.extraReasons.add("START_ACK_TIMEOUT") }
            abortStartFailure(session, err)
            return Result.failure(IllegalStateException(err))
        }
        if (ack != null && ack.status.toInt() != 0) {
            val err = "Firmware từ chối START_SESSION (status=${ack.status})"
            synchronized(session.extraReasons) { session.extraReasons.add("START_NACK:${ack.status}") }
            abortStartFailure(session, err)
            return Result.failure(IllegalStateException(err))
        }
        if (ack == null && session.sessionMeta != null) {
            transport.logDiagnostic("M07.4 CMD_ACK START trễ/rơi nhưng SESSION_META sid=${session.sessionId} đã xác nhận")
        }

        // Await SESSION_META briefly if not already arrived via fallback (non-fatal if delayed slightly)
        if (session.sessionMeta == null) {
            withTimeoutOrNull(600L) { session.sessionMetaDeferred.await() }
        }

        // Check if stopRecording was already requested while starting
        synchronized(stateLock) {
            if (session.stopDeferred != null) {
                return Result.failure(IllegalStateException("Phiên đã bị dừng trong lúc khởi tạo"))
            }
            foregroundBridge.onRecordingStarted(session.sessionUuid, config.labelId.name, config.durationTargetSec)
            _snapshot.update { it.copy(state = RecordingState.RECORDING) }

            var lastNotifyElapsedInt = -1
            session.tickerJob = scope.launch {
                while (true) {
                    val elapsedSec = max(0.0, (monotonicNowMs() - session.startMonotonicMs) / 1000.0)
                    val snap = session.tracker.snapshot()
                    _snapshot.update { cur ->
                        cur.copy(
                            elapsedSec = elapsedSec,
                            samplesReceived = snap.samplesReceived,
                            uniqueSamples = snap.uniqueSamplesReceived,
                            packetsReceived = snap.packetsReceived,
                            directPackets = session.reassembler.directPackets,
                            fragmentedPackets = session.reassembler.fragmentedPackets,
                            reassemblyErrors = session.reassembler.reassemblyErrors,
                            queueDepth = session.queue.size,
                            queueHighWatermark = session.queueHighWatermark.get(),
                            queueOverflowCount = session.queueOverflowCount.get(),
                            droppedQueueSamples = session.droppedQueueSamples.get(),
                            missingSampleCount = snap.missingSampleCount,
                            duplicateSampleCount = snap.duplicateSampleCount.toLong(),
                            outOfOrderSampleCount = snap.outOfOrderSampleCount.toLong(),
                            timestampInvalidSamples = snap.timestampInvalidSamples.toLong(),
                            accClippingSamples = snap.accClippingSamples.toLong(),
                            gyrClippingSamples = snap.gyrClippingSamples.toLong(),
                            chartPoints = if (chartEnabled.get()) {
                                synchronized(session.chartBuffer) { session.chartBuffer.toList() }
                            } else {
                                emptyList()
                            },
                        )
                    }
                    val secInt = elapsedSec.toInt()
                    if (secInt != lastNotifyElapsedInt) {
                        lastNotifyElapsedInt = secInt
                        val mc = synchronized(session.marks) { session.marks.size }
                        foregroundBridge.onRecordingProgress(
                            RecordingState.RECORDING.name,
                            elapsedSec,
                            snap.samplesReceived,
                            mc,
                        )
                    }
                    delay(tickerIntervalMs)
                }
            }

            if (config.durationTargetSec > 0.0) {
                val targetMs = (config.durationTargetSec * 1000.0).toLong().coerceAtLeast(50L)
                session.autoStopJob = scope.launch {
                    delay(targetMs)
                    scope.launch {
                        stopRecording(userRequested = false, stoppedEarly = false)
                    }
                }
            }

            session.bleWatchJob = scope.launch {
                transport.snapshot.collect { ble ->
                    if (ble.connectionState != BleConnectionState.READY) {
                        scope.launch {
                            stopRecording(
                                userRequested = false,
                                disconnectedUnexpectedly = true,
                                stoppedEarly = true,
                            )
                        }
                    }
                }
            }
        }

        // Update IN_PROGRESS metadata again once SESSION_META is known
        if (session.sessionMeta != null) {
            runCatching {
                session.writer.writeMetadata(
                    buildMetadataMap(
                        session = session,
                        stopWallIso = null,
                        stopMonotonicMs = null,
                        actualElapsedSec = 0.0,
                        signalQuality = "IN_PROGRESS",
                        signalOk = false,
                        usableFor = com.watchclock.app.storage.SessionUsability(false, false, false),
                        errorReasons = emptyList(),
                        integrity = session.tracker.snapshot(),
                    ),
                )
            }
        }

        transport.logDiagnostic(
            "M07.3 START stem=${session.stem} sid=${session.sessionId} uuid=${session.sessionUuid.take(8)} target=${config.durationTargetSec}s",
        )
        return Result.success(session.sessionUuid)
    }

    suspend fun markEvent(): Result<MarkEventRecord> {
        val session = synchronized(stateLock) { activeSession }
            ?: return Result.failure(IllegalStateException("Không có phiên ghi đang chạy"))
        if (_snapshot.value.state != RecordingState.RECORDING) {
            return Result.failure(IllegalStateException("Phiên chưa ở trạng thái RECORDING"))
        }

        val writeRes = transport.writeCtrlCommand(
            WatchClockProtocol.encodeMarkEvent(session.sessionId),
        )
        if (writeRes.isFailure) {
            return Result.failure(writeRes.exceptionOrNull() ?: IllegalStateException("Gửi MARK thất bại"))
        }

        val snap = session.tracker.snapshot()
        val mark = MarkEventRecord(
            wallIso = formatUtcIso(clockNowMs()),
            monotonicMs = monotonicNowMs(),
            atSamples = snap.samplesReceived,
            atSeq = session.lastSeqNum,
        )
        val newCount = synchronized(session.marks) {
            session.marks.add(mark)
            session.marks.size
        }
        _snapshot.update { it.copy(marksCount = newCount) }
        transport.logDiagnostic("M07.3 MARK #$newCount atSamples=${mark.atSamples}")
        return Result.success(mark)
    }

    suspend fun stopRecording(
        userRequested: Boolean = true,
        disconnectedUnexpectedly: Boolean = false,
        stoppedEarly: Boolean = userRequested,
        stopReason: String? = null,
    ): CompletedSessionSummary? {
        val deferred: CompletableDeferred<CompletedSessionSummary?>

        synchronized(stateLock) {
            val s = activeSession ?: return null
            if (disconnectedUnexpectedly) {
                s.disconnectedUnexpectedly = true
            }
            if (stoppedEarly) {
                s.stoppedEarly = true
            }
            if (s.stopReason == null) {
                s.stopReason = stopReason ?: when {
                    disconnectedUnexpectedly -> STOP_REASON_BLE_DISCONNECTED
                    userRequested -> STOP_REASON_USER_APP
                    else -> STOP_REASON_AUTO
                }
            }
            val existing = s.stopDeferred
            if (existing != null) {
                deferred = existing
            } else {
                val created = CompletableDeferred<CompletedSessionSummary?>()
                s.stopDeferred = created
                s.autoStopJob?.cancel()
                s.tickerJob?.cancel()
                s.bleWatchJob?.cancel()
                _snapshot.update { it.copy(state = RecordingState.STOPPING) }
                deferred = created
                scope.launch {
                    val summary = runCatching {
                        finalizeSession(s, errorMessageOverride = null)
                    }.getOrNull()
                    created.complete(summary)
                }
            }
        }

        return deferred.await()
    }

    private suspend fun abortStartFailure(session: ActiveSession, errorMsg: String) {
        synchronized(stateLock) {
            session.autoStopJob?.cancel()
            session.tickerJob?.cancel()
            session.bleWatchJob?.cancel()
            session.stoppedEarly = true
            if (session.stopReason == null) {
                session.stopReason = STOP_REASON_START_FAILED
            }
            if (session.stopDeferred == null) {
                session.stopDeferred = CompletableDeferred()
            }
            _snapshot.update { it.copy(state = RecordingState.STOPPING, lastError = errorMsg) }
        }
        val summary = finalizeSession(session, errorMessageOverride = errorMsg)
        session.stopDeferred?.complete(summary)
    }

    private suspend fun finalizeSession(
        session: ActiveSession,
        errorMessageOverride: String?,
    ): CompletedSessionSummary {
        val stopWallMs = clockNowMs()
        val stopMonoMs = monotonicNowMs()
        val actualElapsedSec = max(0.0, (stopMonoMs - session.startMonotonicMs) / 1000.0)

        val bleReady = transport.snapshot.value.connectionState == BleConnectionState.READY
        if (!session.disconnectedUnexpectedly && bleReady) {
            val stopWrite = transport.writeCtrlCommand(
                WatchClockProtocol.encodeStopSession(session.sessionId),
            )
            if (stopWrite.isSuccess) {
                withTimeoutOrNull(stopSummaryTimeoutMs) {
                    session.stopSummaryDeferred.await()
                }
            }
            if (tailDrainDelayMs > 0L) {
                delay(tailDrainDelayMs)
            }
        }

        session.streamJob.cancelAndJoin()
        session.ctrlJob.cancelAndJoin()

        session.queue.put(WriterItem.EndOfStream)
        session.writerThread.join(WRITER_JOIN_TIMEOUT_MS)

        runCatching { session.writer.close() }.onFailure { t ->
            session.writerIoError.compareAndSet(null, t.message ?: t.javaClass.simpleName)
        }

        val integrity = session.tracker.snapshot()
        val binBytesNow = if (session.writer.binFile.exists()) session.writer.binFile.length() else session.writer.bytesWritten
        if (session.stopReason == STOP_REASON_START_FAILED &&
            integrity.samplesReceived == 0 &&
            binBytesNow == 0L
        ) {
            // Avoid leaving an empty 0-byte orphan folder when START failed before any sample arrived.
            runCatching { session.writer.binFile.parentFile?.deleteRecursively() }
            val emptySummary = CompletedSessionSummary(
                sessionUuid = session.sessionUuid,
                stem = session.stem,
                binPath = "",
                metaPath = "",
                signalQuality = "ERROR",
                signalOk = false,
                usableFor = com.watchclock.app.storage.SessionUsability(false, false, false),
                samplesReceived = 0,
                uniqueSamplesReceived = 0,
                mcuTotalSamples = session.stopSummary?.totalSamplesGenerated,
                actualElapsedSec = actualElapsedSec,
                errorReasons = synchronized(session.extraReasons) { session.extraReasons.toList() },
                warningReasons = emptyList(),
                binBytes = 0L,
                stopReason = STOP_REASON_START_FAILED,
                durationTargetSec = session.config.durationTargetSec,
            )
            foregroundBridge.onRecordingCompleted(emptySummary, errorMessageOverride)
            synchronized(stateLock) {
                if (activeSession === session) {
                    activeSession = null
                }
            }
            _snapshot.update { cur ->
                RecordingSnapshot(
                    state = RecordingState.IDLE,
                    config = session.config,
                    sessionUuid = session.sessionUuid,
                    stem = session.stem,
                    trialId = session.trialId,
                    sessionId = session.sessionId,
                    queueDepth = 0,
                    queueCapacity = queueCapacity,
                    lastCompleted = cur.lastCompleted,
                    recoveredSessions = cur.recoveredSessions,
                    lastError = errorMessageOverride,
                )
            }
            transport.logDiagnostic(
                "M07.4 ABORT_EMPTY_START removed 0-sample dir=${session.stem} sid=${session.sessionId} reason=${emptySummary.errorReasons.joinToString(",")}",
            )
            return emptySummary
        }
        val extraReasonsCopy = synchronized(session.extraReasons) { session.extraReasons.toList() }
        val outcome = SessionQualityEvaluator.evaluate(
            integrity = integrity,
            stopSummary = session.stopSummary,
            reassemblyErrors = session.reassembler.reassemblyErrors,
            queueOverflowCount = session.queueOverflowCount.get(),
            writerIoError = session.writerIoError.get(),
            disconnectedUnexpectedly = session.disconnectedUnexpectedly,
            extraReasons = extraReasonsCopy,
        )
        val usableFor = SessionQualityEvaluator.computeUsableFor(
            signalOk = outcome.signalOk,
            verifiedLabel = session.config.verifiedLabel,
            videoVerified = session.config.videoVerified,
            stepCountGt = session.config.stepCountGt,
            fallVerified = session.config.fallVerified,
        )

        val metaPayload = buildMetadataMap(
            session = session,
            stopWallIso = formatUtcIso(stopWallMs),
            stopMonotonicMs = stopMonoMs,
            actualElapsedSec = actualElapsedSec,
            signalQuality = outcome.signalQuality,
            signalOk = outcome.signalOk,
            usableFor = usableFor,
            errorReasons = outcome.errorReasons,
            warningReasons = outcome.warningReasons,
            integrity = integrity,
        )
        val reportPayload = buildQualityReportMap(
            sessionUuid = session.sessionUuid,
            stem = session.stem,
            sessionMeta = session.sessionMeta,
            stopSummary = session.stopSummary,
            integrity = integrity,
            outcome = outcome.copy(usableFor = usableFor),
            directPackets = session.reassembler.directPackets,
            fragmentedPackets = session.reassembler.fragmentedPackets,
            reassemblyErrors = session.reassembler.reassemblyErrors,
            queueOverflowCount = session.queueOverflowCount.get(),
            queueHighWatermark = session.queueHighWatermark.get(),
            actualElapsedSec = actualElapsedSec,
            effectiveMtu = session.effectiveMtu,
            stopReason = session.stopReason,
        )

        runCatching { session.writer.writeMetadata(metaPayload) }.onFailure { t ->
            session.writerIoError.compareAndSet(null, t.message ?: t.javaClass.simpleName)
        }
        runCatching { session.writer.writeQualityReport(reportPayload) }

        val completed = CompletedSessionSummary(
            sessionUuid = session.sessionUuid,
            stem = session.stem,
            binPath = session.writer.binFile.absolutePath,
            metaPath = session.writer.metaFile.absolutePath,
            signalQuality = outcome.signalQuality,
            signalOk = outcome.signalOk,
            usableFor = usableFor,
            samplesReceived = integrity.samplesReceived,
            uniqueSamplesReceived = integrity.uniqueSamplesReceived,
            mcuTotalSamples = session.stopSummary?.totalSamplesGenerated,
            actualElapsedSec = actualElapsedSec,
            errorReasons = outcome.errorReasons,
            warningReasons = outcome.warningReasons,
            binBytes = if (session.writer.binFile.exists()) session.writer.binFile.length() else session.writer.bytesWritten,
            stopReason = session.stopReason ?: "UNKNOWN",
            durationTargetSec = session.config.durationTargetSec,
        )

        foregroundBridge.onRecordingCompleted(completed, errorMessageOverride)

        synchronized(stateLock) {
            if (activeSession === session) {
                activeSession = null
            }
        }

        _snapshot.update { cur ->
            RecordingSnapshot(
                state = RecordingState.IDLE,
                config = session.config,
                sessionUuid = session.sessionUuid,
                stem = session.stem,
                trialId = session.trialId,
                sessionId = session.sessionId,
                elapsedSec = actualElapsedSec,
                samplesReceived = integrity.samplesReceived,
                uniqueSamples = integrity.uniqueSamplesReceived,
                packetsReceived = integrity.packetsReceived,
                directPackets = session.reassembler.directPackets,
                fragmentedPackets = session.reassembler.fragmentedPackets,
                reassemblyErrors = session.reassembler.reassemblyErrors,
                queueDepth = 0,
                queueCapacity = queueCapacity,
                queueHighWatermark = session.queueHighWatermark.get(),
                queueOverflowCount = session.queueOverflowCount.get(),
                droppedQueueSamples = session.droppedQueueSamples.get(),
                missingSampleCount = integrity.missingSampleCount,
                duplicateSampleCount = integrity.duplicateSampleCount.toLong(),
                outOfOrderSampleCount = integrity.outOfOrderSampleCount.toLong(),
                timestampInvalidSamples = integrity.timestampInvalidSamples.toLong(),
                accClippingSamples = integrity.accClippingSamples.toLong(),
                gyrClippingSamples = integrity.gyrClippingSamples.toLong(),
                marksCount = synchronized(session.marks) { session.marks.size },
                lastCompleted = completed,
                recoveredSessions = cur.recoveredSessions,
                lastError = errorMessageOverride,
            )
        }

        transport.logDiagnostic(
            "M07.3 STOP stem=${completed.stem} q=${completed.signalQuality} stop=${completed.stopReason} " +
                "rx=${completed.uniqueSamplesReceived}/${completed.mcuTotalSamples ?: "?"} " +
                "ovf=${session.queueOverflowCount.get()} hwm=${session.queueHighWatermark.get()}/${queueCapacity} " +
                "bin=${completed.binBytes}B err=${completed.errorReasons.joinToString(",")} " +
                "warn=${completed.warningReasons.joinToString(",")}",
        )
        return completed
    }

    private fun buildMetadataMap(
        session: ActiveSession,
        stopWallIso: String?,
        stopMonotonicMs: Long?,
        actualElapsedSec: Double,
        signalQuality: String,
        signalOk: Boolean,
        usableFor: com.watchclock.app.storage.SessionUsability,
        errorReasons: List<String>,
        integrity: com.watchclock.app.protocol.StreamIntegritySnapshot,
        warningReasons: List<String> = emptyList(),
    ): Map<String, Any?> {
        val meta = session.sessionMeta
        val marksList = synchronized(session.marks) {
            session.marks.map { m ->
                linkedMapOf<String, Any?>(
                    "wall_iso" to m.wallIso,
                    "monotonic_ms" to m.monotonicMs,
                    "at_samples" to m.atSamples,
                    "at_seq" to m.atSeq,
                )
            }
        }
        return linkedMapOf(
            "schema_version" to 2,
            "collector" to "android_offline_m07_3",
            "session_uuid" to session.sessionUuid,
            "stem" to session.stem,
            "participant_id" to session.config.participantId,
            "trial_id" to session.trialId,
            "session_type" to session.config.sessionType,
            "session_id" to session.sessionId,
            "intended_label" to session.config.labelId.name,
            "intended_activity" to session.config.activityType,
            "intended_foot_strike" to session.config.footStrikeType,
            "label_id" to session.config.labelId.id,
            "label_name" to session.config.labelId.name,
            "verified_label" to session.config.verifiedLabel,
            "video_verified" to session.config.videoVerified,
            "step_count_gt" to session.config.stepCountGt,
            "fall_event" to session.config.fallEvent,
            "fall_verified" to session.config.fallVerified,
            "environment" to session.config.environment,
            "surface" to session.config.surface,
            "wrist_side" to session.config.wristSide,
            "running_speed_kmh" to session.config.speedKmh,
            "notes" to session.config.notes,
            "imu_acc_range_g" to meta?.accelRangeG,
            "imu_gyr_range_dps" to meta?.gyroRangeDps,
            "odr_hz" to meta?.odrHz,
            "accel_lsb_per_g" to meta?.accelLsbPerG,
            "gyro_lsb_per_1000dps" to meta?.gyroLsbPer1000Dps,
            "effective_mtu" to (meta?.effectiveMtu ?: session.effectiveMtu),
            "start_wall_iso" to session.startWallIso,
            "stop_wall_iso" to stopWallIso,
            "start_monotonic_ms" to session.startMonotonicMs,
            "stop_monotonic_ms" to stopMonotonicMs,
            "duration_target_s" to session.config.durationTargetSec,
            "actual_elapsed_s" to round(actualElapsedSec * 1000.0) / 1000.0,
            "duration_completion_pct" to if (session.config.durationTargetSec > 0.0 && stopWallIso != null) {
                round(actualElapsedSec / session.config.durationTargetSec * 1000.0) / 10.0
            } else {
                null
            },
            "stop_reason" to session.stopReason,
            "marks" to marksList,
            "mcu_session_meta" to sessionMetaToMap(meta),
            "mcu_stop_summary" to stopSummaryToMap(session.stopSummary),
            "samples_received" to integrity.samplesReceived,
            "unique_samples_received" to integrity.uniqueSamplesReceived,
            "packets_received" to integrity.packetsReceived,
            "direct_packets" to session.reassembler.directPackets,
            "fragmented_packets" to session.reassembler.fragmentedPackets,
            "reassembly_errors" to session.reassembler.reassemblyErrors,
            "queue_capacity" to queueCapacity,
            "queue_high_watermark" to session.queueHighWatermark.get(),
            "queue_overflow_count" to session.queueOverflowCount.get(),
            "dropped_queue_samples" to session.droppedQueueSamples.get(),
            "missing_sample_count" to integrity.missingSampleCount,
            "duplicate_sample_count" to integrity.duplicateSampleCount,
            "out_of_order_sample_count" to integrity.outOfOrderSampleCount,
            "timestamp_invalid_samples" to integrity.timestampInvalidSamples,
            "max_ts_invalid_run_samples" to integrity.maxTsInvalidRunSamples,
            "acc_clipping_samples" to integrity.accClippingSamples,
            "gyr_clipping_samples" to integrity.gyrClippingSamples,
            "signal_quality" to signalQuality,
            "signal_ok" to signalOk,
            "quality_status" to signalQuality,
            "usable_for" to usableFor.toMap(),
            "usable_for_training" to usableFor.anyUsable,
            "error_reasons" to errorReasons,
            "warning_reasons" to warningReasons,
            "bin_file" to session.writer.binFile.name,
            "bin_bytes" to if (session.writer.binFile.exists()) session.writer.binFile.length() else session.writer.bytesWritten,
        )
    }

    private fun formatUtcIso(epochMs: Long): String {
        val fmt = SimpleDateFormat("yyyy-MM-dd'T'HH:mm:ss.SSS'Z'", Locale.US)
        fmt.timeZone = TimeZone.getTimeZone("UTC")
        return fmt.format(Date(epochMs))
    }

    companion object {
        const val DEFAULT_QUEUE_CAPACITY = 512
        const val STOP_REASON_AUTO = "AUTO_STOP"
        const val STOP_REASON_USER_APP = "USER_STOP_APP"
        const val STOP_REASON_USER_NOTIFICATION = "USER_STOP_NOTIFICATION"
        const val STOP_REASON_BLE_DISCONNECTED = "BLE_DISCONNECTED"
        const val STOP_REASON_START_FAILED = "START_FAILED"
        const val DEFAULT_ACK_TIMEOUT_MS = 3_000L
        const val DEFAULT_STOP_SUMMARY_TIMEOUT_MS = 3_000L
        const val DEFAULT_TAIL_DRAIN_DELAY_MS = 300L
        const val DEFAULT_TICKER_INTERVAL_MS = 200L
        private const val WRITER_JOIN_TIMEOUT_MS = 5_000L
        private const val CHART_MAX_POINTS = 90
        private const val DEFAULT_CHART_ACC_LSB_PER_G = 4096
        private const val DEFAULT_CHART_GYR_LSB_PER_1000DPS = 32768L

        fun defaultSessionsRootDir(appContext: Context): File {
            val base = appContext.getExternalFilesDir(null) ?: appContext.filesDir
            return File(base, "watch_clock_sessions")
        }
    }
}
