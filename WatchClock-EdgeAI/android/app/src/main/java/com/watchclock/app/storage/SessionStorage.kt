package com.watchclock.app.storage

import com.watchclock.app.protocol.DecodeErrorCode
import com.watchclock.app.protocol.LabelId
import com.watchclock.app.protocol.SessionMetaPacket
import com.watchclock.app.protocol.StopSummaryPacket
import com.watchclock.app.protocol.StreamIntegritySnapshot
import com.watchclock.app.protocol.StreamIntegrityTracker
import com.watchclock.app.protocol.WatchClockProtocol
import java.io.BufferedOutputStream
import java.io.BufferedWriter
import java.io.File
import java.io.FileInputStream
import java.io.FileOutputStream
import java.io.IOException
import java.io.OutputStreamWriter
import java.net.HttpURLConnection
import java.net.URL
import java.text.SimpleDateFormat
import java.util.Date
import java.util.Locale
import java.util.UUID
import java.util.zip.ZipEntry
import java.util.zip.ZipOutputStream

data class SessionRecordConfig(
    val participantId: String = "P01",
    val sessionType: String = "PILOT",
    val activityType: String = "WALK",
    val footStrikeType: String = "UNKNOWN",
    val labelId: LabelId = resolveProtocolLabelId(activityType, footStrikeType),
    val verifiedLabel: String? = null,
    val videoVerified: Boolean = false,
    val stepCountGt: Int? = null,
    val fallEvent: Boolean? = null,
    val fallVerified: Boolean = false,
    val durationTargetSec: Double = 60.0,
    val environment: String = "Outdoor",
    val surface: String = "Asphalt",
    val wristSide: String = "left_dorsal",
    val speedKmh: Double? = null,
    val notes: String = "",
) {
    companion object {
        fun resolveProtocolLabelId(activityType: String, footStrikeType: String): LabelId {
            val act = activityType.trim().uppercase(Locale.US)
            val strike = footStrikeType.trim().uppercase(Locale.US)
            return when (act) {
                "IDLE" -> LabelId.UNLABELED_IDLE
                "WALK" -> LabelId.WALK
                "RUN" -> when (strike) {
                    "HEEL", "HEEL_STRIKE" -> LabelId.HEEL_STRIKE
                    "FOREFOOT", "FOREFOOT_STRIKE" -> LabelId.FOREFOOT_STRIKE
                    "MIDFOOT", "MIDFOOT_STRIKE" -> LabelId.MIDFOOT_STRIKE
                    else -> LabelId.UNLABELED_IDLE
                }
                else -> LabelId.UNLABELED_IDLE
            }
        }
    }
}

enum class SessionExportFormat {
    CSV,
    BUNDLE_ZIP,
}

data class SessionExportCapability(
    val supported: Boolean,
    val reason: String,
)

/**
 * Clean interface prepared for CSV export and laptop Web Collector sync (M07.5).
 */
interface SessionExportPort {
    fun capability(format: SessionExportFormat): SessionExportCapability
    suspend fun exportSession(metaPath: String, format: SessionExportFormat): Result<String>
}

class LocalSessionExportPort : SessionExportPort {
    override fun capability(format: SessionExportFormat): SessionExportCapability =
        when (format) {
            SessionExportFormat.CSV -> SessionExportCapability(
                supported = true,
                reason = "Xuất CSV 15 cột chuẩn Python Collector (RAW int16, sample_index, timestamp_us)",
            )
            SessionExportFormat.BUNDLE_ZIP -> SessionExportCapability(
                supported = true,
                reason = "Đóng gói .bin, .csv, _meta.json (Ground Truth) và _quality_report.json để đồng bộ về laptop",
            )
        }

    override suspend fun exportSession(metaPath: String, format: SessionExportFormat): Result<String> = runCatching {
        val metaFile = File(metaPath)
        if (!metaFile.exists()) throw IOException("Không tìm thấy file metadata: $metaPath")
        val meta = SessionJsonCodec.parseObject(metaFile.readText(Charsets.UTF_8))
        val stem = (meta["stem"] as? String) ?: metaFile.name.removeSuffix("_meta.json")
        val binFile = File(metaFile.parentFile, (meta["bin_file"] as? String) ?: "$stem.bin")
        if (!binFile.exists()) throw IOException("Không tìm thấy file .bin: ${binFile.name}")
        val odrHz = ((meta["odr_hz"] as? Number)?.toInt() ?: 200).coerceAtLeast(1)

        val csvFile = File(metaFile.parentFile, "$stem.csv")
        if (format == SessionExportFormat.CSV || !csvFile.exists() || csvFile.length() == 0L || csvFile.lastModified() < binFile.lastModified()) {
            writeCsvFromBin(binFile, csvFile, odrHz)
        }
        if (format == SessionExportFormat.CSV) {
            return@runCatching csvFile.absolutePath
        }

        val bundleFile = File(metaFile.parentFile, "${stem}_bundle.zip")
        val tmpZip = File(metaFile.parentFile, "${stem}_bundle.zip.tmp")
        val reportFile = File(metaFile.parentFile, "${stem}_quality_report.json")
        val files = listOfNotNull(
            binFile.takeIf { it.exists() },
            csvFile.takeIf { it.exists() },
            metaFile.takeIf { it.exists() },
            reportFile.takeIf { it.exists() },
        )
        ZipOutputStream(BufferedOutputStream(FileOutputStream(tmpZip))).use { zos ->
            val buf = ByteArray(16384)
            for (f in files) {
                zos.putNextEntry(ZipEntry("$stem/${f.name}"))
                FileInputStream(f).use { fis ->
                    while (true) {
                        val n = fis.read(buf)
                        if (n <= 0) break
                        zos.write(buf, 0, n)
                    }
                }
                zos.closeEntry()
            }
        }
        if (bundleFile.exists()) bundleFile.delete()
        if (!tmpZip.renameTo(bundleFile)) {
            tmpZip.copyTo(bundleFile, overwrite = true)
            tmpZip.delete()
        }
        bundleFile.absolutePath
    }

