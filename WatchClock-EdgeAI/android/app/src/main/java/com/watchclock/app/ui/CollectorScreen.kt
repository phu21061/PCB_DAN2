package com.watchclock.app.ui

import androidx.compose.animation.AnimatedVisibility
import androidx.compose.foundation.Canvas
import androidx.compose.foundation.background
import androidx.compose.foundation.layout.Arrangement
import androidx.compose.foundation.layout.Box
import androidx.compose.foundation.layout.BoxWithConstraints
import androidx.compose.foundation.layout.Column
import androidx.compose.foundation.layout.ExperimentalLayoutApi
import androidx.compose.foundation.layout.FlowRow
import androidx.compose.foundation.layout.PaddingValues
import androidx.compose.foundation.layout.Row
import androidx.compose.foundation.layout.Spacer
import androidx.compose.foundation.layout.defaultMinSize
import androidx.compose.foundation.layout.fillMaxSize
import androidx.compose.foundation.layout.fillMaxWidth
import androidx.compose.foundation.layout.height
import androidx.compose.foundation.layout.padding
import androidx.compose.foundation.layout.size
import androidx.compose.foundation.layout.width
import androidx.compose.foundation.lazy.LazyColumn
import androidx.compose.foundation.shape.RoundedCornerShape
import androidx.compose.foundation.text.KeyboardOptions
import androidx.compose.material3.Button
import androidx.compose.material3.ButtonDefaults
import androidx.compose.material3.Card
import androidx.compose.material3.CardDefaults
import androidx.compose.material3.FilterChip
import androidx.compose.material3.LinearProgressIndicator
import androidx.compose.material3.MaterialTheme
import androidx.compose.material3.OutlinedButton
import androidx.compose.material3.OutlinedTextField
import androidx.compose.material3.Switch
import androidx.compose.material3.Text
import androidx.compose.runtime.Composable
import androidx.compose.runtime.getValue
import androidx.compose.runtime.mutableStateOf
import androidx.compose.runtime.remember
import androidx.compose.runtime.setValue
import androidx.compose.ui.Alignment
import androidx.compose.ui.Modifier
import androidx.compose.ui.geometry.Offset
import androidx.compose.ui.graphics.Color
import androidx.compose.ui.graphics.PathEffect
import androidx.compose.ui.platform.LocalDensity
import androidx.compose.ui.text.font.FontFamily
import androidx.compose.ui.text.font.FontWeight
import androidx.compose.ui.text.input.KeyboardType
import androidx.compose.ui.text.style.TextAlign
import androidx.compose.ui.text.style.TextOverflow
import androidx.compose.ui.unit.dp
import androidx.compose.ui.unit.sp
import com.watchclock.app.ble.BleConnectionState
import com.watchclock.app.ble.BleSnapshot
import com.watchclock.app.recording.ChartImuPoint
import com.watchclock.app.recording.RecordingSnapshot
import com.watchclock.app.recording.RecordingState
import com.watchclock.app.storage.CollectorFormDefaults
import com.watchclock.app.storage.CompletedSessionSummary
import java.util.Locale
import kotlin.math.abs
import kotlin.math.max
import kotlin.math.roundToInt

private val SESSION_TYPES = listOf("TEST", "PILOT", "DATASET")
private val ACTIVITY_TYPES = listOf("IDLE", "WALK", "RUN", "STAIRS", "JUMP", "OTHER")
private val FOOT_STRIKE_TYPES_RUN = listOf("HEEL", "FOREFOOT", "MIDFOOT", "UNKNOWN")
private val ENVIRONMENTS = listOf("Outdoor" to "Ngoài trời", "Track" to "Đường chạy", "Indoor" to "Trong nhà", "Road" to "Đường bộ")
private val SURFACES = listOf("Asphalt" to "Nhựa", "Track" to "Tartan", "Treadmill" to "Máy chạy", "Tile" to "Gạch", "Trail" to "Đất/Cỏ")
private val DURATION_PRESETS = listOf(15.0 to "15s", 30.0 to "30s", 60.0 to "60s", 120.0 to "120s", 0.0 to "Đến STOP")

private val ACC_SCALE_STEPS = floatArrayOf(1.0f, 2.0f, 4.0f, 8.0f, 16.0f)
private val GYR_SCALE_STEPS = floatArrayOf(50f, 100f, 250f, 500f, 1000f, 2000f)

fun formatDurationClock(seconds: Double): String {
    val totalSec = max(0, seconds.roundToInt())
    val h = totalSec / 3600
    val m = (totalSec % 3600) / 60
    val s = totalSec % 60
    return if (h > 0) {
        String.format(Locale.US, "%d:%02d:%02d", h, m, s)
    } else {
        String.format(Locale.US, "%02d:%02d", m, s)
    }
}

