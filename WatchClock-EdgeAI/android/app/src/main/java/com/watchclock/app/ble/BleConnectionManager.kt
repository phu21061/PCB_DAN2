package com.watchclock.app.ble

import android.annotation.SuppressLint
import android.bluetooth.BluetoothAdapter
import android.bluetooth.BluetoothDevice
import android.bluetooth.BluetoothGatt
import android.bluetooth.BluetoothGattCallback
import android.bluetooth.BluetoothGattCharacteristic
import android.bluetooth.BluetoothGattDescriptor
import android.bluetooth.BluetoothManager
import android.bluetooth.BluetoothProfile
import android.bluetooth.le.ScanCallback
import android.bluetooth.le.ScanFilter
import android.bluetooth.le.ScanResult
import android.bluetooth.le.ScanSettings
import android.content.Context
import android.os.Build
import android.os.ParcelUuid
import android.os.SystemClock
import android.util.Log
import kotlinx.coroutines.CancellationException
import kotlinx.coroutines.CompletableDeferred
import kotlinx.coroutines.CoroutineScope
import kotlinx.coroutines.Dispatchers
import kotlinx.coroutines.Job
import kotlinx.coroutines.SupervisorJob
import kotlinx.coroutines.asCoroutineDispatcher
import kotlinx.coroutines.channels.BufferOverflow
import kotlinx.coroutines.delay
import kotlinx.coroutines.flow.MutableSharedFlow
import kotlinx.coroutines.flow.MutableStateFlow
import kotlinx.coroutines.flow.SharedFlow
import kotlinx.coroutines.flow.StateFlow
import kotlinx.coroutines.flow.asSharedFlow
import kotlinx.coroutines.flow.asStateFlow
import kotlinx.coroutines.flow.update
import kotlinx.coroutines.launch
import kotlinx.coroutines.withContext
import kotlinx.coroutines.withTimeoutOrNull
import java.text.SimpleDateFormat
import java.util.Date
import java.util.Locale
import java.util.concurrent.Executors

/**
 * Single shared BLE connection manager for the entire application.
 *
 * Uses a single-threaded lifecycle dispatcher + [BleLifecycleGuard] so all
 * state transitions, GATT teardown, stale callback filtering, and reconnect
 * attempts are strictly serialized with zero concurrent connect/reconnect races.
 */
class BleConnectionManager(context: Context) {

    private class GattIncompatibleException(message: String) : IllegalStateException(message)

    private data class GattSession(
        val id: Long,
        var gatt: BluetoothGatt? = null,
        val address: String,
        val name: String,
        var ctrlChar: BluetoothGattCharacteristic? = null,
        var streamChar: BluetoothGattCharacteristic? = null,
        var statusChar: BluetoothGattCharacteristic? = null,
        val disconnectedSignal: CompletableDeferred<Unit> = CompletableDeferred(),
    )

    private val appContext: Context = context.applicationContext
    private val bluetoothManager =
        appContext.getSystemService(Context.BLUETOOTH_SERVICE) as BluetoothManager

    private val lifecycleDispatcher =
        Executors.newSingleThreadExecutor { r -> Thread(r, "WatchClockBleLifecycle") }
            .asCoroutineDispatcher()
    private val lifecycleScope = CoroutineScope(SupervisorJob() + lifecycleDispatcher)
    private val ioScope = CoroutineScope(SupervisorJob() + Dispatchers.IO)
    private val opQueue = GattOperationQueue(defaultTimeoutMs = GATT_OP_TIMEOUT_MS)
    private val guard = BleLifecycleGuard()

    private val _snapshot = MutableStateFlow(BleSnapshot())
    val snapshot: StateFlow<BleSnapshot> = _snapshot.asStateFlow()

    private val _ctrlNotifications = MutableSharedFlow<ByteArray>(
        extraBufferCapacity = 64,
        onBufferOverflow = BufferOverflow.DROP_OLDEST,
    )
    val ctrlNotifications: SharedFlow<ByteArray> = _ctrlNotifications.asSharedFlow()

    private val _streamNotifications = MutableSharedFlow<ByteArray>(
        extraBufferCapacity = 256,
        onBufferOverflow = BufferOverflow.DROP_OLDEST,
    )
    val streamNotifications: SharedFlow<ByteArray> = _streamNotifications.asSharedFlow()

    private val discoveredMap = LinkedHashMap<String, ScannedWatchDevice>()
    private val sessionByGatt = java.util.IdentityHashMap<BluetoothGatt, Long>()

    private var activeSession: GattSession? = null
    private var scanJob: Job? = null
    private var setupJob: Job? = null
    private var connectTimeoutJob: Job? = null
    private var reconnectJob: Job? = null
    private var reconnectScanCallback: ScanCallback? = null
    private var reconnectScanHit: CompletableDeferred<BluetoothDevice>? = null
    private var connectStartedElapsedMs: Long = 0L
    private var recoveryStartedElapsedMs: Long? = null

    private val timeFmt = SimpleDateFormat("HH:mm:ss", Locale.US)

    init {
        refreshAdapterAndPermissions()
    }

    fun refreshAdapterAndPermissions() {
        val adapter = bluetoothManager.adapter
        val enabled = adapter?.isEnabled == true
        val granted = BlePermissionHelper.hasAllBlePermissions(appContext)
        _snapshot.update {
            it.copy(
                bluetoothEnabled = enabled,
                permissionsGranted = granted,
            )
        }
    }

    fun setAutoReconnect(enabled: Boolean) {
        lifecycleScope.launch {
            guard.autoReconnectEnabled = enabled
            _snapshot.update { it.copy(autoReconnectEnabled = enabled) }
            if (!enabled && guard.state == BleConnectionState.RECONNECTING) {
                cancelReconnectLoopLocked()
                guard.onReconnectExhausted()
                syncStateFromGuard()
                appendLog("Đã tắt Auto-Reconnect, dừng quá trình thử lại")
            }
        }
    }

    fun startScan(timeoutMs: Long = 12_000L) {
        lifecycleScope.launch {
            startUserScanLocked(timeoutMs)
        }
    }

