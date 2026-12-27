package com.watchclock.app.protocol

import java.nio.ByteBuffer
import java.nio.ByteOrder
import kotlin.math.abs

enum class LabelId(val id: Int) {
    UNLABELED_IDLE(0),
    WALK(1),
    HEEL_STRIKE(2),
    FOREFOOT_STRIKE(3),
    MIDFOOT_STRIKE(4),
    SYNC_GESTURE(5),
    TRANSITION(6),
    ;

    companion object {
        fun fromId(id: Int): LabelId? = entries.firstOrNull { it.id == id }
    }
}

enum class CtrlOpcode(val code: Int) {
    START_SESSION(0x01),
    SET_LABEL(0x02),
    MARK_EVENT(0x03),
    STOP_SESSION(0x04),
    ACK_GROUP(0x05),
    NACK_RANGE(0x06),
    RESUME_SYNC(0x07),
    GET_INFO(0x08),
    SET_TIME_HMS(0x09),
}

enum class CtrlRspType(val code: Int) {
    CMD_ACK(0x81),
    SESSION_META(0x82),
    STOP_SUMMARY(0x83),
    ;

    companion object {
        fun fromCode(code: Int): CtrlRspType? = entries.firstOrNull { it.code == code }
    }
}

enum class PhyMode(val code: Int) {
    UNKNOWN(0),
    PHY_1M(1),
    PHY_2M(2),
    ;

    companion object {
        fun fromCode(code: Int): PhyMode = entries.firstOrNull { it.code == code } ?: UNKNOWN
    }
}

enum class DecodeErrorCode {
    BAD_LENGTH,
    UNSUPPORTED_VERSION,
    BAD_SAMPLE_COUNT,
    SESSION_MISMATCH,
    UNKNOWN_CTRL_RSP,
}

class ProtocolDecodeException(
    val errorCode: DecodeErrorCode,
    message: String,
) : IllegalArgumentException(message)

/**
 * Unremapped RAW int16 BMI260 sample preserved identically from MCU FIFO.
 */
data class ImuSampleRaw(
    val ax: Short,
    val ay: Short,
    val az: Short,
    val gx: Short,
    val gy: Short,
    val gz: Short,
) {
    fun axG(accelLsbPerG: Int): Double = ax.toDouble() / accelLsbPerG
    fun ayG(accelLsbPerG: Int): Double = ay.toDouble() / accelLsbPerG
    fun azG(accelLsbPerG: Int): Double = az.toDouble() / accelLsbPerG

    fun gxDps(gyroLsbPer1000Dps: Long): Double = gx.toDouble() / (gyroLsbPer1000Dps / 1000.0)
    fun gyDps(gyroLsbPer1000Dps: Long): Double = gy.toDouble() / (gyroLsbPer1000Dps / 1000.0)
    fun gzDps(gyroLsbPer1000Dps: Long): Double = gz.toDouble() / (gyroLsbPer1000Dps / 1000.0)

    fun hasAccClipping(thresholdLsb: Int = WatchClockProtocol.DEFAULT_CLIP_ABS_THRESHOLD_LSB): Boolean =
        abs(ax.toInt()) >= thresholdLsb ||
            abs(ay.toInt()) >= thresholdLsb ||
            abs(az.toInt()) >= thresholdLsb

    fun hasGyrClipping(thresholdLsb: Int = WatchClockProtocol.DEFAULT_CLIP_ABS_THRESHOLD_LSB): Boolean =
        abs(gx.toInt()) >= thresholdLsb ||
            abs(gy.toInt()) >= thresholdLsb ||
            abs(gz.toInt()) >= thresholdLsb
}