fun formatStopReasonVi(stopReason: String): String = when (stopReason) {
    "AUTO_STOP" -> "Tự động dừng"
    "USER_STOP_APP" -> "Dừng từ ứng dụng"
    "USER_STOP_NOTIFICATION" -> "Dừng từ thông báo"
    "BLE_DISCONNECTED" -> "Mất kết nối BLE"
    "START_FAILED" -> "Lỗi khởi tạo"
    "INTERRUPTED_RECOVERED" -> "Phục hồi sau ngắt"
    else -> stopReason
}

@OptIn(ExperimentalLayoutApi::class)
@Composable
fun CollectorScreen(
    bleState: BleSnapshot,
    recording: RecordingSnapshot,
    defaults: CollectorFormDefaults,
    nextTrialId: Int,
    countdownRemainingSec: Int?,
    onUpdateDefaults: ((CollectorFormDefaults) -> CollectorFormDefaults) -> Unit,
    onStartWithCountdown: () -> Unit,
    onCancelCountdown: () -> Unit,
    onMarkEvent: () -> Unit,
    onStopRecording: () -> Unit,
    onDismissRecovered: () -> Unit,
    onOpenDeviceTab: () -> Unit,
    onOpenSessionDetail: (metaPath: String) -> Unit,
) {
    val cleanDefaults = defaults.normalized()
    val bleReady = bleState.connectionState == BleConnectionState.READY
    val supportsStream = bleState.endpoints.capabilities.supportsRawStream
    val canStartRecord = bleReady && supportsStream
    val isIdle = recording.state == RecordingState.IDLE
    var customDurationText by remember(cleanDefaults.durationTargetSec) {
        mutableStateOf(
            if (cleanDefaults.durationTargetSec > 0.0) cleanDefaults.durationTargetSec.toInt().toString() else "",
        )
    }

    LazyColumn(
        modifier = Modifier.fillMaxSize(),
        contentPadding = PaddingValues(horizontal = 16.dp, vertical = 12.dp),
        verticalArrangement = Arrangement.spacedBy(12.dp),
    ) {
        if (!bleReady && isIdle && countdownRemainingSec == null) {
            item {
                Card(
                    colors = CardDefaults.cardColors(containerColor = MaterialTheme.colorScheme.secondaryContainer),
                ) {
                    Row(
                        modifier = Modifier
                            .fillMaxWidth()
                            .padding(14.dp),
                        horizontalArrangement = Arrangement.SpaceBetween,
                        verticalAlignment = Alignment.CenterVertically,
                    ) {
                        Column(modifier = Modifier.weight(1f).padding(end = 8.dp)) {
                            Text("Đồng hồ chưa kết nối", fontWeight = FontWeight.Bold)
                            Text(
                                "Trạng thái Bluetooth: ${bleState.connectionState.name}",
                                style = MaterialTheme.typography.bodySmall,
                            )
                        }
                        OutlinedButton(onClick = onOpenDeviceTab) {
                            Text("Kết nối")
                        }
                    }
                }
            }
        } else if (bleReady && !supportsStream && isIdle && countdownRemainingSec == null) {
            item {
                Card(
                    colors = CardDefaults.cardColors(containerColor = MaterialTheme.colorScheme.secondaryContainer),
                ) {
                    Column(
                        modifier = Modifier
                            .fillMaxWidth()
                            .padding(14.dp),
                        verticalArrangement = Arrangement.spacedBy(4.dp),
                    ) {
                        Text("Đồng hồ đang chạy firmware INFERENCE", fontWeight = FontWeight.Bold)
                        Text(
                            "Chế độ hiện tại chỉ mở CTRL & STATUS (tắt STREAM RAW). Nạp Collect V1 để thu dataset mới.",
                            style = MaterialTheme.typography.bodySmall,
                        )
                    }
                }
            }
        }

        if (recording.recoveredSessions.isNotEmpty() && isIdle) {
            item {
                Card(
                    colors = CardDefaults.cardColors(containerColor = MaterialTheme.colorScheme.errorContainer),
                ) {
                    Column(
                        modifier = Modifier.padding(14.dp),
                        verticalArrangement = Arrangement.spacedBy(6.dp),
                    ) {
                        Text(
                            "Đã khôi phục ${recording.recoveredSessions.size} phiên bị ngắt đột ngột",
                            fontWeight = FontWeight.Bold,
                            color = MaterialTheme.colorScheme.onErrorContainer,
                        )
                        recording.recoveredSessions.take(3).forEach { r ->
                            Text(
                                "Phiên phục hồi: ${r.uniqueSamples} mẫu (${r.recoveredBatches} gói)",
                                style = MaterialTheme.typography.bodySmall,
                                color = MaterialTheme.colorScheme.onErrorContainer,
                            )
                        }
                        OutlinedButton(onClick = onDismissRecovered) {
                            Text("Đã hiểu")
                        }
                    }
                }
            }
        }

        if (countdownRemainingSec != null) {
            item {
                CountdownCard(
                    secondsLeft = countdownRemainingSec,
                    defaults = cleanDefaults,
                    trialId = nextTrialId,
                    onCancel = onCancelCountdown,
                )
            }
            return@LazyColumn
        }

        if (!isIdle) {
            item {
                ActiveRecordingView(
                    bleState = bleState,
                    recording = recording,
                    chartEnabled = cleanDefaults.chartEnabled,
                    onToggleChart = { enabled -> onUpdateDefaults { it.copy(chartEnabled = enabled) } },
                    onMarkEvent = onMarkEvent,
                    onStopRecording = onStopRecording,
                )
            }
            return@LazyColumn
        }

        // One-tap START button showing Activity, Duration, and Countdown clearly
        item {
            val activityLine = if (cleanDefaults.activityType == "RUN") {
                "RUN (${cleanDefaults.footStrikeType})"
            } else {
                cleanDefaults.activityType
            }
            val durationLine = if (cleanDefaults.durationTargetSec > 0.0) {
                formatDurationClock(cleanDefaults.durationTargetSec)
            } else {
                "Thu đến STOP"
            }
            val countdownLine = if (cleanDefaults.countdownSec > 0) {
                "Đếm ngược ${cleanDefaults.countdownSec}s"
            } else {
                "Ghi ngay"
            }
            Button(
                onClick = onStartWithCountdown,
                enabled = canStartRecord,
                modifier = Modifier
                    .fillMaxWidth()
                    .defaultMinSize(minHeight = 66.dp),
                contentPadding = PaddingValues(horizontal = 16.dp, vertical = 12.dp),
            ) {
                Column(horizontalAlignment = Alignment.CenterHorizontally) {
                    Text(
                        text = "BẮT ĐẦU GHI DỮ LIỆU (#$nextTrialId)",
                        fontSize = 17.sp,
                        fontWeight = FontWeight.Bold,
                        textAlign = TextAlign.Center,
                    )
                    Spacer(Modifier.height(2.dp))
                    Text(
                        text = "$activityLine · $durationLine · $countdownLine",
                        style = MaterialTheme.typography.bodySmall,
                        fontWeight = FontWeight.Medium,
                        textAlign = TextAlign.Center,
                    )
                }
            }
        }

        recording.lastError?.let { err ->
            item {
                Card(colors = CardDefaults.cardColors(containerColor = MaterialTheme.colorScheme.errorContainer)) {
                    Text(
                        text = err,
                        modifier = Modifier.padding(12.dp),
                        color = MaterialTheme.colorScheme.onErrorContainer,
                    )
                }
            }
        }

        recording.lastCompleted?.let { done ->
            item {
                LastCompletedCompactCard(
                    done = done,
                    trialId = recording.trialId,
                    onInspect = { onOpenSessionDetail(done.metaPath) },
                )
            }
        }

        // Session Configuration Card
        item {
            Card(modifier = Modifier.fillMaxWidth()) {
                Column(
                    modifier = Modifier.padding(16.dp),
                    verticalArrangement = Arrangement.spacedBy(12.dp),
                ) {
                    Row(
                        modifier = Modifier.fillMaxWidth(),
                        horizontalArrangement = Arrangement.SpaceBetween,
                        verticalAlignment = Alignment.CenterVertically,
                    ) {
                        Text("Thiết lập phiên thu", style = MaterialTheme.typography.titleMedium, fontWeight = FontWeight.Bold)
                        StatusBadge(label = "Lần thu #$nextTrialId", color = MaterialTheme.colorScheme.primary)
                    }

                    Row(
                        modifier = Modifier.fillMaxWidth(),
                        horizontalArrangement = Arrangement.spacedBy(10.dp),
                    ) {
                        OutlinedTextField(
                            value = cleanDefaults.participantId,
                            onValueChange = { v -> onUpdateDefaults { it.copy(participantId = v.take(24)) } },
                            label = { Text("Mã người chạy") },
                            singleLine = true,
                            modifier = Modifier.weight(1f),
                        )
                        OutlinedTextField(
                            value = cleanDefaults.speedText,
                            onValueChange = { v -> onUpdateDefaults { it.copy(speedText = v.take(10)) } },
                            label = { Text("Tốc độ (km/h)") },
                            placeholder = { Text("Chưa xác định") },
                            singleLine = true,
                            keyboardOptions = KeyboardOptions(keyboardType = KeyboardType.Decimal),
                            modifier = Modifier.weight(1f),
                        )
                    }

                    SectionLabel("Loại phiên (Session Type)")
                    FlowRow(horizontalArrangement = Arrangement.spacedBy(8.dp)) {
                        SESSION_TYPES.forEach { t ->
                            FilterChip(
                                selected = cleanDefaults.sessionType == t,
                                onClick = { onUpdateDefaults { it.copy(sessionType = t) } },
                                label = { Text(t) },
                            )
                        }
                    }

                    SectionLabel("Hoạt động (Activity)")
                    FlowRow(horizontalArrangement = Arrangement.spacedBy(8.dp), verticalArrangement = Arrangement.spacedBy(6.dp)) {
                        ACTIVITY_TYPES.forEach { act ->
                            FilterChip(
                                selected = cleanDefaults.activityType == act,
                                onClick = {
                                    onUpdateDefaults { cur ->
                                        cur.copy(
                                            activityType = act,
                                            footStrikeType = if (act == "RUN") {
                                                if (cur.footStrikeType == "N_A") "UNKNOWN" else cur.footStrikeType
                                            } else {
                                                "N_A"
                                            },
                                        )
                                    }
                                },
                                label = { Text(act) },
                            )
                        }
                    }

                    SectionLabel("Kiểu tiếp đất dự kiến (Foot Strike)")
                    AnimatedVisibility(visible = cleanDefaults.activityType == "RUN") {
                        FlowRow(horizontalArrangement = Arrangement.spacedBy(8.dp), verticalArrangement = Arrangement.spacedBy(6.dp)) {
                            FOOT_STRIKE_TYPES_RUN.forEach { strike ->
                                FilterChip(
                                    selected = cleanDefaults.footStrikeType == strike,
                                    onClick = { onUpdateDefaults { it.copy(footStrikeType = strike) } },
                                    label = { Text(strike) },
                                )
                            }
                        }
                    }
                    if (cleanDefaults.activityType != "RUN") {
                        Text(
                            text = "Tự động đặt: N/A (chỉ cho phép chọn khi Activity = RUN)",
                            style = MaterialTheme.typography.bodySmall,
                            color = MaterialTheme.colorScheme.onSurfaceVariant,
                        )
                    }

                    SectionLabel("Thời lượng thu")
                    FlowRow(horizontalArrangement = Arrangement.spacedBy(8.dp), verticalArrangement = Arrangement.spacedBy(6.dp)) {
                        DURATION_PRESETS.forEach { (sec, label) ->
                            FilterChip(
                                selected = cleanDefaults.durationTargetSec == sec,
                                onClick = {
                                    customDurationText = if (sec > 0.0) sec.toInt().toString() else ""
                                    onUpdateDefaults { it.copy(durationTargetSec = sec) }
                                },
                                label = { Text(label) },
                            )
                        }
                    }

                    OutlinedTextField(
                        value = customDurationText,
                        onValueChange = { raw ->
                            customDurationText = raw.filter { ch -> ch.isDigit() }.take(4)
                            val parsed = customDurationText.toDoubleOrNull()
                            if (parsed != null && parsed >= 1.0) {
                                onUpdateDefaults { it.copy(durationTargetSec = parsed) }
                            } else if (customDurationText.isEmpty()) {
                                onUpdateDefaults { it.copy(durationTargetSec = 0.0) }
                            }
                        },
                        label = { Text("Thời lượng tùy chỉnh (giây · để trống = Đến STOP)") },
                        singleLine = true,
                        keyboardOptions = KeyboardOptions(keyboardType = KeyboardType.Number),
                        modifier = Modifier.fillMaxWidth(),
                    )

                    SectionLabel("Môi trường & Bề mặt")
                    FlowRow(horizontalArrangement = Arrangement.spacedBy(8.dp), verticalArrangement = Arrangement.spacedBy(6.dp)) {
                        ENVIRONMENTS.forEach { (code, text) ->
                            FilterChip(
                                selected = cleanDefaults.environment == code,
                                onClick = { onUpdateDefaults { it.copy(environment = code) } },
                                label = { Text(text) },
                            )
                        }
                    }
                    FlowRow(horizontalArrangement = Arrangement.spacedBy(8.dp), verticalArrangement = Arrangement.spacedBy(6.dp)) {
                        SURFACES.forEach { (code, text) ->
                            FilterChip(
                                selected = cleanDefaults.surface == code,
                                onClick = { onUpdateDefaults { it.copy(surface = code) } },
                                label = { Text(text) },
                            )
                        }
                    }

                    SectionLabel("Vị trí đeo thiết bị")
                    Row(horizontalArrangement = Arrangement.spacedBy(8.dp)) {
                        FilterChip(
                            selected = cleanDefaults.wristSide == "left_dorsal",
                            onClick = { onUpdateDefaults { it.copy(wristSide = "left_dorsal") } },
                            label = { Text("Cổ tay trái") },
                        )
                        FilterChip(
                            selected = cleanDefaults.wristSide == "right_dorsal",
                            onClick = { onUpdateDefaults { it.copy(wristSide = "right_dorsal") } },
                            label = { Text("Cổ tay phải") },
                        )
                    }
                }
            }
        }

        // Countdown & Chart preferences
        item {
            Card(modifier = Modifier.fillMaxWidth()) {
                Column(
                    modifier = Modifier.padding(16.dp),
                    verticalArrangement = Arrangement.spacedBy(10.dp),
                ) {
                    Text("Tùy chọn ghi dữ liệu", style = MaterialTheme.typography.titleSmall, fontWeight = FontWeight.Bold)
                    Row(horizontalArrangement = Arrangement.spacedBy(8.dp)) {
                        FilterChip(
                            selected = cleanDefaults.countdownSec == 5,
                            onClick = { onUpdateDefaults { it.copy(countdownSec = 5) } },
                            label = { Text("Đếm ngược 5s") },
                        )
                        FilterChip(
                            selected = cleanDefaults.countdownSec == 0,
                            onClick = { onUpdateDefaults { it.copy(countdownSec = 0) } },
                            label = { Text("Bắt đầu ngay") },
                        )
                    }
                    ToggleRow(
                        label = "Âm báo đếm ngược & bắt đầu",
                        checked = cleanDefaults.countdownAudioEnabled,
                        onCheckedChange = { v -> onUpdateDefaults { it.copy(countdownAudioEnabled = v) } },
                    )
                    ToggleRow(
                        label = "Rung phản hồi đếm ngược",
                        checked = cleanDefaults.countdownHapticEnabled,
                        onCheckedChange = { v -> onUpdateDefaults { it.copy(countdownHapticEnabled = v) } },
                    )
                    ToggleRow(
                        label = "Hiển thị biểu đồ ACC/GYR nhẹ",
                        checked = cleanDefaults.chartEnabled,
                        onCheckedChange = { v -> onUpdateDefaults { it.copy(chartEnabled = v) } },
                    )
                }
            }
        }
    }
}

