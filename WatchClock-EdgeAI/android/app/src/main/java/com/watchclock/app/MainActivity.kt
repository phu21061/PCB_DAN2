package com.watchclock.app

import android.media.AudioManager
import android.media.ToneGenerator
import android.os.Bundle
import androidx.activity.ComponentActivity
import androidx.activity.compose.rememberLauncherForActivityResult
import androidx.activity.compose.setContent
import androidx.activity.result.contract.ActivityResultContracts
import androidx.activity.viewModels
import androidx.compose.foundation.clickable
import androidx.compose.foundation.layout.Arrangement
import androidx.compose.foundation.layout.Box
import androidx.compose.foundation.layout.Row
import androidx.compose.foundation.layout.fillMaxSize
import androidx.compose.foundation.layout.padding
import androidx.compose.material3.ExperimentalMaterial3Api
import androidx.compose.material3.MaterialTheme
import androidx.compose.material3.NavigationBar
import androidx.compose.material3.NavigationBarItem
import androidx.compose.material3.Scaffold
import androidx.compose.material3.SnackbarHost
import androidx.compose.material3.SnackbarHostState
import androidx.compose.material3.Text
import androidx.compose.material3.TextButton
import androidx.compose.material3.TopAppBar
import androidx.compose.runtime.LaunchedEffect
import androidx.compose.runtime.collectAsState
import androidx.compose.runtime.getValue
import androidx.compose.runtime.remember
import androidx.compose.ui.Alignment
import androidx.compose.ui.Modifier
import androidx.compose.ui.hapticfeedback.HapticFeedbackType
import androidx.compose.ui.platform.LocalHapticFeedback
import androidx.compose.ui.text.font.FontWeight
import androidx.compose.ui.unit.dp
import com.watchclock.app.ble.BleConnectionState
import com.watchclock.app.ble.BlePermissionHelper
import com.watchclock.app.recording.RecordingState
import com.watchclock.app.ui.AppTab
import com.watchclock.app.ui.CollectorScreen
import com.watchclock.app.ui.DeviceScreen
import com.watchclock.app.ui.HistoryScreen
import com.watchclock.app.ui.MainViewModel
import com.watchclock.app.ui.StatusBadge
import com.watchclock.app.ui.StatusColors
import com.watchclock.app.ui.WatchClockTheme

class MainActivity : ComponentActivity() {
    private val viewModel: MainViewModel by viewModels()
    private val toneGenerator: ToneGenerator? by lazy {
        runCatching { ToneGenerator(AudioManager.STREAM_NOTIFICATION, 75) }.getOrNull()
    }