    private fun writeCsvFromBin(binFile: File, csvFile: File, odrHz: Int): Int {
        val samplePeriodUs = kotlin.math.round(1_000_000.0 / odrHz.toDouble()).toLong()
        val tmpCsv = File(csvFile.parentFile, "${csvFile.name}.tmp")
        var rows = 0
        BufferedWriter(OutputStreamWriter(FileOutputStream(tmpCsv), Charsets.UTF_8)).use { bw ->
            bw.write("sample_index,timestamp_us,timestamp_valid,ax,ay,az,gx,gy,gz,session_id,seq_num,label_id,flags,gps_speed_cms,dropped_batches\n")
            val pktBuf = ByteArray(WatchClockProtocol.IMU_BATCH_PKT_BYTES)
            FileInputStream(binFile).use { fis ->
                while (true) {
                    var read = 0
                    while (read < pktBuf.size) {
                        val r = fis.read(pktBuf, read, pktBuf.size - read)
                        if (r < 0) break
                        read += r
                    }
                    if (read < pktBuf.size) break
                    val pkt = WatchClockProtocol.decodeBatchPacket(pktBuf, expectedSessionId = null)
                    val tsValidInt = if (pkt.timestampValid) 1 else 0
                    for (idx in pkt.samples.indices) {
                        val s = pkt.samples[idx]
                        val sampleIndex = pkt.firstSampleIndex + idx.toULong()
                        val tsUs = if (pkt.timestampValid) {
                            (pkt.t0Us + idx.toULong() * samplePeriodUs.toULong()).toString()
                        } else {
                            "0"
                        }
                        bw.write(
                            "$sampleIndex,$tsUs,$tsValidInt,${s.ax},${s.ay},${s.az},${s.gx},${s.gy},${s.gz},${pkt.sessionId},${pkt.seqNum},${pkt.labelId},${pkt.flags},${pkt.gpsSpeedCms},${pkt.droppedBatches}\n",
                        )
                        rows++
                    }
                }
            }
            bw.flush()
        }
        if (csvFile.exists()) csvFile.delete()
        if (!tmpCsv.renameTo(csvFile)) {
            tmpCsv.copyTo(csvFile, overwrite = true)
            tmpCsv.delete()
        }
        return rows
    }
}

object LaptopSyncClient {
    fun uploadBundle(bundleFile: File, baseUrl: String, pin: String): Result<String> = runCatching {
        val cleanBase = baseUrl.trim().trimEnd('/')
        if (!cleanBase.startsWith("http://") && !cleanBase.startsWith("https://")) {
            throw IllegalArgumentException("URL phải bắt đầu bằng http:// hoặc https://")
        }
        if (!bundleFile.exists()) throw IOException("Không tìm thấy bundle: ${bundleFile.name}")

        var bearerToken: String? = null
        val authStatus = readJsonGet("$cleanBase/api/auth/status")
        val authRequired = (authStatus["auth_required"] as? Boolean) == true
        if (authRequired) {
            if (pin.isBlank()) throw IllegalArgumentException("Cần nhập PIN Web Collector để đồng bộ")
            val loginConn = (URL("$cleanBase/api/auth/login").openConnection() as HttpURLConnection).apply {
                requestMethod = "POST"
                connectTimeout = 5000
                readTimeout = 8000
                doOutput = true
                setRequestProperty("Content-Type", "application/json")
            }
            loginConn.outputStream.use { os ->
                os.write(SessionJsonCodec.toJson(mapOf("pin" to pin.trim())).toByteArray(Charsets.UTF_8))
            }
            val loginCode = loginConn.responseCode
            val loginBody = (if (loginCode in 200..299) loginConn.inputStream else loginConn.errorStream)
                ?.bufferedReader(Charsets.UTF_8)?.readText().orEmpty()
            loginConn.disconnect()
            if (loginCode !in 200..299) {
                throw IOException("Xác thực PIN thất bại ($loginCode): $loginBody")
            }
            val loginMap = SessionJsonCodec.parseObject(loginBody)
            bearerToken = loginMap["token"] as? String
        }

        val uploadConn = (URL("$cleanBase/api/sessions/import_bundle").openConnection() as HttpURLConnection).apply {
            requestMethod = "POST"
            connectTimeout = 8000
            readTimeout = 20000
            doOutput = true
            setRequestProperty("Content-Type", "application/zip")
            if (!bearerToken.isNullOrBlank()) {
                setRequestProperty("X-Collector-Token", bearerToken)
            }
        }
        uploadConn.outputStream.use { os ->
            FileInputStream(bundleFile).use { fis ->
                fis.copyTo(os, bufferSize = 16384)
            }
        }
        val code = uploadConn.responseCode
        val respBody = (if (code in 200..299) uploadConn.inputStream else uploadConn.errorStream)
            ?.bufferedReader(Charsets.UTF_8)?.readText().orEmpty()
        uploadConn.disconnect()
        if (code !in 200..299) {
            throw IOException("Upload thất bại ($code): $respBody")
        }
        val respMap = SessionJsonCodec.parseObject(respBody)
        (respMap["status"] as? String) ?: "imported"
    }

    private fun readJsonGet(urlStr: String): Map<String, Any?> {
        val conn = (URL(urlStr).openConnection() as HttpURLConnection).apply {
            requestMethod = "GET"
            connectTimeout = 5000
            readTimeout = 5000
        }
        return try {
            val body = conn.inputStream.bufferedReader(Charsets.UTF_8).readText()
            SessionJsonCodec.parseObject(body)
        } finally {
            conn.disconnect()
        }
    }
}

class PendingSessionExportPort : SessionExportPort {
    override fun capability(format: SessionExportFormat): SessionExportCapability =
        SessionExportCapability(
            supported = false,
            reason = "Tính năng xuất ${format.name} đang chờ tích hợp ở bản cập nhật kế tiếp",
        )

    override suspend fun exportSession(metaPath: String, format: SessionExportFormat): Result<String> =
        Result.failure(UnsupportedOperationException(capability(format).reason))
}

