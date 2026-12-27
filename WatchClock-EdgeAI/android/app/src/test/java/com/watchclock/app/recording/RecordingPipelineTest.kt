package com.watchclock.app.recording

import com.watchclock.app.ble.BleConnectionState
import com.watchclock.app.ble.BleSnapshot
import com.watchclock.app.ble.CharacteristicStatus
import com.watchclock.app.ble.FirmwareCapabilities
import com.watchclock.app.ble.GattEndpointSnapshot
import com.watchclock.app.ble.MtuNegotiationInfo
import com.watchclock.app.ble.WatchFirmwareMode
import com.watchclock.app.protocol.CtrlOpcode
import com.watchclock.app.protocol.CtrlRspType
import com.watchclock.app.protocol.LabelId
import com.watchclock.app.protocol.WatchClockProtocol
import com.watchclock.app.storage.SessionJsonCodec
import com.watchclock.app.storage.SessionQualityEvaluator
import com.watchclock.app.storage.SessionRecordConfig
import com.watchclock.app.storage.SessionStorageRepository
import kotlinx.coroutines.channels.BufferOverflow
import kotlinx.coroutines.flow.MutableSharedFlow
import kotlinx.coroutines.flow.MutableStateFlow
import kotlinx.coroutines.flow.SharedFlow
import kotlinx.coroutines.flow.StateFlow
import kotlinx.coroutines.flow.asSharedFlow
import kotlinx.coroutines.flow.asStateFlow
import kotlinx.coroutines.runBlocking
import org.junit.Assert.assertEquals
import org.junit.Assert.assertFalse
import org.junit.Assert.assertNotNull
import org.junit.Assert.assertTrue
import org.junit.Rule
import org.junit.Test
import org.junit.rules.TemporaryFolder
import java.io.File
import java.nio.ByteBuffer
import java.nio.ByteOrder
import java.util.concurrent.CountDownLatch
import java.util.concurrent.TimeUnit

private class FakeRecordingTransport(
    mtuBytes: Int = 247,
    mode: WatchFirmwareMode = WatchFirmwareMode.COLLECT,
) : RecordingBleTransport {
    private val _snapshot = MutableStateFlow(
        BleSnapshot(
            connectionState = BleConnectionState.READY,
            mtu = MtuNegotiationInfo.fromMtu(mtuBytes, negotiated = true),
            endpoints = GattEndpointSnapshot(
                serviceDiscovered = true,
                ctrl = CharacteristicStatus(present = true, hasCccd = true, cccdSubscribed = true, supportsRead = true, supportsWrite = true, supportsNotify = true),
                status = CharacteristicStatus(present = true, hasCccd = true, cccdSubscribed = true, supportsRead = true, supportsNotify = true),
                stream = if (mode == WatchFirmwareMode.COLLECT) {
                    CharacteristicStatus(present = true, hasCccd = true, cccdSubscribed = true, supportsNotify = true)
                } else {
                    CharacteristicStatus(present = false)
                },
                capabilities = FirmwareCapabilities(
                    mode = mode,
                    supportsCtrl = true,
                    supportsStatus = true,
                    supportsRawStream = (mode == WatchFirmwareMode.COLLECT),
                ),
            ),
        ),
    )
    override val snapshot: StateFlow<BleSnapshot> = _snapshot.asStateFlow()

    private val _ctrlNotifications = MutableSharedFlow<ByteArray>(
        extraBufferCapacity = 64,
        onBufferOverflow = BufferOverflow.DROP_OLDEST,
    )
    override val ctrlNotifications: SharedFlow<ByteArray> = _ctrlNotifications.asSharedFlow()

    private val _streamNotifications = MutableSharedFlow<ByteArray>(
        extraBufferCapacity = 128,
        onBufferOverflow = BufferOverflow.DROP_OLDEST,
    )
    override val streamNotifications: SharedFlow<ByteArray> = _streamNotifications.asSharedFlow()

    val sentCommands = ArrayList<ByteArray>()
    var onCommandWritten: ((opcode: Int, sessionId: Int) -> Unit)? = null

    override suspend fun writeCtrlCommand(payload: ByteArray): Result<Unit> {
        synchronized(sentCommands) { sentCommands.add(payload) }
        val opcode = payload[0].toInt() and 0xFF
        val sid = ((payload[2].toInt() and 0xFF) or ((payload[3].toInt() and 0xFF) shl 8))
        onCommandWritten?.invoke(opcode, sid)
        return Result.success(Unit)
    }

    override fun logDiagnostic(message: String) = Unit

    fun emitCtrl(bytes: ByteArray) {
        assertTrue(_ctrlNotifications.tryEmit(bytes))
    }

    fun emitStream(bytes: ByteArray) {
        assertTrue(_streamNotifications.tryEmit(bytes))
    }

    fun setConnectionState(state: BleConnectionState) {
        _snapshot.value = _snapshot.value.copy(connectionState = state)
    }
}

