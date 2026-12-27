package com.watchclock.app.ui

import android.app.Application
import androidx.lifecycle.AndroidViewModel
import androidx.lifecycle.viewModelScope
import com.watchclock.app.WatchClockApplication
import com.watchclock.app.ble.AppMode
import com.watchclock.app.ble.BleConnectionManager
import com.watchclock.app.ble.BleConnectionState
import com.watchclock.app.ble.BlePermissionHelper
import com.watchclock.app.ble.BleSnapshot
import com.watchclock.app.protocol.ImuSampleRaw
import com.watchclock.app.protocol.LabelId
import com.watchclock.app.protocol.SessionMetaPacket
import com.watchclock.app.protocol.StopSummaryPacket
import com.watchclock.app.protocol.StreamIntegrityTracker
import com.watchclock.app.protocol.StreamReassembler
import com.watchclock.app.protocol.WatchClockProtocol
import com.watchclock.app.recording.RecordingSessionController
import com.watchclock.app.recording.RecordingSnapshot
import com.watchclock.app.recording.RecordingState
import com.watchclock.app.storage.CollectorFormDefaults
import com.watchclock.app.storage.CollectorPreferences
import com.watchclock.app.storage.GroundTruthUpdate
import com.watchclock.app.storage.LaptopSyncClient
import com.watchclock.app.storage.SessionExportCapability
import com.watchclock.app.storage.SessionExportFormat
import com.watchclock.app.storage.SessionExportPort
import com.watchclock.app.storage.SessionStorageRepository
import com.watchclock.app.storage.StoredSessionDetail
import com.watchclock.app.storage.StoredSessionSummary
import com.watchclock.app.storage.ThemePreference
import java.io.File
import kotlinx.coroutines.Dispatchers
import kotlinx.coroutines.Job
import kotlinx.coroutines.delay
import kotlinx.coroutines.flow.MutableStateFlow
import kotlinx.coroutines.flow.StateFlow
import kotlinx.coroutines.flow.asStateFlow
import kotlinx.coroutines.launch
import kotlinx.coroutines.withContext
import kotlinx.coroutines.withTimeoutOrNull
import java.util.Locale

data class ProtocolProbeState(
    val running: Boolean = false,
    val summary: String? = null,
)

enum class AppTab(val title: String) {
    DEVICE("Thiết bị"),
    COLLECTOR("Thu dữ liệu"),
    HISTORY("Lịch sử"),
}

class MainViewModel(application: Application) : AndroidViewModel(application) {
    private val app = application as WatchClockApplication
    private val bleManager: BleConnectionManager = app.bleConnectionManager
    private val recordingController: RecordingSessionController = app.recordingController
    private val repository: SessionStorageRepository = app.recordingRepository
    private val preferences: CollectorPreferences = app.collectorPreferences
    private val exportPort: SessionExportPort = app.sessionExportPort

    val bleState: StateFlow<BleSnapshot> = bleManager.snapshot
    val recordingState: StateFlow<RecordingSnapshot> = recordingController.snapshot

    private val _notificationGranted = MutableStateFlow(
        BlePermissionHelper.hasNotificationPermission(application),
    )
    val notificationGranted: StateFlow<Boolean> = _notificationGranted.asStateFlow()

    private val _selectedTab = MutableStateFlow(AppTab.DEVICE)
    val selectedTab: StateFlow<AppTab> = _selectedTab.asStateFlow()

    private val _appMode = MutableStateFlow(AppMode.RESEARCH)
    val appMode: StateFlow<AppMode> = _appMode.asStateFlow()

    private val _formDefaults = MutableStateFlow(preferences.load())
    val formDefaults: StateFlow<CollectorFormDefaults> = _formDefaults.asStateFlow()

    private val _nextTrialId = MutableStateFlow(1)
    val nextTrialId: StateFlow<Int> = _nextTrialId.asStateFlow()

    private val _countdownRemainingSec = MutableStateFlow<Int?>(null)
    val countdownRemainingSec: StateFlow<Int?> = _countdownRemainingSec.asStateFlow()

    private val _historySessions = MutableStateFlow<List<StoredSessionSummary>>(emptyList())
    val historySessions: StateFlow<List<StoredSessionSummary>> = _historySessions.asStateFlow()

    private val _selectedDetail = MutableStateFlow<StoredSessionDetail?>(null)
    val selectedDetail: StateFlow<StoredSessionDetail?> = _selectedDetail.asStateFlow()

