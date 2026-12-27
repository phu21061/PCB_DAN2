package com.watchclock.app.ui

import androidx.compose.animation.AnimatedVisibility
import androidx.compose.foundation.clickable
import androidx.compose.foundation.layout.Arrangement
import androidx.compose.foundation.layout.Column
import androidx.compose.foundation.layout.ExperimentalLayoutApi
import androidx.compose.foundation.layout.FlowRow
import androidx.compose.foundation.layout.PaddingValues
import androidx.compose.foundation.layout.Row
import androidx.compose.foundation.layout.fillMaxSize
import androidx.compose.foundation.layout.fillMaxWidth
import androidx.compose.foundation.layout.padding
import androidx.compose.foundation.lazy.LazyColumn
import androidx.compose.foundation.lazy.items
import androidx.compose.foundation.rememberScrollState
import androidx.compose.foundation.text.KeyboardOptions
import androidx.compose.foundation.verticalScroll
import androidx.compose.material3.Button
import androidx.compose.material3.Card
import androidx.compose.material3.FilterChip
import androidx.compose.material3.HorizontalDivider
import androidx.compose.material3.MaterialTheme
import androidx.compose.material3.OutlinedButton
import androidx.compose.material3.OutlinedTextField
import androidx.compose.material3.Surface
import androidx.compose.material3.Switch
import androidx.compose.material3.Text
import androidx.compose.runtime.Composable
import androidx.compose.runtime.getValue
import androidx.compose.runtime.mutableStateOf
import androidx.compose.runtime.remember
import androidx.compose.runtime.setValue
import androidx.compose.ui.Alignment
import androidx.compose.ui.Modifier
import androidx.compose.ui.text.font.FontFamily
import androidx.compose.ui.text.font.FontWeight
import androidx.compose.ui.text.input.KeyboardType
import androidx.compose.ui.unit.dp
import androidx.compose.ui.window.Dialog
import androidx.compose.ui.window.DialogProperties
import com.watchclock.app.storage.CollectorFormDefaults
import com.watchclock.app.storage.GroundTruthUpdate
import com.watchclock.app.storage.SessionExportCapability
import com.watchclock.app.storage.SessionQualityEvaluator
import com.watchclock.app.storage.StoredSessionDetail
import com.watchclock.app.storage.StoredSessionSummary
import com.watchclock.app.storage.UsabilityExplanation
import java.util.Locale

private enum class HistoryFilter(val label: String) {
    ALL("Tất cả"),
    SIGNAL_OK("Đạt tín hiệu"),
    NEED_GT("Chờ xác minh"),
}

private val VERIFIED_LABEL_OPTIONS = listOf(
    null to "Chưa xác định",
    "HEEL_STRIKE" to "HEEL_STRIKE",
    "FOREFOOT_STRIKE" to "FOREFOOT_STRIKE",
    "MIDFOOT_STRIKE" to "MIDFOOT_STRIKE",
    "UNCERTAIN" to "UNCERTAIN",
    "INVALID_SEGMENT" to "INVALID_SEGMENT",
)

