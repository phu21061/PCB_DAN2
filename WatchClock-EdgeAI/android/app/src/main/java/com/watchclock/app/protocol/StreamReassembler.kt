package com.watchclock.app.protocol

import java.io.ByteArrayOutputStream

/**
 * Reassembles 148-byte protocol v2 packets from either unfragmented ATT
 * notifications or 2-byte `ble_frag_hdr` fragments bounded by the negotiated MTU.
 */
class StreamReassembler(
    maxAttPayloadBytes: Int? = null,
) {
    private val lock = Any()
    private var maxAttPayload: Int? = maxAttPayloadBytes?.takeIf { it > WatchClockProtocol.FRAG_HDR_BYTES }

    private var activeSessionId: Int? = null
    private var currentSeqLow: Int? = null
    private var expectedTotal: Int = 0
    private var nextFragIdx: Int = 0
    private val buffer = ByteArrayOutputStream(WatchClockProtocol.IMU_BATCH_PKT_BYTES)

    var directPackets: Int = 0
        private set
    var fragmentedPackets: Int = 0
        private set
    var reassemblyErrors: Int = 0
        private set

    fun updateEffectiveMtu(mtuBytes: Int) {
        synchronized(lock) {
            val payload = mtuBytes - 3
            maxAttPayload = payload.takeIf { it > WatchClockProtocol.FRAG_HDR_BYTES }
        }
    }

    fun onSessionChanged(newSessionId: Int?) {
        synchronized(lock) {
            if (activeSessionId != newSessionId) {
                activeSessionId = newSessionId
                resetPartialLocked()
            }
        }
    }

    fun reset(clearCounters: Boolean = false) {
        synchronized(lock) {
            resetPartialLocked()
            if (clearCounters) {
                directPackets = 0
                fragmentedPackets = 0
                reassemblyErrors = 0
                activeSessionId = null
            }
        }
    }

    fun feed(payload: ByteArray): ByteArray? = synchronized(lock) {
        val limit = maxAttPayload
        if (limit != null && payload.size > limit) {
            reassemblyErrors++
            resetPartialLocked()
            return null
        }

        if (payload.size == WatchClockProtocol.IMU_BATCH_PKT_BYTES) {
            if (currentSeqLow != null) {
                reassemblyErrors++
                resetPartialLocked()
            }
            directPackets++
            return payload
        }

        if (payload.size <= WatchClockProtocol.FRAG_HDR_BYTES) {
            reassemblyErrors++
            resetPartialLocked()
            return null
        }

        val seqLow = payload[0].toInt() and 0xFF
        val fragInfo = payload[1].toInt() and 0xFF
        val fragIdx = (fragInfo ushr 4) and 0x0F
        val fragTotal = fragInfo and 0x0F

        if (fragTotal == 0 || fragIdx >= fragTotal) {
            reassemblyErrors++
            resetPartialLocked()
            return null
        }

        val chunkLen = payload.size - WatchClockProtocol.FRAG_HDR_BYTES
        if (fragIdx == 0) {
            if (currentSeqLow != null) {
                reassemblyErrors++
            }
            resetPartialLocked()
            currentSeqLow = seqLow
            expectedTotal = fragTotal
            nextFragIdx = 1
            buffer.write(payload, WatchClockProtocol.FRAG_HDR_BYTES, chunkLen)
        } else {
            if (currentSeqLow != seqLow || expectedTotal != fragTotal || nextFragIdx != fragIdx) {
                reassemblyErrors++
                resetPartialLocked()
                return null
            }
            buffer.write(payload, WatchClockProtocol.FRAG_HDR_BYTES, chunkLen)
            nextFragIdx++
        }

        if (nextFragIdx == expectedTotal) {
            val assembled = buffer.toByteArray()
            resetPartialLocked()
            if (assembled.size != WatchClockProtocol.IMU_BATCH_PKT_BYTES) {
                reassemblyErrors++
                return null
            }
            fragmentedPackets++
            return assembled
        }

        return null
    }

    private fun resetPartialLocked() {
        currentSeqLow = null
        expectedTotal = 0
        nextFragIdx = 0
        buffer.reset()
    }
}
