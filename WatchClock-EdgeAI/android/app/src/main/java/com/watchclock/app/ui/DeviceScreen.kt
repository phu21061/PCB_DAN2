package com.watchclock.app.ui

import androidx.compose.animation.AnimatedVisibility
import androidx.compose.foundation.clickable
import androidx.compose.foundation.layout.Arrangement
import androidx.compose.foundation.layout.Column
import androidx.compose.foundation.layout.PaddingValues
import androidx.compose.foundation.layout.Row
import androidx.compose.foundation.layout.Spacer
import androidx.compose.foundation.layout.fillMaxSize
import androidx.compose.foundation.layout.fillMaxWidth
import androidx.compose.foundation.layout.height
import androidx.compose.foundation.layout.padding
import androidx.compose.foundation.lazy.LazyColumn
import androidx.compose.foundation.lazy.items
import androidx.compose.material3.Button
import androidx.compose.material3.ButtonDefaults
import androidx.compose.material3.Card
import androidx.compose.material3.CardDefaults
import androidx.compose.material3.FilterChip
import androidx.compose.material3.HorizontalDivider
import androidx.compose.material3.MaterialTheme
import androidx.compose.material3.OutlinedButton
import androidx.compose.material3.Surface
import androidx.compose.material3.Switch
import androidx.compose.material3.Text
import androidx.compose.runtime.Composable
import androidx.compose.runtime.getValue
import androidx.compose.runtime.mutableStateOf
import androidx.compose.runtime.saveable.rememberSaveable
import androidx.compose.runtime.setValue
import androidx.compose.ui.Alignment
import androidx.compose.ui.Modifier
import androidx.compose.ui.text.font.FontFamily
import androidx.compose.ui.text.font.FontWeight
import androidx.compose.ui.unit.dp
import com.watchclock.app.ble.AppMode
import com.watchclock.app.ble.BleConnectionState
import com.watchclock.app.ble.BleSnapshot
import com.watchclock.app.ble.CharacteristicStatus
import com.watchclock.app.ble.ScannedWatchDevice
import com.watchclock.app.ble.WatchClockUuids
import com.watchclock.app.ble.WatchFirmwareMode