data class ImuBatchPacket(
    val seqNum: Long,
    val firstSampleIndex: ULong,
    val t0Us: ULong,
    val sessionId: Int,
    val gpsSpeedCms: Int,
    val labelId: Int,
    val sampleCount: Int,
    val flags: Int,
    val droppedBatches: Int,
    val samples: List<ImuSampleRaw>,
) {
    val protoVer: Int
        get() = (flags ushr WatchClockProtocol.PROTO_VER_SHIFT) and 0x03

    val timestampValid: Boolean
        get() = (flags and WatchClockProtocol.FLAG_TIMESTAMP_VALID) != 0

    val eventMark: Boolean
        get() = (flags and WatchClockProtocol.FLAG_EVENT_MARK) != 0

    val fifoOverflow: Boolean
        get() = (flags and WatchClockProtocol.FLAG_FIFO_OVERFLOW) != 0

    val gyrClippingFlag: Boolean
        get() = (flags and WatchClockProtocol.FLAG_GYR_CLIPPING) != 0

    val accClippingFlag: Boolean
        get() = (flags and WatchClockProtocol.FLAG_ACC_CLIPPING) != 0

    val isTailLast: Boolean
        get() = (flags and WatchClockProtocol.FLAG_TAIL_LAST_PKT) != 0
}

sealed interface CtrlResponse {
    val rspType: Int
}

data class CtrlAckPacket(
    override val rspType: Int,
    val cmdOpcode: Int,
    val status: Short,
    val sessionId: Int,
    val labelId: Int,
    val reserved: Int,
    val appliedSeq: Long,
    val appliedTMs: Long,
) : CtrlResponse

data class SessionMetaPacket(
    override val rspType: Int,
    val protoVer: Int,
    val chipId: Int,
    val axisConvention: Int,
    val sessionId: Int,
    val odrHz: Int,
    val accelRangeG: Int,
    val phyMode: Int,
    val gyroRangeDps: Int,
    val accelLsbPerG: Int,
    val clipAbsThresholdLsb: Int,
    val gyroLsbPer1000Dps: Long,
    val ringCapacityBatches: Int,
    val effectiveMtu: Int,
    val startSampleIndex: ULong,
) : CtrlResponse {
    val gyroLsbPerDps: Double
        get() = gyroLsbPer1000Dps.toDouble() / 1000.0
}

data class StopSummaryPacket(
    override val rspType: Int,
    val protoVer: Int,
    val sessionId: Int,
    val totalBatchesGenerated: Long,
    val totalSamplesGenerated: Long,
    val totalDroppedBatches: Long,
    val fifoOverflowCount: Long,
    val i2cErrorCount: Long,
    val accClippingSamples: Long,
    val gyrClippingSamples: Long,
    val untimestampedSamples: Long,
    val durationMs: Long,
) : CtrlResponse

object WatchClockProtocol {
    const val PROTO_VERSION = 2
    const val PROTO_VER_SHIFT = 6
    const val IMU_BATCH_MAX_SAMPLES = 10
    const val IMU_AXES_PER_SAMPLE = 6
    const val IMU_BATCH_PKT_BYTES = 148
    const val FRAG_HDR_BYTES = 2
    const val CTRL_CMD_BYTES = 12
    const val CTRL_ACK_BYTES = 16
    const val SESSION_META_BYTES = 32
    const val STOP_SUMMARY_BYTES = 40

    const val GPS_SPEED_INVALID = 0xFFFF
    const val CHIP_ID_BMI260 = 0x27
    const val DEFAULT_CLIP_ABS_THRESHOLD_LSB = 32760

    const val FLAG_TIMESTAMP_VALID = 1 shl 0
    const val FLAG_EVENT_MARK = 1 shl 1
    const val FLAG_FIFO_OVERFLOW = 1 shl 2
    const val FLAG_GYR_CLIPPING = 1 shl 3
    const val FLAG_ACC_CLIPPING = 1 shl 4
    const val FLAG_TAIL_LAST_PKT = 1 shl 5

    fun encodeCtrlCmd(
        opcode: CtrlOpcode,
        argU8: Int = 0,
        sessionId: Int = 0,
        argU32A: Long = 0L,
        argU32B: Long = 0L,
    ): ByteArray {
        val buf = ByteBuffer.allocate(CTRL_CMD_BYTES).order(ByteOrder.LITTLE_ENDIAN)
        buf.put((opcode.code and 0xFF).toByte())
        buf.put((argU8 and 0xFF).toByte())
        buf.putShort((sessionId and 0xFFFF).toShort())
        buf.putInt((argU32A and 0xFFFFFFFFL).toInt())
        buf.putInt((argU32B and 0xFFFFFFFFL).toInt())
        return buf.array()
    }