@Composable
private fun CountdownCard(
    secondsLeft: Int,
    defaults: CollectorFormDefaults,
    trialId: Int,
    onCancel: () -> Unit,
) {
    Card(
        colors = CardDefaults.cardColors(containerColor = MaterialTheme.colorScheme.primaryContainer),
        modifier = Modifier.fillMaxWidth(),
    ) {
        Column(
            modifier = Modifier
                .fillMaxWidth()
                .padding(24.dp),
            horizontalAlignment = Alignment.CenterHorizontally,
            verticalArrangement = Arrangement.spacedBy(12.dp),
        ) {
            Text(
                text = "Chuẩn bị ghi · ${defaults.participantId} · Lần #$trialId",
                style = MaterialTheme.typography.titleMedium,
                color = MaterialTheme.colorScheme.onPrimaryContainer,
            )
            Text(
                text = "$secondsLeft",
                fontSize = 68.sp,
                lineHeight = 76.sp,
                fontWeight = FontWeight.ExtraBold,
                color = MaterialTheme.colorScheme.onPrimaryContainer,
            )
            Text(
                text = "${defaults.activityType}${if (defaults.activityType == "RUN") " (${defaults.footStrikeType})" else ""} · ${
                    if (defaults.durationTargetSec > 0) formatDurationClock(defaults.durationTargetSec) else "Đến STOP"
                }",
                style = MaterialTheme.typography.bodyMedium,
                color = MaterialTheme.colorScheme.onPrimaryContainer,
            )
            Button(
                onClick = onCancel,
                colors = ButtonDefaults.buttonColors(containerColor = MaterialTheme.colorScheme.error),
                modifier = Modifier.fillMaxWidth(),
            ) {
                Text("Hủy đếm ngược")
            }
        }
    }
}