@Composable
fun DeviceScreen(
    bleState: BleSnapshot,
    appMode: AppMode,
    notificationGranted: Boolean,
    probeState: ProtocolProbeState,
    onToggleMode: () -> Unit,
    onRequestPermissions: () -> Unit,
    onStartScan: () -> Unit,
    onStopScan: () -> Unit,
    onConnect: (address: String, name: String) -> Unit,
    onDisconnect: () -> Unit,
    onReconnectLast: () -> Unit,
    onRefreshStatus: () -> Unit,
    onRunProtocolProbe2s: () -> Unit,
    onToggleAutoReconnect: (Boolean) -> Unit,
) {
    val state = bleState.connectionState
    val isScanning = state == BleConnectionState.SCANNING
    val isBusyOrConnected = state in setOf(
        BleConnectionState.CONNECTING,
        BleConnectionState.DISCOVERING,
        BleConnectionState.READY,
        BleConnectionState.DISCONNECTING,
    )
    val isReconnecting = state == BleConnectionState.RECONNECTING
    var showDiagnostics by rememberSaveable { mutableStateOf(false) }

    LazyColumn(
        modifier = Modifier.fillMaxSize(),
        contentPadding = PaddingValues(horizontal = 16.dp, vertical = 12.dp),
        verticalArrangement = Arrangement.spacedBy(12.dp),
    ) {
        if (!bleState.permissionsGranted || !bleState.bluetoothEnabled || !notificationGranted) {
            item {
                Card(
                    colors = CardDefaults.cardColors(containerColor = MaterialTheme.colorScheme.errorContainer),
                ) {
                    Column(
                        modifier = Modifier.padding(14.dp),
                        verticalArrangement = Arrangement.spacedBy(8.dp),
                    ) {
                        val msg = when {
                            !bleState.permissionsGranted -> "Cần cấp quyền BLE để quét và kết nối đồng hồ"
                            !bleState.bluetoothEnabled -> "Bluetooth trên điện thoại đang tắt"
                            else -> "Cần quyền thông báo để hiển thị trạng thái ghi khi khóa màn hình"
                        }
                        Text(
                            text = msg,
                            fontWeight = FontWeight.SemiBold,
                            color = MaterialTheme.colorScheme.onErrorContainer,
                        )
                        if (!bleState.permissionsGranted || !notificationGranted) {
                            Button(onClick = onRequestPermissions) {
                                Text("Cấp quyền cần thiết")
                            }
                        }
                    }
                }
            }
        }

        if (!bleState.lastError.isNullOrBlank()) {
            item {
                Card(
                    colors = CardDefaults.cardColors(containerColor = MaterialTheme.colorScheme.errorContainer),
                ) {
                    Text(
                        text = bleState.lastError,
                        modifier = Modifier.padding(12.dp),
                        color = MaterialTheme.colorScheme.onErrorContainer,
                    )
                }
            }
        }

        item {
            Card(modifier = Modifier.fillMaxWidth()) {
                Column(
                    modifier = Modifier.padding(16.dp),
                    verticalArrangement = Arrangement.spacedBy(10.dp),
                ) {
                    Row(
                        modifier = Modifier.fillMaxWidth(),
                        horizontalArrangement = Arrangement.SpaceBetween,
                        verticalAlignment = Alignment.CenterVertically,
                    ) {
                        Column {
                            Text("Đồng hồ đeo cổ tay", style = MaterialTheme.typography.titleMedium, fontWeight = FontWeight.Bold)
                            Text(
                                text = bleState.connectedName ?: "Chưa chọn thiết bị",
                                style = MaterialTheme.typography.bodyMedium,
                                color = MaterialTheme.colorScheme.onSurfaceVariant,
                            )
                        }
                        StatusBadge(
                            label = state.name,
                            color = when (state) {
                                BleConnectionState.READY -> StatusColors.PassGreen
                                BleConnectionState.RECONNECTING -> StatusColors.WarningAmber
                                BleConnectionState.DISCONNECTED -> MaterialTheme.colorScheme.outline
                                else -> MaterialTheme.colorScheme.primary
                            },
                        )
                    }

                    if (!bleState.connectedAddress.isNullOrBlank()) {
                        val mtu = bleState.mtu
                        val fwMode = bleState.endpoints.capabilities.mode
                        Text(
                            text = "MAC: ${bleState.connectedAddress} · MTU ${mtu.mtuBytes} B (${if (mtu.requiresFragmentation) "Frag" else "Direct"}) · FW ${fwMode.label}",
                            style = MaterialTheme.typography.bodySmall,
                            color = MaterialTheme.colorScheme.onSurfaceVariant,
                        )
                    }

                    if (isReconnecting) {
                        Text(
                            text = "Đang tự động tìm lại đồng hồ (${bleState.reconnectAttempt}/${bleState.maxReconnectAttempts})...",
                            style = MaterialTheme.typography.bodySmall,
                            fontWeight = FontWeight.SemiBold,
                            color = StatusColors.WarningAmber,
                        )
                    }

                    Row(
                        modifier = Modifier.fillMaxWidth(),
                        horizontalArrangement = Arrangement.SpaceBetween,
                        verticalAlignment = Alignment.CenterVertically,
                    ) {
                        Text(
                            text = "Tự động kết nối lại",
                            style = MaterialTheme.typography.bodyMedium,
                            modifier = Modifier
                                .weight(1f)
                                .padding(end = 12.dp),
                        )
                        Switch(
                            checked = bleState.autoReconnectEnabled,
                            onCheckedChange = onToggleAutoReconnect,
                        )
                    }

                    Row(
                        modifier = Modifier.fillMaxWidth(),
                        horizontalArrangement = Arrangement.spacedBy(10.dp),
                    ) {
                        OutlinedButton(
                            onClick = onReconnectLast,
                            enabled = !isBusyOrConnected && bleState.permissionsGranted,
                            modifier = Modifier.weight(1f),
                        ) {
                            Text(if (isReconnecting) "Thử ngay" else "Reconnect")
                        }
                        Button(
                            onClick = onDisconnect,
                            enabled = isBusyOrConnected || isReconnecting,
                            colors = ButtonDefaults.buttonColors(containerColor = MaterialTheme.colorScheme.error),
                            modifier = Modifier.weight(1f),
                        ) {
                            Text(if (isReconnecting) "Hủy Retry" else "Disconnect")
                        }
                    }
                }
            }
        }

        item {
            Row(
                modifier = Modifier.fillMaxWidth(),
                horizontalArrangement = Arrangement.SpaceBetween,
                verticalAlignment = Alignment.CenterVertically,
            ) {
                Text(
                    "Thiết bị xung quanh (${bleState.scannedDevices.size})",
                    style = MaterialTheme.typography.titleMedium,
                    fontWeight = FontWeight.SemiBold,
                )
                if (isScanning) {
                    OutlinedButton(onClick = onStopScan) { Text("Dừng quét") }
                } else {
                    Button(
                        onClick = onStartScan,
                        enabled = !isBusyOrConnected && bleState.permissionsGranted && bleState.bluetoothEnabled,
                    ) {
                        Text("Quét BLE")
                    }
                }
            }
        }

        items(bleState.scannedDevices, key = { it.address }) { dev ->
            ScannedDeviceRow(
                device = dev,
                enabled = !isBusyOrConnected,
                onClick = { onConnect(dev.address, dev.name) },
            )
        }

        item {
            Card(modifier = Modifier.fillMaxWidth()) {
                Column(
                    modifier = Modifier.padding(14.dp),
                    verticalArrangement = Arrangement.spacedBy(8.dp),
                ) {
                    Row(
                        modifier = Modifier.fillMaxWidth(),
                        horizontalArrangement = Arrangement.SpaceBetween,
                        verticalAlignment = Alignment.CenterVertically,
                    ) {
                        Column(modifier = Modifier.weight(1f)) {
                            Text("Chế độ ứng dụng", style = MaterialTheme.typography.titleSmall, fontWeight = FontWeight.SemiBold)
                            Text(
                                text = if (appMode == AppMode.RESEARCH) {
                                    "Đang bật Research Collector thu dataset IMU"
                                } else {
                                    "Kiến trúc User Mode sẵn sàng cho TinyML, Cadence, GPS Map & SOS"
                                },
                                style = MaterialTheme.typography.bodySmall,
                                color = MaterialTheme.colorScheme.onSurfaceVariant,
                            )
                        }
                        FilterChip(
                            selected = appMode == AppMode.RESEARCH,
                            onClick = onToggleMode,
                            label = { Text(appMode.displayLabel) },
                        )
                    }
                }
            }
        }

        item {
            Card(modifier = Modifier.fillMaxWidth()) {
                Column(modifier = Modifier.padding(14.dp)) {
                    Row(
                        modifier = Modifier
                            .fillMaxWidth()
                            .clickable { showDiagnostics = !showDiagnostics },
                        horizontalArrangement = Arrangement.SpaceBetween,
                        verticalAlignment = Alignment.CenterVertically,
                    ) {
                        Text(
                            "Chẩn đoán GATT & Kỹ thuật",
                            style = MaterialTheme.typography.titleSmall,
                            fontWeight = FontWeight.SemiBold,
                        )
                        Text(
                            if (showDiagnostics) "Thu gọn" else "Mở rộng",
                            style = MaterialTheme.typography.labelMedium,
                            color = MaterialTheme.colorScheme.primary,
                        )
                    }

                    AnimatedVisibility(visible = showDiagnostics) {
                        Column(
                            modifier = Modifier.padding(top = 10.dp),
                            verticalArrangement = Arrangement.spacedBy(6.dp),
                        ) {
                            Text(
                                text = "Service ...abcdef0: ${if (bleState.endpoints.serviceDiscovered) "OK" else "--"} · Mode ${bleState.endpoints.capabilities.mode.label} · ATT payload ${bleState.mtu.attPayloadBytes} B (Batch ${WatchClockUuids.IMU_BATCH_PKT_BYTES} B)",
                                style = MaterialTheme.typography.bodySmall,
                            )
                            EndpointStatusRow("CTRL (...abcdef2)", bleState.endpoints.ctrl)
                            EndpointStatusRow(
                                "STREAM (...abcdef6)",
                                bleState.endpoints.stream,
                                absentText = if (bleState.endpoints.capabilities.mode == WatchFirmwareMode.INFERENCE) "tắt (Inference)" else "chưa có",
                            )
                            EndpointStatusRow("STATUS (...abcdef5)", bleState.endpoints.status)

                            Row(
                                modifier = Modifier.fillMaxWidth(),
                                horizontalArrangement = Arrangement.spacedBy(8.dp),
                            ) {
                                OutlinedButton(
                                    onClick = onRefreshStatus,
                                    enabled = state == BleConnectionState.READY,
                                    modifier = Modifier.weight(1f),
                                ) {
                                    Text("Đọc STATUS")
                                }
                                OutlinedButton(
                                    onClick = onRunProtocolProbe2s,
                                    enabled = state == BleConnectionState.READY &&
                                        bleState.endpoints.capabilities.supportsRawStream &&
                                        !probeState.running,
                                    modifier = Modifier.weight(1f),
                                ) {
                                    Text(
                                        when {
                                            probeState.running -> "Đang test..."
                                            state == BleConnectionState.READY && !bleState.endpoints.capabilities.supportsRawStream -> "Inference (no stream)"
                                            else -> "Probe gói 2s"
                                        },
                                    )
                                }
                            }

                            Text(
                                text = bleState.watchStatusText ?: "STATUS: chưa đọc",
                                fontFamily = FontFamily.Monospace,
                                style = MaterialTheme.typography.labelSmall,
                            )
                            probeState.summary?.let { msg ->
                                Text(
                                    text = msg,
                                    fontFamily = FontFamily.Monospace,
                                    style = MaterialTheme.typography.labelSmall,
                                    color = MaterialTheme.colorScheme.primary,
                                )
                            }

                            HorizontalDivider(modifier = Modifier.padding(vertical = 4.dp))
                            Text("Nhật ký BLE gần nhất", style = MaterialTheme.typography.labelMedium)
                            if (bleState.eventLogs.isEmpty()) {
                                Text("Chưa có sự kiện", style = MaterialTheme.typography.labelSmall)
                            } else {
                                bleState.eventLogs.take(10).forEach { line ->
                                    Text(
                                        text = line,
                                        fontFamily = FontFamily.Monospace,
                                        style = MaterialTheme.typography.labelSmall,
                                    )
                                }
                            }
                        }
                    }
                }
            }
        }
    }
}

