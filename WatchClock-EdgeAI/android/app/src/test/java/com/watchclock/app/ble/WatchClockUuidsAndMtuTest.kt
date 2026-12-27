package com.watchclock.app.ble

import android.Manifest
import android.os.Build
import org.junit.Assert.assertEquals
import org.junit.Assert.assertFalse
import org.junit.Assert.assertTrue
import org.junit.Test

class WatchClockUuidsAndMtuTest {

    @Test
    fun `uuids match watch_clock firmware and python protocol`() {
        assertEquals("12345678-1234-5678-1234-56789abcdef0", WatchClockUuids.SERVICE.toString())
        assertEquals("12345678-1234-5678-1234-56789abcdef2", WatchClockUuids.CTRL.toString())
        assertEquals("12345678-1234-5678-1234-56789abcdef5", WatchClockUuids.STATUS.toString())
        assertEquals("12345678-1234-5678-1234-56789abcdef6", WatchClockUuids.STREAM.toString())
        assertEquals("00002902-0000-1000-8000-00805f9b34fb", WatchClockUuids.CCCD.toString())
    }

    @Test
    fun `mtu payload evaluation avoids hardcoding 247`() {
        val direct247 = MtuNegotiationInfo.fromMtu(247, negotiated = true)
        assertEquals(244, direct247.attPayloadBytes)
        assertFalse(direct247.requiresFragmentation)

        val border151 = MtuNegotiationInfo.fromMtu(151, negotiated = true)
        assertEquals(148, border151.attPayloadBytes)
        assertFalse(border151.requiresFragmentation)

        val small64 = MtuNegotiationInfo.fromMtu(64, negotiated = true)
        assertEquals(61, small64.attPayloadBytes)
        assertTrue(small64.requiresFragmentation)

        val default23 = MtuNegotiationInfo.fromMtu(23, negotiated = false)
        assertEquals(20, default23.attPayloadBytes)
        assertTrue(default23.requiresFragmentation)
    }

    @Test
    fun `runtime ble permissions match android sdk level without location on api 31 plus`() {
        val api33Perms = BlePermissionHelper.requiredBlePermissions(Build.VERSION_CODES.TIRAMISU)
        assertEquals(
            listOf(
                Manifest.permission.BLUETOOTH_SCAN,
                Manifest.permission.BLUETOOTH_CONNECT,
                Manifest.permission.POST_NOTIFICATIONS,
            ),
            api33Perms,
        )

        val api31Perms = BlePermissionHelper.requiredBlePermissions(Build.VERSION_CODES.S)
        assertEquals(
            listOf(Manifest.permission.BLUETOOTH_SCAN, Manifest.permission.BLUETOOTH_CONNECT),
            api31Perms,
        )

        val api29Perms = BlePermissionHelper.requiredBlePermissions(Build.VERSION_CODES.Q)
        assertEquals(listOf(Manifest.permission.ACCESS_FINE_LOCATION), api29Perms)
    }
}