@Composable
private fun ActiveRecordingView(
    bleState: BleSnapshot,
    recording: RecordingSnapshot,
    chartEnabled: Boolean,
    onToggleChart: (Boolean) -> Unit,
    onMarkEvent: () -> Unit,
    onStopRecording: () -> Unit,
) {
    val isRecording = recording.state == RecordingState.RECORDING
    val target = recording.config.durationTargetSec
    val fontScale = LocalDensity.current.fontScale

    Column(verticalArrangement = Arrangement.spacedBy(12.dp)) {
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
                    Text(
                        text = "${recording.config.participantId} · #${recording.trialId} · ${recording.config.activityType}",
                        style = MaterialTheme.typography.titleMedium,
                        fontWeight = FontWeight.Bold,
                        modifier = Modifier.weight(1f).padding(end = 8.dp),
                        maxLines = 1,
                        overflow = TextOverflow.Ellipsis,
                    )
                    StatusBadge(
                        label = "BLE ${bleState.connectionState.name}",
                        color = if (bleState.connectionState == BleConnectionState.READY) {
                            StatusColors.PassGreen
                        } else {
                            StatusColors.ErrorRed
                        },
                    )
                }

                BoxWithConstraints(modifier = Modifier.fillMaxWidth()) {
                    val elapsedText = formatDurationClock(recording.elapsedSec)
                    val targetText = if (target > 0.0) "/ ${formatDurationClock(target)}" else "Đang thu"
                    val primarySp = when {
                        maxWidth < 290.dp || fontScale > 1.25f -> 28.sp
                        maxWidth < 340.dp || fontScale > 1.1f -> 32.sp
                        else -> 38.sp
                    }
                    Row(
                        modifier = Modifier.fillMaxWidth(),
                        verticalAlignment = Alignment.Bottom,
                        horizontalArrangement = Arrangement.spacedBy(10.dp),
                    ) {
                        Text(
                            text = elapsedText,
                            fontSize = primarySp,
                            lineHeight = primarySp * 1.15f,
                            fontWeight = FontWeight.ExtraBold,
                            fontFamily = FontFamily.Monospace,
                            color = MaterialTheme.colorScheme.primary,
                            maxLines = 1,
                            softWrap = false,
                        )
                        Text(
                            text = targetText,
                            fontSize = 18.sp,
                            lineHeight = 22.sp,
                            fontWeight = FontWeight.SemiBold,
                            fontFamily = FontFamily.Monospace,
                            color = MaterialTheme.colorScheme.onSurfaceVariant,
                            maxLines = 1,
                            softWrap = false,
                            modifier = Modifier.padding(bottom = 4.dp),
                        )
                    }
                }

                if (target > 0.0) {
                    val progress = (recording.elapsedSec / target).toFloat().coerceIn(0f, 1f)
                    LinearProgressIndicator(
                        progress = { progress },
                        modifier = Modifier
                            .fillMaxWidth()
                            .height(8.dp),
                    )
                }
            }
        }

        // 2x2 high-contrast metrics grid
        Row(
            modifier = Modifier.fillMaxWidth(),
            horizontalArrangement = Arrangement.spacedBy(10.dp),
        ) {
            MetricTile(
                title = "Số mẫu (Duy nhất)",
                value = "${recording.samplesReceived} (${recording.uniqueSamples})",
                modifier = Modifier.weight(1f),
            )
            MetricTile(
                title = "Mất mẫu",
                value = "${recording.missingSampleCount}",
                highlightColor = if (recording.missingSampleCount == 0L) StatusColors.PassGreen else StatusColors.ErrorRed,
                modifier = Modifier.weight(1f),
            )
        }
        Row(
            modifier = Modifier.fillMaxWidth(),
            horizontalArrangement = Arrangement.spacedBy(10.dp),
        ) {
            val clipTotal = recording.accClippingSamples + recording.gyrClippingSamples
            MetricTile(
                title = "Bão hòa (ACC/GYR)",
                value = "${recording.accClippingSamples}/${recording.gyrClippingSamples}",
                highlightColor = if (clipTotal == 0L) StatusColors.PassGreen else StatusColors.ErrorRed,
                modifier = Modifier.weight(1f),
            )
            MetricTile(
                title = "TS chưa hợp lệ",
                value = "${recording.timestampInvalidSamples}",
                highlightColor = if (recording.timestampInvalidSamples == 0L) {
                    StatusColors.PassGreen
                } else {
                    StatusColors.WarningAmber
                },
                modifier = Modifier.weight(1f),
            )
        }

        Row(
            modifier = Modifier.fillMaxWidth(),
            horizontalArrangement = Arrangement.spacedBy(10.dp),
        ) {
            OutlinedButton(
                onClick = onMarkEvent,
                enabled = isRecording,
                modifier = Modifier
                    .weight(1f)
                    .height(58.dp),
            ) {
                Text("ĐÁNH DẤU (${recording.marksCount})", fontSize = 15.sp, fontWeight = FontWeight.Bold, maxLines = 1)
            }
            Button(
                onClick = onStopRecording,
                enabled = isRecording,
                colors = ButtonDefaults.buttonColors(containerColor = MaterialTheme.colorScheme.error),
                modifier = Modifier
                    .weight(1f)
                    .height(58.dp),
            ) {
                Text("DỪNG GHI", fontSize = 15.sp, fontWeight = FontWeight.Bold, maxLines = 1)
            }
        }

        Card(modifier = Modifier.fillMaxWidth()) {
            Column(
                modifier = Modifier.padding(14.dp),
                verticalArrangement = Arrangement.spacedBy(10.dp),
            ) {
                ToggleRow(
                    label = "Biểu đồ trực tiếp (hiển thị ~20 Hz · lưu RAW 200 Hz)",
                    checked = chartEnabled,
                    onCheckedChange = onToggleChart,
                )
                if (chartEnabled) {
                    ImuMiniChart(
                        title = "Gia tốc ACC",
                        unit = "g",
                        points = recording.chartPoints,
                        extractSeries = { p -> Triple(p.axG, p.ayG, p.azG) },
                        scaleSteps = ACC_SCALE_STEPS,
                    )
                    ImuMiniChart(
                        title = "Con quay GYR",
                        unit = "dps",
                        points = recording.chartPoints,
                        extractSeries = { p -> Triple(p.gxDps, p.gyDps, p.gzDps) },
                        scaleSteps = GYR_SCALE_STEPS,
                    )
                }
            }
        }
    }
}