    fun stopScan() {
        lifecycleScope.launch {
            stopUserScanLocked()
        }
    }

    fun connect(address: String, deviceName: String? = null) {
        lifecycleScope.launch {
            connectInternalLocked(
                address = address,
                deviceName = deviceName,
                fromReconnect = false,
            )
        }
    }

    fun reconnectLast() {
        lifecycleScope.launch {
            val addr = guard.targetAddress ?: _snapshot.value.connectedAddress
            if (addr == null) {
                setError("Chưa có thiết bị trước đó để kết nối lại")
                return@launch
            }
            val name = activeSession?.name ?: _snapshot.value.connectedName ?: WatchClockUuids.DEFAULT_DEVICE_NAME
            connectInternalLocked(
                address = addr,
                deviceName = name,
                fromReconnect = false,
            )
        }
    }

    fun disconnect() {
        lifecycleScope.launch {
            disconnectUserLocked()
        }
    }

    fun readWatchStatus() {
        lifecycleScope.launch {
            val session = activeSession
            val gatt = session?.gatt
            val statusCh = session?.statusChar
            if (session == null || gatt == null || statusCh == null || guard.state != BleConnectionState.READY) {
                return@launch
            }
            val sid = session.id
            ioScope.launch {
                try {
                    val raw = opQueue.execute<ByteArray>("readStatus", sessionId = sid) {
                        gatt.readCharacteristic(statusCh)
                    }
                    lifecycleScope.launch {
                        if (!guard.isCurrentSession(sid)) return@launch
                        val text = raw.toString(Charsets.UTF_8)
                        _snapshot.update { it.copy(watchStatusText = text, lastError = null) }
                        appendLog("STATUS: $text")
                    }
                } catch (t: Throwable) {
                    lifecycleScope.launch {
                        if (guard.isCurrentSession(sid)) {
                            setError("Đọc STATUS thất bại: ${t.message}")
                        }
                    }
                }
            }
        }
    }

    fun release() {
        disconnect()
    }