@OptIn(ExperimentalLayoutApi::class)
@Composable
fun HistoryScreen(
    sessions: List<StoredSessionSummary>,
    selectedDetail: StoredSessionDetail?,
    exportCapability: SessionExportCapability,
    defaults: CollectorFormDefaults,
    onRefresh: () -> Unit,
    onSelectSession: (metaPath: String) -> Unit,
    onDismissDetail: () -> Unit,
    onSaveGroundTruth: (metaPath: String, update: GroundTruthUpdate) -> Unit,
    onTriggerExport: (metaPath: String) -> Unit,
    onTriggerBundleExport: (metaPath: String) -> Unit,
    onSyncSessionToLaptop: (metaPath: String, url: String, pin: String) -> Unit,
    onSyncAllToLaptop: (url: String, pin: String) -> Unit,
) {
    var filter by remember { mutableStateOf(HistoryFilter.ALL) }
    var showSyncCard by remember { mutableStateOf(false) }
    var syncUrl by remember(defaults.laptopSyncUrl) { mutableStateOf(defaults.laptopSyncUrl) }
    var syncPin by remember(defaults.laptopSyncPin) { mutableStateOf(defaults.laptopSyncPin) }

    val filtered = remember(sessions, filter) {
        when (filter) {
            HistoryFilter.ALL -> sessions
            HistoryFilter.SIGNAL_OK -> sessions.filter { it.signalOk }
            HistoryFilter.NEED_GT -> sessions.filter {
                it.verifiedLabel == null && !it.videoVerified && it.stepCountGt == null && !it.fallVerified
            }
        }
    }

    LazyColumn(
        modifier = Modifier.fillMaxSize(),
        contentPadding = PaddingValues(horizontal = 16.dp, vertical = 12.dp),
        verticalArrangement = Arrangement.spacedBy(10.dp),
    ) {
        item {
            FlowRow(
                modifier = Modifier.fillMaxWidth(),
                horizontalArrangement = Arrangement.SpaceBetween,
                verticalArrangement = Arrangement.spacedBy(8.dp),
            ) {
                Text(
                    "Lịch sử thu (${filtered.size}/${sessions.size})",
                    style = MaterialTheme.typography.titleMedium,
                    fontWeight = FontWeight.Bold,
                    modifier = Modifier.align(Alignment.CenterVertically),
                )
                Row(
                    modifier = Modifier.align(Alignment.CenterVertically),
                    horizontalArrangement = Arrangement.spacedBy(8.dp),
                ) {
                    OutlinedButton(
                        onClick = { showSyncCard = !showSyncCard },
                        contentPadding = PaddingValues(horizontal = 12.dp, vertical = 6.dp),
                    ) {
                        Text(
                            if (showSyncCard) "Ẩn đồng bộ" else "Đồng bộ",
                            maxLines = 1,
                            softWrap = false,
                        )
                    }
                    OutlinedButton(
                        onClick = onRefresh,
                        contentPadding = PaddingValues(horizontal = 12.dp, vertical = 6.dp),
                    ) {
                        Text("Làm mới", maxLines = 1, softWrap = false)
                    }
                }
            }
        }

        item {
            AnimatedVisibility(visible = showSyncCard) {
                Card(modifier = Modifier.fillMaxWidth()) {
                    Column(
                        modifier = Modifier.padding(12.dp),
                        verticalArrangement = Arrangement.spacedBy(8.dp),
                    ) {
                        Text("Đồng bộ về Web Collector (LAN / Wi-Fi)", fontWeight = FontWeight.Bold)
                        OutlinedTextField(
                            value = syncUrl,
                            onValueChange = { syncUrl = it },
                            label = { Text("URL Laptop (VD: http://192.168.1.x:8000)") },
                            singleLine = true,
                            modifier = Modifier.fillMaxWidth(),
                        )
                        OutlinedTextField(
                            value = syncPin,
                            onValueChange = { syncPin = it },
                            label = { Text("PIN Web Collector (nếu bật auth)") },
                            singleLine = true,
                            keyboardOptions = KeyboardOptions(keyboardType = KeyboardType.Number),
                            modifier = Modifier.fillMaxWidth(),
                        )
                        Button(
                            onClick = { onSyncAllToLaptop(syncUrl, syncPin) },
                            enabled = sessions.any { it.signalQuality != "IN_PROGRESS" },
                            modifier = Modifier.fillMaxWidth(),
                        ) {
                            Text("Đồng bộ tất cả phiên về Laptop")
                        }
                    }
                }
            }
        }

        item {
            FlowRow(horizontalArrangement = Arrangement.spacedBy(8.dp)) {
                HistoryFilter.entries.forEach { f ->
                    FilterChip(
                        selected = filter == f,
                        onClick = { filter = f },
                        label = { Text(f.label) },
                    )
                }
            }
        }

        if (filtered.isEmpty()) {
            item {
                Card(modifier = Modifier.fillMaxWidth()) {
                    Text(
                        text = "Chưa có phiên nào phù hợp bộ lọc",
                        modifier = Modifier.padding(16.dp),
                        color = MaterialTheme.colorScheme.onSurfaceVariant,
                    )
                }
            }
        } else {
            items(filtered, key = { it.metaPath }) { item ->
                HistorySessionCard(
                    item = item,
                    onClick = { onSelectSession(item.metaPath) },
                )
            }
        }
    }

    if (selectedDetail != null) {
        SessionDetailDialog(
            detail = selectedDetail,
            exportCapability = exportCapability,
            syncUrl = syncUrl,
            syncPin = syncPin,
            onDismiss = onDismissDetail,
            onSaveGroundTruth = { upd -> onSaveGroundTruth(selectedDetail.summary.metaPath, upd) },
            onTriggerExport = { onTriggerExport(selectedDetail.summary.metaPath) },
            onTriggerBundleExport = { onTriggerBundleExport(selectedDetail.summary.metaPath) },
            onSyncToLaptop = { onSyncSessionToLaptop(selectedDetail.summary.metaPath, syncUrl, syncPin) },
        )
    }
}

