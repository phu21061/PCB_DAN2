package com.watchclock.app.ble

import org.junit.Assert.assertEquals
import org.junit.Assert.assertFalse
import org.junit.Assert.assertNotNull
import org.junit.Assert.assertTrue
import org.junit.Test

class BleLifecycleGuardTest {

    private val addr = "02:00:00:00:00:01"

    @Test
    fun `rapid duplicate connect is idempotent and prevents parallel GATT`() {
        val guard = BleLifecycleGuard()
        val first = guard.requestConnect(addr)
        assertTrue(first is BleLifecycleGuard.ConnectDecision.StartNew)
        assertEquals(BleConnectionState.CONNECTING, guard.state)

        val second = guard.requestConnect(addr)
        assertTrue(second is BleLifecycleGuard.ConnectDecision.AlreadyActiveOrPending)
        assertEquals(1L, guard.activeSessionId)

        assertTrue(guard.onPhysicalConnected(1L))
        assertTrue(guard.onSetupReady(1L))
        assertEquals(BleConnectionState.READY, guard.state)

        val third = guard.requestConnect(addr)
        assertTrue(third is BleLifecycleGuard.ConnectDecision.AlreadyActiveOrPending)
    }

    @Test
    fun `stale callback from closed GATT does not cancel new session or trigger retry`() {
        val guard = BleLifecycleGuard()
        val d1 = guard.requestConnect(addr) as BleLifecycleGuard.ConnectDecision.StartNew
        assertTrue(guard.onPhysicalConnected(d1.sessionId))
        assertTrue(guard.onSetupReady(d1.sessionId))

        // User disconnects and immediately starts a fresh connection.
        val closedId = guard.requestUserDisconnect()
        assertEquals(d1.sessionId, closedId)
        guard.completeUserDisconnect()

        val d2 = guard.requestConnect(addr) as BleLifecycleGuard.ConnectDecision.StartNew
        assertEquals(BleConnectionState.CONNECTING, guard.state)
        assertTrue(d2.sessionId > d1.sessionId)

        // Late callback from GATT #1 arrives now -> MUST be rejected!
        assertFalse(guard.isCurrentSession(d1.sessionId))
        assertFalse(guard.onLinkLost(d1.sessionId))
        assertFalse(guard.onPhysicalConnected(d1.sessionId))
        assertFalse(guard.onSetupReady(d1.sessionId))
        assertEquals(BleConnectionState.CONNECTING, guard.state)
        assertEquals(d2.sessionId, guard.activeSessionId)
    }

    @Test
    fun `user disconnect suppresses auto reconnect while unexpected link loss enables it`() {
        val guard = BleLifecycleGuard()
        guard.autoReconnectEnabled = true

        val d1 = guard.requestConnect(addr) as BleLifecycleGuard.ConnectDecision.StartNew
        assertTrue(guard.onPhysicalConnected(d1.sessionId))
        assertTrue(guard.onSetupReady(d1.sessionId))

        // User-initiated disconnect must transition to DISCONNECTED without starting retry.
        assertNotNull(guard.requestUserDisconnect())
        guard.completeUserDisconnect()
        assertEquals(BleConnectionState.DISCONNECTED, guard.state)
        assertFalse(guard.onLinkLost(d1.sessionId))

        // New connection drops unexpectedly -> must transition to RECONNECTING.
        val d2 = guard.requestConnect(addr) as BleLifecycleGuard.ConnectDecision.StartNew
        assertTrue(guard.onPhysicalConnected(d2.sessionId))
        assertTrue(guard.onSetupReady(d2.sessionId))
        assertTrue(guard.onLinkLost(d2.sessionId))
        assertEquals(BleConnectionState.RECONNECTING, guard.state)

        // User taps Cancel / Disconnect during RECONNECTING -> stops retry cleanly.
        guard.requestUserDisconnect()
        guard.completeUserDisconnect()
        assertEquals(BleConnectionState.DISCONNECTED, guard.state)
        assertTrue(guard.userDisconnectRequested)
    }

    @Test
    fun `auto reconnect disabled stops unexpected drop immediately`() {
        val guard = BleLifecycleGuard()
        guard.autoReconnectEnabled = false

        val d1 = guard.requestConnect(addr) as BleLifecycleGuard.ConnectDecision.StartNew
        assertTrue(guard.onPhysicalConnected(d1.sessionId))
        assertTrue(guard.onSetupReady(d1.sessionId))

        assertFalse(guard.onLinkLost(d1.sessionId))
        assertEquals(BleConnectionState.DISCONNECTED, guard.state)
    }

    @Test
    fun `incompatible gatt suppresses auto reconnect and exposes mode capability check`() {
        val guard = BleLifecycleGuard()
        guard.autoReconnectEnabled = true

        val d1 = guard.requestConnect(addr) as BleLifecycleGuard.ConnectDecision.StartNew
        assertTrue(guard.onPhysicalConnected(d1.sessionId))
        assertFalse(guard.onLinkLost(d1.sessionId, suppressAutoReconnect = true))
        assertEquals(BleConnectionState.DISCONNECTED, guard.state)

        val infEndpoints = GattEndpointSnapshot(
            serviceDiscovered = true,
            ctrl = CharacteristicStatus(present = true, hasCccd = true, cccdSubscribed = true, supportsRead = true, supportsWrite = true, supportsNotify = true),
            status = CharacteristicStatus(present = true, hasCccd = true, cccdSubscribed = true, supportsRead = true, supportsNotify = true),
            stream = CharacteristicStatus(present = false),
            capabilities = FirmwareCapabilities(mode = WatchFirmwareMode.INFERENCE, supportsCtrl = true, supportsStatus = true, supportsRawStream = false),
        )
        assertTrue(infEndpoints.allCoreEndpointsReady)
        assertFalse(infEndpoints.isRawStreamReady)
    }
}