    fun encodeStartSession(sessionId: Int, labelId: LabelId, hostSyncMs: Long = 0L): ByteArray =
        encodeCtrlCmd(CtrlOpcode.START_SESSION, labelId.id, sessionId, hostSyncMs)

    fun encodeStopSession(sessionId: Int): ByteArray =
        encodeCtrlCmd(CtrlOpcode.STOP_SESSION, 0, sessionId)

    fun encodeMarkEvent(sessionId: Int, markerCode: Long = 0L): ByteArray =
        encodeCtrlCmd(CtrlOpcode.MARK_EVENT, 0, sessionId, markerCode)

    fun decodeBatchPacket(
        data: ByteArray,
        expectedSessionId: Int? = null,
    ): ImuBatchPacket {
        if (data.size != IMU_BATCH_PKT_BYTES) {
            throw ProtocolDecodeException(
                DecodeErrorCode.BAD_LENGTH,
                "Expected $IMU_BATCH_PKT_BYTES bytes, got ${data.size}",
            )
        }

        val buf = ByteBuffer.wrap(data).order(ByteOrder.LITTLE_ENDIAN)
        val seqNum = buf.int.toLong() and 0xFFFFFFFFL
        val firstSampleIndex = buf.long.toULong()
        val t0Us = buf.long.toULong()
        val sessionId = buf.short.toInt() and 0xFFFF
        val gpsSpeedCms = buf.short.toInt() and 0xFFFF
        val labelId = buf.get().toInt() and 0xFF
        val sampleCount = buf.get().toInt() and 0xFF
        val flags = buf.get().toInt() and 0xFF
        val droppedBatches = buf.get().toInt() and 0xFF

        val protoVer = (flags ushr PROTO_VER_SHIFT) and 0x03
        if (protoVer != PROTO_VERSION) {
            throw ProtocolDecodeException(
                DecodeErrorCode.UNSUPPORTED_VERSION,
                "Expected proto_ver=$PROTO_VERSION, got $protoVer",
            )
        }
        if (sampleCount == 0 || sampleCount > IMU_BATCH_MAX_SAMPLES) {
            throw ProtocolDecodeException(
                DecodeErrorCode.BAD_SAMPLE_COUNT,
                "Invalid sample_count=$sampleCount",
            )
        }
        if (expectedSessionId != null && sessionId != expectedSessionId) {
            throw ProtocolDecodeException(
                DecodeErrorCode.SESSION_MISMATCH,
                "Expected session_id=$expectedSessionId, got $sessionId",
            )
        }

        val rows = ArrayList<ImuSampleRaw>(sampleCount)
        for (i in 0 until sampleCount) {
            rows.add(
                ImuSampleRaw(
                    ax = buf.short,
                    ay = buf.short,
                    az = buf.short,
                    gx = buf.short,
                    gy = buf.short,
                    gz = buf.short,
                ),
            )
        }

        return ImuBatchPacket(
            seqNum = seqNum,
            firstSampleIndex = firstSampleIndex,
            t0Us = t0Us,
            sessionId = sessionId,
            gpsSpeedCms = gpsSpeedCms,
            labelId = labelId,
            sampleCount = sampleCount,
            flags = flags,
            droppedBatches = droppedBatches,
            samples = rows,
        )
    }