private fun pickNiceAutoScale(points: List<ChartImuPoint>, extract: (ChartImuPoint) -> Triple<Float, Float, Float>, steps: FloatArray): Float {
    var observedMax = 0f
    for (pt in points) {
        val (x, y, z) = extract(pt)
        observedMax = max(observedMax, max(abs(x), max(abs(y), abs(z))))
    }
    val padded = observedMax * 1.15f
    return steps.firstOrNull { it >= padded } ?: max(steps.last(), padded)
}

@Composable
private fun ImuMiniChart(
    title: String,
    unit: String,
    points: List<ChartImuPoint>,
    extractSeries: (ChartImuPoint) -> Triple<Float, Float, Float>,
    scaleSteps: FloatArray,
) {
    val gridColor = MaterialTheme.colorScheme.outline.copy(alpha = 0.45f)
    val labelColor = MaterialTheme.colorScheme.onSurfaceVariant
    val scale = pickNiceAutoScale(points, extractSeries, scaleSteps)
    val spanSec = (points.size / 20.0).coerceAtLeast(0.5)
    val scaleStr = if (scale < 10f) String.format(Locale.US, "%.1f", scale) else scale.toInt().toString()

    val colorX = Color(0xFFEF4444)
    val colorY = Color(0xFF10B981)
    val colorZ = Color(0xFF3B82F6)

    Column(verticalArrangement = Arrangement.spacedBy(4.dp)) {
        Row(
            modifier = Modifier.fillMaxWidth(),
            horizontalArrangement = Arrangement.SpaceBetween,
            verticalAlignment = Alignment.CenterVertically,
        ) {
            Text(
                "$title ($unit) · Auto ±$scaleStr$unit",
                style = MaterialTheme.typography.labelMedium,
                fontWeight = FontWeight.SemiBold,
            )
            Row(horizontalArrangement = Arrangement.spacedBy(8.dp), verticalAlignment = Alignment.CenterVertically) {
                LegendSwatch("X", colorX)
                LegendSwatch("Y", colorY)
                LegendSwatch("Z", colorZ)
            }
        }

        Row(
            modifier = Modifier.fillMaxWidth(),
            verticalAlignment = Alignment.CenterVertically,
        ) {
            Column(
                modifier = Modifier
                    .width(46.dp)
                    .height(112.dp),
                verticalArrangement = Arrangement.SpaceBetween,
                horizontalAlignment = Alignment.End,
            ) {
                Text("+$scaleStr", style = MaterialTheme.typography.labelSmall, fontFamily = FontFamily.Monospace, color = labelColor)
                Text("0", style = MaterialTheme.typography.labelSmall, fontFamily = FontFamily.Monospace, color = labelColor)
                Text("-$scaleStr", style = MaterialTheme.typography.labelSmall, fontFamily = FontFamily.Monospace, color = labelColor)
            }
            Spacer(Modifier.width(6.dp))
            Canvas(
                modifier = Modifier
                    .weight(1f)
                    .height(112.dp),
            ) {
                val midY = size.height / 2f
                val dash = PathEffect.dashPathEffect(floatArrayOf(8f, 6f), 0f)
                drawLine(gridColor, Offset(0f, 2f), Offset(size.width, 2f), strokeWidth = 1f, pathEffect = dash)
                drawLine(gridColor, Offset(0f, midY), Offset(size.width, midY), strokeWidth = 1.8f)
                drawLine(gridColor, Offset(0f, size.height - 2f), Offset(size.width, size.height - 2f), strokeWidth = 1f, pathEffect = dash)
                if (points.size < 2) return@Canvas

                val stepX = size.width / (points.size - 1).coerceAtLeast(1)
                fun toY(v: Float): Float = midY - (v / scale).coerceIn(-1f, 1f) * (size.height * 0.46f)

                for (i in 0 until points.size - 1) {
                    val x0 = i * stepX
                    val x1 = (i + 1) * stepX
                    val a = extractSeries(points[i])
                    val b = extractSeries(points[i + 1])
                    drawLine(colorX, Offset(x0, toY(a.first)), Offset(x1, toY(b.first)), strokeWidth = 2.4f)
                    drawLine(colorY, Offset(x0, toY(a.second)), Offset(x1, toY(b.second)), strokeWidth = 2.4f)
                    drawLine(colorZ, Offset(x0, toY(a.third)), Offset(x1, toY(b.third)), strokeWidth = 2.4f)
                }
            }
        }

        Row(
            modifier = Modifier
                .fillMaxWidth()
                .padding(start = 52.dp),
            horizontalArrangement = Arrangement.SpaceBetween,
        ) {
            Text(String.format(Locale.US, "-%.1fs", spanSec), style = MaterialTheme.typography.labelSmall, color = labelColor)
            Text(String.format(Locale.US, "-%.1fs", spanSec / 2.0), style = MaterialTheme.typography.labelSmall, color = labelColor)
            Text("0s", style = MaterialTheme.typography.labelSmall, color = labelColor)
        }
    }
}