data class StoredSessionSummary(
    val stem: String,
    val sessionUuid: String,
    val metaPath: String,
    val binPath: String,
    val participantId: String,
    val trialId: Int,
    val sessionType: String,
    val intendedActivity: String,
    val intendedFootStrike: String,
    val intendedLabel: String,
    val surface: String,
    val environment: String,
    val wristSide: String,
    val speedKmh: Double?,
    val startWallIso: String,
    val durationTargetSec: Double,
    val actualElapsedSec: Double,
    val stopReason: String,
    val samplesReceived: Int,
    val uniqueSamplesReceived: Int,
    val binBytes: Long,
    val signalQuality: String,
    val signalOk: Boolean,
    val verifiedLabel: String?,
    val videoVerified: Boolean,
    val stepCountGt: Int?,
    val fallEvent: Boolean?,
    val fallVerified: Boolean,
    val usableFor: SessionUsability,
    val errorReasons: List<String>,
    val warningReasons: List<String>,
)

data class StoredSessionDetail(
    val summary: StoredSessionSummary,
    val missingSampleCount: Long,
    val duplicateSampleCount: Long,
    val outOfOrderSampleCount: Long,
    val timestampInvalidSamples: Long,
    val timestampInvalidPct: Double,
    val maxTsInvalidRunSamples: Int,
    val accClippingSamples: Long,
    val gyrClippingSamples: Long,
    val queueHighWatermark: Int,
    val queueOverflowCount: Int,
    val odrHz: Int?,
    val accelRangeG: Int?,
    val gyroRangeDps: Int?,
    val effectiveMtu: Int?,
    val marksCount: Int,
    val notes: String,
)

data class GroundTruthUpdate(
    val verifiedLabel: String?,
    val videoVerified: Boolean,
    val stepCountGt: Int?,
    val fallEvent: Boolean?,
    val fallVerified: Boolean,
    val notes: String,
)

data class MarkEventRecord(
    val wallIso: String,
    val monotonicMs: Long,
    val atSamples: Int,
    val atSeq: Long?,
)

data class SessionUsability(
    val footStrike: Boolean,
    val stepCounter: Boolean,
    val fallDetection: Boolean,
) {
    fun toMap(): Map<String, Boolean> = linkedMapOf(
        "foot_strike" to footStrike,
        "step_counter" to stepCounter,
        "fall_detection" to fallDetection,
    )

    val anyUsable: Boolean
        get() = footStrike || stepCounter || fallDetection
}

data class UsabilityExplanation(
    val usable: Boolean,
    val applicable: Boolean,
    val reason: String,
)

data class SessionUsabilityExplanation(
    val footStrike: UsabilityExplanation,
    val stepCounter: UsabilityExplanation,
    val fallDetection: UsabilityExplanation,
)

data class SessionQualityOutcome(
    val signalQuality: String,
    val signalOk: Boolean,
    val usableFor: SessionUsability,
    val errorReasons: List<String>,
    val warningReasons: List<String> = emptyList(),
)

data class CompletedSessionSummary(
    val sessionUuid: String,
    val stem: String,
    val binPath: String,
    val metaPath: String,
    val signalQuality: String,
    val signalOk: Boolean,
    val usableFor: SessionUsability,
    val samplesReceived: Int,
    val uniqueSamplesReceived: Int,
    val mcuTotalSamples: Long?,
    val actualElapsedSec: Double,
    val errorReasons: List<String>,
    val warningReasons: List<String> = emptyList(),
    val binBytes: Long,
    val stopReason: String = "UNKNOWN",
    val durationTargetSec: Double = 0.0,
)

data class RecoveredSessionInfo(
    val stem: String,
    val sessionUuid: String,
    val recoveredBatches: Int,
    val uniqueSamples: Int,
    val metaPath: String,
)

object SessionQualityEvaluator {
    private val INVALID_FOOT_STRIKE_LABELS = setOf("UNVERIFIED", "UNCERTAIN", "INVALID_SEGMENT")
    const val MAX_WARNING_TS_INVALID_PCT = 5.0
    const val MAX_WARNING_TS_INVALID_RUN_SAMPLES = 100

    fun computeUsableFor(
        signalOk: Boolean,
        verifiedLabel: String?,
        videoVerified: Boolean,
        stepCountGt: Int?,
        fallVerified: Boolean,
    ): SessionUsability {
        if (!signalOk) {
            return SessionUsability(footStrike = false, stepCounter = false, fallDetection = false)
        }
        val normLabel = verifiedLabel?.trim()?.uppercase(Locale.US).orEmpty()
        return SessionUsability(
            footStrike = videoVerified && normLabel.isNotEmpty() && normLabel !in INVALID_FOOT_STRIKE_LABELS,
            stepCounter = stepCountGt != null && stepCountGt >= 0,
            fallDetection = videoVerified || fallVerified,
        )
    }

    fun explainUsability(
        signalOk: Boolean,
        intendedActivity: String,
        verifiedLabel: String?,
        videoVerified: Boolean,
        stepCountGt: Int?,
        fallVerified: Boolean,
        errorReasons: List<String>,
    ): SessionUsabilityExplanation {
        val usable = computeUsableFor(signalOk, verifiedLabel, videoVerified, stepCountGt, fallVerified)
        val act = intendedActivity.trim().uppercase(Locale.US)
        val errSummary = errorReasons.firstOrNull() ?: "SIGNAL_ERROR"
        val normLabel = verifiedLabel?.trim()?.uppercase(Locale.US).orEmpty()

        val foot = when {
            !signalOk -> UsabilityExplanation(false, act == "RUN" || normLabel.isNotEmpty(), "Chưa đạt — Tín hiệu lỗi ($errSummary)")
            act != "RUN" && normLabel.isEmpty() -> UsabilityExplanation(false, false, "Không áp dụng — Chỉ dùng cho hoạt động RUN")
            !videoVerified -> UsabilityExplanation(false, true, "Chưa đạt — Chưa xác minh qua video")
            normLabel.isEmpty() || normLabel in INVALID_FOOT_STRIKE_LABELS ->
                UsabilityExplanation(false, true, "Chưa đạt — Chưa chọn nhãn kiểu tiếp đất hợp lệ")
            else -> UsabilityExplanation(true, true, "Đạt — Video đã xác minh ($normLabel)")
        }

        val stepApplicable = act in setOf("WALK", "RUN", "STAIRS") || stepCountGt != null
        val step = when {
            !signalOk -> UsabilityExplanation(false, stepApplicable, "Chưa đạt — Tín hiệu lỗi ($errSummary)")
            !stepApplicable -> UsabilityExplanation(false, false, "Không áp dụng — Chưa nhập số bước cho $act")
            stepCountGt == null || stepCountGt < 0 -> UsabilityExplanation(false, true, "Chưa đạt — Chưa nhập số bước thực tế")
            else -> UsabilityExplanation(true, true, "Đạt — Đã có $stepCountGt bước thực tế")
        }

        val fall = when {
            !signalOk -> UsabilityExplanation(false, true, "Chưa đạt — Tín hiệu lỗi ($errSummary)")
            fallVerified -> UsabilityExplanation(true, true, "Đạt — Đã xác minh nhãn Fall Detection")
            videoVerified -> UsabilityExplanation(true, true, "Đạt — Đã xác minh qua video")
            else -> UsabilityExplanation(false, true, "Chưa đạt — Chưa xác minh video hoặc Fall")
        }

        return SessionUsabilityExplanation(
            footStrike = foot,
            stepCounter = step,
            fallDetection = fall,
        )
    }