private object TestProtocolBuilder {
    fun buildAck(opcode: CtrlOpcode, sessionId: Int, status: Int = 0): ByteArray {
        val buf = ByteBuffer.allocate(WatchClockProtocol.CTRL_ACK_BYTES).order(ByteOrder.LITTLE_ENDIAN)
        buf.put(CtrlRspType.CMD_ACK.code.toByte())
        buf.put(opcode.code.toByte())
        buf.putShort(status.toShort())
        buf.putShort(sessionId.toShort())
        buf.put(0)
        buf.put(0)
        buf.putInt(0)
        buf.putInt(1000)
        return buf.array()
    }

    fun buildSessionMeta(sessionId: Int, mtu: Int = 247): ByteArray {
        val buf = ByteBuffer.allocate(WatchClockProtocol.SESSION_META_BYTES).order(ByteOrder.LITTLE_ENDIAN)
        buf.put(CtrlRspType.SESSION_META.code.toByte())
        buf.put(WatchClockProtocol.PROTO_VERSION.toByte())
        buf.put(WatchClockProtocol.CHIP_ID_BMI260.toByte())
        buf.put(0) // RAW axis convention
        buf.putShort(sessionId.toShort())
        buf.putShort(200) // odr
        buf.put(8) // ±8g
        buf.put(2) // 2M PHY
        buf.putShort(1000) // ±1000 dps
        buf.putShort(4096) // accel_lsb_per_g
        buf.putShort(32760)
        buf.putInt(32768) // gyro_lsb_per_1000dps
        buf.putShort(256)
        buf.putShort(mtu.toShort())
        buf.putLong(0L)
        return buf.array()
    }

    fun buildStopSummary(sessionId: Int, batches: Long, samples: Long): ByteArray {
        val buf = ByteBuffer.allocate(WatchClockProtocol.STOP_SUMMARY_BYTES).order(ByteOrder.LITTLE_ENDIAN)
        buf.put(CtrlRspType.STOP_SUMMARY.code.toByte())
        buf.put(WatchClockProtocol.PROTO_VERSION.toByte())
        buf.putShort(sessionId.toShort())
        buf.putInt(batches.toInt())
        buf.putInt(samples.toInt())
        buf.putInt(0) // dropped
        buf.putInt(0) // fifo ovf
        buf.putInt(0) // i2c err
        buf.putInt(0) // acc clip
        buf.putInt(0) // gyr clip
        buf.putInt(0) // untimestamped
        buf.putInt(500) // duration ms
        return buf.array()
    }

    fun buildBatch(
        seqNum: Long,
        firstSampleIndex: Long,
        t0Us: Long,
        sessionId: Int,
        sampleCount: Int = 10,
        flags: Int = (WatchClockProtocol.PROTO_VERSION shl WatchClockProtocol.PROTO_VER_SHIFT) or
            WatchClockProtocol.FLAG_TIMESTAMP_VALID,
        baseAx: Short = -32768,
    ): ByteArray {
        val buf = ByteBuffer.allocate(WatchClockProtocol.IMU_BATCH_PKT_BYTES).order(ByteOrder.LITTLE_ENDIAN)
        buf.putInt(seqNum.toInt())
        buf.putLong(firstSampleIndex)
        buf.putLong(t0Us)
        buf.putShort(sessionId.toShort())
        buf.putShort(WatchClockProtocol.GPS_SPEED_INVALID.toShort())
        buf.put(LabelId.UNLABELED_IDLE.id.toByte())
        buf.put(sampleCount.toByte())
        buf.put(flags.toByte())
        buf.put(0) // dropped batches
        for (i in 0 until WatchClockProtocol.IMU_BATCH_MAX_SAMPLES) {
            if (i < sampleCount) {
                buf.putShort((baseAx + i).toShort())
                buf.putShort(123)
                buf.putShort(-4096)
                buf.putShort(-10)
                buf.putShort(20)
                buf.putShort(-30)
            } else {
                repeat(6) { buf.putShort(0) }
            }
        }
        return buf.array()
    }
}