    private val _statusFeedback = MutableStateFlow<String?>(null)
    val statusFeedback: StateFlow<String?> = _statusFeedback.asStateFlow()

    private val _probeState = MutableStateFlow(ProtocolProbeState())
    val probeState: StateFlow<ProtocolProbeState> = _probeState.asStateFlow()

    val csvExportCapability: SessionExportCapability = exportPort.capability(SessionExportFormat.CSV)

    private var countdownJob: Job? = null
    private var nextProbeSid = 100

    init {
        recordingController.setChartEnabled(_formDefaults.value.chartEnabled)
        refreshHistoryAndTrialId()
        viewModelScope.launch {
            var lastCompletedUuid: String? = null
            recordingState.collect { snap ->
                val doneUuid = snap.lastCompleted?.sessionUuid
                if (doneUuid != null && doneUuid != lastCompletedUuid) {
                    lastCompletedUuid = doneUuid
                    refreshHistoryAndTrialId()
                }
            }
        }
    }

    fun selectTab(tab: AppTab) {
        _selectedTab.value = tab
        if (tab == AppTab.HISTORY || tab == AppTab.COLLECTOR) {
            refreshHistoryAndTrialId()
        }
    }

    fun refreshPermissionsAndAdapter() {
        bleManager.refreshAdapterAndPermissions()
        _notificationGranted.value = BlePermissionHelper.hasNotificationPermission(app)
    }

    fun startScan() = bleManager.startScan()
    fun stopScan() = bleManager.stopScan()
    fun connect(address: String, name: String) = bleManager.connect(address, name)
    fun disconnect() = bleManager.disconnect()
    fun reconnectLast() = bleManager.reconnectLast()
    fun refreshStatus() = bleManager.readWatchStatus()
    fun setAutoReconnect(enabled: Boolean) = bleManager.setAutoReconnect(enabled)

    fun toggleAppMode() {
        _appMode.value = if (_appMode.value == AppMode.RESEARCH) AppMode.USER else AppMode.RESEARCH
    }

    fun cycleThemePreference() {
        val entries = ThemePreference.entries
        val next = entries[(entries.indexOf(_formDefaults.value.themePreference) + 1) % entries.size]
        updateFormDefaults { it.copy(themePreference = next) }
    }

    fun updateFormDefaults(transform: (CollectorFormDefaults) -> CollectorFormDefaults) {
        val updated = transform(_formDefaults.value).normalized()
        _formDefaults.value = updated
        preferences.save(updated)
        recordingController.setChartEnabled(updated.chartEnabled)
    }

    fun startRecordingWithCountdown(
        onTickCue: (audio: Boolean, haptic: Boolean) -> Unit,
        onStartCue: (audio: Boolean, haptic: Boolean) -> Unit,
    ) {
        if (_countdownRemainingSec.value != null || recordingState.value.state != RecordingState.IDLE) return
        if (bleState.value.connectionState != BleConnectionState.READY ||
            !bleState.value.endpoints.capabilities.supportsRawStream
        ) return

        val defaults = _formDefaults.value
        val sec = defaults.countdownSec.coerceIn(0, 15)
        if (sec == 0) {
            onStartCue(defaults.countdownAudioEnabled, defaults.countdownHapticEnabled)
            viewModelScope.launch {
                recordingController.startRecording(defaults.toFreshRecordConfig())
            }
            return
        }

        countdownJob?.cancel()
        countdownJob = viewModelScope.launch {
            for (remaining in sec downTo 1) {
                if (bleState.value.connectionState != BleConnectionState.READY) {
                    _countdownRemainingSec.value = null
                    return@launch
                }
                _countdownRemainingSec.value = remaining
                onTickCue(defaults.countdownAudioEnabled, defaults.countdownHapticEnabled)
                delay(1_000L)
            }
            _countdownRemainingSec.value = null
            onStartCue(defaults.countdownAudioEnabled, defaults.countdownHapticEnabled)
            // Always construct fresh config with nulled Ground Truth before starting
            val freshConfig = _formDefaults.value.toFreshRecordConfig()
            recordingController.startRecording(freshConfig)
        }
    }

    fun cancelCountdown() {
        countdownJob?.cancel()
        countdownJob = null
        _countdownRemainingSec.value = null
    }

    fun stopRecording() {
        viewModelScope.launch {
            recordingController.stopRecording(
                userRequested = true,
                stopReason = RecordingSessionController.STOP_REASON_USER_APP,
            )
        }
    }

    fun markEvent() {
        viewModelScope.launch {
            recordingController.markEvent()
        }
    }

