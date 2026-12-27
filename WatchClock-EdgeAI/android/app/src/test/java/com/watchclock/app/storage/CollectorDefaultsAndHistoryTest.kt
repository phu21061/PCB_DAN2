package com.watchclock.app.storage

import com.watchclock.app.protocol.LabelId
import com.watchclock.app.protocol.WatchClockProtocol
import kotlinx.coroutines.runBlocking
import org.junit.Assert.assertEquals
import org.junit.Assert.assertFalse
import org.junit.Assert.assertNull
import org.junit.Assert.assertTrue
import org.junit.Rule
import org.junit.Test
import org.junit.rules.TemporaryFolder
import java.io.File
import java.nio.ByteBuffer
import java.nio.ByteOrder
import java.util.zip.ZipFile

class CollectorDefaultsAndHistoryTest {

    @Rule
    @JvmField
    val tempFolder = TemporaryFolder()

    @Test
    fun `fresh record config resolves protocol label and resets ground truth to null`() {
        val defaults = CollectorFormDefaults(
            participantId = "P07",
            sessionType = "DATASET",
            activityType = "RUN",
            footStrikeType = "FOREFOOT",
            speedText = "10.5",
            environment = "Track",
            surface = "Track",
            wristSide = "left_dorsal",
            durationTargetSec = 0.0,
        )

        val cfg = defaults.toFreshRecordConfig()
        assertEquals("P07", cfg.participantId)
        assertEquals("DATASET", cfg.sessionType)
        assertEquals("RUN", cfg.activityType)
        assertEquals("FOREFOOT", cfg.footStrikeType)
        assertEquals(LabelId.FOREFOOT_STRIKE, cfg.labelId)
        assertEquals(10.5, cfg.speedKmh ?: 0.0, 0.001)
        assertNull(cfg.verifiedLabel)
        assertFalse(cfg.videoVerified)
        assertNull(cfg.stepCountGt)
        assertNull(cfg.fallEvent)
        assertFalse(cfg.fallVerified)

        assertEquals(LabelId.WALK, SessionRecordConfig.resolveProtocolLabelId("WALK", "HEEL"))
        assertEquals(LabelId.HEEL_STRIKE, SessionRecordConfig.resolveProtocolLabelId("RUN", "HEEL"))
        assertEquals(LabelId.UNLABELED_IDLE, SessionRecordConfig.resolveProtocolLabelId("STAIRS", "UNKNOWN"))
    }

    @Test
    fun `history reads legacy M073 and M074 sessions and updates ground truth without altering BIN or signal_quality`() {
        val repo = SessionStorageRepository(tempFolder.root, minFreeSpaceBytes = 0L)
        val cfg = CollectorFormDefaults(activityType = "RUN", footStrikeType = "HEEL").toFreshRecordConfig()
        val (writer, stem, uuid) = repo.createWriter(cfg, trialId = 12)
        val dummyBin = ByteArray(148) { 0x2A }
        writer.writeRawBatch(dummyBin)
        writer.close()

        writer.writeMetadata(
            linkedMapOf(
                "schema_version" to 2,
                "session_uuid" to uuid,
                "stem" to stem,
                "participant_id" to "P01",
                "trial_id" to 12,
                "session_type" to "PILOT",
                "intended_label" to "HEEL_STRIKE",
                "intended_activity" to "RUN",
                "intended_foot_strike" to "HEEL",
                "verified_label" to null,
                "video_verified" to false,
                "step_count_gt" to null,
                "fall_event" to null,
                "fall_verified" to false,
                "actual_elapsed_s" to 60.1,
                "stop_reason" to "AUTO_STOP",
                "samples_received" to 10,
                "unique_samples_received" to 10,
                "signal_quality" to "PASS",
                "signal_ok" to true,
                "usable_for" to mapOf("foot_strike" to false, "step_counter" to false, "fall_detection" to false),
                "bin_file" to writer.binFile.name,
                "bin_bytes" to 148L,
            ),
        )
        writer.writeQualityReport(
            linkedMapOf(
                "session_uuid" to uuid,
                "signal_quality" to "PASS",
                "signal_ok" to true,
                "usable_for" to mapOf("foot_strike" to false, "step_counter" to false, "fall_detection" to false),
                "usable_for_training" to false,
            ),
        )

        val beforeList = repo.listSessions()
        assertEquals(1, beforeList.size)
        assertNull(beforeList[0].verifiedLabel)
        assertNull(beforeList[0].stepCountGt)
        assertNull(beforeList[0].fallEvent)
        assertFalse(beforeList[0].usableFor.anyUsable)

        val binBefore = File(beforeList[0].binPath).readBytes()
        val updRes = repo.updateGroundTruth(
            beforeList[0].metaPath,
            GroundTruthUpdate(
                verifiedLabel = "HEEL_STRIKE",
                videoVerified = true,
                stepCountGt = 132,
                fallEvent = false,
                fallVerified = true,
                notes = "Verified 120 FPS video",
            ),
        )
        assertTrue(updRes.isSuccess)
        val after = updRes.getOrThrow()
        assertEquals("PASS", after.signalQuality)
        assertEquals("HEEL_STRIKE", after.verifiedLabel)
        assertTrue(after.videoVerified)
        assertEquals(132, after.stepCountGt)
        assertEquals(false, after.fallEvent)
        assertTrue(after.usableFor.footStrike)
        assertTrue(after.usableFor.stepCounter)
        assertTrue(after.usableFor.fallDetection)

        // BIN must remain byte-for-byte untouched
        assertTrue(binBefore.contentEquals(File(after.binPath).readBytes()))

        val reportMap = SessionJsonCodec.parseObject(writer.reportFile.readText(Charsets.UTF_8))
        assertEquals(true, reportMap["usable_for_training"])
    }