class RecordingPipelineTest {

    @Rule
    @JvmField
    val tempFolder = TemporaryFolder()

    @Test
    fun `start mark stop reconciles stop summary writes 148B bin and preserves raw int16`() = runBlocking {
        val transport = FakeRecordingTransport()
        val repo = SessionStorageRepository(tempFolder.root, minFreeSpaceBytes = 0L)
        val controller = RecordingSessionController(
            transport = transport,
            repository = repo,
            stopSummaryTimeoutMs = 1_000L,
            tailDrainDelayMs = 40L,
        )

        var activeSid = 0
        transport.onCommandWritten = { opcode, sid ->
            activeSid = sid
            when (opcode) {
                CtrlOpcode.START_SESSION.code -> {
                    transport.emitCtrl(TestProtocolBuilder.buildAck(CtrlOpcode.START_SESSION, sid))
                    transport.emitCtrl(TestProtocolBuilder.buildSessionMeta(sid))
                }
                CtrlOpcode.MARK_EVENT.code -> {
                    transport.emitCtrl(TestProtocolBuilder.buildAck(CtrlOpcode.MARK_EVENT, sid))
                }
                CtrlOpcode.STOP_SESSION.code -> {
                    transport.emitCtrl(TestProtocolBuilder.buildStopSummary(sid, batches = 2, samples = 20))
                }
            }
        }

        val startRes = controller.startRecording(
            SessionRecordConfig(
                participantId = "P01",
                labelId = LabelId.WALK,
                durationTargetSec = 0.0,
            ),
        )
        assertTrue(startRes.isSuccess)

        val pkt0 = TestProtocolBuilder.buildBatch(seqNum = 0, firstSampleIndex = 0, t0Us = 100_000L, sessionId = activeSid, baseAx = -12345)
        val pkt1 = TestProtocolBuilder.buildBatch(seqNum = 1, firstSampleIndex = 10, t0Us = 150_000L, sessionId = activeSid, baseAx = -100)
        transport.emitStream(pkt0)
        transport.emitStream(pkt1)

        // Allow stream collector coroutine to receive
        Thread.sleep(60L)
        assertTrue(controller.markEvent().isSuccess)

        val summary = controller.stopRecording(userRequested = true, stoppedEarly = false)
        assertNotNull(summary)
        summary!!

        assertEquals("PASS", summary.signalQuality)
        assertTrue(summary.signalOk)
        assertFalse(summary.usableFor.anyUsable) // unverified cannot become trainable automatically
        assertEquals(20, summary.uniqueSamplesReceived)
        assertEquals(20L, summary.mcuTotalSamples)
        assertEquals(2L * 148L, summary.binBytes)

        val binBytes = File(summary.binPath).readBytes()
        assertEquals(296, binBytes.size)
        val firstDecoded = WatchClockProtocol.decodeBatchPacket(binBytes.copyOfRange(0, 148), expectedSessionId = activeSid)
        assertEquals((-12345).toShort(), firstDecoded.samples[0].ax)
        assertEquals(1, controller.snapshot.value.marksCount)

        val metaMap = SessionJsonCodec.parseObject(File(summary.metaPath).readText(Charsets.UTF_8))
        assertEquals(2, (metaMap["schema_version"] as Number).toInt())
        assertEquals(8, (metaMap["imu_acc_range_g"] as Number).toInt())
        assertEquals(1000, (metaMap["imu_gyr_range_dps"] as Number).toInt())
        assertEquals(summary.sessionUuid, metaMap["session_uuid"])
        assertEquals(false, metaMap["usable_for_training"])

        // Verify per-task usability matrix separates Foot Strike vs Step Counter vs Fall Detection
        val stepOnlyUsable = SessionQualityEvaluator.computeUsableFor(
            signalOk = true,
            verifiedLabel = "UNVERIFIED",
            videoVerified = false,
            stepCountGt = 85,
            fallVerified = false,
        )
        assertFalse(stepOnlyUsable.footStrike)
        assertTrue(stepOnlyUsable.stepCounter)
        assertFalse(stepOnlyUsable.fallDetection)
    }