    fun evaluate(
        integrity: StreamIntegritySnapshot,
        stopSummary: StopSummaryPacket?,
        reassemblyErrors: Int,
        queueOverflowCount: Int,
        writerIoError: String?,
        disconnectedUnexpectedly: Boolean,
        extraReasons: List<String> = emptyList(),
    ): SessionQualityOutcome {
        val reasons = ArrayList<String>()
        val warnings = ArrayList<String>()
        reasons.addAll(extraReasons)
        if (disconnectedUnexpectedly) reasons.add("BLE_DISCONNECTED_UNEXPECTEDLY")
        // A user STOP before duration_target_s is a session-control event (stop_reason),
        // not a signal defect: it is recorded separately and never downgrades quality.
        if (integrity.samplesReceived == 0) reasons.add("NO_SAMPLES_RECEIVED")
        if (integrity.missingSampleCount > 0L) reasons.add("MISSING_SAMPLES:${integrity.missingSampleCount}")
        if (integrity.duplicateSampleCount > 0) reasons.add("DUPLICATE_SAMPLES:${integrity.duplicateSampleCount}")
        if (integrity.outOfOrderSampleCount > 0) reasons.add("OUT_OF_ORDER_SAMPLES:${integrity.outOfOrderSampleCount}")
        if (reassemblyErrors > 0) reasons.add("REASSEMBLY_ERRORS:$reassemblyErrors")
        if (integrity.malformedPackets > 0) reasons.add("MALFORMED_PACKETS:${integrity.malformedPackets}")
        if (integrity.wrongSessionPackets > 0) reasons.add("WRONG_SESSION_PACKETS:${integrity.wrongSessionPackets}")
        if (queueOverflowCount > 0) reasons.add("QUEUE_OVERFLOW:$queueOverflowCount")
        if (!writerIoError.isNullOrBlank()) reasons.add("WRITER_IO_ERROR:$writerIoError")
        if (integrity.timestampBackwardJumps > 0) {
            reasons.add("TIMESTAMP_BACKWARD_JUMPS:${integrity.timestampBackwardJumps}")
        }

        if (stopSummary != null) {
            val diff = stopSummary.totalSamplesGenerated - integrity.uniqueSamplesReceived.toLong()
            if (diff != 0L) reasons.add("MCU_PC_MISMATCH:$diff")
            if (stopSummary.fifoOverflowCount > 0L) reasons.add("FIFO_OVERFLOW:${stopSummary.fifoOverflowCount}")
            if (stopSummary.i2cErrorCount > 0L) reasons.add("I2C_ERROR:${stopSummary.i2cErrorCount}")
            if (stopSummary.totalDroppedBatches > 0L) {
                reasons.add("RING_DROPPED_BATCHES:${stopSummary.totalDroppedBatches}")
            }
        }
        if (integrity.accClippingSamples > 0 || integrity.gyrClippingSamples > 0) {
            reasons.add("CLIPPING:acc=${integrity.accClippingSamples},gyr=${integrity.gyrClippingSamples}")
        }

        if (integrity.timestampInvalidSamples > 0 && integrity.samplesReceived > 0) {
            val tsInvPct = (integrity.timestampInvalidSamples.toDouble() / integrity.samplesReceived.toDouble()) * 100.0
            val formattedPct = String.format(Locale.US, "%.3f", tsInvPct)
            val runLen = integrity.maxTsInvalidRunSamples
            if (tsInvPct > MAX_WARNING_TS_INVALID_PCT || runLen > MAX_WARNING_TS_INVALID_RUN_SAMPLES) {
                reasons.add(
                    "TIMESTAMP_INVALID_SEVERE:${integrity.timestampInvalidSamples} (${formattedPct}%,max_run=$runLen)",
                )
            } else {
                warnings.add(
                    "TIMESTAMP_INVALID:${integrity.timestampInvalidSamples} (${formattedPct}%,max_run=$runLen)",
                )
            }
        }

        val ok = reasons.isEmpty()
        val quality = when {
            !ok -> "ERROR"
            warnings.isNotEmpty() -> "WARNING"
            else -> "PASS"
        }
        return SessionQualityOutcome(
            signalQuality = quality,
            signalOk = ok,
            usableFor = SessionUsability(false, false, false),
            errorReasons = reasons,
            warningReasons = warnings,
        )
    }
}

/**
 * Crash-resilient binary + metadata writer outputting 148-byte packets directly
 * compatible with `tools/collector/stream_writer.py`.
 */