    @Test
    fun `non-run activities normalize intended foot strike to N_A and preserve legacy reads`() {
        val walkWithForefoot = CollectorFormDefaults(
            activityType = "WALK",
            footStrikeType = "FOREFOOT",
        )
        val normalized = walkWithForefoot.normalized()
        assertEquals("WALK", normalized.activityType)
        assertEquals("N_A", normalized.footStrikeType)

        val freshCfg = walkWithForefoot.toFreshRecordConfig()
        assertEquals("WALK", freshCfg.activityType)
        assertEquals("N_A", freshCfg.footStrikeType)
        assertEquals(LabelId.WALK, freshCfg.labelId)
        assertNull(freshCfg.verifiedLabel)

        val runCfg = CollectorFormDefaults(activityType = "RUN", footStrikeType = "N_A").normalized()
        assertEquals("UNKNOWN", runCfg.footStrikeType)

        // Explain usability separates 0 steps (valid GT) from null (unentered) and blocks unverified training
        val zeroStepExp = SessionQualityEvaluator.explainUsability(
            signalOk = true,
            intendedActivity = "IDLE",
            verifiedLabel = null,
            videoVerified = false,
            stepCountGt = 0,
            fallVerified = false,
            errorReasons = emptyList(),
        )
        assertTrue(zeroStepExp.stepCounter.usable)
        assertFalse(zeroStepExp.footStrike.usable)
        assertFalse(zeroStepExp.fallDetection.usable)

        val nullStepExp = SessionQualityEvaluator.explainUsability(
            signalOk = true,
            intendedActivity = "WALK",
            verifiedLabel = null,
            videoVerified = false,
            stepCountGt = null,
            fallVerified = false,
            errorReasons = emptyList(),
        )
        assertFalse(nullStepExp.stepCounter.usable)
        assertFalse(nullStepExp.footStrike.applicable)
    }

    @Test
    fun `pending export port reports capability without throwing on capability query`() {
        val port = PendingSessionExportPort()
        val cap = port.capability(SessionExportFormat.CSV)
        assertFalse(cap.supported)
        assertTrue(cap.reason.isNotBlank())
    }

    @Test
    fun `local export port converts 148B bin to 15-col CSV and packages 4-file ZIP bundle`() = runBlocking {
        val repo = SessionStorageRepository(tempFolder.root, minFreeSpaceBytes = 0L)
        val cfg = CollectorFormDefaults(activityType = "RUN", footStrikeType = "HEEL").toFreshRecordConfig()
        val (writer, stem, uuid) = repo.createWriter(cfg, trialId = 21)

        val buf = ByteBuffer.allocate(WatchClockProtocol.IMU_BATCH_PKT_BYTES).order(ByteOrder.LITTLE_ENDIAN)
        buf.putInt(0) // seq_num
        buf.putLong(100L) // first_sample_index
        buf.putLong(2_000_000L) // t0_us
        buf.putShort(215.toShort()) // session_id
        buf.putShort(0xFFFF.toShort()) // gps_speed_cms
        buf.put(LabelId.HEEL_STRIKE.id.toByte())
        buf.put(10.toByte()) // sample_count
        buf.put(((WatchClockProtocol.PROTO_VERSION shl 6) or WatchClockProtocol.FLAG_TIMESTAMP_VALID or WatchClockProtocol.FLAG_TAIL_LAST_PKT).toByte())
        buf.put(0.toByte())
        for (i in 0 until 10) {
            buf.putShort(if (i == 0) Short.MIN_VALUE else (i * 100).toShort())
            buf.putShort((i - 5).toShort())
            buf.putShort(4096.toShort())
            buf.putShort((i * 2).toShort())
            buf.putShort((-i * 3).toShort())
            buf.putShort(if (i == 9) Short.MAX_VALUE else i.toShort())
        }
        writer.writeRawBatch(buf.array())
        writer.close()

        writer.writeMetadata(
            linkedMapOf(
                "schema_version" to 2,
                "session_uuid" to uuid,
                "stem" to stem,
                "participant_id" to "P01",
                "trial_id" to 21,
                "odr_hz" to 200,
                "bin_file" to writer.binFile.name,
            ),
        )
        writer.writeQualityReport(linkedMapOf("session_uuid" to uuid, "signal_quality" to "PASS"))

        val port = LocalSessionExportPort()
        assertTrue(port.capability(SessionExportFormat.CSV).supported)
        val csvPath = port.exportSession(writer.metaFile.absolutePath, SessionExportFormat.CSV).getOrThrow()
        val lines = File(csvPath).readLines()
        assertEquals(
            "sample_index,timestamp_us,timestamp_valid,ax,ay,az,gx,gy,gz,session_id,seq_num,label_id,flags,gps_speed_cms,dropped_batches",
            lines[0],
        )
        assertEquals(11, lines.size)
        assertTrue(lines[1].startsWith("100,2000000,1,-32768,-5,4096,0,0,0,215,0,2,"))
        assertTrue(lines[2].startsWith("101,2005000,1,100,-4,4096,"))

        val zipPath = port.exportSession(writer.metaFile.absolutePath, SessionExportFormat.BUNDLE_ZIP).getOrThrow()
        ZipFile(zipPath).use { zf ->
            val names = zf.entries().asSequence().map { it.name }.toSet()
            assertTrue(names.contains("$stem/$stem.bin"))
            assertTrue(names.contains("$stem/$stem.csv"))
            assertTrue(names.contains("$stem/${stem}_meta.json"))
            assertTrue(names.contains("$stem/${stem}_quality_report.json"))
        }
    }
}
