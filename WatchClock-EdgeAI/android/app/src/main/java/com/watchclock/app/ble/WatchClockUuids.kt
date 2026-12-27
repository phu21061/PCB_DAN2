package com.watchclock.app.ble

import java.util.UUID

/**
 * Shared GATT identifiers and framing limits matching firmware (`ble_protocol.h`)
 * and Python Collector (`tools/collector/protocol.py`).
 *
 * Future service slots planned at the architecture level (NOT registered as unused UUIDs):
 * - ACTIVITY, LOCATION, INFERENCE, ALERT, CONFIG.
 */
object WatchClockUuids {
    val SERVICE: UUID = UUID.fromString("12345678-1234-5678-1234-56789abcdef0")
    val CTRL: UUID = UUID.fromString("12345678-1234-5678-1234-56789abcdef2")
    val STATUS: UUID = UUID.fromString("12345678-1234-5678-1234-56789abcdef5")
    val STREAM: UUID = UUID.fromString("12345678-1234-5678-1234-56789abcdef6")
    val CCCD: UUID = UUID.fromString("00002902-0000-1000-8000-00805f9b34fb")

    const val DEFAULT_DEVICE_NAME = "watch_clock_bringup"
    const val IMU_BATCH_PKT_BYTES = 148
    const val ATT_OVERHEAD_BYTES = 3
    const val DEFAULT_ATT_MTU = 23
    const val PREFERRED_ATT_MTU = 247
}
