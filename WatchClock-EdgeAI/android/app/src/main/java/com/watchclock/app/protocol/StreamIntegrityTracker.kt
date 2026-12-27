package com.watchclock.app.protocol

data class StreamIntegritySnapshot(
    val expectedSessionId: Int?,
    val packetsReceived: Int,
    val samplesReceived: Int,
    val uniqueSamplesReceived: Int,
    val wrongSessionPackets: Int,
    val malformedPackets: Int,
    val missingSeqCount: Long,
    val duplicateSeqCount: Int,
    val outOfOrderSeqCount: Int,
    val missingSampleCount: Long,
    val duplicateSampleCount: Int,
    val outOfOrderSampleCount: Int,
    val timestampValidSamples: Int,
    val timestampInvalidSamples: Int,
    val maxTsInvalidRunSamples: Int = 0,
    val timestampBackwardJumps: Int,
    val accClippingSamples: Int,
    val gyrClippingSamples: Int,
    val tailPackets: Int,
    val fifoOverflowPackets: Int,
    val maxReportedDroppedBatches: Int,
    val sessionMeta: SessionMetaPacket?,
)

/**
 * Audits decoded protocol v2 batches for session isolation, seq_num & sample_index
 * continuity, dynamic clipping threshold, and timestamp_invalid retention.
 */