    @Test
    fun `auto stop completes session cleanly without manual stop`() = runBlocking {
        val transport = FakeRecordingTransport()
        val repo = SessionStorageRepository(tempFolder.root, minFreeSpaceBytes = 0L)
        val controller = RecordingSessionController(
            transport = transport,
            repository = repo,
            stopSummaryTimeoutMs = 500L,
            tailDrainDelayMs = 20L,
            tickerIntervalMs = 30L,
        )

        var activeSid = 0
        transport.onCommandWritten = { opcode, sid ->
            activeSid = sid
            if (opcode == CtrlOpcode.START_SESSION.code) {
                transport.emitCtrl(TestProtocolBuilder.buildAck(CtrlOpcode.START_SESSION, sid))
                transport.emitCtrl(TestProtocolBuilder.buildSessionMeta(sid))
            } else if (opcode == CtrlOpcode.STOP_SESSION.code) {
                transport.emitCtrl(TestProtocolBuilder.buildStopSummary(sid, batches = 1, samples = 10))
            }
        }

        assertTrue(
            controller.startRecording(
                SessionRecordConfig(participantId = "P01", durationTargetSec = 0.15),
            ).isSuccess,
        )
        transport.emitStream(
            TestProtocolBuilder.buildBatch(seqNum = 0, firstSampleIndex = 0, t0Us = 10_000L, sessionId = activeSid, baseAx = 42),
        )

        val deadline = System.currentTimeMillis() + 3_000L
        while (controller.snapshot.value.lastCompleted == null && System.currentTimeMillis() < deadline) {
            Thread.sleep(25L)
        }
        val completed = controller.snapshot.value.lastCompleted
        assertNotNull(completed)
        assertEquals(RecordingState.IDLE, controller.snapshot.value.state)
        assertEquals("PASS", completed!!.signalQuality)
        assertEquals(148L, completed.binBytes)
    }

    @Test
    fun `bounded queue overflow counts drops cleanly without overwriting or blocking`() = runBlocking {
        val transport = FakeRecordingTransport()
        val repo = SessionStorageRepository(tempFolder.root, minFreeSpaceBytes = 0L)
        val firstWriteEntered = CountDownLatch(1)
        val releaseWriter = CountDownLatch(1)

        val controller = RecordingSessionController(
            transport = transport,
            repository = repo,
            queueCapacity = 2,
            stopSummaryTimeoutMs = 300L,
            tailDrainDelayMs = 20L,
            beforeBatchWriteHook = { idx ->
                if (idx == 0) {
                    firstWriteEntered.countDown()
                    releaseWriter.await(2, TimeUnit.SECONDS)
                }
            },
        )

        var activeSid = 0
        transport.onCommandWritten = { opcode, sid ->
            activeSid = sid
            if (opcode == CtrlOpcode.START_SESSION.code) {
                transport.emitCtrl(TestProtocolBuilder.buildAck(CtrlOpcode.START_SESSION, sid))
            } else if (opcode == CtrlOpcode.STOP_SESSION.code) {
                transport.emitCtrl(TestProtocolBuilder.buildStopSummary(sid, batches = 5, samples = 50))
            }
        }

        assertTrue(controller.startRecording(SessionRecordConfig(durationTargetSec = 0.0)).isSuccess)

        // Item 0 enters writer thread and blocks on latch -> items 1 & 2 fill queue(cap=2) -> items 3 & 4 overflow
        transport.emitStream(TestProtocolBuilder.buildBatch(0, 0, 1_000L, activeSid))
        assertTrue(firstWriteEntered.await(2, TimeUnit.SECONDS))
        for (i in 1..4) {
            transport.emitStream(TestProtocolBuilder.buildBatch(i.toLong(), i * 10L, (i + 1) * 1_000L, activeSid))
        }
        Thread.sleep(60L)
        releaseWriter.countDown()

        val done = controller.stopRecording(userRequested = true, stoppedEarly = false)!!
        assertEquals("ERROR", done.signalQuality)
        assertTrue(controller.snapshot.value.queueOverflowCount >= 2)
        assertTrue(controller.snapshot.value.droppedQueueSamples >= 20)
        assertTrue(done.errorReasons.any { it.startsWith("QUEUE_OVERFLOW:") })
    }