@Composable
fun StatusBadge(label: String, color: androidx.compose.ui.graphics.Color) {
    Surface(
        color = color.copy(alpha = 0.16f),
        shape = MaterialTheme.shapes.small,
    ) {
        Text(
            text = label,
            modifier = Modifier.padding(horizontal = 10.dp, vertical = 4.dp),
            style = MaterialTheme.typography.labelMedium,
            fontWeight = FontWeight.Bold,
            color = color,
        )
    }
}

@Composable
private fun EndpointStatusRow(
    label: String,
    ep: CharacteristicStatus,
    absentText: String = "chưa có",
) {
    val summary = if (!ep.present) {
        absentText
    } else {
        buildList {
            if (ep.supportsRead) add("R")
            if (ep.supportsWrite) add("W")
            if (ep.supportsNotify) add("N")
            add(when {
                ep.cccdSubscribed -> "CCCD:OK"
                ep.hasCccd -> "CCCD"
                else -> "no-CCCD"
            })
        }.joinToString(" · ")
    }
    Row(
        modifier = Modifier.fillMaxWidth(),
        horizontalArrangement = Arrangement.SpaceBetween,
    ) {
        Text(label, style = MaterialTheme.typography.bodySmall)
        Text(
            summary,
            style = MaterialTheme.typography.bodySmall,
            fontWeight = FontWeight.SemiBold,
            color = if (ep.present) StatusColors.PassGreen else MaterialTheme.colorScheme.onSurfaceVariant,
        )
    }
}

@Composable
private fun ScannedDeviceRow(
    device: ScannedWatchDevice,
    enabled: Boolean,
    onClick: () -> Unit,
) {
    Card(
        modifier = Modifier
            .fillMaxWidth()
            .clickable(enabled = enabled, onClick = onClick),
    ) {
        Row(
            modifier = Modifier
                .fillMaxWidth()
                .padding(14.dp),
            horizontalArrangement = Arrangement.SpaceBetween,
            verticalAlignment = Alignment.CenterVertically,
        ) {
            Column(modifier = Modifier.weight(1f)) {
                Text(
                    text = device.name,
                    fontWeight = if (device.hasWatchClockService) FontWeight.Bold else FontWeight.Medium,
                )
                Spacer(Modifier.height(2.dp))
                Text(
                    text = "${device.address}${if (device.hasWatchClockService) " · watch_clock" else ""}",
                    style = MaterialTheme.typography.bodySmall,
                    color = MaterialTheme.colorScheme.onSurfaceVariant,
                )
            }
            Text(
                text = "${device.rssi} dBm",
                style = MaterialTheme.typography.bodyMedium,
                fontWeight = FontWeight.SemiBold,
            )
        }
    }
}