    fun decodeCtrlResponse(data: ByteArray): CtrlResponse {
        if (data.isEmpty()) {
            throw ProtocolDecodeException(DecodeErrorCode.BAD_LENGTH, "Empty CTRL response")
        }
        val rspCode = data[0].toInt() and 0xFF
        val buf = ByteBuffer.wrap(data).order(ByteOrder.LITTLE_ENDIAN)

        return when (CtrlRspType.fromCode(rspCode)) {
            CtrlRspType.CMD_ACK -> {
                if (data.size != CTRL_ACK_BYTES) {
                    throw ProtocolDecodeException(
                        DecodeErrorCode.BAD_LENGTH,
                        "CMD_ACK expected $CTRL_ACK_BYTES bytes, got ${data.size}",
                    )
                }
                CtrlAckPacket(
                    rspType = buf.get().toInt() and 0xFF,
                    cmdOpcode = buf.get().toInt() and 0xFF,
                    status = buf.short,
                    sessionId = buf.short.toInt() and 0xFFFF,
                    labelId = buf.get().toInt() and 0xFF,
                    reserved = buf.get().toInt() and 0xFF,
                    appliedSeq = buf.int.toLong() and 0xFFFFFFFFL,
                    appliedTMs = buf.int.toLong() and 0xFFFFFFFFL,
                )
            }

            CtrlRspType.SESSION_META -> {
                if (data.size != SESSION_META_BYTES) {
                    throw ProtocolDecodeException(
                        DecodeErrorCode.BAD_LENGTH,
                        "SESSION_META expected $SESSION_META_BYTES bytes, got ${data.size}",
                    )
                }
                val rspType = buf.get().toInt() and 0xFF
                val protoVer = buf.get().toInt() and 0xFF
                if (protoVer != PROTO_VERSION) {
                    throw ProtocolDecodeException(
                        DecodeErrorCode.UNSUPPORTED_VERSION,
                        "SESSION_META proto_ver=$protoVer unsupported",
                    )
                }
                SessionMetaPacket(
                    rspType = rspType,
                    protoVer = protoVer,
                    chipId = buf.get().toInt() and 0xFF,
                    axisConvention = buf.get().toInt() and 0xFF,
                    sessionId = buf.short.toInt() and 0xFFFF,
                    odrHz = buf.short.toInt() and 0xFFFF,
                    accelRangeG = buf.get().toInt() and 0xFF,
                    phyMode = buf.get().toInt() and 0xFF,
                    gyroRangeDps = buf.short.toInt() and 0xFFFF,
                    accelLsbPerG = buf.short.toInt() and 0xFFFF,
                    clipAbsThresholdLsb = buf.short.toInt() and 0xFFFF,
                    gyroLsbPer1000Dps = buf.int.toLong() and 0xFFFFFFFFL,
                    ringCapacityBatches = buf.short.toInt() and 0xFFFF,
                    effectiveMtu = buf.short.toInt() and 0xFFFF,
                    startSampleIndex = buf.long.toULong(),
                )
            }

            CtrlRspType.STOP_SUMMARY -> {
                if (data.size != STOP_SUMMARY_BYTES) {
                    throw ProtocolDecodeException(
                        DecodeErrorCode.BAD_LENGTH,
                        "STOP_SUMMARY expected $STOP_SUMMARY_BYTES bytes, got ${data.size}",
                    )
                }
                val rspType = buf.get().toInt() and 0xFF
                val protoVer = buf.get().toInt() and 0xFF
                if (protoVer != PROTO_VERSION) {
                    throw ProtocolDecodeException(
                        DecodeErrorCode.UNSUPPORTED_VERSION,
                        "STOP_SUMMARY proto_ver=$protoVer unsupported",
                    )
                }
                StopSummaryPacket(
                    rspType = rspType,
                    protoVer = protoVer,
                    sessionId = buf.short.toInt() and 0xFFFF,
                    totalBatchesGenerated = buf.int.toLong() and 0xFFFFFFFFL,
                    totalSamplesGenerated = buf.int.toLong() and 0xFFFFFFFFL,
                    totalDroppedBatches = buf.int.toLong() and 0xFFFFFFFFL,
                    fifoOverflowCount = buf.int.toLong() and 0xFFFFFFFFL,
                    i2cErrorCount = buf.int.toLong() and 0xFFFFFFFFL,
                    accClippingSamples = buf.int.toLong() and 0xFFFFFFFFL,
                    gyrClippingSamples = buf.int.toLong() and 0xFFFFFFFFL,
                    untimestampedSamples = buf.int.toLong() and 0xFFFFFFFFL,
                    durationMs = buf.int.toLong() and 0xFFFFFFFFL,
                )
            }

            null -> throw ProtocolDecodeException(
                DecodeErrorCode.UNKNOWN_CTRL_RSP,
                "Unknown CTRL response type=0x${rspCode.toString(16)}",
            )
        }
    }
}