    @Test
    fun `unexpected ble disconnect flushes written packets and flags error`() = runBlocking {
        val transport = FakeRecordingTransport()
        val repo = SessionStorageRepository(tempFolder.root, minFreeSpaceBytes = 0L)
        val controller = RecordingSessionController(
            transport = transport,
            repository = repo,
            stopSummaryTimeoutMs = 200L,
            tailDrainDelayMs = 10L,
        )

        var activeSid = 0
        transport.onCommandWritten = { opcode, sid ->
            activeSid = sid
            if (opcode == CtrlOpcode.START_SESSION.code) {
                transport.emitCtrl(TestProtocolBuilder.buildAck(CtrlOpcode.START_SESSION, sid))
            }
        }

        assertTrue(controller.startRecording(SessionRecordConfig(durationTargetSec = 0.0)).isSuccess)
        transport.emitStream(TestProtocolBuilder.buildBatch(0, 0, 1_000L, activeSid))
        Thread.sleep(50L)

        transport.setConnectionState(BleConnectionState.RECONNECTING)

        val deadline = System.currentTimeMillis() + 2_000L
        while (controller.snapshot.value.lastCompleted == null && System.currentTimeMillis() < deadline) {
            Thread.sleep(20L)
        }
        val completed = controller.snapshot.value.lastCompleted!!
        assertEquals("ERROR", completed.signalQuality)
        assertFalse(completed.signalOk)
        assertTrue(completed.errorReasons.contains("BLE_DISCONNECTED_UNEXPECTEDLY"))
        assertEquals(148L, completed.binBytes)
    }

    @Test
    fun `incomplete IN_PROGRESS session recovers whole packets and never marks trainable`() {
        val repo = SessionStorageRepository(tempFolder.root, minFreeSpaceBytes = 0L)
        val cfg = SessionRecordConfig(participantId = "P01", verifiedLabel = "HEEL_STRIKE", videoVerified = true)
        val (writer, stem, uuid) = repo.createWriter(cfg, trialId = 7)
        val pkt = TestProtocolBuilder.buildBatch(0, 0, 5_000L, sessionId = 333)
        writer.writeRawBatch(pkt)
        writer.close()

        // Append partial torn bytes (e.g. 19 bytes from crash mid-write)
        writer.binFile.appendBytes(ByteArray(19) { 0x5A })
        writer.writeMetadata(
            linkedMapOf(
                "schema_version" to 2,
                "session_uuid" to uuid,
                "stem" to stem,
                "trial_id" to 7,
                "session_id" to 333,
                "signal_quality" to "IN_PROGRESS",
                "signal_ok" to false,
            ),
        )

        val recovered = repo.recoverIncompleteSessions()
        assertEquals(1, recovered.size)
        assertEquals(1, recovered[0].recoveredBatches)
        assertEquals(10, recovered[0].uniqueSamples)

        val meta = SessionJsonCodec.parseObject(writer.metaFile.readText(Charsets.UTF_8))
        assertEquals("ERROR", meta["signal_quality"])
        assertEquals(false, meta["usable_for_training"])
        @Suppress("UNCHECKED_CAST")
        val reasons = meta["error_reasons"] as List<String>
        assertTrue(reasons.contains("INTERRUPTED_RECOVERED"))
        assertTrue(writer.reportFile.exists())
    }

