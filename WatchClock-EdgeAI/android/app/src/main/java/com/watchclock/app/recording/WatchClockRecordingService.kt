package com.watchclock.app.recording

import android.annotation.SuppressLint
import android.app.Notification
import android.app.NotificationChannel
import android.app.NotificationManager
import android.app.PendingIntent
import android.app.Service
import android.content.Context
import android.content.Intent
import android.content.pm.ServiceInfo
import android.os.Build
import android.os.IBinder
import android.os.PowerManager
import android.util.Log
import androidx.core.app.NotificationCompat
import androidx.core.app.ServiceCompat
import androidx.core.content.ContextCompat
import com.watchclock.app.MainActivity
import com.watchclock.app.WatchClockApplication
import com.watchclock.app.ble.BlePermissionHelper
import com.watchclock.app.storage.CompletedSessionSummary
import kotlinx.coroutines.CoroutineScope
import kotlinx.coroutines.Dispatchers
import kotlinx.coroutines.Job
import kotlinx.coroutines.SupervisorJob
import kotlinx.coroutines.cancel
import kotlinx.coroutines.launch
import java.util.Locale

/**
 * ForegroundService (type connectedDevice) keeping BLE 200 Hz IMU recording alive
 * when screen locks or Activity goes to background (Android 13+, M07.3).
 */
class WatchClockRecordingService : Service() {
    private val serviceScope = CoroutineScope(SupervisorJob() + Dispatchers.Main.immediate)
    private var snapshotJob: Job? = null
    private var wakeLock: PowerManager.WakeLock? = null
    private var lastNotifySec: Int = -1
    private var lastNotifyMarks: Int = -1
    private var lastNotifyState: RecordingState? = null
    private var lastNotifyMonoMs: Long = 0L

    override fun onBind(intent: Intent?): IBinder? = null

    override fun onCreate() {
        super.onCreate()
        ensureNotificationChannels(this)
    }

