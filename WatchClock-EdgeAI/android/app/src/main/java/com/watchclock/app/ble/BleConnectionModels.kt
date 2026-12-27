package com.watchclock.app.ble

import kotlin.math.max

enum class AppMode(val displayLabel: String) {
    RESEARCH("Research Mode"),
    USER("User Mode"),
}

enum class WatchFirmwareMode(val label: String) {
    UNKNOWN("Chưa xác định"),
    COLLECT("COLLECT"),
    INFERENCE("INFERENCE"),
}

data class FirmwareCapabilities(
    val mode: WatchFirmwareMode = WatchFirmwareMode.UNKNOWN,
    val supportsCtrl: Boolean = false,
    val supportsStatus: Boolean = false,
    val supportsRawStream: Boolean = false,
    val supportsMetrics: Boolean = false,
    val supportsGpsLocation: Boolean = false,
    val supportsFallEvent: Boolean = false,
)

enum class BleConnectionState {
    DISCONNECTED,
    SCANNING,
    CONNECTING,
    DISCOVERING,
    READY,
    RECONNECTING,
    DISCONNECTING,
}

data class ScannedWatchDevice(
    val address: String,
    val name: String,
    val rssi: Int,
    val hasWatchClockService: Boolean,
    val lastSeenMs: Long,
)

data class CharacteristicStatus(
    val present: Boolean = false,
    val hasCccd: Boolean = false,
    val cccdSubscribed: Boolean = false,
    val supportsRead: Boolean = false,
    val supportsWrite: Boolean = false,
    val supportsNotify: Boolean = false,
)

data class GattEndpointSnapshot(
    val serviceDiscovered: Boolean = false,
    val ctrl: CharacteristicStatus = CharacteristicStatus(),
    val stream: CharacteristicStatus = CharacteristicStatus(),
    val status: CharacteristicStatus = CharacteristicStatus(),
    val capabilities: FirmwareCapabilities = FirmwareCapabilities(),
) {
    val allCoreEndpointsReady: Boolean
        get() = serviceDiscovered &&
            ctrl.present && ctrl.hasCccd && ctrl.cccdSubscribed && ctrl.supportsWrite && ctrl.supportsNotify &&
            status.present && status.hasCccd && status.cccdSubscribed && status.supportsRead && status.supportsNotify

    val isRawStreamReady: Boolean
        get() = allCoreEndpointsReady &&
            stream.present && stream.hasCccd && stream.cccdSubscribed && stream.supportsNotify
}

data class MtuNegotiationInfo(
    val mtuBytes: Int = WatchClockUuids.DEFAULT_ATT_MTU,
    val attPayloadBytes: Int = WatchClockUuids.DEFAULT_ATT_MTU - WatchClockUuids.ATT_OVERHEAD_BYTES,
    val requiresFragmentation: Boolean = true,
    val negotiated: Boolean = false,
) {
    companion object {
        fun fromMtu(mtuBytes: Int, negotiated: Boolean): MtuNegotiationInfo {
            val clamped = mtuBytes.coerceAtLeast(WatchClockUuids.DEFAULT_ATT_MTU)
            val payload = max(0, clamped - WatchClockUuids.ATT_OVERHEAD_BYTES)
            return MtuNegotiationInfo(
                mtuBytes = clamped,
                attPayloadBytes = payload,
                requiresFragmentation = payload < WatchClockUuids.IMU_BATCH_PKT_BYTES,
                negotiated = negotiated,
            )
        }
    }
}

data class BleSnapshot(
    val connectionState: BleConnectionState = BleConnectionState.DISCONNECTED,
    val bluetoothEnabled: Boolean = false,
    val permissionsGranted: Boolean = false,
    val connectedAddress: String? = null,
    val connectedName: String? = null,
    val mtu: MtuNegotiationInfo = MtuNegotiationInfo(),
    val endpoints: GattEndpointSnapshot = GattEndpointSnapshot(),
    val watchStatusText: String? = null,
    val autoReconnectEnabled: Boolean = true,
    val reconnectAttempt: Int = 0,
    val maxReconnectAttempts: Int = BleLifecycleGuard.RECONNECT_BACKOFFS_MS.size,
    val lastRecoveryTimeMs: Long? = null,
    val scannedDevices: List<ScannedWatchDevice> = emptyList(),
    val lastError: String? = null,
    val eventLogs: List<String> = emptyList(),
)