@OptIn(ExperimentalLayoutApi::class)
@Composable
private fun HistorySessionCard(
    item: StoredSessionSummary,
    onClick: () -> Unit,
) {
    val qColor = when (item.signalQuality) {
        "PASS" -> StatusColors.PassGreen
        "WARNING" -> StatusColors.WarningAmber
        else -> StatusColors.ErrorRed
    }
    Card(
        modifier = Modifier
            .fillMaxWidth()
            .clickable(onClick = onClick),
    ) {
        Column(
            modifier = Modifier.padding(14.dp),
            verticalArrangement = Arrangement.spacedBy(6.dp),
        ) {
            Row(
                modifier = Modifier.fillMaxWidth(),
                horizontalArrangement = Arrangement.SpaceBetween,
                verticalAlignment = Alignment.CenterVertically,
            ) {
                Text(
                    text = "${item.participantId} · Phiên #${item.trialId.toString().padStart(3, '0')} · ${item.sessionType}",
                    style = MaterialTheme.typography.titleSmall,
                    fontWeight = FontWeight.Bold,
                )
                StatusBadge(label = item.signalQuality, color = qColor)
            }

            val activityLine = if (item.intendedActivity == "RUN") {
                "RUN (${item.intendedFootStrike})"
            } else {
                item.intendedActivity
            }
            Text(
                text = "$activityLine · ${formatStopReasonVi(item.stopReason)}",
                style = MaterialTheme.typography.bodyMedium,
            )

            Text(
                text = "${formatDurationClock(item.actualElapsedSec)} · ${item.uniqueSamplesReceived} mẫu · Nhãn xác minh: ${item.verifiedLabel ?: "Chưa xác định"}",
                style = MaterialTheme.typography.bodySmall,
                color = MaterialTheme.colorScheme.onSurfaceVariant,
            )

            FlowRow(horizontalArrangement = Arrangement.spacedBy(6.dp), verticalArrangement = Arrangement.spacedBy(4.dp)) {
                UsabilityChip("Foot Strike", item.usableFor.footStrike)
                UsabilityChip("Step Counter", item.usableFor.stepCounter)
                UsabilityChip("Fall", item.usableFor.fallDetection)
            }
        }
    }
}

@Composable
private fun UsabilityChip(name: String, usable: Boolean) {
    val color = if (usable) StatusColors.PassGreen else StatusColors.NeutralSlate
    Surface(
        color = color.copy(alpha = 0.16f),
        shape = MaterialTheme.shapes.extraSmall,
    ) {
        Text(
            text = "$name: ${if (usable) "Đạt" else "Chưa đạt"}",
            modifier = Modifier.padding(horizontal = 8.dp, vertical = 3.dp),
            style = MaterialTheme.typography.labelSmall,
            color = color,
            fontWeight = FontWeight.SemiBold,
        )
    }
}