    @SuppressLint("MissingPermission")
    suspend fun writeCtrlCommand(payload: ByteArray): Result<Unit> {
        val (sessionId, gatt, ctrlCh) = withContext(lifecycleDispatcher) {
            val s = activeSession
            if (s == null || guard.state != BleConnectionState.READY) {
                Triple(0L, null, null)
            } else {
                Triple(s.id, s.gatt, s.ctrlChar)
            }
        }
        if (sessionId == 0L || gatt == null || ctrlCh == null) {
            return Result.failure(IllegalStateException("BLE chưa READY để ghi CTRL"))
        }
        if (!BlePermissionHelper.hasAllBlePermissions(appContext)) {
            return Result.failure(IllegalStateException("Thiếu quyền BLE"))
        }
        return runCatching {
            opQueue.execute<Unit>("writeCtrl", sessionId = sessionId) {
                if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.TIRAMISU) {
                    gatt.writeCharacteristic(
                        ctrlCh,
                        payload,
                        BluetoothGattCharacteristic.WRITE_TYPE_DEFAULT,
                    ) == android.bluetooth.BluetoothStatusCodes.SUCCESS
                } else {
                    @Suppress("DEPRECATION")
                    ctrlCh.writeType = BluetoothGattCharacteristic.WRITE_TYPE_DEFAULT
                    @Suppress("DEPRECATION")
                    ctrlCh.value = payload
                    @Suppress("DEPRECATION")
                    gatt.writeCharacteristic(ctrlCh)
                }
            }
        }
    }

    fun logDiagnostic(message: String) {
        lifecycleScope.launch { appendLog(message) }
    }

    @SuppressLint("MissingPermission")
    private fun startUserScanLocked(timeoutMs: Long) {
        refreshAdapterAndPermissions()
        val snap = _snapshot.value
        if (!snap.permissionsGranted) {
            setError("Chưa cấp quyền BLE cho ứng dụng")
            return
        }
        val adapter = bluetoothManager.adapter
        if (adapter == null || !adapter.isEnabled) {
            setError("Bluetooth đang tắt")
            return
        }
        val scanner = adapter.bluetoothLeScanner
        if (scanner == null) {
            setError("Thiết bị không hỗ trợ BLE scanner")
            return
        }
        if (guard.state in setOf(
                BleConnectionState.CONNECTING,
                BleConnectionState.DISCOVERING,
                BleConnectionState.READY,
                BleConnectionState.DISCONNECTING,
            )
        ) {
            setError("Đang có kết nối BLE (${guard.state.name}), hãy Disconnect trước khi quét")
            return
        }

        if (guard.state == BleConnectionState.RECONNECTING) {
            cancelReconnectLoopLocked()
            guard.onReconnectExhausted()
        }

        stopUserScanLocked()
        discoveredMap.clear()

        val settings = ScanSettings.Builder()
            .setScanMode(ScanSettings.SCAN_MODE_LOW_LATENCY)
            .build()

        try {
            scanner.startScan(null, settings, userScanCallback)
            guard.onScanStarted()
            _snapshot.update {
                it.copy(
                    connectionState = guard.state,
                    scannedDevices = emptyList(),
                    lastError = null,
                )
            }
            appendLog("Bắt đầu quét BLE (${timeoutMs / 1000}s)")

            scanJob = lifecycleScope.launch {
                delay(timeoutMs)
                stopUserScanLocked()
            }
        } catch (se: SecurityException) {
            setError("Thiếu quyền quét BLE: ${se.message}")
        } catch (t: Throwable) {
            setError("Không thể quét BLE: ${t.message}")
        }
    }

    @SuppressLint("MissingPermission")
    private fun stopUserScanLocked() {
        scanJob?.cancel()
        scanJob = null
        val scanner = bluetoothManager.adapter?.bluetoothLeScanner
        if (scanner != null && BlePermissionHelper.hasAllBlePermissions(appContext)) {
            try {
                scanner.stopScan(userScanCallback)
            } catch (_: Throwable) {
            }
        }
        guard.onScanStopped()
        syncStateFromGuard()
    }

    @SuppressLint("MissingPermission")
    private suspend fun connectInternalLocked(
        address: String,
        deviceName: String?,
        fromReconnect: Boolean,
    ) {
        refreshAdapterAndPermissions()
        val snap = _snapshot.value
        if (!snap.permissionsGranted) {
            setError("Chưa cấp quyền BLE")
            return
        }
        val adapter: BluetoothAdapter? = bluetoothManager.adapter
        if (adapter == null || !adapter.isEnabled) {
            setError("Bluetooth đang tắt")
            return
        }

        stopUserScanLocked()
        if (!fromReconnect) {
            cancelReconnectLoopLocked()
            recoveryStartedElapsedMs = null
        }

        when (val decision = guard.requestConnect(address, forceFromReconnect = fromReconnect)) {
            is BleLifecycleGuard.ConnectDecision.AlreadyActiveOrPending -> {
                appendLog(decision.reason)
                return
            }

            is BleLifecycleGuard.ConnectDecision.StartNew -> {
                val resolvedName = deviceName
                    ?: discoveredMap[address]?.name
                    ?: _snapshot.value.connectedName
                    ?: WatchClockUuids.DEFAULT_DEVICE_NAME

                // Cleanly tear down any prior GATT instance before creating a new one.
                if (decision.previousSessionIdToClose != null || activeSession != null) {
                    teardownActiveSessionLocked("Khởi tạo kết nối mới #$${decision.sessionId}")
                }

                val device = try {
                    adapter.getRemoteDevice(address)
                } catch (iae: IllegalArgumentException) {
                    guard.onReconnectExhausted()
                    syncStateFromGuard()
                    setError("Địa chỉ MAC không hợp lệ: $address")
                    return
                }

                val session = GattSession(
                    id = decision.sessionId,
                    address = address,
                    name = resolvedName,
                )
                activeSession = session
                connectStartedElapsedMs = SystemClock.elapsedRealtime()

                _snapshot.update {
                    it.copy(
                        connectionState = guard.state,
                        connectedAddress = address,
                        connectedName = resolvedName,
                        mtu = MtuNegotiationInfo(),
                        endpoints = GattEndpointSnapshot(),
                        watchStatusText = null,
                        lastError = null,
                        reconnectAttempt = if (fromReconnect) it.reconnectAttempt else 0,
                    )
                }
                appendLog("connectGatt(#${session.id}) tới $resolvedName ($address)")

                try {
                    val gatt = device.connectGatt(
                        appContext,
                        false,
                        gattCallback,
                        BluetoothDevice.TRANSPORT_LE,
                    )
                    if (gatt == null) {
                        handleSessionFailureLocked(session.id, "connectGatt() trả về null")
                        return
                    }
                    session.gatt = gatt
                    synchronized(sessionByGatt) {
                        sessionByGatt[gatt] = session.id
                    }
                    startConnectTimeoutLocked(session.id)
                } catch (se: SecurityException) {
                    handleSessionFailureLocked(session.id, "Thiếu quyền BLUETOOTH_CONNECT: ${se.message}")
                }
            }
        }
    }

    private fun startConnectTimeoutLocked(sessionId: Long) {
        connectTimeoutJob?.cancel()
        connectTimeoutJob = lifecycleScope.launch {
            delay(CONNECT_TIMEOUT_MS)
            if (guard.isCurrentSession(sessionId) && guard.state == BleConnectionState.CONNECTING) {
                appendLog("connectGatt(#$sessionId) quá thời gian ${CONNECT_TIMEOUT_MS / 1000}s")
                handleSessionFailureLocked(sessionId, "Connect timeout (${CONNECT_TIMEOUT_MS / 1000}s)")
            }
        }
    }

    private suspend fun disconnectUserLocked() {
        val wasReconnecting = guard.state == BleConnectionState.RECONNECTING
        stopUserScanLocked()
        cancelReconnectLoopLocked()
        guard.requestUserDisconnect()
        syncStateFromGuard()

        teardownActiveSessionLocked("Người dùng ngắt kết nối")
        guard.completeUserDisconnect()
        recoveryStartedElapsedMs = null

        _snapshot.update {
            it.copy(
                connectionState = BleConnectionState.DISCONNECTED,
                connectedAddress = null,
                connectedName = null,
                mtu = MtuNegotiationInfo(),
                endpoints = GattEndpointSnapshot(),
                watchStatusText = null,
                reconnectAttempt = 0,
                lastError = null,
            )
        }
        appendLog(
            if (wasReconnecting) {
                "Đã hủy auto-reconnect và giải phóng BluetoothGatt"
            } else {
                "Đã ngắt kết nối chủ động và giải phóng BluetoothGatt"
            },
        )
    }

    @SuppressLint("MissingPermission")
    private suspend fun teardownActiveSessionLocked(reason: String) {
        connectTimeoutJob?.cancel()
        connectTimeoutJob = null
        setupJob?.cancel()
        setupJob = null
        opQueue.cancelAll(reason)

        val session = activeSession ?: return
        activeSession = null
        session.ctrlChar = null
        session.streamChar = null
        session.statusChar = null

        val gatt = session.gatt ?: return
        session.gatt = null

        if (BlePermissionHelper.hasAllBlePermissions(appContext)) {
            try {
                gatt.disconnect()
            } catch (_: Throwable) {
            }
            // Wait briefly for stack disconnect callback before closing to avoid rapid-reconnect collisions.
            withTimeoutOrNull(DISCONNECT_CLOSE_WAIT_MS) {
                session.disconnectedSignal.await()
            }
            closeGattSafely(gatt)
        }
        synchronized(sessionByGatt) {
            sessionByGatt.remove(gatt)
        }
    }

    @SuppressLint("MissingPermission")
    private fun closeGattSafely(gatt: BluetoothGatt) {
        try {
            gatt.close()
        } catch (_: Throwable) {
        }
    }

    @SuppressLint("MissingPermission")
    private suspend fun handleSessionFailureLocked(
        sessionId: Long,
        reason: String,
        suppressAutoReconnect: Boolean = false,
    ) {
        if (!guard.isCurrentSession(sessionId)) return

        connectTimeoutJob?.cancel()
        connectTimeoutJob = null
        setupJob?.cancel()
        setupJob = null
        opQueue.cancelAll(reason)

        val session = activeSession
        val addr = session?.address ?: guard.targetAddress
        val name = session?.name ?: WatchClockUuids.DEFAULT_DEVICE_NAME

        if (session != null && session.id == sessionId) {
            activeSession = null
            session.gatt?.let { gatt ->
                session.gatt = null
                if (BlePermissionHelper.hasAllBlePermissions(appContext)) {
                    closeGattSafely(gatt)
                }
                synchronized(sessionByGatt) {
                    sessionByGatt.remove(gatt)
                }
            }
        }

        val shouldReconnect = guard.onLinkLost(sessionId, suppressAutoReconnect = suppressAutoReconnect)
        if (shouldReconnect && addr != null) {
            if (recoveryStartedElapsedMs == null) {
                recoveryStartedElapsedMs = SystemClock.elapsedRealtime()
            }
            _snapshot.update {
                it.copy(
                    connectionState = BleConnectionState.RECONNECTING,
                    endpoints = GattEndpointSnapshot(),
                    mtu = MtuNegotiationInfo(),
                    watchStatusText = null,
                    lastError = reason,
                )
            }
            startReconnectLoopLocked(addr, name)
        } else {
            recoveryStartedElapsedMs = null
            _snapshot.update {
                it.copy(
                    connectionState = BleConnectionState.DISCONNECTED,
                    endpoints = GattEndpointSnapshot(),
                    mtu = MtuNegotiationInfo(),
                    watchStatusText = null,
                    reconnectAttempt = 0,
                    lastError = if (guard.userDisconnectRequested) null else reason,
                )
            }
        }
    }

    @SuppressLint("MissingPermission")
    private fun startReconnectLoopLocked(address: String, name: String) {
        cancelReconnectLoopLocked()
        val backoffs = BleLifecycleGuard.RECONNECT_BACKOFFS_MS
        val maxAttempts = backoffs.size

        reconnectJob = lifecycleScope.launch {
            for (idx in 0 until maxAttempts) {
                if (guard.userDisconnectRequested || !guard.autoReconnectEnabled || guard.state != BleConnectionState.RECONNECTING) {
                    return@launch
                }
                val attempt = idx + 1
                val waitBeforeScanMs = backoffs[idx]
                _snapshot.update {
                    it.copy(
                        connectionState = BleConnectionState.RECONNECTING,
                        reconnectAttempt = attempt,
                        maxReconnectAttempts = maxAttempts,
                    )
                }
                appendLog("Auto-reconnect ($attempt/$maxAttempts): chờ ${waitBeforeScanMs}ms rồi quét tìm $address")
                delay(waitBeforeScanMs)

                if (guard.userDisconnectRequested || !guard.autoReconnectEnabled || guard.state != BleConnectionState.RECONNECTING) {
                    return@launch
                }

                // Actively scan for target MAC so reconnect fires immediately when watch powers back on.
                val foundDevice = scanForDeviceForReconnectLocked(address, RECONNECT_SCAN_WINDOW_MS)
                if (guard.userDisconnectRequested || !guard.autoReconnectEnabled || guard.state != BleConnectionState.RECONNECTING) {
                    return@launch
                }

                if (foundDevice == null) {
                    appendLog("Auto-reconnect ($attempt/$maxAttempts): chưa thấy $address quảng bá")
                    continue
                }

                appendLog("Auto-reconnect ($attempt/$maxAttempts): đã thấy $address, đang kết nối lại")
                connectInternalLocked(
                    address = address,
                    deviceName = name,
                    fromReconnect = true,
                )
                return@launch
            }

            if (guard.state == BleConnectionState.RECONNECTING) {
                guard.onReconnectExhausted()
                recoveryStartedElapsedMs = null
                _snapshot.update {
                    it.copy(
                        connectionState = BleConnectionState.DISCONNECTED,
                        reconnectAttempt = 0,
                        lastError = "Không thể tự kết nối lại sau $maxAttempts lần thử. Nhấn Reconnect để thử lại.",
                    )
                }
                appendLog("Hết $maxAttempts lần tự động reconnect")
            }
        }
    }

    @SuppressLint("MissingPermission")
    private suspend fun scanForDeviceForReconnectLocked(
        address: String,
        windowMs: Long,
    ): BluetoothDevice? {
        val adapter = bluetoothManager.adapter ?: return null
        if (!adapter.isEnabled || !BlePermissionHelper.hasAllBlePermissions(appContext)) return null
        val scanner = adapter.bluetoothLeScanner ?: return null

        val hit = CompletableDeferred<BluetoothDevice>()
        reconnectScanHit = hit

        val cb = object : ScanCallback() {
            override fun onScanResult(callbackType: Int, result: ScanResult) {
                val dev = result.device ?: return
                if (dev.address.equals(address, ignoreCase = true)) {
                    hit.complete(dev)
                }
            }

            override fun onScanFailed(errorCode: Int) {
                hit.cancel()
            }
        }
        reconnectScanCallback = cb

        val filter = ScanFilter.Builder().setDeviceAddress(address).build()
        val settings = ScanSettings.Builder()
            .setScanMode(ScanSettings.SCAN_MODE_LOW_LATENCY)
            .build()

        return try {
            scanner.startScan(listOf(filter), settings, cb)
            withTimeoutOrNull(windowMs) {
                hit.await()
            }
        } catch (_: Throwable) {
            null
        } finally {
            stopReconnectScanLocked()
        }
    }

    @SuppressLint("MissingPermission")
    private fun stopReconnectScanLocked() {
        val cb = reconnectScanCallback
        reconnectScanCallback = null
        reconnectScanHit?.cancel()
        reconnectScanHit = null
        val scanner = bluetoothManager.adapter?.bluetoothLeScanner
        if (cb != null && scanner != null && BlePermissionHelper.hasAllBlePermissions(appContext)) {
            try {
                scanner.stopScan(cb)
            } catch (_: Throwable) {
            }
        }
    }

    private fun cancelReconnectLoopLocked() {
        reconnectJob?.cancel()
        reconnectJob = null
        stopReconnectScanLocked()
    }

    private val userScanCallback = object : ScanCallback() {
        @SuppressLint("MissingPermission")
        override fun onScanResult(callbackType: Int, result: ScanResult) {
            val device = result.device ?: return
            val address = device.address ?: return
            val rawName = try {
                device.name ?: result.scanRecord?.deviceName
            } catch (_: SecurityException) {
                result.scanRecord?.deviceName
            }
            val serviceUuids = result.scanRecord?.serviceUuids.orEmpty()
            val hasSvc = serviceUuids.contains(ParcelUuid(WatchClockUuids.SERVICE))
            val resolvedName = rawName ?: if (hasSvc) "watch_clock (no name)" else return

            val entry = ScannedWatchDevice(
                address = address,
                name = resolvedName,
                rssi = result.rssi,
                hasWatchClockService = hasSvc,
                lastSeenMs = System.currentTimeMillis(),
            )
            lifecycleScope.launch {
                if (guard.state != BleConnectionState.SCANNING) return@launch
                discoveredMap[address] = entry
                val sorted = discoveredMap.values.sortedWith(
                    compareByDescending<ScannedWatchDevice> { it.hasWatchClockService }
                        .thenByDescending { it.name.contains("watch_clock", ignoreCase = true) }
                        .thenByDescending { it.rssi },
                )
                _snapshot.update { it.copy(scannedDevices = sorted) }
            }
        }

        override fun onScanFailed(errorCode: Int) {
            lifecycleScope.launch {
                guard.onScanStopped()
                syncStateFromGuard()
                setError("BLE scan failed (code=$errorCode)")
            }
        }
    }

    private fun resolveSessionIdForCallback(gatt: BluetoothGatt): Long? = synchronized(sessionByGatt) {
        sessionByGatt[gatt]
    }

    private val gattCallback = object : BluetoothGattCallback() {
        @SuppressLint("MissingPermission")
        override fun onConnectionStateChange(gatt: BluetoothGatt, status: Int, newState: Int) {
            val cbSessionId = resolveSessionIdForCallback(gatt)
            lifecycleScope.launch {
                // Signal graceful teardown wait if this GATT is being closed by user disconnect.
                if (newState == BluetoothProfile.STATE_DISCONNECTED) {
                    activeSession?.takeIf { it.gatt === gatt }?.disconnectedSignal?.complete(Unit)
                }

                // Strictly reject stale callbacks from old/closed GATT instances!
                val session = activeSession
                if (session == null || session.gatt !== gatt || cbSessionId == null || !guard.isCurrentSession(cbSessionId)) {
                    appendLog("[STALE] Bỏ qua onConnectionStateChange (sid=$cbSessionId, status=$status, newState=$newState)")
                    if (newState == BluetoothProfile.STATE_DISCONNECTED || status != BluetoothGatt.GATT_SUCCESS) {
                        closeGattSafely(gatt)
                        synchronized(sessionByGatt) { sessionByGatt.remove(gatt) }
                    }
                    return@launch
                }

                if (status != BluetoothGatt.GATT_SUCCESS || newState == BluetoothProfile.STATE_DISCONNECTED) {
                    val reason = "Mất/lỗi kết nối BLE (status=$status, newState=$newState)"
                    appendLog(reason)
                    handleSessionFailureLocked(session.id, reason)
                    return@launch
                }

                if (newState == BluetoothProfile.STATE_CONNECTED) {
                    if (!guard.onPhysicalConnected(session.id)) return@launch
                    connectTimeoutJob?.cancel()
                    connectTimeoutJob = null
                    syncStateFromGuard()
                    appendLog("GATT #${session.id} đã kết nối vật lý -> discoverServices")
                    launchGattSetupLocked(session)
                }
            }
        }

        override fun onServicesDiscovered(gatt: BluetoothGatt, status: Int) {
            val sid = resolveSessionIdForCallback(gatt)
            if (sid == null || !guard.isCurrentSession(sid)) return
            if (status == BluetoothGatt.GATT_SUCCESS) {
                opQueue.completeSuccess(Unit, sessionId = sid)
            } else {
                opQueue.completeFailure("discoverServices status=$status", sessionId = sid)
            }
        }

        override fun onMtuChanged(gatt: BluetoothGatt, mtu: Int, status: Int) {
            val sid = resolveSessionIdForCallback(gatt)
            if (sid == null || !guard.isCurrentSession(sid)) return
            val negotiated = status == BluetoothGatt.GATT_SUCCESS
            val info = MtuNegotiationInfo.fromMtu(mtu, negotiated = negotiated)
            lifecycleScope.launch {
                if (!guard.isCurrentSession(sid)) return@launch
                _snapshot.update { it.copy(mtu = info) }
                appendLog(
                    "ATT MTU (#$sid) = ${info.mtuBytes} B (payload=${info.attPayloadBytes} B, ${
                        if (info.requiresFragmentation) "FRAG" else "DIRECT"
                    }, status=$status)",
                )
            }
            opQueue.completeSuccess(info, sessionId = sid)
        }

        override fun onCharacteristicRead(
            gatt: BluetoothGatt,
            characteristic: BluetoothGattCharacteristic,
            value: ByteArray,
            status: Int,
        ) {
            val sid = resolveSessionIdForCallback(gatt)
            if (sid == null || !guard.isCurrentSession(sid)) return
            if (status == BluetoothGatt.GATT_SUCCESS) {
                opQueue.completeSuccess(value, sessionId = sid)
            } else {
                opQueue.completeFailure("readCharacteristic(${characteristic.uuid}) status=$status", sessionId = sid)
            }
        }

        @Deprecated("Required for API < 33")
        @Suppress("DEPRECATION")
        override fun onCharacteristicRead(
            gatt: BluetoothGatt,
            characteristic: BluetoothGattCharacteristic,
            status: Int,
        ) {
            if (Build.VERSION.SDK_INT < Build.VERSION_CODES.TIRAMISU) {
                val value = characteristic.value ?: ByteArray(0)
                onCharacteristicRead(gatt, characteristic, value, status)
            }
        }

        override fun onCharacteristicChanged(
            gatt: BluetoothGatt,
            characteristic: BluetoothGattCharacteristic,
            value: ByteArray,
        ) {
            val sid = resolveSessionIdForCallback(gatt)
            if (sid == null || !guard.isCurrentSession(sid)) return
            when (characteristic.uuid) {
                WatchClockUuids.STATUS -> {
                    val text = value.toString(Charsets.UTF_8)
                    lifecycleScope.launch {
                        if (guard.isCurrentSession(sid)) {
                            _snapshot.update { it.copy(watchStatusText = text) }
                        }
                    }
                }
                WatchClockUuids.CTRL -> _ctrlNotifications.tryEmit(value.copyOf())
                WatchClockUuids.STREAM -> _streamNotifications.tryEmit(value.copyOf())
            }
        }

        @Deprecated("Required for API < 33")
        @Suppress("DEPRECATION")
        override fun onCharacteristicChanged(
            gatt: BluetoothGatt,
            characteristic: BluetoothGattCharacteristic,
        ) {
            if (Build.VERSION.SDK_INT < Build.VERSION_CODES.TIRAMISU) {
                onCharacteristicChanged(gatt, characteristic, characteristic.value ?: ByteArray(0))
            }
        }

        override fun onCharacteristicWrite(
            gatt: BluetoothGatt,
            characteristic: BluetoothGattCharacteristic,
            status: Int,
        ) {
            val sid = resolveSessionIdForCallback(gatt)
            if (sid == null || !guard.isCurrentSession(sid)) return
            if (status == BluetoothGatt.GATT_SUCCESS) {
                opQueue.completeSuccess(Unit, sessionId = sid)
            } else {
                opQueue.completeFailure("writeCharacteristic(${characteristic.uuid}) status=$status", sessionId = sid)
            }
        }

        override fun onDescriptorWrite(
            gatt: BluetoothGatt,
            descriptor: BluetoothGattDescriptor,
            status: Int,
        ) {
            val sid = resolveSessionIdForCallback(gatt)
            if (sid == null || !guard.isCurrentSession(sid)) return
            if (status == BluetoothGatt.GATT_SUCCESS) {
                opQueue.completeSuccess(Unit, sessionId = sid)
            } else {
                opQueue.completeFailure("writeDescriptor(${descriptor.uuid}) status=$status", sessionId = sid)
            }
        }

        override fun onServiceChanged(gatt: BluetoothGatt) {
            val sid = resolveSessionIdForCallback(gatt)
            if (sid == null || !guard.isCurrentSession(sid)) return
            lifecycleScope.launch {
                if (guard.isCurrentSession(sid)) {
                    appendLog("GATT Service Changed (#$sid)")
                }
            }
        }
    }

    private fun refreshDeviceCache(gatt: BluetoothGatt): Boolean {
        return runCatching {
            val method = gatt.javaClass.getMethod("refresh")
            (method.invoke(gatt) as? Boolean) ?: false
        }.getOrDefault(false)
    }

    @SuppressLint("MissingPermission")
    private fun launchGattSetupLocked(session: GattSession) {
        val sid = session.id
        val gatt = session.gatt ?: return
        setupJob?.cancel()
        setupJob = ioScope.launch {
            try {
                // Clear stale Android Fluoride GATT cache before discovery so mode switches
                // (Collect <-> Inference on the same MAC) never use outdated attribute handles.
                val cacheCleared = refreshDeviceCache(gatt)
                if (cacheCleared) {
                    delay(120L)
                }

                // 1. Discover GATT services sequentially (with 1 cache-refresh retry if missing).
                opQueue.execute<Unit>("discoverServices", sessionId = sid) {
                    gatt.discoverServices()
                }

                var service = gatt.getService(WatchClockUuids.SERVICE)
                if (service == null) {
                    val seen = gatt.services.joinToString(", ") { it.uuid.toString().takeLast(8) }
                    withContext(lifecycleDispatcher) {
                        if (guard.isCurrentSession(sid)) {
                            appendLog("discoverServices(#$sid) chưa thấy ...abcdef0 (seen=[${seen.ifEmpty { "empty" }}]) -> refresh cache")
                        }
                    }
                    refreshDeviceCache(gatt)
                    delay(350L)
                    opQueue.execute<Unit>("discoverServicesRetry", sessionId = sid) {
                        gatt.discoverServices()
                    }
                    service = gatt.getService(WatchClockUuids.SERVICE)
                }
                if (service == null) {
                    val seenAfter = gatt.services.joinToString(", ") { it.uuid.toString().takeLast(8) }
                    throw GattIncompatibleException(
                        "Không tìm thấy watch_clock service (...abcdef0). Services thấy: [${seenAfter.ifEmpty { "trống" }}]",
                    )
                }

                val cCtrl = service.getCharacteristic(WatchClockUuids.CTRL)
                val cStream = service.getCharacteristic(WatchClockUuids.STREAM)
                val cStatus = service.getCharacteristic(WatchClockUuids.STATUS)

                val initialEndpoints = GattEndpointSnapshot(
                    serviceDiscovered = true,
                    ctrl = inspectCharacteristic(cCtrl),
                    stream = inspectCharacteristic(cStream),
                    status = inspectCharacteristic(cStatus),
                )

                withContext(lifecycleDispatcher) {
                    if (!guard.isCurrentSession(sid)) return@withContext
                    session.ctrlChar = cCtrl
                    session.streamChar = cStream
                    session.statusChar = cStatus
                    _snapshot.update { it.copy(endpoints = initialEndpoints) }
                    appendLog(
                        "GATT (#$sid) OK: CTRL=${initialEndpoints.ctrl.present} STREAM=${initialEndpoints.stream.present} STATUS=${initialEndpoints.status.present}",
                    )
                }

                if (!initialEndpoints.ctrl.present || !initialEndpoints.ctrl.hasCccd ||
                    !initialEndpoints.ctrl.supportsWrite || !initialEndpoints.ctrl.supportsNotify ||
                    !initialEndpoints.status.present || !initialEndpoints.status.hasCccd ||
                    !initialEndpoints.status.supportsRead || !initialEndpoints.status.supportsNotify
                ) {
                    throw GattIncompatibleException(
                        "GATT không tương thích: thiếu CTRL/STATUS hoặc CCCD (CTRL=${initialEndpoints.ctrl.present}, STATUS=${initialEndpoints.status.present})",
                    )
                }

                // 2. Request preferred MTU dynamically (never assume 247 succeeds).
                try {
                    opQueue.execute<MtuNegotiationInfo>(
                        "requestMtu(${WatchClockUuids.PREFERRED_ATT_MTU})",
                        sessionId = sid,
                    ) {
                        gatt.requestMtu(WatchClockUuids.PREFERRED_ATT_MTU)
                    }
                } catch (mtuErr: Throwable) {
                    withContext(lifecycleDispatcher) {
                        if (guard.isCurrentSession(sid) && !_snapshot.value.mtu.negotiated) {
                            _snapshot.update {
                                it.copy(
                                    mtu = MtuNegotiationInfo.fromMtu(
                                        WatchClockUuids.DEFAULT_ATT_MTU,
                                        negotiated = false,
                                    ),
                                )
                            }
                            appendLog("requestMtu fallback (#$sid): ${mtuErr.message}")
                        }
                    }
                }

                // 3. Read initial STATUS text & subscribe CCCD sequentially on STATUS, CTRL, and optional STREAM.
                var endpointsProgress = initialEndpoints
                var statusTextSnapshot: String? = null
                if (cStatus != null && endpointsProgress.status.supportsRead) {
                    val statusBytes = opQueue.execute<ByteArray>("readStatus", sessionId = sid) {
                        gatt.readCharacteristic(cStatus)
                    }
                    val text = statusBytes.toString(Charsets.UTF_8)
                    statusTextSnapshot = text
                    withContext(lifecycleDispatcher) {
                        if (guard.isCurrentSession(sid)) {
                            _snapshot.update { it.copy(watchStatusText = text) }
                            appendLog("STATUS (#$sid): $text")
                        }
                    }
                }

                if (cStatus != null && endpointsProgress.status.supportsNotify && endpointsProgress.status.hasCccd) {
                    enableNotificationsSequential(gatt, cStatus, sid)
                    endpointsProgress = endpointsProgress.copy(
                        status = endpointsProgress.status.copy(cccdSubscribed = true),
                    )
                    updateEndpointsIfCurrent(sid, endpointsProgress)
                }

                if (cCtrl != null && endpointsProgress.ctrl.supportsNotify && endpointsProgress.ctrl.hasCccd) {
                    enableNotificationsSequential(gatt, cCtrl, sid)
                    endpointsProgress = endpointsProgress.copy(
                        ctrl = endpointsProgress.ctrl.copy(cccdSubscribed = true),
                    )
                    updateEndpointsIfCurrent(sid, endpointsProgress)
                }

                if (cStream != null && endpointsProgress.stream.supportsNotify && endpointsProgress.stream.hasCccd) {
                    enableNotificationsSequential(gatt, cStream, sid)
                    endpointsProgress = endpointsProgress.copy(
                        stream = endpointsProgress.stream.copy(cccdSubscribed = true),
                    )
                    updateEndpointsIfCurrent(sid, endpointsProgress)
                }

                val hasRawStream = endpointsProgress.isRawStreamReady
                val fwMode = when {
                    hasRawStream -> WatchFirmwareMode.COLLECT
                    statusTextSnapshot?.contains("MODE=COLLECT", ignoreCase = true) == true && hasRawStream ->
                        WatchFirmwareMode.COLLECT
                    else -> WatchFirmwareMode.INFERENCE
                }
                val capabilities = FirmwareCapabilities(
                    mode = fwMode,
                    supportsCtrl = endpointsProgress.ctrl.cccdSubscribed && endpointsProgress.ctrl.supportsWrite,
                    supportsStatus = endpointsProgress.status.cccdSubscribed && endpointsProgress.status.supportsRead,
                    supportsRawStream = hasRawStream,
                )
                endpointsProgress = endpointsProgress.copy(capabilities = capabilities)
                updateEndpointsIfCurrent(sid, endpointsProgress)

                // Probe CTRL bidirectional GET_INFO non-fatally to verify CTRL Write+Notify in both modes.
                if (cCtrl != null && capabilities.supportsCtrl) {
                    runCatching {
                        val getInfoCmd = com.watchclock.app.protocol.WatchClockProtocol.encodeCtrlCmd(
                            com.watchclock.app.protocol.CtrlOpcode.GET_INFO,
                        )
                        val metaDeferred = CompletableDeferred<com.watchclock.app.protocol.SessionMetaPacket>()
                        val metaListenJob = ioScope.launch {
                            _ctrlNotifications.collect { payload ->
                                runCatching {
                                    com.watchclock.app.protocol.WatchClockProtocol.decodeCtrlResponse(payload)
                                }.onSuccess { rsp ->
                                    if (rsp is com.watchclock.app.protocol.SessionMetaPacket) {
                                        metaDeferred.complete(rsp)
                                    }
                                }
                            }
                        }
                        try {
                            opQueue.execute<Unit>("ctrlGetInfo", sessionId = sid) {
                                if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.TIRAMISU) {
                                    gatt.writeCharacteristic(
                                        cCtrl,
                                        getInfoCmd,
                                        BluetoothGattCharacteristic.WRITE_TYPE_DEFAULT,
                                    ) == android.bluetooth.BluetoothStatusCodes.SUCCESS
                                } else {
                                    @Suppress("DEPRECATION")
                                    cCtrl.writeType = BluetoothGattCharacteristic.WRITE_TYPE_DEFAULT
                                    @Suppress("DEPRECATION")
                                    cCtrl.value = getInfoCmd
                                    @Suppress("DEPRECATION")
                                    gatt.writeCharacteristic(cCtrl)
                                }
                            }
                            val meta = withTimeoutOrNull(1_500L) { metaDeferred.await() }
                            if (meta != null) {
                                withContext(lifecycleDispatcher) {
                                    if (guard.isCurrentSession(sid)) {
                                        appendLog(
                                            "GET_INFO (#$sid): ${meta.odrHz}Hz ±${meta.accelRangeG}g ±${meta.gyroRangeDps}dps ring=${meta.ringCapacityBatches} mtu=${meta.effectiveMtu}",
                                        )
                                    }
                                }
                            }
                        } finally {
                            metaListenJob.cancel()
                        }
                    }
                }

                withContext(lifecycleDispatcher) {
                    if (!guard.isCurrentSession(sid)) return@withContext
                    if (!endpointsProgress.allCoreEndpointsReady) {
                        handleSessionFailureLocked(
                            sid,
                            "Thiếu characteristic hoặc CCCD bắt buộc (CTRL/STATUS)",
                            suppressAutoReconnect = true,
                        )
                        return@withContext
                    }
                    if (!guard.onSetupReady(sid)) return@withContext
                    val nowMs = SystemClock.elapsedRealtime()
                    val connectMs = nowMs - connectStartedElapsedMs
                    val recMs = recoveryStartedElapsedMs?.let { nowMs - it }
                    recoveryStartedElapsedMs = null

                    _snapshot.update {
                        it.copy(
                            connectionState = BleConnectionState.READY,
                            reconnectAttempt = 0,
                            lastRecoveryTimeMs = recMs ?: connectMs,
                            lastError = null,
                        )
                    }
                    val modeTag = fwMode.label
                    val epSummary = if (hasRawStream) "CTRL/STATUS/STREAM OK" else "CTRL/STATUS OK, STREAM=tắt"
                    appendLog(
                        if (recMs != null) {
                            "READY (#$sid) [$modeTag] — Phục hồi sau ${recMs}ms ($epSummary)"
                        } else {
                            "READY (#$sid) [$modeTag] — Sẵn sàng sau ${connectMs}ms ($epSummary)"
                        },
                    )
                }
            } catch (_: CancellationException) {
                // Normal cancellation when disconnecting or replacing GATT session.
            } catch (t: Throwable) {
                val incompatible = t is GattIncompatibleException
                lifecycleScope.launch {
                    if (guard.isCurrentSession(sid)) {
                        val msg = "Thiết lập GATT (#$sid) lỗi: ${t.message}"
                        appendLog(msg)
                        handleSessionFailureLocked(
                            sid,
                            msg,
                            suppressAutoReconnect = incompatible,
                        )
                    }
                }
            }
        }
    }

    private suspend fun updateEndpointsIfCurrent(sid: Long, endpoints: GattEndpointSnapshot) {
        withContext(lifecycleDispatcher) {
            if (guard.isCurrentSession(sid)) {
                _snapshot.update { it.copy(endpoints = endpoints) }
            }
        }
    }

    @SuppressLint("MissingPermission")
    private suspend fun enableNotificationsSequential(
        gatt: BluetoothGatt,
        characteristic: BluetoothGattCharacteristic,
        sessionId: Long,
    ) {
        val cccd = characteristic.getDescriptor(WatchClockUuids.CCCD)
            ?: throw IllegalStateException("CCCD missing on ${characteristic.uuid}")
        if (!gatt.setCharacteristicNotification(characteristic, true)) {
            throw IllegalStateException("setCharacteristicNotification failed")
        }
        opQueue.execute<Unit>("enableNotify(${characteristic.uuid})", sessionId = sessionId) {
            if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.TIRAMISU) {
                gatt.writeDescriptor(
                    cccd,
                    BluetoothGattDescriptor.ENABLE_NOTIFICATION_VALUE,
                ) == android.bluetooth.BluetoothStatusCodes.SUCCESS
            } else {
                @Suppress("DEPRECATION")
                cccd.value = BluetoothGattDescriptor.ENABLE_NOTIFICATION_VALUE
                @Suppress("DEPRECATION")
                gatt.writeDescriptor(cccd)
            }
        }
    }

    private fun inspectCharacteristic(ch: BluetoothGattCharacteristic?): CharacteristicStatus {
        if (ch == null) return CharacteristicStatus()
        val props = ch.properties
        val hasCccd = ch.getDescriptor(WatchClockUuids.CCCD) != null
        return CharacteristicStatus(
            present = true,
            hasCccd = hasCccd,
            supportsRead = (props and BluetoothGattCharacteristic.PROPERTY_READ) != 0,
            supportsWrite = (props and (BluetoothGattCharacteristic.PROPERTY_WRITE or BluetoothGattCharacteristic.PROPERTY_WRITE_NO_RESPONSE)) != 0,
            supportsNotify = (props and BluetoothGattCharacteristic.PROPERTY_NOTIFY) != 0,
        )
    }

    private fun syncStateFromGuard() {
        _snapshot.update { it.copy(connectionState = guard.state) }
    }

    private fun setError(message: String) {
        Log.e(LOG_TAG, message)
        _snapshot.update { it.copy(lastError = message) }
    }

    private fun appendLog(message: String) {
        Log.w(LOG_TAG, message)
        val ts = timeFmt.format(Date())
        val line = "[$ts] $message"
        _snapshot.update { current ->
            val updated = (listOf(line) + current.eventLogs).take(40)
            current.copy(eventLogs = updated)
        }
    }

    private companion object {
        const val LOG_TAG = "WatchClockBLE"
        const val GATT_OP_TIMEOUT_MS = 6_000L
        const val CONNECT_TIMEOUT_MS = 10_000L
        const val DISCONNECT_CLOSE_WAIT_MS = 500L
        const val RECONNECT_SCAN_WINDOW_MS = 10_000L
    }
}
