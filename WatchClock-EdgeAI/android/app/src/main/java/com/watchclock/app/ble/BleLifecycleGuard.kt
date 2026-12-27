package com.watchclock.app.ble

/**
 * Pure state/generation guard ensuring at most one active GATT session,
 * idempotent connect requests, strict stale-callback rejection, and clean
 * separation between user-initiated disconnect vs unexpected link loss.
 */
class BleLifecycleGuard {
    var activeSessionId: Long = 0L
        private set

    var state: BleConnectionState = BleConnectionState.DISCONNECTED
        private set

    var targetAddress: String? = null
        private set

    var userDisconnectRequested: Boolean = false
        private set

    var autoReconnectEnabled: Boolean = true

    private var nextSessionId: Long = 0L

    sealed interface ConnectDecision {
        data class StartNew(val sessionId: Long, val previousSessionIdToClose: Long?) : ConnectDecision
        data class AlreadyActiveOrPending(val reason: String) : ConnectDecision
    }

    fun requestConnect(address: String, forceFromReconnect: Boolean = false): ConnectDecision {
        val isBusySameDevice = targetAddress == address && state in setOf(
            BleConnectionState.CONNECTING,
            BleConnectionState.DISCOVERING,
            BleConnectionState.READY,
        )
        if (isBusySameDevice) {
            return ConnectDecision.AlreadyActiveOrPending(
                "Đang ${state.name} tới $address, bỏ qua lệnh trùng",
            )
        }
        if (!forceFromReconnect && targetAddress == address && state == BleConnectionState.RECONNECTING) {
            // User explicitly tapped Connect/Reconnect while waiting in backoff -> restart immediately.
            val prev = activeSessionId.takeIf { it > 0L }
            userDisconnectRequested = false
            val newId = ++nextSessionId
            activeSessionId = newId
            state = BleConnectionState.CONNECTING
            return ConnectDecision.StartNew(newId, prev)
        }

        val prev = activeSessionId.takeIf { it > 0L }
        userDisconnectRequested = false
        targetAddress = address
        val newId = ++nextSessionId
        activeSessionId = newId
        state = BleConnectionState.CONNECTING
        return ConnectDecision.StartNew(newId, prev)
    }

    fun onScanStarted() {
        if (state == BleConnectionState.DISCONNECTED) {
            state = BleConnectionState.SCANNING
        }
    }

    fun onScanStopped() {
        if (state == BleConnectionState.SCANNING) {
            state = BleConnectionState.DISCONNECTED
        }
    }

    fun isCurrentSession(sessionId: Long): Boolean = sessionId > 0L && sessionId == activeSessionId

    fun onPhysicalConnected(sessionId: Long): Boolean {
        if (!isCurrentSession(sessionId)) return false
        if (state != BleConnectionState.CONNECTING && state != BleConnectionState.RECONNECTING) {
            return false
        }
        state = BleConnectionState.DISCOVERING
        return true
    }

    fun onSetupReady(sessionId: Long): Boolean {
        if (!isCurrentSession(sessionId)) return false
        state = BleConnectionState.READY
        return true
    }

    fun requestUserDisconnect(): Long? {
        userDisconnectRequested = true
        val prev = activeSessionId.takeIf { it > 0L }
        activeSessionId = 0L
        state = if (prev != null) BleConnectionState.DISCONNECTING else BleConnectionState.DISCONNECTED
        return prev
    }

    fun completeUserDisconnect() {
        state = BleConnectionState.DISCONNECTED
        activeSessionId = 0L
    }

    /**
     * Handles an unexpected GATT failure/disconnect callback.
     * Returns `true` if auto-reconnect should start, `false` if stale, stopped, or GATT-incompatible.
     */
    fun onLinkLost(sessionId: Long, suppressAutoReconnect: Boolean = false): Boolean {
        if (!isCurrentSession(sessionId)) return false
        activeSessionId = 0L
        if (suppressAutoReconnect || userDisconnectRequested || !autoReconnectEnabled || targetAddress == null) {
            state = BleConnectionState.DISCONNECTED
            return false
        }
        state = BleConnectionState.RECONNECTING
        return true
    }

    fun onReconnectExhausted() {
        if (state == BleConnectionState.RECONNECTING) {
            activeSessionId = 0L
            state = BleConnectionState.DISCONNECTED
        }
    }

    companion object {
        val RECONNECT_BACKOFFS_MS = longArrayOf(1_000L, 2_000L, 4_000L, 6_000L, 8_000L)
    }
}