class BinarySessionWriter(
    val sessionDir: File,
    val stem: String,
    val sessionUuid: String,
    private val flushIntervalMs: Long = 1_000L,
    private val minFreeSpaceBytes: Long = DEFAULT_MIN_FREE_BYTES,
) {
    val binFile = File(sessionDir, "$stem.bin")
    val metaFile = File(sessionDir, "${stem}_meta.json")
    val reportFile = File(sessionDir, "${stem}_quality_report.json")

    private var out: BufferedOutputStream? = null
    private var lastFlushMonoMs: Long = 0L
    var packetsWritten: Int = 0
        private set
    var bytesWritten: Long = 0L
        private set

    fun open() {
        if (!sessionDir.exists() && !sessionDir.mkdirs()) {
            throw IOException("Cannot create session dir: ${sessionDir.absolutePath}")
        }
        if (minFreeSpaceBytes > 0L && sessionDir.usableSpace in 1 until minFreeSpaceBytes) {
            throw IOException("Low storage space (${sessionDir.usableSpace} B < $minFreeSpaceBytes B)")
        }
        out = BufferedOutputStream(FileOutputStream(binFile, false), 8192)
        lastFlushMonoMs = System.nanoTime() / 1_000_000L
    }

    fun writeRawBatch(raw148: ByteArray) {
        val stream = out ?: throw IOException("Writer is closed")
        if (raw148.size != WatchClockProtocol.IMU_BATCH_PKT_BYTES) {
            throw IllegalArgumentException("Expected 148B packet, got ${raw148.size}")
        }
        stream.write(raw148)
        packetsWritten++
        bytesWritten += raw148.size
        val nowMs = System.nanoTime() / 1_000_000L
        if ((nowMs - lastFlushMonoMs) >= flushIntervalMs) {
            stream.flush()
            lastFlushMonoMs = nowMs
        }
    }

    fun flush() {
        out?.flush()
    }

    fun writeMetadata(payload: Map<String, Any?>) {
        metaFile.writeText(SessionJsonCodec.toJson(payload), Charsets.UTF_8)
    }

    fun writeQualityReport(payload: Map<String, Any?>) {
        reportFile.writeText(SessionJsonCodec.toJson(payload), Charsets.UTF_8)
    }

    fun close() {
        val stream = out ?: return
        out = null
        try {
            stream.flush()
        } finally {
            stream.close()
        }
    }

    companion object {
        const val DEFAULT_MIN_FREE_BYTES = 5L * 1024L * 1024L
    }
}