@OptIn(ExperimentalLayoutApi::class)
@Composable
private fun SessionDetailDialog(
    detail: StoredSessionDetail,
    exportCapability: SessionExportCapability,
    syncUrl: String,
    syncPin: String,
    onDismiss: () -> Unit,
    onSaveGroundTruth: (GroundTruthUpdate) -> Unit,
    onTriggerExport: () -> Unit,
    onTriggerBundleExport: () -> Unit,
    onSyncToLaptop: () -> Unit,
) {
    val s = detail.summary
    var verifiedLabel by remember(s.metaPath, s.verifiedLabel) { mutableStateOf(s.verifiedLabel) }
    var videoVerified by remember(s.metaPath, s.videoVerified) { mutableStateOf(s.videoVerified) }
    var stepText by remember(s.metaPath, s.stepCountGt) { mutableStateOf(s.stepCountGt?.toString() ?: "") }
    var fallEvent by remember(s.metaPath, s.fallEvent) { mutableStateOf(s.fallEvent) }
    var fallVerified by remember(s.metaPath, s.fallVerified) { mutableStateOf(s.fallVerified) }
    var notes by remember(s.metaPath, detail.notes) { mutableStateOf(detail.notes) }
    var showTechnical by remember(s.metaPath) { mutableStateOf(false) }
    var showFallControls by remember(s.metaPath, s.intendedActivity, s.fallEvent, s.fallVerified) {
        mutableStateOf(
            s.intendedActivity in setOf("IDLE", "JUMP", "OTHER") ||
                s.fallEvent != null ||
                s.fallVerified,
        )
    }

    val parsedStepGt = stepText.trim().takeIf { it.isNotEmpty() }?.toIntOrNull()
    val actUpper = s.intendedActivity.trim().uppercase(Locale.US)
    val showFootStrikeEditor = actUpper == "RUN" || s.verifiedLabel != null
    val showStepEditor = actUpper in setOf("WALK", "RUN", "STAIRS") || s.stepCountGt != null

    val explanation = SessionQualityEvaluator.explainUsability(
        signalOk = s.signalOk,
        intendedActivity = s.intendedActivity,
        verifiedLabel = verifiedLabel,
        videoVerified = videoVerified,
        stepCountGt = parsedStepGt,
        fallVerified = fallVerified,
        errorReasons = s.errorReasons,
    )

    Dialog(
        onDismissRequest = onDismiss,
        properties = DialogProperties(usePlatformDefaultWidth = false),
    ) {
        Surface(
            modifier = Modifier
                .fillMaxSize()
                .padding(12.dp),
            shape = MaterialTheme.shapes.large,
            tonalElevation = 4.dp,
        ) {
            Column(
                modifier = Modifier
                    .fillMaxSize()
                    .verticalScroll(rememberScrollState())
                    .padding(16.dp),
                verticalArrangement = Arrangement.spacedBy(12.dp),
            ) {
                Row(
                    modifier = Modifier.fillMaxWidth(),
                    horizontalArrangement = Arrangement.SpaceBetween,
                    verticalAlignment = Alignment.CenterVertically,
                ) {
                    Column(modifier = Modifier.weight(1f).padding(end = 8.dp)) {
                        Text(
                            text = "${s.participantId} · Phiên #${s.trialId}",
                            style = MaterialTheme.typography.titleLarge,
                            fontWeight = FontWeight.Bold,
                        )
                        Text(
                            text = "${s.intendedActivity} · ${s.sessionType} · ${formatDurationClock(s.actualElapsedSec)}",
                            style = MaterialTheme.typography.bodySmall,
                            color = MaterialTheme.colorScheme.onSurfaceVariant,
                        )
                    }
                    OutlinedButton(onClick = onDismiss) { Text("Đóng") }
                }

                // Signal Quality Card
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
                            Text("Chất lượng tín hiệu", fontWeight = FontWeight.Bold)
                            StatusBadge(
                                label = s.signalQuality,
                                color = when (s.signalQuality) {
                                    "PASS" -> StatusColors.PassGreen
                                    "WARNING" -> StatusColors.WarningAmber
                                    else -> StatusColors.ErrorRed
                                },
                            )
                        }
                        Text("Dừng phiên: ${formatStopReasonVi(s.stopReason)}")
                        Text(
                            "Tốc độ: ${s.speedKmh?.let { "$it km/h" } ?: "Chưa xác định"} · Bề mặt: ${s.surface} · ${s.environment}",
                            style = MaterialTheme.typography.bodySmall,
                        )
                        Text(
                            String.format(
                                Locale.US,
                                "Mẫu thu: %d/%d · Mất: %d · Bão hòa: %d/%d · TS lỗi: %d (%.2f%%)",
                                s.uniqueSamplesReceived,
                                s.samplesReceived,
                                detail.missingSampleCount,
                                detail.accClippingSamples,
                                detail.gyrClippingSamples,
                                detail.timestampInvalidSamples,
                                detail.timestampInvalidPct,
                            ),
                            style = MaterialTheme.typography.bodySmall,
                        )
                        if (s.errorReasons.isNotEmpty()) {
                            Text("Nguyên nhân lỗi: ${s.errorReasons.joinToString(", ")}", color = StatusColors.ErrorRed, style = MaterialTheme.typography.bodySmall)
                        }
                        if (s.warningReasons.isNotEmpty()) {
                            Text("Cảnh báo: ${s.warningReasons.joinToString(", ")}", color = StatusColors.WarningAmber, style = MaterialTheme.typography.bodySmall)
                        }
                    }
                }

                // Post-Recording Ground Truth Form
                Card(modifier = Modifier.fillMaxWidth()) {
                    Column(
                        modifier = Modifier.padding(14.dp),
                        verticalArrangement = Arrangement.spacedBy(10.dp),
                    ) {
                        Text("Xác minh Ground Truth sau khi thu", fontWeight = FontWeight.Bold)
                        Text(
                            "Nhãn chưa xác minh không được tự động dùng để huấn luyện AI. Cập nhật không làm thay đổi dữ liệu RAW.",
                            style = MaterialTheme.typography.bodySmall,
                            color = MaterialTheme.colorScheme.onSurfaceVariant,
                        )

                        if (showFootStrikeEditor) {
                            Text("Kiểu tiếp đất xác thực (Verified Label)", style = MaterialTheme.typography.labelMedium)
                            FlowRow(horizontalArrangement = Arrangement.spacedBy(8.dp), verticalArrangement = Arrangement.spacedBy(6.dp)) {
                                VERIFIED_LABEL_OPTIONS.forEach { (code, text) ->
                                    FilterChip(
                                        selected = verifiedLabel == code,
                                        onClick = { verifiedLabel = code },
                                        label = { Text(text) },
                                    )
                                }
                            }
                        }

                        Row(
                            modifier = Modifier.fillMaxWidth(),
                            horizontalArrangement = Arrangement.SpaceBetween,
                            verticalAlignment = Alignment.CenterVertically,
                        ) {
                            Text(
                                text = "Đã xác minh qua Video",
                                modifier = Modifier
                                    .weight(1f)
                                    .padding(end = 12.dp),
                            )
                            Switch(checked = videoVerified, onCheckedChange = { videoVerified = it })
                        }

                        if (showStepEditor) {
                            OutlinedTextField(
                                value = stepText,
                                onValueChange = { raw -> stepText = raw.filter { it.isDigit() }.take(6) },
                                label = { Text("Số bước thực tế (Step Count GT)") },
                                placeholder = { Text("Chưa nhập (nhập 0 nếu đứng yên)") },
                                supportingText = {
                                    Text(
                                        if (parsedStepGt == null) {
                                            "Trạng thái: Chưa nhập"
                                        } else {
                                            "Trạng thái: Đã đặt $parsedStepGt bước"
                                        },
                                    )
                                },
                                singleLine = true,
                                keyboardOptions = KeyboardOptions(keyboardType = KeyboardType.Number),
                                modifier = Modifier.fillMaxWidth(),
                            )
                        }

                        if (!showFallControls) {
                            OutlinedButton(
                                onClick = { showFallControls = true },
                                modifier = Modifier.fillMaxWidth(),
                            ) {
                                Text("Mở phần ghi nhận sự kiện té ngã (Fall)")
                            }
                        } else {
                            Text("Sự kiện té ngã (Fall Event)", style = MaterialTheme.typography.labelMedium)
                            FlowRow(horizontalArrangement = Arrangement.spacedBy(8.dp)) {
                                FilterChip(selected = fallEvent == null, onClick = { fallEvent = null }, label = { Text("Chưa xác định") })
                                FilterChip(selected = fallEvent == true, onClick = { fallEvent = true }, label = { Text("Có té ngã") })
                                FilterChip(selected = fallEvent == false, onClick = { fallEvent = false }, label = { Text("Không té ngã") })
                            }

                            Row(
                                modifier = Modifier.fillMaxWidth(),
                                horizontalArrangement = Arrangement.SpaceBetween,
                                verticalAlignment = Alignment.CenterVertically,
                            ) {
                                Text(
                                    text = "Đã xác minh nhãn Fall Detection",
                                    modifier = Modifier
                                        .weight(1f)
                                        .padding(end = 12.dp),
                                )
                                Switch(checked = fallVerified, onCheckedChange = { fallVerified = it })
                            }
                        }

                        OutlinedTextField(
                            value = notes,
                            onValueChange = { notes = it.take(240) },
                            label = { Text("Ghi chú phiên") },
                            modifier = Modifier.fillMaxWidth(),
                        )

                        HorizontalDivider()
                        Text("Giải thích điều kiện sử dụng (usable_for):", style = MaterialTheme.typography.labelMedium, fontWeight = FontWeight.SemiBold)
                        UsabilityExplainRow("Foot Strike", explanation.footStrike)
                        UsabilityExplainRow("Step Counter", explanation.stepCounter)
                        UsabilityExplainRow("Fall Detection", explanation.fallDetection)

                        Button(
                            onClick = {
                                onSaveGroundTruth(
                                    GroundTruthUpdate(
                                        verifiedLabel = verifiedLabel,
                                        videoVerified = videoVerified,
                                        stepCountGt = parsedStepGt,
                                        fallEvent = fallEvent,
                                        fallVerified = fallVerified,
                                        notes = notes,
                                    ),
                                )
                            },
                            modifier = Modifier.fillMaxWidth(),
                        ) {
                            Text("Lưu Ground Truth")
                        }
                    }
                }

                // Collapsible Technical Diagnostics Card (UUID, stem, BIN name, FIFO/queue metrics)
                Card(modifier = Modifier.fillMaxWidth()) {
                    Column(modifier = Modifier.padding(14.dp)) {
                        Row(
                            modifier = Modifier
                                .fillMaxWidth()
                                .clickable { showTechnical = !showTechnical },
                            horizontalArrangement = Arrangement.SpaceBetween,
                            verticalAlignment = Alignment.CenterVertically,
                        ) {
                            Text("Chi tiết kỹ thuật & Chẩn đoán", fontWeight = FontWeight.SemiBold)
                            Text(
                                if (showTechnical) "Thu gọn" else "Mở rộng",
                                style = MaterialTheme.typography.labelMedium,
                                color = MaterialTheme.colorScheme.primary,
                            )
                        }
                        AnimatedVisibility(visible = showTechnical) {
                            Column(
                                modifier = Modifier.padding(top = 8.dp),
                                verticalArrangement = Arrangement.spacedBy(4.dp),
                            ) {
                                Text("Stem: ${s.stem}", fontFamily = FontFamily.Monospace, style = MaterialTheme.typography.labelSmall)
                                Text("UUID: ${s.sessionUuid}", fontFamily = FontFamily.Monospace, style = MaterialTheme.typography.labelSmall)
                                Text("Dung lượng BIN: ${String.format(Locale.US, "%.1f KB (%d B)", s.binBytes / 1024.0, s.binBytes)}", fontFamily = FontFamily.Monospace, style = MaterialTheme.typography.labelSmall)
                                Text(
                                    "Dup=${detail.duplicateSampleCount} · OOO=${detail.outOfOrderSampleCount} · max_ts_run=${detail.maxTsInvalidRunSamples} · queue hwm=${detail.queueHighWatermark}, ovf=${detail.queueOverflowCount}",
                                    fontFamily = FontFamily.Monospace,
                                    style = MaterialTheme.typography.labelSmall,
                                )
                                Text(
                                    "IMU ±${detail.accelRangeG ?: 0}g / ±${detail.gyroRangeDps ?: 0}dps @ ${detail.odrHz ?: 0}Hz · MTU ${detail.effectiveMtu ?: 0} B · MARK ${detail.marksCount}",
                                    fontFamily = FontFamily.Monospace,
                                    style = MaterialTheme.typography.labelSmall,
                                )
                            }
                        }
                    }
                }

                // Export readiness card
                Card(modifier = Modifier.fillMaxWidth()) {
                    Column(
                        modifier = Modifier.padding(14.dp),
                        verticalArrangement = Arrangement.spacedBy(6.dp),
                    ) {
                        Text("Xuất dữ liệu & Đồng bộ", fontWeight = FontWeight.Bold)
                        Text(
                            exportCapability.reason,
                            style = MaterialTheme.typography.bodySmall,
                            color = MaterialTheme.colorScheme.onSurfaceVariant,
                        )
                        OutlinedButton(
                            onClick = onTriggerExport,
                            enabled = exportCapability.supported,
                            modifier = Modifier.fillMaxWidth(),
                        ) {
                            Text("Xuất CSV (${String.format(Locale.US, "%.1f KB", s.binBytes / 1024.0)})")
                        }
                        OutlinedButton(
                            onClick = onTriggerBundleExport,
                            enabled = exportCapability.supported,
                            modifier = Modifier.fillMaxWidth(),
                        ) {
                            Text("Đóng gói Bundle (.zip) giữ nguyên RAW + GT")
                        }
                        Button(
                            onClick = onSyncToLaptop,
                            enabled = exportCapability.supported && syncUrl.isNotBlank(),
                            modifier = Modifier.fillMaxWidth(),
                        ) {
                            Text("Đồng bộ phiên này về Laptop")
                        }
                    }
                }
            }
        }
    }
}

@Composable
private fun UsabilityExplainRow(
    taskName: String,
    exp: UsabilityExplanation,
) {
    val badgeColor = when {
        exp.usable -> StatusColors.PassGreen
        !exp.applicable -> StatusColors.NeutralSlate
        else -> StatusColors.WarningAmber
    }
    Column(verticalArrangement = Arrangement.spacedBy(2.dp)) {
        Row(
            modifier = Modifier.fillMaxWidth(),
            horizontalArrangement = Arrangement.SpaceBetween,
            verticalAlignment = Alignment.CenterVertically,
        ) {
            Text(taskName, style = MaterialTheme.typography.bodySmall, fontWeight = FontWeight.SemiBold)
            Text(
                text = when {
                    exp.usable -> "Đạt"
                    !exp.applicable -> "Không áp dụng"
                    else -> "Chưa đạt"
                },
                style = MaterialTheme.typography.labelMedium,
                fontWeight = FontWeight.Bold,
                color = badgeColor,
            )
        }
        Text(
            text = exp.reason,
            style = MaterialTheme.typography.labelSmall,
            color = MaterialTheme.colorScheme.onSurfaceVariant,
        )
    }
}