@Composable
private fun LegendSwatch(axis: String, color: Color) {
    Row(verticalAlignment = Alignment.CenterVertically, horizontalArrangement = Arrangement.spacedBy(3.dp)) {
        Box(
            modifier = Modifier
                .size(8.dp)
                .background(color, RoundedCornerShape(2.dp)),
        )
        Text(axis, style = MaterialTheme.typography.labelSmall, fontWeight = FontWeight.SemiBold)
    }
}

@Composable
private fun MetricTile(
    title: String,
    value: String,
    modifier: Modifier = Modifier,
    highlightColor: Color? = null,
) {
    Card(modifier = modifier) {
        Column(modifier = Modifier.padding(12.dp)) {
            Text(
                text = title,
                style = MaterialTheme.typography.labelMedium,
                color = MaterialTheme.colorScheme.onSurfaceVariant,
                maxLines = 1,
                overflow = TextOverflow.Ellipsis,
            )
            Spacer(Modifier.height(4.dp))
            Text(
                text = value,
                style = MaterialTheme.typography.titleMedium,
                fontWeight = FontWeight.Bold,
                fontFamily = FontFamily.Monospace,
                color = highlightColor ?: MaterialTheme.colorScheme.onSurface,
                maxLines = 1,
            )
        }
    }
}