class SessionStorageRepository(
    val baseDir: File,
    private val minFreeSpaceBytes: Long = BinarySessionWriter.DEFAULT_MIN_FREE_BYTES,
) {
    private val stemTimeFmt = SimpleDateFormat("yyyyMMdd_HHmmss", Locale.US)

    fun sanitizeToken(raw: String, fallback: String): String {
        val cleaned = raw.trim().replace(Regex("[^A-Za-z0-9_-]+"), "_").trim('_')
        return if (cleaned.isNotEmpty()) cleaned.take(32) else fallback
    }

    fun nextTrialId(): Int {
        if (!baseDir.exists()) return 1
        var maxId = 0
        baseDir.walkTopDown()
            .filter { it.isFile && it.name.endsWith("_meta.json") }
            .forEach { file ->
                runCatching {
                    val map = SessionJsonCodec.parseObject(file.readText(Charsets.UTF_8))
                    val tid = (map["trial_id"] as? Number)?.toInt() ?: 0
                    if (tid > maxId) maxId = tid
                }
            }
        return maxId + 1
    }

    fun createWriter(cfg: SessionRecordConfig, trialId: Int): Triple<BinarySessionWriter, String, String> {
        val pid = sanitizeToken(cfg.participantId, "P01")
        val uuid = UUID.randomUUID().toString()
        val shortId = uuid.substring(0, 8)
        val ts = stemTimeFmt.format(Date())
        val slug = cfg.labelId.name.lowercase(Locale.US)
        val stem = "T${trialId.toString().padStart(3, '0')}_${ts}_${slug}_$shortId"
        val dir = File(File(baseDir, pid), stem)
        val writer = BinarySessionWriter(dir, stem, uuid, minFreeSpaceBytes = minFreeSpaceBytes)
        writer.open()
        return Triple(writer, stem, uuid)
    }

    /**
     * Scans for any prior sessions left in `IN_PROGRESS` state (e.g. app killed mid-recording),
     * decodes intact 148-byte packets from `.bin`, writes recovered `_meta.json` + `_quality_report.json`
     * with `signal_quality = ERROR` and `usable_for = all false`.
     */
    fun recoverIncompleteSessions(): List<RecoveredSessionInfo> {
        if (!baseDir.exists()) return emptyList()
        val recovered = ArrayList<RecoveredSessionInfo>()

        baseDir.walkTopDown()
            .filter { it.isFile && it.name.endsWith("_meta.json") }
            .forEach { metaFile ->
                val rawJson = runCatching { metaFile.readText(Charsets.UTF_8) }.getOrNull() ?: return@forEach
                val metaMap = runCatching { SessionJsonCodec.parseObject(rawJson) }.getOrNull() ?: return@forEach
                val sq = metaMap["signal_quality"] as? String
                if (sq != "IN_PROGRESS") return@forEach

                val stem = (metaMap["stem"] as? String) ?: metaFile.name.removeSuffix("_meta.json")
                val uuid = (metaMap["session_uuid"] as? String) ?: ""
                val sid = (metaMap["session_id"] as? Number)?.toInt()
                val binFile = File(metaFile.parentFile, "$stem.bin")

                val tracker = StreamIntegrityTracker(expectedSessionId = sid)
                var wholePackets = 0
                if (binFile.exists() && binFile.length() >= WatchClockProtocol.IMU_BATCH_PKT_BYTES) {
                    val buf = ByteArray(WatchClockProtocol.IMU_BATCH_PKT_BYTES)
                    FileInputStream(binFile).use { fis ->
                        while (true) {
                            var read = 0
                            while (read < buf.size) {
                                val r = fis.read(buf, read, buf.size - read)
                                if (r < 0) break
                                read += r
                            }
                            if (read < buf.size) break
                            try {
                                val pkt = WatchClockProtocol.decodeBatchPacket(buf, expectedSessionId = sid)
                                tracker.observeBatch(pkt)
                                wholePackets++
                            } catch (e: Exception) {
                                if ((e as? com.watchclock.app.protocol.ProtocolDecodeException)?.errorCode == DecodeErrorCode.SESSION_MISMATCH) {
                                    tracker.recordMalformedPacket()
                                } else {
                                    tracker.recordMalformedPacket()
                                }
                            }
                        }
                    }
                }

                val snap = tracker.snapshot()
                val outcome = SessionQualityEvaluator.evaluate(
                    integrity = snap,
                    stopSummary = null,
                    reassemblyErrors = 0,
                    queueOverflowCount = 0,
                    writerIoError = null,
                    disconnectedUnexpectedly = false,
                    extraReasons = listOf("INTERRUPTED_RECOVERED"),
                )

                val updated = LinkedHashMap(metaMap)
                updated["signal_quality"] = outcome.signalQuality
                updated["stop_reason"] = "INTERRUPTED_RECOVERED"
                updated["signal_ok"] = false
                updated["quality_status"] = outcome.signalQuality
                updated["usable_for"] = outcome.usableFor.toMap()
                updated["usable_for_training"] = false
                updated["error_reasons"] = outcome.errorReasons
                updated["samples_received"] = snap.samplesReceived
                updated["unique_samples_received"] = snap.uniqueSamplesReceived
                updated["missing_sample_count"] = snap.missingSampleCount
                updated["duplicate_sample_count"] = snap.duplicateSampleCount
                updated["out_of_order_sample_count"] = snap.outOfOrderSampleCount
                updated["timestamp_invalid_samples"] = snap.timestampInvalidSamples
                updated["acc_clipping_samples"] = snap.accClippingSamples
                updated["gyr_clipping_samples"] = snap.gyrClippingSamples
                updated["recovered_bin_packets"] = wholePackets
                updated["bin_bytes"] = if (binFile.exists()) binFile.length() else 0L
                metaFile.writeText(SessionJsonCodec.toJson(updated), Charsets.UTF_8)

                val reportFile = File(metaFile.parentFile, "${stem}_quality_report.json")
                reportFile.writeText(
                    SessionJsonCodec.toJson(
                        buildQualityReportMap(
                            sessionUuid = uuid,
                            stem = stem,
                            sessionMeta = null,
                            stopSummary = null,
                            integrity = snap,
                            outcome = outcome,
                            directPackets = wholePackets,
                            fragmentedPackets = 0,
                            reassemblyErrors = 0,
                            queueOverflowCount = 0,
                            queueHighWatermark = 0,
                            actualElapsedSec = (metaMap["actual_elapsed_s"] as? Number)?.toDouble() ?: 0.0,
                            effectiveMtu = (metaMap["effective_mtu"] as? Number)?.toInt(),
                        ),
                    ),
                    Charsets.UTF_8,
                )

                recovered.add(
                    RecoveredSessionInfo(
                        stem = stem,
                        sessionUuid = uuid,
                        recoveredBatches = wholePackets,
                        uniqueSamples = snap.uniqueSamplesReceived,
                        metaPath = metaFile.absolutePath,
                    ),
                )
            }

        return recovered
    }

    fun listSessions(): List<StoredSessionSummary> {
        if (!baseDir.exists()) return emptyList()
        val list = ArrayList<StoredSessionSummary>()
        baseDir.walkTopDown()
            .filter { it.isFile && it.name.endsWith("_meta.json") }
            .forEach { file ->
                parseSummaryFromMeta(file)?.let { list.add(it) }
            }
        return list.sortedWith(
            compareByDescending<StoredSessionSummary> { it.trialId }
                .thenByDescending { it.startWallIso },
        )
    }

    fun loadSessionDetail(metaPath: String): StoredSessionDetail? {
        val metaFile = File(metaPath)
        if (!metaFile.exists()) return null
        val summary = parseSummaryFromMeta(metaFile) ?: return null
        val meta = runCatching { SessionJsonCodec.parseObject(metaFile.readText(Charsets.UTF_8)) }.getOrNull()
            ?: return null
        val reportFile = File(metaFile.parentFile, "${summary.stem}_quality_report.json")
        val report = if (reportFile.exists()) {
            runCatching { SessionJsonCodec.parseObject(reportFile.readText(Charsets.UTF_8)) }.getOrNull()
        } else {
            null
        }

        val samples = summary.samplesReceived
        val tsInvalid = (meta["timestamp_invalid_samples"] as? Number)?.toLong() ?: 0L
        val tsInvPct = (report?.get("timestamp_invalid_pct") as? Number)?.toDouble()
            ?: if (samples > 0) kotlin.math.round((tsInvalid * 10000.0) / samples) / 100.0 else 0.0
        val marksCount = (meta["marks"] as? List<*>)?.size ?: 0

        @Suppress("UNCHECKED_CAST")
        val imuCfg = report?.get("imu_config") as? Map<String, Any?>
        return StoredSessionDetail(
            summary = summary,
            missingSampleCount = (meta["missing_sample_count"] as? Number)?.toLong() ?: 0L,
            duplicateSampleCount = (meta["duplicate_sample_count"] as? Number)?.toLong() ?: 0L,
            outOfOrderSampleCount = (meta["out_of_order_sample_count"] as? Number)?.toLong() ?: 0L,
            timestampInvalidSamples = tsInvalid,
            timestampInvalidPct = tsInvPct,
            maxTsInvalidRunSamples = (meta["max_ts_invalid_run_samples"] as? Number)?.toInt()
                ?: (report?.get("max_ts_invalid_run_samples") as? Number)?.toInt() ?: 0,
            accClippingSamples = (meta["acc_clipping_samples"] as? Number)?.toLong() ?: 0L,
            gyrClippingSamples = (meta["gyr_clipping_samples"] as? Number)?.toLong() ?: 0L,
            queueHighWatermark = (meta["queue_high_watermark"] as? Number)?.toInt() ?: 0,
            queueOverflowCount = (meta["queue_overflow_count"] as? Number)?.toInt() ?: 0,
            odrHz = (meta["odr_hz"] as? Number)?.toInt()
                ?: (imuCfg?.get("odr_hz") as? Number)?.toInt(),
            accelRangeG = (meta["imu_acc_range_g"] as? Number)?.toInt()
                ?: (imuCfg?.get("imu_acc_range_g") as? Number)?.toInt(),
            gyroRangeDps = (meta["imu_gyr_range_dps"] as? Number)?.toInt()
                ?: (imuCfg?.get("imu_gyr_range_dps") as? Number)?.toInt(),
            effectiveMtu = (meta["effective_mtu"] as? Number)?.toInt(),
            marksCount = marksCount,
            notes = (meta["notes"] as? String) ?: "",
        )
    }

    /**
     * Updates post-recording ground truth inside `_meta.json` and `_quality_report.json`
     * without altering `.bin` raw IMU data, `signal_quality`, or `stop_reason`.
     */
    fun updateGroundTruth(metaPath: String, update: GroundTruthUpdate): Result<StoredSessionSummary> = runCatching {
        val metaFile = File(metaPath)
        if (!metaFile.exists()) throw IOException("Không tìm thấy metadata phiên")
        val rawMap = SessionJsonCodec.parseObject(metaFile.readText(Charsets.UTF_8))
        val updated = LinkedHashMap(rawMap)
        val signalOk = (updated["signal_ok"] as? Boolean) == true
        val normVerified = update.verifiedLabel?.trim()?.takeIf {
            it.isNotEmpty() && !it.equals("UNVERIFIED", ignoreCase = true)
        }
        val usable = SessionQualityEvaluator.computeUsableFor(
            signalOk = signalOk,
            verifiedLabel = normVerified,
            videoVerified = update.videoVerified,
            stepCountGt = update.stepCountGt,
            fallVerified = update.fallVerified,
        )

        updated["verified_label"] = normVerified
        updated["video_verified"] = update.videoVerified
        updated["step_count_gt"] = update.stepCountGt
        updated["fall_event"] = update.fallEvent
        updated["fall_verified"] = update.fallVerified
        updated["notes"] = update.notes
        updated["usable_for"] = usable.toMap()
        updated["usable_for_training"] = usable.anyUsable
        metaFile.writeText(SessionJsonCodec.toJson(updated), Charsets.UTF_8)

        val stem = (updated["stem"] as? String) ?: metaFile.name.removeSuffix("_meta.json")
        val reportFile = File(metaFile.parentFile, "${stem}_quality_report.json")
        if (reportFile.exists()) {
            runCatching {
                val rep = LinkedHashMap(SessionJsonCodec.parseObject(reportFile.readText(Charsets.UTF_8)))
                rep["usable_for"] = usable.toMap()
                rep["usable_for_training"] = usable.anyUsable
                reportFile.writeText(SessionJsonCodec.toJson(rep), Charsets.UTF_8)
            }
        }
        parseSummaryFromMeta(metaFile) ?: throw IOException("Không đọc lại được metadata sau khi lưu")
    }

    private fun parseSummaryFromMeta(metaFile: File): StoredSessionSummary? {
        val map = runCatching { SessionJsonCodec.parseObject(metaFile.readText(Charsets.UTF_8)) }.getOrNull()
            ?: return null
        val stem = (map["stem"] as? String) ?: metaFile.name.removeSuffix("_meta.json")
        val binName = (map["bin_file"] as? String) ?: "$stem.bin"
        val binFile = File(metaFile.parentFile, binName)
        @Suppress("UNCHECKED_CAST")
        val usableMap = map["usable_for"] as? Map<String, Any?>
        val usable = SessionUsability(
            footStrike = (usableMap?.get("foot_strike") as? Boolean) == true,
            stepCounter = (usableMap?.get("step_counter") as? Boolean) == true,
            fallDetection = (usableMap?.get("fall_detection") as? Boolean) == true,
        )
        @Suppress("UNCHECKED_CAST")
        val errors = (map["error_reasons"] as? List<*>)?.mapNotNull { it as? String } ?: emptyList()
        @Suppress("UNCHECKED_CAST")
        val warnings = (map["warning_reasons"] as? List<*>)?.mapNotNull { it as? String } ?: emptyList()
        val rawVerified = (map["verified_label"] as? String)?.takeIf {
            it.isNotBlank() && !it.equals("UNVERIFIED", ignoreCase = true)
        }
        val sq = (map["signal_quality"] as? String) ?: "UNKNOWN"
        return StoredSessionSummary(
            stem = stem,
            sessionUuid = (map["session_uuid"] as? String) ?: "",
            metaPath = metaFile.absolutePath,
            binPath = binFile.absolutePath,
            participantId = (map["participant_id"] as? String) ?: "P01",
            trialId = (map["trial_id"] as? Number)?.toInt() ?: 0,
            sessionType = (map["session_type"] as? String) ?: "PILOT",
            intendedActivity = (map["intended_activity"] as? String)
                ?: (map["intended_label"] as? String) ?: "UNKNOWN",
            intendedFootStrike = (map["intended_foot_strike"] as? String) ?: "N/A",
            intendedLabel = (map["intended_label"] as? String) ?: "UNLABELED_IDLE",
            surface = (map["surface"] as? String) ?: "--",
            environment = (map["environment"] as? String) ?: "Outdoor",
            wristSide = (map["wrist_side"] as? String) ?: "left_dorsal",
            speedKmh = (map["running_speed_kmh"] as? Number)?.toDouble(),
            startWallIso = (map["start_wall_iso"] as? String) ?: "",
            durationTargetSec = (map["duration_target_s"] as? Number)?.toDouble() ?: 0.0,
            actualElapsedSec = (map["actual_elapsed_s"] as? Number)?.toDouble() ?: 0.0,
            stopReason = (map["stop_reason"] as? String)
                ?: if (errors.contains("STOPPED_EARLY")) "USER_STOP" else if (sq == "IN_PROGRESS") "IN_PROGRESS" else "AUTO_STOP",
            samplesReceived = (map["samples_received"] as? Number)?.toInt() ?: 0,
            uniqueSamplesReceived = (map["unique_samples_received"] as? Number)?.toInt() ?: 0,
            binBytes = (map["bin_bytes"] as? Number)?.toLong() ?: if (binFile.exists()) binFile.length() else 0L,
            signalQuality = sq,
            signalOk = (map["signal_ok"] as? Boolean) == true,
            verifiedLabel = rawVerified,
            videoVerified = (map["video_verified"] as? Boolean) == true,
            stepCountGt = (map["step_count_gt"] as? Number)?.toInt(),
            fallEvent = map["fall_event"] as? Boolean,
            fallVerified = (map["fall_verified"] as? Boolean) == true,
            usableFor = usable,
            errorReasons = errors,
            warningReasons = warnings,
        )
    }
}