    @Test
    fun `raw MIN_VALUE -32768 is preserved byte-for-byte in bin while flagging clipping`() = runBlocking {
        val transport = FakeRecordingTransport()
        val repo = SessionStorageRepository(tempFolder.root, minFreeSpaceBytes = 0L)
        val controller = RecordingSessionController(
            transport = transport,
            repository = repo,
            stopSummaryTimeoutMs = 400L,
            tailDrainDelayMs = 20L,
        )

        var activeSid = 0
        transport.onCommandWritten = { opcode, sid ->
            activeSid = sid
            if (opcode == CtrlOpcode.START_SESSION.code) {
                transport.emitCtrl(TestProtocolBuilder.buildAck(CtrlOpcode.START_SESSION, sid))
                transport.emitCtrl(TestProtocolBuilder.buildSessionMeta(sid))
            } else if (opcode == CtrlOpcode.STOP_SESSION.code) {
                transport.emitCtrl(TestProtocolBuilder.buildStopSummary(sid, batches = 1, samples = 10))
            }
        }

        assertTrue(controller.startRecording(SessionRecordConfig(durationTargetSec = 0.0)).isSuccess)
        transport.emitStream(
            TestProtocolBuilder.buildBatch(seqNum = 0, firstSampleIndex = 0, t0Us = 1_000L, sessionId = activeSid, baseAx = Short.MIN_VALUE),
        )
        Thread.sleep(50L)

        val done = controller.stopRecording(userRequested = true, stoppedEarly = false)!!
        assertEquals("ERROR", done.signalQuality)
        assertTrue(done.errorReasons.any { it.startsWith("CLIPPING:") })
        val decoded = WatchClockProtocol.decodeBatchPacket(File(done.binPath).readBytes(), expectedSessionId = activeSid)
        assertEquals(Short.MIN_VALUE, decoded.samples[0].ax)
    }

    @Test
    fun `isolated ts_invalid under threshold classifies as WARNING while severe run classifies as ERROR`() {
        val minorSnap = com.watchclock.app.protocol.StreamIntegritySnapshot(
            expectedSessionId = 202,
            packetsReceived = 1219,
            samplesReceived = 12157,
            uniqueSamplesReceived = 12157,
            wrongSessionPackets = 0,
            malformedPackets = 0,
            missingSeqCount = 0L,
            duplicateSeqCount = 0,
            outOfOrderSeqCount = 0,
            missingSampleCount = 0L,
            duplicateSampleCount = 0,
            outOfOrderSampleCount = 0,
            timestampValidSamples = 12073,
            timestampInvalidSamples = 84,
            maxTsInvalidRunSamples = 42,
            timestampBackwardJumps = 0,
            accClippingSamples = 0,
            gyrClippingSamples = 0,
            tailPackets = 1,
            fifoOverflowPackets = 0,
            maxReportedDroppedBatches = 0,
            sessionMeta = null,
        )
        val stopOk = com.watchclock.app.protocol.StopSummaryPacket(
            rspType = 0x83,
            protoVer = 2,
            sessionId = 202,
            totalBatchesGenerated = 1219L,
            totalSamplesGenerated = 12157L,
            totalDroppedBatches = 0L,
            fifoOverflowCount = 0L,
            i2cErrorCount = 0L,
            accClippingSamples = 0L,
            gyrClippingSamples = 0L,
            untimestampedSamples = 84L,
            durationMs = 60210L,
        )

        val minorOutcome = SessionQualityEvaluator.evaluate(
            integrity = minorSnap,
            stopSummary = stopOk,
            reassemblyErrors = 0,
            queueOverflowCount = 0,
            writerIoError = null,
            disconnectedUnexpectedly = false,
        )
        assertEquals("WARNING", minorOutcome.signalQuality)
        assertTrue(minorOutcome.signalOk)
        assertTrue(minorOutcome.errorReasons.isEmpty())
        assertTrue(minorOutcome.warningReasons.any { it.startsWith("TIMESTAMP_INVALID:84") })

        val severeOutcome = SessionQualityEvaluator.evaluate(
            integrity = minorSnap.copy(timestampInvalidSamples = 150, maxTsInvalidRunSamples = 120),
            stopSummary = stopOk,
            reassemblyErrors = 0,
            queueOverflowCount = 0,
            writerIoError = null,
            disconnectedUnexpectedly = false,
        )
        assertEquals("ERROR", severeOutcome.signalQuality)
        assertFalse(severeOutcome.signalOk)
        assertTrue(severeOutcome.errorReasons.any { it.startsWith("TIMESTAMP_INVALID_SEVERE:") })
    }