    fun dismissRecoveredSessions() = recordingController.dismissRecoveredSessions()

    fun refreshHistoryAndTrialId() {
        viewModelScope.launch {
            val (nextTid, sessions) = withContext(Dispatchers.IO) {
                repository.nextTrialId() to repository.listSessions()
            }
            _nextTrialId.value = nextTid
            _historySessions.value = sessions
        }
    }

    fun openSessionDetail(metaPath: String) {
        viewModelScope.launch {
            val detail = withContext(Dispatchers.IO) { repository.loadSessionDetail(metaPath) }
            _selectedDetail.value = detail
        }
    }

    fun closeSessionDetail() {
        _selectedDetail.value = null
    }

    fun saveGroundTruth(metaPath: String, update: GroundTruthUpdate) {
        viewModelScope.launch {
            val res = withContext(Dispatchers.IO) { repository.updateGroundTruth(metaPath, update) }
            res.onSuccess {
                _selectedDetail.value = withContext(Dispatchers.IO) { repository.loadSessionDetail(metaPath) }
                refreshHistoryAndTrialId()
                _statusFeedback.value = "Đã lưu Ground Truth"
            }.onFailure { err ->
                _statusFeedback.value = "Lỗi lưu Ground Truth: ${err.message}"
            }
        }
    }

    fun triggerExport(metaPath: String) {
        viewModelScope.launch {
            val res = withContext(Dispatchers.IO) {
                exportPort.exportSession(metaPath, SessionExportFormat.CSV)
            }
            _statusFeedback.value = res.fold(
                onSuccess = { path -> "Đã xuất CSV: ${File(path).name}" },
                onFailure = { err -> "Lỗi xuất CSV: ${err.message}" },
            )
        }
    }

    fun triggerBundleExport(metaPath: String) {
        viewModelScope.launch {
            val res = withContext(Dispatchers.IO) {
                exportPort.exportSession(metaPath, SessionExportFormat.BUNDLE_ZIP)
            }
            _statusFeedback.value = res.fold(
                onSuccess = { path -> "Đã đóng gói ZIP: ${File(path).name}" },
                onFailure = { err -> "Lỗi đóng gói ZIP: ${err.message}" },
            )
        }
    }

    fun syncSessionToLaptop(metaPath: String, baseUrl: String, pin: String) {
        updateFormDefaults { it.copy(laptopSyncUrl = baseUrl, laptopSyncPin = pin) }
        viewModelScope.launch {
            _statusFeedback.value = "Đang đóng gói & đồng bộ về laptop..."
            val outcome = withContext(Dispatchers.IO) {
                val bundleRes = exportPort.exportSession(metaPath, SessionExportFormat.BUNDLE_ZIP)
                bundleRes.fold(
                    onSuccess = { path -> LaptopSyncClient.uploadBundle(File(path), baseUrl, pin) },
                    onFailure = { err -> Result.failure(err) },
                )
            }
            _statusFeedback.value = outcome.fold(
                onSuccess = { status ->
                    when (status) {
                        "imported" -> "Đã đồng bộ phiên mới về laptop"
                        "updated_ground_truth" -> "Đã cập nhật Ground Truth lên laptop"
                        else -> "Phiên đã tồn tại trên laptop ($status)"
                    }
                },
                onFailure = { err -> "Lỗi đồng bộ: ${err.message}" },
            )
        }
    }

    fun syncAllToLaptop(baseUrl: String, pin: String) {
        updateFormDefaults { it.copy(laptopSyncUrl = baseUrl, laptopSyncPin = pin) }
        viewModelScope.launch {
            val items = _historySessions.value.filter { it.signalQuality != "IN_PROGRESS" }
            if (items.isEmpty()) {
                _statusFeedback.value = "Không có phiên hoàn tất để đồng bộ"
                return@launch
            }
            _statusFeedback.value = "Đang đồng bộ ${items.size} phiên về laptop..."
            val summaryText = withContext(Dispatchers.IO) {
                var imported = 0
                var updated = 0
                var skipped = 0
                var failed = 0
                var lastErr = ""
                for (item in items) {
                    val res = exportPort.exportSession(item.metaPath, SessionExportFormat.BUNDLE_ZIP).fold(
                        onSuccess = { p -> LaptopSyncClient.uploadBundle(File(p), baseUrl, pin) },
                        onFailure = { err -> Result.failure(err) },
                    )
                    res.onSuccess { st ->
                        when (st) {
                            "imported" -> imported++
                            "updated_ground_truth" -> updated++
                            else -> skipped++
                        }
                    }.onFailure { err ->
                        failed++
                        lastErr = err.message ?: "Lỗi không rõ"
                    }
                }
                if (failed > 0) {
                    "Đồng bộ xong: $imported mới, $updated cập nhật GT, $skipped trùng, $failed lỗi ($lastErr)"
                } else {
                    "Đồng bộ xong: $imported mới, $updated cập nhật GT, $skipped đã có"
                }
            }
            _statusFeedback.value = summaryText
        }
    }