fun sessionMetaToMap(meta: SessionMetaPacket?): Map<String, Any?>? {
    if (meta == null) return null
    return linkedMapOf(
        "rsp_type" to meta.rspType,
        "proto_ver" to meta.protoVer,
        "chip_id" to meta.chipId,
        "axis_convention" to meta.axisConvention,
        "session_id" to meta.sessionId,
        "odr_hz" to meta.odrHz,
        "accel_range_g" to meta.accelRangeG,
        "phy_mode" to meta.phyMode,
        "gyro_range_dps" to meta.gyroRangeDps,
        "accel_lsb_per_g" to meta.accelLsbPerG,
        "clip_abs_threshold_lsb" to meta.clipAbsThresholdLsb,
        "gyro_lsb_per_1000dps" to meta.gyroLsbPer1000Dps,
        "ring_capacity_batches" to meta.ringCapacityBatches,
        "effective_mtu" to meta.effectiveMtu,
        "start_sample_index" to meta.startSampleIndex.toString().toLongOrNull(),
    )
}

fun stopSummaryToMap(summary: StopSummaryPacket?): Map<String, Any?>? {
    if (summary == null) return null
    return linkedMapOf(
        "rsp_type" to summary.rspType,
        "proto_ver" to summary.protoVer,
        "session_id" to summary.sessionId,
        "total_batches_generated" to summary.totalBatchesGenerated,
        "total_samples_generated" to summary.totalSamplesGenerated,
        "total_dropped_batches" to summary.totalDroppedBatches,
        "fifo_overflow_count" to summary.fifoOverflowCount,
        "i2c_error_count" to summary.i2cErrorCount,
        "acc_clipping_samples" to summary.accClippingSamples,
        "gyr_clipping_samples" to summary.gyrClippingSamples,
        "untimestamped_samples" to summary.untimestampedSamples,
        "duration_ms" to summary.durationMs,
    )
}