@Composable
private fun LastCompletedCompactCard(
    done: CompletedSessionSummary,
    trialId: Int,
    onInspect: () -> Unit,
) {
    val qColor = when (done.signalQuality) {
        "PASS" -> StatusColors.PassGreen
        "WARNING" -> StatusColors.WarningAmber
        else -> StatusColors.ErrorRed
    }
    Card(modifier = Modifier.fillMaxWidth()) {
        Column(
            modifier = Modifier.padding(14.dp),
            verticalArrangement = Arrangement.spacedBy(6.dp),
        ) {
            Row(
                modifier = Modifier.fillMaxWidth(),
                horizontalArrangement = Arrangement.SpaceBetween,
                verticalAlignment = Alignment.CenterVertically,
            ) {
                Text("Phiên vừa xong · #$trialId", style = MaterialTheme.typography.titleSmall, fontWeight = FontWeight.Bold)
                StatusBadge(label = done.signalQuality, color = qColor)
            }
            Text(
                text = "${done.uniqueSamplesReceived} mẫu · ${formatDurationClock(done.actualElapsedSec)} · ${formatStopReasonVi(done.stopReason)}",
                style = MaterialTheme.typography.bodySmall,
            )
            if (done.errorReasons.isNotEmpty() || done.warningReasons.isNotEmpty()) {
                val msg = (done.errorReasons + done.warningReasons).joinToString(", ")
                Text(msg, style = MaterialTheme.typography.labelSmall, color = qColor)
            }
            OutlinedButton(onClick = onInspect, modifier = Modifier.fillMaxWidth()) {
                Text("Xem chi tiết & Gắn nhãn")
            }
        }
    }
}

@Composable
private fun SectionLabel(text: String) {
    Text(
        text = text,
        style = MaterialTheme.typography.labelLarge,
        fontWeight = FontWeight.SemiBold,
        color = MaterialTheme.colorScheme.onSurfaceVariant,
    )
}

@Composable
private fun ToggleRow(
    label: String,
    checked: Boolean,
    onCheckedChange: (Boolean) -> Unit,
) {
    Row(
        modifier = Modifier.fillMaxWidth(),
        horizontalArrangement = Arrangement.SpaceBetween,
        verticalAlignment = Alignment.CenterVertically,
    ) {
        Text(
            text = label,
            style = MaterialTheme.typography.bodyMedium,
            modifier = Modifier
                .weight(1f)
                .padding(end = 12.dp),
        )
        Switch(checked = checked, onCheckedChange = onCheckedChange)
    }
}
