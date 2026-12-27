package com.watchclock.app.protocol

import org.junit.Assert.assertArrayEquals
import org.junit.Assert.assertEquals
import org.junit.Assert.assertFalse
import org.junit.Assert.assertThrows
import org.junit.Assert.assertTrue
import org.junit.Test

/**
 * Cross-validates Kotlin codec bit-for-bit against golden vectors produced by
 * firmware C (`ble_protocol.c` / `ble_stream.c`) and Python (`tools/collector/protocol.py`).
 */
class WatchClockProtocolTest {

    private fun hexToBytes(hex: String): ByteArray {
        val clean = hex.trim()
        require(clean.length % 2 == 0)
        return ByteArray(clean.length / 2) { i ->
            clean.substring(i * 2, i * 2 + 2).toInt(16).toByte()
        }
    }

    @Test
    fun `encode START MARK STOP matches python collector verbatim`() {
        val start = WatchClockProtocol.encodeCtrlCmd(CtrlOpcode.START_SESSION, 2, 0x1234, 11L, 22L)
        assertArrayEquals(hexToBytes("010234120b00000016000000"), start)

        val mark = WatchClockProtocol.encodeMarkEvent(0x1234)
        assertArrayEquals(hexToBytes("030034120000000000000000"), mark)

        val stop = WatchClockProtocol.encodeStopSession(0x1234)
        assertArrayEquals(hexToBytes("040034120000000000000000"), stop)
    }

    @Test
    fun `decode CMD_ACK SESSION_META STOP_SUMMARY matches python collector and dynamic scaling`() {
        val ack = WatchClockProtocol.decodeCtrlResponse(
            hexToBytes("8101f3ff341202002a00000006120f00"),
        ) as CtrlAckPacket
        assertEquals(CtrlRspType.CMD_ACK.code, ack.rspType)
        assertEquals(CtrlOpcode.START_SESSION.code, ack.cmdOpcode)
        assertEquals((-13).toShort(), ack.status)
        assertEquals(0x1234, ack.sessionId)
        assertEquals(LabelId.HEEL_STRIKE.id, ack.labelId)
        assertEquals(42L, ack.appliedSeq)
        assertEquals(987654L, ack.appliedTMs)

        val meta = WatchClockProtocol.decodeCtrlResponse(
            hexToBytes("820227003412c8000802e8030010f87f008000004000f700cb04fb711f010000"),
        ) as SessionMetaPacket
        assertEquals(2, meta.protoVer)
        assertEquals(WatchClockProtocol.CHIP_ID_BMI260, meta.chipId)
        assertEquals(0, meta.axisConvention)
        assertEquals(0x1234, meta.sessionId)
        assertEquals(200, meta.odrHz)
        assertEquals(8, meta.accelRangeG)
        assertEquals(PhyMode.PHY_2M.code, meta.phyMode)
        assertEquals(1000, meta.gyroRangeDps)
        assertEquals(4096, meta.accelLsbPerG)
        assertEquals(32760, meta.clipAbsThresholdLsb)
        assertEquals(32768L, meta.gyroLsbPer1000Dps)
        assertEquals(32.768, meta.gyroLsbPerDps, 1e-6)
        assertEquals(64, meta.ringCapacityBatches)
        assertEquals(247, meta.effectiveMtu)
        assertEquals(1234567890123UL, meta.startSampleIndex)

        val summary = WatchClockProtocol.decodeCtrlResponse(
            hexToBytes("8302341278000000ab04000002000000010000000000000003000000040000000f0000008eea0000"),
        ) as StopSummaryPacket
        assertEquals(0x1234, summary.sessionId)
        assertEquals(120L, summary.totalBatchesGenerated)
        assertEquals(1195L, summary.totalSamplesGenerated)
        assertEquals(2L, summary.totalDroppedBatches)
        assertEquals(1L, summary.fifoOverflowCount)
        assertEquals(0L, summary.i2cErrorCount)
        assertEquals(3L, summary.accClippingSamples)
        assertEquals(4L, summary.gyrClippingSamples)
        assertEquals(15L, summary.untimestampedSamples)
        assertEquals(60046L, summary.durationMs)
    }