fun buildQualityReportMap(
    sessionUuid: String,
    stem: String,
    sessionMeta: SessionMetaPacket?,
    stopSummary: StopSummaryPacket?,
    integrity: StreamIntegritySnapshot,
    outcome: SessionQualityOutcome,
    directPackets: Int,
    fragmentedPackets: Int,
    reassemblyErrors: Int,
    queueOverflowCount: Int,
    queueHighWatermark: Int,
    actualElapsedSec: Double,
    effectiveMtu: Int?,
    stopReason: String? = null,
): Map<String, Any?> {
    val mcuDiff = stopSummary?.let { it.totalSamplesGenerated - integrity.uniqueSamplesReceived.toLong() }
    val tsInvPct = if (integrity.samplesReceived > 0) {
        (integrity.timestampInvalidSamples.toDouble() / integrity.samplesReceived.toDouble()) * 100.0
    } else {
        0.0
    }
    return linkedMapOf(
        "session_uuid" to sessionUuid,
        "stem" to stem,
        "expected_session_id" to integrity.expectedSessionId,
        "effective_mtu" to (sessionMeta?.effectiveMtu ?: effectiveMtu),
        "imu_config" to linkedMapOf(
            "imu_acc_range_g" to sessionMeta?.accelRangeG,
            "imu_gyr_range_dps" to sessionMeta?.gyroRangeDps,
            "odr_hz" to sessionMeta?.odrHz,
            "accel_lsb_per_g" to sessionMeta?.accelLsbPerG,
            "gyro_lsb_per_1000dps" to sessionMeta?.gyroLsbPer1000Dps,
        ),
        "wall_elapsed_s" to kotlin.math.round(actualElapsedSec * 1000.0) / 1000.0,
        "stop_reason" to stopReason,
        "packets_received" to integrity.packetsReceived,
        "direct_packets" to directPackets,
        "fragmented_packets" to fragmentedPackets,
        "reassembly_errors" to reassemblyErrors,
        "malformed_packets" to integrity.malformedPackets,
        "wrong_session_packets" to integrity.wrongSessionPackets,
        "samples_received" to integrity.samplesReceived,
        "unique_samples_received" to integrity.uniqueSamplesReceived,
        "missing_seq_count" to integrity.missingSeqCount,
        "duplicate_seq_count" to integrity.duplicateSeqCount,
        "out_of_order_seq_count" to integrity.outOfOrderSeqCount,
        "missing_sample_count" to integrity.missingSampleCount,
        "duplicate_sample_count" to integrity.duplicateSampleCount,
        "out_of_order_sample_count" to integrity.outOfOrderSampleCount,
        "timestamp_valid_samples" to integrity.timestampValidSamples,
        "timestamp_invalid_samples" to integrity.timestampInvalidSamples,
        "timestamp_invalid_pct" to kotlin.math.round(tsInvPct * 10000.0) / 10000.0,
        "max_ts_invalid_run_samples" to integrity.maxTsInvalidRunSamples,
        "timestamp_backward_jumps" to integrity.timestampBackwardJumps,
        "acc_clipping_samples" to integrity.accClippingSamples,
        "gyr_clipping_samples" to integrity.gyrClippingSamples,
        "tail_packets" to integrity.tailPackets,
        "fifo_overflow_packets" to integrity.fifoOverflowPackets,
        "max_reported_dropped_batches" to integrity.maxReportedDroppedBatches,
        "queue_overflow_count" to queueOverflowCount,
        "queue_high_watermark" to queueHighWatermark,
        "mcu_stop_summary" to stopSummaryToMap(stopSummary),
        "mcu_minus_pc_unique_samples" to mcuDiff,
        "signal_quality" to outcome.signalQuality,
        "signal_ok" to outcome.signalOk,
        "usable_for" to outcome.usableFor.toMap(),
        "usable_for_training" to outcome.usableFor.anyUsable,
        "error_reasons" to outcome.errorReasons,
        "warning_reasons" to outcome.warningReasons,
    )
}