    @Test
    fun `manual stop before duration target records stop_reason without downgrading signal_quality`() = runBlocking {
        val transport = FakeRecordingTransport()
        val repo = SessionStorageRepository(tempFolder.root, minFreeSpaceBytes = 0L)
        val controller = RecordingSessionController(
            transport = transport,
            repository = repo,
            stopSummaryTimeoutMs = 400L,
            tailDrainDelayMs = 20L,
        )

        var activeSid = 0
        transport.onCommandWritten = { opcode, sid ->
            activeSid = sid
            if (opcode == CtrlOpcode.START_SESSION.code) {
                transport.emitCtrl(TestProtocolBuilder.buildAck(CtrlOpcode.START_SESSION, sid))
                transport.emitCtrl(TestProtocolBuilder.buildSessionMeta(sid))
            } else if (opcode == CtrlOpcode.STOP_SESSION.code) {
                transport.emitCtrl(TestProtocolBuilder.buildStopSummary(sid, batches = 1, samples = 10))
            }
        }

        assertTrue(controller.startRecording(SessionRecordConfig(durationTargetSec = 60.0)).isSuccess)
        transport.emitStream(
            TestProtocolBuilder.buildBatch(seqNum = 0, firstSampleIndex = 0, t0Us = 1_000L, sessionId = activeSid, baseAx = 100),
        )
        Thread.sleep(50L)

        val done = controller.stopRecording(
            userRequested = true,
            stopReason = RecordingSessionController.STOP_REASON_USER_NOTIFICATION,
        )!!
        assertEquals("PASS", done.signalQuality)
        assertTrue(done.signalOk)
        assertEquals(RecordingSessionController.STOP_REASON_USER_NOTIFICATION, done.stopReason)
        assertEquals(60.0, done.durationTargetSec, 0.001)
        assertTrue(done.actualElapsedSec < 5.0)
        val meta = SessionJsonCodec.parseObject(File(done.metaPath).readText(Charsets.UTF_8))
        assertEquals(RecordingSessionController.STOP_REASON_USER_NOTIFICATION, meta["stop_reason"])
        assertEquals("PASS", meta["signal_quality"])
    }

    @Test
    fun `start succeeds when SESSION_META confirms sid even if CMD_ACK dropped`() = runBlocking {
        val transport = FakeRecordingTransport()
        val repo = SessionStorageRepository(tempFolder.root, minFreeSpaceBytes = 0L)
        val controller = RecordingSessionController(
            transport = transport,
            repository = repo,
            ackTimeoutMs = 200L,
            stopSummaryTimeoutMs = 400L,
            tailDrainDelayMs = 20L,
        )

        var activeSid = 0
        transport.onCommandWritten = { opcode, sid ->
            activeSid = sid
            if (opcode == CtrlOpcode.START_SESSION.code) {
                // Simulate CMD_ACK dropped, only SESSION_META received for matching sid.
                transport.emitCtrl(TestProtocolBuilder.buildSessionMeta(sid))
            } else if (opcode == CtrlOpcode.STOP_SESSION.code) {
                transport.emitCtrl(TestProtocolBuilder.buildStopSummary(sid, batches = 1, samples = 10))
            }
        }

        val res = controller.startRecording(SessionRecordConfig(durationTargetSec = 0.0))
        assertTrue(res.isSuccess)
        transport.emitStream(
            TestProtocolBuilder.buildBatch(seqNum = 0, firstSampleIndex = 0, t0Us = 1_000L, sessionId = activeSid, baseAx = 100),
        )
        Thread.sleep(50L)

        val done = controller.stopRecording(userRequested = true, stoppedEarly = false)!!
        assertEquals("PASS", done.signalQuality)
        assertEquals(10, done.uniqueSamplesReceived)
    }

    @Test
    fun `failed start with zero samples deletes empty folder and sends STOP_SESSION`() = runBlocking {
        val transport = FakeRecordingTransport()
        val repo = SessionStorageRepository(tempFolder.root, minFreeSpaceBytes = 0L)
        val controller = RecordingSessionController(
            transport = transport,
            repository = repo,
            ackTimeoutMs = 100L,
            stopSummaryTimeoutMs = 150L,
            tailDrainDelayMs = 10L,
        )

        val res = controller.startRecording(SessionRecordConfig(participantId = "P01", durationTargetSec = 0.0))
        assertTrue(res.isFailure)
        val opcodes = transport.sentCommands.map { it[0].toInt() and 0xFF }
        assertTrue(opcodes.contains(CtrlOpcode.START_SESSION.code))
        assertTrue(opcodes.contains(CtrlOpcode.STOP_SESSION.code))
        assertEquals(0, repo.listSessions().size)
        assertEquals(RecordingState.IDLE, controller.snapshot.value.state)
    }
}