    @Test
    fun `decode full 148B golden batch from firmware C preserves raw int16 -32768 clipping and flags`() {
        val raw = hexToBytes(
            "04030201a086010000000000ea16b04c0200000034125901020a9b07" +
                "0080f401001030f8dc05ceff" +
                "12fd900101105cf91405cfff" +
                "0cfe2c01021088fa4c04d0ff" +
                "06ffc8000310b4fb8403d1ff" +
                "0000ff7f0410e0fcbc02d2ff" +
                "fa00000005100cfef401d3ff" +
                "f4019cff061038ff2c01d4ff" +
                "ee0238ff071008806400d5ff" +
                "e803d4fe081090019cffd6ff" +
                "e20470fe0910bc02f87fd7ff",
        )
        val pkt = WatchClockProtocol.decodeBatchPacket(raw, expectedSessionId = 0x1234)
        assertEquals(0x01020304L, pkt.seqNum)
        assertEquals(100000UL, pkt.firstSampleIndex)
        assertEquals(9876543210UL, pkt.t0Us)
        assertEquals(0x1234, pkt.sessionId)
        assertEquals(345, pkt.gpsSpeedCms)
        assertEquals(LabelId.HEEL_STRIKE.id, pkt.labelId)
        assertEquals(10, pkt.sampleCount)
        assertEquals(7, pkt.droppedBatches)
        assertEquals(2, pkt.protoVer)
        assertTrue(pkt.timestampValid)
        assertTrue(pkt.eventMark)
        assertTrue(pkt.accClippingFlag)
        assertTrue(pkt.gyrClippingFlag)
        assertFalse(pkt.fifoOverflow)
        assertFalse(pkt.isTailLast)

        // Row 0: ax = -32768 (Short.MIN_VALUE), az = 4096 (= 1.0g at +/-8g)
        assertEquals((-32768).toShort(), pkt.samples[0].ax)
        assertEquals(500.toShort(), pkt.samples[0].ay)
        assertEquals(4096.toShort(), pkt.samples[0].az)
        assertEquals(1.0, pkt.samples[0].azG(4096), 1e-6)
        assertTrue(pkt.samples[0].hasAccClipping())

        // Row 4: ay = 32767
        assertEquals(32767.toShort(), pkt.samples[4].ay)

        // Row 7: gx = -32760
        assertEquals((-32760).toShort(), pkt.samples[7].gx)
        assertTrue(pkt.samples[7].hasGyrClipping())

        // Row 9: gy = 32760 (1000 dps at +/-1000 dps sensitivity 32768)
        assertEquals(32760.toShort(), pkt.samples[9].gy)
        assertEquals(32760.0 / 32.768, pkt.samples[9].gyDps(32768L), 1e-4)
    }

    @Test
    fun `decode tail batch preserves samples when timestamp invalid`() {
        val raw = hexToBytes(
            "0501000050c300000000000000000000000000003412ffff0303ac00" +
                "9cffc8000010d4fe90010080" +
                "9bffc8000010d4fe90010080" +
                "9affc8000010d4fe90010080" +
                "000000000000000000000000".repeat(7),
        )
        val pkt = WatchClockProtocol.decodeBatchPacket(raw)
        assertEquals(0x105L, pkt.seqNum)
        assertEquals(50000UL, pkt.firstSampleIndex)
        assertEquals(0UL, pkt.t0Us)
        assertEquals(WatchClockProtocol.GPS_SPEED_INVALID, pkt.gpsSpeedCms)
        assertEquals(3, pkt.sampleCount)
        assertEquals(3, pkt.samples.size)
        assertFalse(pkt.timestampValid)
        assertTrue(pkt.fifoOverflow)
        assertTrue(pkt.isTailLast)
        assertEquals((-102).toShort(), pkt.samples[2].ax)
        assertEquals((-32768).toShort(), pkt.samples[2].gz)
    }

    @Test
    fun `malformed packets raise exact ProtocolDecodeException error codes`() {
        val lenErr = assertThrows(ProtocolDecodeException::class.java) {
            WatchClockProtocol.decodeBatchPacket(ByteArray(147))
        }
        assertEquals(DecodeErrorCode.BAD_LENGTH, lenErr.errorCode)

        val badVer = hexToBytes(
            "0501000050c300000000000000000000000000003412ffff0303ac00" +
                "000000000000000000000000".repeat(10),
        ).also { it[26] = 0x20 } // proto_ver = 0 instead of 2
        val verErr = assertThrows(ProtocolDecodeException::class.java) {
            WatchClockProtocol.decodeBatchPacket(badVer)
        }
        assertEquals(DecodeErrorCode.UNSUPPORTED_VERSION, verErr.errorCode)

        val badCnt = hexToBytes(
            "0501000050c300000000000000000000000000003412ffff0303ac00" +
                "000000000000000000000000".repeat(10),
        ).also { it[25] = 11 }
        val cntErr = assertThrows(ProtocolDecodeException::class.java) {
            WatchClockProtocol.decodeBatchPacket(badCnt)
        }
        assertEquals(DecodeErrorCode.BAD_SAMPLE_COUNT, cntErr.errorCode)

        val validTail = hexToBytes(
            "0501000050c300000000000000000000000000003412ffff0303ac00" +
                "000000000000000000000000".repeat(10),
        )
        val sidErr = assertThrows(ProtocolDecodeException::class.java) {
            WatchClockProtocol.decodeBatchPacket(validTail, expectedSessionId = 99)
        }
        assertEquals(DecodeErrorCode.SESSION_MISMATCH, sidErr.errorCode)
    }
}