    fun clearStatusFeedback() {
        _statusFeedback.value = null
    }

    fun runProtocolProbe2s() {
        if (_probeState.value.running || bleState.value.connectionState != BleConnectionState.READY) return
        val sid = nextProbeSid++
        if (nextProbeSid > 65000) nextProbeSid = 100

        viewModelScope.launch {
            _probeState.value = ProtocolProbeState(running = true, summary = "Đang kiểm tra gói BLE 2s (sid=$sid)...")
            val mtu = bleState.value.mtu.mtuBytes
            val reassembler = StreamReassembler().apply {
                updateEffectiveMtu(mtu)
                onSessionChanged(sid)
            }
            val tracker = StreamIntegrityTracker(expectedSessionId = sid)

            var sessionMeta: SessionMetaPacket? = null
            var stopSummary: StopSummaryPacket? = null
            var firstSample: ImuSampleRaw? = null

            val ctrlJob = launch {
                bleManager.ctrlNotifications.collect { bytes ->
                    runCatching { WatchClockProtocol.decodeCtrlResponse(bytes) }.onSuccess { rsp ->
                        when (rsp) {
                            is SessionMetaPacket -> if (rsp.sessionId == sid) {
                                sessionMeta = rsp
                                tracker.applySessionMeta(rsp)
                            }
                            is StopSummaryPacket -> if (rsp.sessionId == sid) {
                                stopSummary = rsp
                            }
                            else -> Unit
                        }
                    }
                }
            }

            val streamJob = launch {
                bleManager.streamNotifications.collect { payload ->
                    val rawPkt = reassembler.feed(payload) ?: return@collect
                    runCatching {
                        WatchClockProtocol.decodeBatchPacket(rawPkt, expectedSessionId = sid)
                    }.onSuccess { pkt ->
                        if (tracker.observeBatch(pkt) && firstSample == null && pkt.samples.isNotEmpty()) {
                            firstSample = pkt.samples[0]
                        }
                    }.onFailure {
                        tracker.recordMalformedPacket()
                    }
                }
            }

            try {
                bleManager.writeCtrlCommand(
                    WatchClockProtocol.encodeStartSession(sid, LabelId.UNLABELED_IDLE),
                ).getOrThrow()

                delay(2_000L)

                bleManager.writeCtrlCommand(
                    WatchClockProtocol.encodeStopSession(sid),
                ).getOrThrow()

                withTimeoutOrNull(3_000L) {
                    while (stopSummary == null) {
                        delay(50L)
                    }
                }
                delay(100L)

                val snap = tracker.snapshot()
                val meta = sessionMeta
                val sum = stopSummary
                val sampleStr = firstSample?.let { s ->
                    if (meta != null && meta.accelLsbPerG > 0 && meta.gyroLsbPer1000Dps > 0L) {
                        String.format(
                            Locale.US,
                            "az=%.3fg gz=%.1fdps",
                            s.azG(meta.accelLsbPerG),
                            s.gzDps(meta.gyroLsbPer1000Dps),
                        )
                    } else {
                        "raw=(${s.ax},${s.ay},${s.az})"
                    }
                } ?: "no-sample"

                val line = buildString {
                    append("Probe sid=$sid pkts=${snap.packetsReceived}(frag=${reassembler.fragmentedPackets},err=${reassembler.reassemblyErrors}) ")
                    append("rx=${snap.uniqueSamplesReceived}/${sum?.totalSamplesGenerated ?: "?"} ")
                    append("miss=${snap.missingSampleCount} ts_inv=${snap.timestampInvalidSamples} $sampleStr")
                }
                bleManager.logDiagnostic(line)
                _probeState.value = ProtocolProbeState(running = false, summary = line)
            } catch (t: Throwable) {
                val err = "Lỗi probe BLE: ${t.message}"
                bleManager.logDiagnostic(err)
                _probeState.value = ProtocolProbeState(running = false, summary = err)
            } finally {
                ctrlJob.cancel()
                streamJob.cancel()
            }
        }
    }
}