class StreamIntegrityTracker(
    expectedSessionId: Int? = null,
) {
    private var expectedSessionId: Int? = expectedSessionId
    private var sessionMeta: SessionMetaPacket? = null

    private var packetsReceived = 0
    private var samplesReceived = 0
    private var wrongSessionPackets = 0
    private var malformedPackets = 0
    private var tailPackets = 0
    private var fifoOverflowPackets = 0
    private var maxReportedDroppedBatches = 0

    private var prevSeq: Long? = null
    private val seenSeqs = HashSet<Long>()
    private var missingSeqCount = 0L
    private var duplicateSeqCount = 0
    private var outOfOrderSeqCount = 0

    private var prevSampleIndex: ULong? = null
    private val seenSampleIndices = HashSet<ULong>()
    private var missingSampleCount = 0L
    private var duplicateSampleCount = 0
    private var outOfOrderSampleCount = 0

    private var timestampValidSamples = 0
    private var timestampInvalidSamples = 0
    private var currentTsInvalidRunSamples = 0
    private var maxTsInvalidRunSamples = 0
    private var timestampBackwardJumps = 0
    private var prevT0Us: ULong? = null

    private var accClippingSamples = 0
    private var gyrClippingSamples = 0

    fun reset(expectedSessionId: Int? = null, meta: SessionMetaPacket? = null) {
        this.expectedSessionId = expectedSessionId
        this.sessionMeta = meta
        packetsReceived = 0
        samplesReceived = 0
        wrongSessionPackets = 0
        malformedPackets = 0
        tailPackets = 0
        fifoOverflowPackets = 0
        maxReportedDroppedBatches = 0
        prevSeq = null
        seenSeqs.clear()
        missingSeqCount = 0L
        duplicateSeqCount = 0
        outOfOrderSeqCount = 0
        prevSampleIndex = null
        seenSampleIndices.clear()
        missingSampleCount = 0L
        duplicateSampleCount = 0
        outOfOrderSampleCount = 0
        timestampValidSamples = 0
        timestampInvalidSamples = 0
        currentTsInvalidRunSamples = 0
        maxTsInvalidRunSamples = 0
        timestampBackwardJumps = 0
        prevT0Us = null
        accClippingSamples = 0
        gyrClippingSamples = 0
    }

    fun applySessionMeta(meta: SessionMetaPacket) {
        sessionMeta = meta
        if (expectedSessionId == null) {
            expectedSessionId = meta.sessionId
        }
    }

    fun recordMalformedPacket() {
        malformedPackets++
    }

    /**
     * Observes a decoded batch. Returns `false` if rejected for session mismatch.
     * Samples with `timestampValid == false` are ALWAYS retained and counted.
     */
    fun observeBatch(pkt: ImuBatchPacket): Boolean {
        val targetSid = expectedSessionId
        if (targetSid != null && pkt.sessionId != targetSid) {
            wrongSessionPackets++
            return false
        }

        packetsReceived++
        if (pkt.isTailLast) tailPackets++
        if (pkt.fifoOverflow) fifoOverflowPackets++
        if (pkt.droppedBatches > maxReportedDroppedBatches) {
            maxReportedDroppedBatches = pkt.droppedBatches
        }

        if (!seenSeqs.add(pkt.seqNum)) {
            duplicateSeqCount++
        }
        val pSeq = prevSeq
        if (pSeq != null) {
            if (pkt.seqNum < pSeq) {
                outOfOrderSeqCount++
            } else if (pkt.seqNum > pSeq + 1L) {
                missingSeqCount += pkt.seqNum - pSeq - 1L
            }
        }
        prevSeq = pkt.seqNum

        if (pkt.timestampValid) {
            val prevTs = prevT0Us
            if (prevTs != null && pkt.t0Us < prevTs) {
                timestampBackwardJumps++
            }
            prevT0Us = pkt.t0Us
        }

        val clipThreshold = sessionMeta?.clipAbsThresholdLsb
            ?.takeIf { it > 0 }
            ?: WatchClockProtocol.DEFAULT_CLIP_ABS_THRESHOLD_LSB

        for (i in pkt.samples.indices) {
            val sIdx = pkt.firstSampleIndex + i.toULong()
            samplesReceived++
            seenSampleIndices.add(sIdx)
            val pIdx = prevSampleIndex
            if (pIdx != null) {
                if (sIdx <= pIdx) {
                    outOfOrderSampleCount++
                } else if (sIdx > pIdx + 1UL) {
                    missingSampleCount += (sIdx - pIdx - 1UL).toLong()
                }
            }
            prevSampleIndex = sIdx

            if (pkt.timestampValid) {
                timestampValidSamples++
                currentTsInvalidRunSamples = 0
            } else {
                timestampInvalidSamples++
                currentTsInvalidRunSamples++
                if (currentTsInvalidRunSamples > maxTsInvalidRunSamples) {
                    maxTsInvalidRunSamples = currentTsInvalidRunSamples
                }
            }

            val s = pkt.samples[i]
            if (s.hasAccClipping(clipThreshold)) accClippingSamples++
            if (s.hasGyrClipping(clipThreshold)) gyrClippingSamples++
        }
        // Derive exact duplicates from observed count minus unique indices.
        duplicateSampleCount = samplesReceived - seenSampleIndices.size
        return true
    }

    fun snapshot(): StreamIntegritySnapshot = StreamIntegritySnapshot(
        expectedSessionId = expectedSessionId,
        packetsReceived = packetsReceived,
        samplesReceived = samplesReceived,
        uniqueSamplesReceived = seenSampleIndices.size,
        wrongSessionPackets = wrongSessionPackets,
        malformedPackets = malformedPackets,
        missingSeqCount = missingSeqCount,
        duplicateSeqCount = duplicateSeqCount,
        outOfOrderSeqCount = outOfOrderSeqCount,
        missingSampleCount = missingSampleCount,
        duplicateSampleCount = duplicateSampleCount,
        outOfOrderSampleCount = outOfOrderSampleCount,
        timestampValidSamples = timestampValidSamples,
        timestampInvalidSamples = timestampInvalidSamples,
        maxTsInvalidRunSamples = maxTsInvalidRunSamples,
        timestampBackwardJumps = timestampBackwardJumps,
        accClippingSamples = accClippingSamples,
        gyrClippingSamples = gyrClippingSamples,
        tailPackets = tailPackets,
        fifoOverflowPackets = fifoOverflowPackets,
        maxReportedDroppedBatches = maxReportedDroppedBatches,
        sessionMeta = sessionMeta,
    )
}