    override fun onStartCommand(intent: Intent?, flags: Int, startId: Int): Int {
        val action = intent?.action
        val app = applicationContext as WatchClockApplication
        val controller = app.recordingController

        when (action) {
            ACTION_STOP_RECORDING -> {
                Log.w(LOG_TAG, "Notification STOP action clicked")
                serviceScope.launch {
                    controller.stopRecording(
                        userRequested = true,
                        stopReason = RecordingSessionController.STOP_REASON_USER_NOTIFICATION,
                    )
                }
                return START_NOT_STICKY
            }

            ACTION_MARK_EVENT -> {
                Log.w(LOG_TAG, "Notification MARK action clicked")
                serviceScope.launch {
                    controller.markEvent()
                }
                return START_NOT_STICKY
            }
        }

        val label = intent?.getStringExtra(EXTRA_LABEL) ?: "UNLABELED_IDLE"
        val snap = controller.snapshot.value
        val notification = buildRecordingNotification(
            context = this,
            state = snap.state,
            labelName = snap.config.labelId.name.ifEmpty { label },
            elapsedSec = snap.elapsedSec,
            samplesReceived = snap.samplesReceived,
            marksCount = snap.marksCount,
        )

        val fgsType = if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.Q) {
            ServiceInfo.FOREGROUND_SERVICE_TYPE_CONNECTED_DEVICE
        } else {
            0
        }
        ServiceCompat.startForeground(this, NOTIFICATION_ID, notification, fgsType)
        lastNotifyMonoMs = System.nanoTime() / 1_000_000L
        Log.w(LOG_TAG, "startForeground id=$NOTIFICATION_ID channel=$CHANNEL_RECORDING_ID type=$fgsType")
        acquireBoundedWakeLock()
        startObservingController(controller)
        return START_NOT_STICKY
    }

    private fun startObservingController(controller: RecordingSessionController) {
        if (snapshotJob != null) return
        val nm = getSystemService(NotificationManager::class.java)
        snapshotJob = serviceScope.launch {
            controller.snapshot.collect { snap ->
                if (snap.state == RecordingState.IDLE) {
                    return@collect
                }
                val secInt = snap.elapsedSec.toInt()
                val nowMs = System.nanoTime() / 1_000_000L
                val stateChanged = snap.state != lastNotifyState || snap.marksCount != lastNotifyMarks
                val oneHzElapsed = secInt != lastNotifySec && (nowMs - lastNotifyMonoMs) >= 900L
                if (stateChanged || oneHzElapsed) {
                    lastNotifySec = secInt
                    lastNotifyMarks = snap.marksCount
                    lastNotifyState = snap.state
                    lastNotifyMonoMs = nowMs
                    if (BlePermissionHelper.hasNotificationPermission(this@WatchClockRecordingService)) {
                        nm?.notify(
                            NOTIFICATION_ID,
                            buildRecordingNotification(
                                context = this@WatchClockRecordingService,
                                state = snap.state,
                                labelName = snap.config.labelId.name,
                                elapsedSec = snap.elapsedSec,
                                samplesReceived = snap.samplesReceived,
                                marksCount = snap.marksCount,
                            ),
                        )
                    }
                }
            }
        }
    }

    private fun acquireBoundedWakeLock() {
        val pm = getSystemService(PowerManager::class.java) ?: return
        val current = wakeLock
        if (current != null && current.isHeld) return
        val lock = pm.newWakeLock(PowerManager.PARTIAL_WAKE_LOCK, WAKE_LOCK_TAG).apply {
            setReferenceCounted(false)
        }
        lock.acquire(MAX_WAKELOCK_MS)
        wakeLock = lock
        Log.w(LOG_TAG, "Acquired PARTIAL_WAKE_LOCK (timeout=${MAX_WAKELOCK_MS / 1000}s)")
    }

    private fun releaseWakeLock() {
        val lock = wakeLock ?: return
        wakeLock = null
        if (lock.isHeld) {
            runCatching { lock.release() }
            Log.w(LOG_TAG, "Released PARTIAL_WAKE_LOCK")
        }
    }

    override fun onDestroy() {
        snapshotJob?.cancel()
        snapshotJob = null
        serviceScope.cancel()
        releaseWakeLock()
        Log.w(LOG_TAG, "Service onDestroy -> ForegroundService stopped")
        super.onDestroy()
    }

    companion object {
        private const val LOG_TAG = "WatchClockRec"
        private const val LEGACY_CHANNEL_ID = "watch_clock_recording"
        const val CHANNEL_RECORDING_ID = "watch_clock_recording_v2"
        const val CHANNEL_RESULTS_ID = "watch_clock_results"
        const val NOTIFICATION_ID = 7301
        const val NOTIFICATION_RESULT_ID = 7302
        private const val WAKE_LOCK_TAG = "watch_clock:RecordingWakeLock"
        private const val MAX_WAKELOCK_MS = 30L * 60L * 1000L

        const val ACTION_START_FOREGROUND = "com.watchclock.app.action.START_FOREGROUND"
        const val ACTION_STOP_RECORDING = "com.watchclock.app.action.STOP_RECORDING"
        const val ACTION_MARK_EVENT = "com.watchclock.app.action.MARK_EVENT"
        private const val EXTRA_LABEL = "extra_label"
        private const val EXTRA_DURATION_SEC = "extra_duration_sec"

        fun start(context: Context, labelName: String, durationTargetSec: Double) {
            ensureNotificationChannels(context)
            val intent = Intent(context, WatchClockRecordingService::class.java).apply {
                action = ACTION_START_FOREGROUND
                putExtra(EXTRA_LABEL, labelName)
                putExtra(EXTRA_DURATION_SEC, durationTargetSec)
            }
            ContextCompat.startForegroundService(context, intent)
        }

        fun stop(context: Context) {
            context.stopService(Intent(context, WatchClockRecordingService::class.java))
        }

        fun stopAndNotifyResult(
            context: Context,
            summary: CompletedSessionSummary,
            errorMessage: String?,
        ) {
            ensureNotificationChannels(context)
            stop(context)
            postCompletionNotification(context, summary, errorMessage)
        }

        fun ensureNotificationChannels(context: Context) {
            if (Build.VERSION.SDK_INT < Build.VERSION_CODES.O) return
            val nm = context.getSystemService(NotificationManager::class.java) ?: return

            // Legacy v1 channel used IMPORTANCE_LOW (suppressed on ColorOS lock screen); remove cleanly.
            runCatching { nm.deleteNotificationChannel(LEGACY_CHANNEL_ID) }

            if (nm.getNotificationChannel(CHANNEL_RECORDING_ID) == null) {
                val recChannel = NotificationChannel(
                    CHANNEL_RECORDING_ID,
                    "Đang ghi dữ liệu IMU",
                    NotificationManager.IMPORTANCE_DEFAULT,
                ).apply {
                    description = "Hiển thị trạng thái ghi BLE 200 Hz và nút MARK/STOP khi khóa màn hình"
                    setSound(null, null)
                    enableVibration(false)
                    enableLights(false)
                    setShowBadge(false)
                    lockscreenVisibility = Notification.VISIBILITY_PUBLIC
                }
                nm.createNotificationChannel(recChannel)
            }

            if (nm.getNotificationChannel(CHANNEL_RESULTS_ID) == null) {
                val resultChannel = NotificationChannel(
                    CHANNEL_RESULTS_ID,
                    "Kết quả phiên ghi",
                    NotificationManager.IMPORTANCE_DEFAULT,
                ).apply {
                    description = "Thông báo sau khi hoàn tất hoặc lỗi phiên ghi IMU"
                    setSound(null, null)
                    enableVibration(false)
                    enableLights(false)
                    setShowBadge(true)
                    lockscreenVisibility = Notification.VISIBILITY_PUBLIC
                }
                nm.createNotificationChannel(resultChannel)
            }
        }

        private fun buildRecordingNotification(
            context: Context,
            state: RecordingState,
            labelName: String,
            elapsedSec: Double,
            samplesReceived: Int,
            marksCount: Int,
        ): Notification {
            val openIntent = PendingIntent.getActivity(
                context,
                100,
                Intent(context, MainActivity::class.java).apply {
                    flags = Intent.FLAG_ACTIVITY_SINGLE_TOP or Intent.FLAG_ACTIVITY_CLEAR_TOP
                },
                PendingIntent.FLAG_UPDATE_CURRENT or PendingIntent.FLAG_IMMUTABLE,
            )

            val stopIntent = PendingIntent.getService(
                context,
                101,
                Intent(context, WatchClockRecordingService::class.java).apply {
                    action = ACTION_STOP_RECORDING
                },
                PendingIntent.FLAG_UPDATE_CURRENT or PendingIntent.FLAG_IMMUTABLE,
            )

            val markIntent = PendingIntent.getService(
                context,
                102,
                Intent(context, WatchClockRecordingService::class.java).apply {
                    action = ACTION_MARK_EVENT
                },
                PendingIntent.FLAG_UPDATE_CURRENT or PendingIntent.FLAG_IMMUTABLE,
            )

            val statusText = String.format(
                Locale.US,
                "%s · %.0fs · %d mẫu · MARK %d",
                state.name,
                elapsedSec,
                samplesReceived,
                marksCount,
            )

            val builder = NotificationCompat.Builder(context, CHANNEL_RECORDING_ID)
                .setSmallIcon(android.R.drawable.ic_media_play)
                .setContentTitle("watch_clock · $labelName")
                .setContentText(statusText)
                .setCategory(NotificationCompat.CATEGORY_SERVICE)
                .setVisibility(NotificationCompat.VISIBILITY_PUBLIC)
                .setOngoing(true)
                .setOnlyAlertOnce(true)
                .setSilent(true)
                .setContentIntent(openIntent)
                .setForegroundServiceBehavior(NotificationCompat.FOREGROUND_SERVICE_IMMEDIATE)

            if (state == RecordingState.RECORDING) {
                builder.addAction(android.R.drawable.ic_input_add, "MARK", markIntent)
            }
            builder.addAction(android.R.drawable.ic_media_pause, "STOP", stopIntent)
            return builder.build()
        }

        @SuppressLint("MissingPermission")
        private fun postCompletionNotification(
            context: Context,
            summary: CompletedSessionSummary,
            errorMessage: String?,
        ) {
            if (!BlePermissionHelper.hasNotificationPermission(context)) {
                Log.w(LOG_TAG, "Skip result notification: POST_NOTIFICATIONS not granted")
                return
            }
            val nm = context.getSystemService(NotificationManager::class.java) ?: return
            val openIntent = PendingIntent.getActivity(
                context,
                103,
                Intent(context, MainActivity::class.java).apply {
                    flags = Intent.FLAG_ACTIVITY_SINGLE_TOP or Intent.FLAG_ACTIVITY_CLEAR_TOP
                },
                PendingIntent.FLAG_UPDATE_CURRENT or PendingIntent.FLAG_IMMUTABLE,
            )

            val isError = !summary.signalOk || !errorMessage.isNullOrBlank()
            val title = if (isError) {
                "Lỗi ghi IMU: ${summary.stem}"
            } else {
                "Đã lưu phiên ${summary.stem} (${summary.signalQuality})"
            }
            val stopNote = String.format(
                Locale.US,
                "Dừng: %s (%.1f/%.0fs)",
                summary.stopReason,
                summary.actualElapsedSec,
                summary.durationTargetSec,
            )

            val body = if (isError) {
                val reasons = buildList {
                    if (!errorMessage.isNullOrBlank()) add(errorMessage)
                    addAll(summary.errorReasons)
                }.joinToString(", ").ifEmpty { "Lỗi không xác định" }
                val fileState = if (summary.binBytes > 0L) {
                    "Đã giữ ${summary.binBytes} B (${summary.uniqueSamplesReceived} mẫu) tại ${summary.stem}.bin"
                } else {
                    "Chưa lưu được dữ liệu BIN"
                }
                "Nguyên nhân: $reasons | $fileState | $stopNote"
            } else {
                val warnNote = if (summary.warningReasons.isNotEmpty()) {
                    " · Cảnh báo: ${summary.warningReasons.joinToString(",")}"
                } else {
                    ""
                }
                String.format(
                    Locale.US,
                    "%d mẫu · %d B · %s.bin · %s%s",
                    summary.uniqueSamplesReceived,
                    summary.binBytes,
                    summary.stem,
                    stopNote,
                    warnNote,
                )
            }

            val notif = NotificationCompat.Builder(context, CHANNEL_RESULTS_ID)
                .setSmallIcon(
                    if (isError) android.R.drawable.stat_notify_error else android.R.drawable.stat_sys_download_done,
                )
                .setContentTitle(title)
                .setContentText(body)
                .setStyle(NotificationCompat.BigTextStyle().bigText(body))
                .setVisibility(NotificationCompat.VISIBILITY_PUBLIC)
                .setAutoCancel(true)
                .setOngoing(false)
                .setSilent(true)
                .setContentIntent(openIntent)
                .build()

            nm.notify(NOTIFICATION_RESULT_ID, notif)
            Log.w(LOG_TAG, "Posted result notification id=$NOTIFICATION_RESULT_ID q=${summary.signalQuality}")
        }
    }
}
