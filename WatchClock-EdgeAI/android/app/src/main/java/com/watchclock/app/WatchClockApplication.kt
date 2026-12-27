package com.watchclock.app

import android.app.Application
import com.watchclock.app.ble.BleConnectionManager
import com.watchclock.app.recording.AndroidRecordingForegroundBridge
import com.watchclock.app.recording.BleManagerRecordingTransport
import com.watchclock.app.recording.RecordingSessionController
import com.watchclock.app.storage.CollectorPreferences
import com.watchclock.app.storage.LocalSessionExportPort
import com.watchclock.app.storage.SessionExportPort
import com.watchclock.app.storage.SessionStorageRepository

class WatchClockApplication : Application() {
    val bleConnectionManager: BleConnectionManager by lazy {
        BleConnectionManager(this)
    }

    val recordingRepository: SessionStorageRepository by lazy {
        SessionStorageRepository(RecordingSessionController.defaultSessionsRootDir(this))
    }

    val collectorPreferences: CollectorPreferences by lazy {
        CollectorPreferences(this)
    }

    val sessionExportPort: SessionExportPort by lazy {
        LocalSessionExportPort()
    }

    val recordingController: RecordingSessionController by lazy {
        RecordingSessionController(
            transport = BleManagerRecordingTransport(bleConnectionManager),
            repository = recordingRepository,
            foregroundBridge = AndroidRecordingForegroundBridge(this),
        )
    }

    override fun onCreate() {
        super.onCreate()
        recordingController.recoverIncompleteSessionsAsync()
    }

    override fun onTerminate() {
        super.onTerminate()
        bleConnectionManager.release()
    }
}