    @OptIn(ExperimentalMaterial3Api::class)
    override fun onCreate(savedInstanceState: Bundle?) {
        super.onCreate(savedInstanceState)
        setContent {
            val formDefaults by viewModel.formDefaults.collectAsState()
            val bleState by viewModel.bleState.collectAsState()
            val recordingState by viewModel.recordingState.collectAsState()
            val notificationGranted by viewModel.notificationGranted.collectAsState()
            val selectedTab by viewModel.selectedTab.collectAsState()
            val appMode by viewModel.appMode.collectAsState()
            val nextTrialId by viewModel.nextTrialId.collectAsState()
            val countdownSec by viewModel.countdownRemainingSec.collectAsState()
            val historySessions by viewModel.historySessions.collectAsState()
            val selectedDetail by viewModel.selectedDetail.collectAsState()
            val statusFeedback by viewModel.statusFeedback.collectAsState()
            val probeState by viewModel.probeState.collectAsState()

            val haptics = LocalHapticFeedback.current
            val snackbarHostState = remember { SnackbarHostState() }

            val permissionLauncher = rememberLauncherForActivityResult(
                contract = ActivityResultContracts.RequestMultiplePermissions(),
            ) {
                viewModel.refreshPermissionsAndAdapter()
            }

            LaunchedEffect(Unit) {
                viewModel.refreshPermissionsAndAdapter()
            }

            LaunchedEffect(statusFeedback) {
                val msg = statusFeedback
                if (!msg.isNullOrBlank()) {
                    snackbarHostState.showSnackbar(msg)
                    viewModel.clearStatusFeedback()
                }
            }

            WatchClockTheme(preference = formDefaults.themePreference) {
                Scaffold(
                    snackbarHost = { SnackbarHost(snackbarHostState) },
                    topBar = {
                        TopAppBar(
                            title = {
                                Text(
                                    text = if (recordingState.state != RecordingState.IDLE) {
                                        "watch_clock · REC"
                                    } else {
                                        "watch_clock"
                                    },
                                    fontWeight = FontWeight.Bold,
                                )
                            },
                            actions = {
                                Row(
                                    verticalAlignment = Alignment.CenterVertically,
                                    horizontalArrangement = Arrangement.spacedBy(4.dp),
                                    modifier = Modifier.padding(end = 8.dp),
                                ) {
                                    TextButton(onClick = viewModel::cycleThemePreference) {
                                        Text(
                                            when (formDefaults.themePreference.name) {
                                                "LIGHT" -> "Sáng"
                                                "DARK" -> "Tối"
                                                else -> "Hệ thống"
                                            },
                                            style = MaterialTheme.typography.labelMedium,
                                        )
                                    }
                                    Box(modifier = Modifier.clickable { viewModel.selectTab(AppTab.DEVICE) }) {
                                        StatusBadge(
                                            label = bleState.connectionState.name,
                                            color = when (bleState.connectionState) {
                                                BleConnectionState.READY -> StatusColors.PassGreen
                                                BleConnectionState.RECONNECTING -> StatusColors.WarningAmber
                                                BleConnectionState.DISCONNECTED -> MaterialTheme.colorScheme.outline
                                                else -> MaterialTheme.colorScheme.primary
                                            },
                                        )
                                    }
                                }
                            },
                        )
                    },
                    bottomBar = {
                        NavigationBar {
                            AppTab.entries.forEach { tab ->
                                NavigationBarItem(
                                    selected = selectedTab == tab,
                                    onClick = { viewModel.selectTab(tab) },
                                    icon = {
                                        Text(
                                            text = when (tab) {
                                                AppTab.DEVICE -> "BLE"
                                                AppTab.COLLECTOR -> "REC"
                                                AppTab.HISTORY -> "${historySessions.size}"
                                            },
                                            fontWeight = FontWeight.Bold,
                                            style = MaterialTheme.typography.labelMedium,
                                        )
                                    },
                                    label = { Text(tab.title) },
                                )
                            }
                        }
                    },
                ) { innerPadding ->
                    Box(
                        modifier = Modifier
                            .fillMaxSize()
                            .padding(innerPadding),
                    ) {
                        when (selectedTab) {
                            AppTab.DEVICE -> DeviceScreen(
                                bleState = bleState,
                                appMode = appMode,
                                notificationGranted = notificationGranted,
                                probeState = probeState,
                                onToggleMode = viewModel::toggleAppMode,
                                onRequestPermissions = {
                                    permissionLauncher.launch(
                                        BlePermissionHelper.requiredBlePermissions().toTypedArray(),
                                    )
                                },
                                onStartScan = viewModel::startScan,
                                onStopScan = viewModel::stopScan,
                                onConnect = viewModel::connect,
                                onDisconnect = viewModel::disconnect,
                                onReconnectLast = viewModel::reconnectLast,
                                onRefreshStatus = viewModel::refreshStatus,
                                onRunProtocolProbe2s = viewModel::runProtocolProbe2s,
                                onToggleAutoReconnect = viewModel::setAutoReconnect,
                            )

                            AppTab.COLLECTOR -> CollectorScreen(
                                bleState = bleState,
                                recording = recordingState,
                                defaults = formDefaults,
                                nextTrialId = nextTrialId,
                                countdownRemainingSec = countdownSec,
                                onUpdateDefaults = viewModel::updateFormDefaults,
                                onStartWithCountdown = {
                                    viewModel.startRecordingWithCountdown(
                                        onTickCue = { audio, haptic ->
                                            if (audio) {
                                                runCatching { toneGenerator?.startTone(ToneGenerator.TONE_PROP_BEEP, 90) }
                                            }
                                            if (haptic) {
                                                haptics.performHapticFeedback(HapticFeedbackType.TextHandleMove)
                                            }
                                        },
                                        onStartCue = { audio, haptic ->
                                            if (audio) {
                                                runCatching { toneGenerator?.startTone(ToneGenerator.TONE_PROP_ACK, 200) }
                                            }
                                            if (haptic) {
                                                haptics.performHapticFeedback(HapticFeedbackType.LongPress)
                                            }
                                        },
                                    )
                                },
                                onCancelCountdown = viewModel::cancelCountdown,
                                onMarkEvent = viewModel::markEvent,
                                onStopRecording = viewModel::stopRecording,
                                onDismissRecovered = viewModel::dismissRecoveredSessions,
                                onOpenDeviceTab = { viewModel.selectTab(AppTab.DEVICE) },
                                onOpenSessionDetail = { metaPath ->
                                    viewModel.openSessionDetail(metaPath)
                                    viewModel.selectTab(AppTab.HISTORY)
                                },
                            )

                            AppTab.HISTORY -> HistoryScreen(
                                sessions = historySessions,
                                selectedDetail = selectedDetail,
                                exportCapability = viewModel.csvExportCapability,
                                defaults = formDefaults,
                                onRefresh = viewModel::refreshHistoryAndTrialId,
                                onSelectSession = viewModel::openSessionDetail,
                                onDismissDetail = viewModel::closeSessionDetail,
                                onSaveGroundTruth = viewModel::saveGroundTruth,
                                onTriggerExport = viewModel::triggerExport,
                                onTriggerBundleExport = viewModel::triggerBundleExport,
                                onSyncSessionToLaptop = viewModel::syncSessionToLaptop,
                                onSyncAllToLaptop = viewModel::syncAllToLaptop,
                            )
                        }
                    }
                }
            }
        }
    }

    override fun onResume() {
        super.onResume()
        viewModel.refreshPermissionsAndAdapter()
    }

    override fun onDestroy() {
        runCatching { toneGenerator?.release() }
        super.onDestroy()
    }
}
