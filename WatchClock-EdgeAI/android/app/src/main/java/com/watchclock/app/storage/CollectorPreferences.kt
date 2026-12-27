package com.watchclock.app.storage

import android.content.Context

enum class ThemePreference(val label: String) {
    SYSTEM("Hệ thống"),
    LIGHT("Sáng (Ngoài trời)"),
    DARK("Tối"),
}

data class CollectorFormDefaults(
    val participantId: String = "P01",
    val sessionType: String = "PILOT",
    val activityType: String = "WALK",
    val footStrikeType: String = "UNKNOWN",
    val speedText: String = "",
    val environment: String = "Outdoor",
    val surface: String = "Asphalt",
    val wristSide: String = "left_dorsal",
    val durationTargetSec: Double = 60.0,
    val countdownSec: Int = 5,
    val countdownAudioEnabled: Boolean = true,
    val countdownHapticEnabled: Boolean = true,
    val chartEnabled: Boolean = true,
    val themePreference: ThemePreference = ThemePreference.SYSTEM,
    val laptopSyncUrl: String = "http://localhost:8000",
    val laptopSyncPin: String = "",
) {
    /**
     * Ensures intended Foot Strike is only active for `RUN`, resetting all other
     * activities (`IDLE`, `WALK`, `STAIRS`, `JUMP`, `OTHER`) to `N_A`.
     */
    fun normalized(): CollectorFormDefaults {
        val normAct = activityType.trim().uppercase(java.util.Locale.US).ifEmpty { "WALK" }
        val normStrike = if (normAct == "RUN") {
            if (footStrikeType == "N_A" || footStrikeType.isBlank()) "UNKNOWN" else footStrikeType
        } else {
            "N_A"
        }
        return copy(activityType = normAct, footStrikeType = normStrike)
    }

    /**
     * Builds a fresh SessionRecordConfig while strictly resetting all Ground Truth labels
     * (`verifiedLabel = null`, `videoVerified = false`, `stepCountGt = null`, `fallEvent = null`).
     */
    fun toFreshRecordConfig(): SessionRecordConfig {
        val clean = normalized()
        return SessionRecordConfig(
            participantId = clean.participantId.trim().ifEmpty { "P01" },
            sessionType = clean.sessionType,
            activityType = clean.activityType,
            footStrikeType = clean.footStrikeType,
            labelId = SessionRecordConfig.resolveProtocolLabelId(clean.activityType, clean.footStrikeType),
            verifiedLabel = null,
            videoVerified = false,
            stepCountGt = null,
            fallEvent = null,
            fallVerified = false,
            durationTargetSec = clean.durationTargetSec,
            environment = clean.environment,
            surface = clean.surface,
            wristSide = clean.wristSide,
            speedKmh = clean.speedText.trim().replace(',', '.').toDoubleOrNull(),
            notes = "",
        )
    }
}

/**
 * Persists reusable collector session preferences (Participant, Activity, Duration, Theme)
 * without persisting or carrying over Ground Truth labels across sessions.
 */
class CollectorPreferences(context: Context) {
    private val prefs = context.getSharedPreferences(PREF_NAME, Context.MODE_PRIVATE)

    fun load(): CollectorFormDefaults {
        val themeName = prefs.getString(KEY_THEME, ThemePreference.SYSTEM.name)
        val theme = ThemePreference.entries.firstOrNull { it.name == themeName } ?: ThemePreference.SYSTEM
        return CollectorFormDefaults(
            participantId = prefs.getString(KEY_PARTICIPANT, "P01") ?: "P01",
            sessionType = prefs.getString(KEY_SESSION_TYPE, "PILOT") ?: "PILOT",
            activityType = prefs.getString(KEY_ACTIVITY, "WALK") ?: "WALK",
            footStrikeType = prefs.getString(KEY_FOOT_STRIKE, "N_A") ?: "N_A",
            speedText = prefs.getString(KEY_SPEED, "") ?: "",
            environment = prefs.getString(KEY_ENVIRONMENT, "Outdoor") ?: "Outdoor",
            surface = prefs.getString(KEY_SURFACE, "Asphalt") ?: "Asphalt",
            wristSide = prefs.getString(KEY_WRIST, "left_dorsal") ?: "left_dorsal",
            durationTargetSec = java.lang.Double.longBitsToDouble(
                prefs.getLong(KEY_DURATION_BITS, java.lang.Double.doubleToRawLongBits(60.0)),
            ),
            countdownSec = prefs.getInt(KEY_COUNTDOWN_SEC, 5),
            countdownAudioEnabled = prefs.getBoolean(KEY_AUDIO, true),
            countdownHapticEnabled = prefs.getBoolean(KEY_HAPTIC, true),
            chartEnabled = prefs.getBoolean(KEY_CHART, true),
            themePreference = theme,
            laptopSyncUrl = prefs.getString(KEY_SYNC_URL, "http://localhost:8000") ?: "http://localhost:8000",
            laptopSyncPin = prefs.getString(KEY_SYNC_PIN, "") ?: "",
        ).normalized()
    }

    fun save(defaults: CollectorFormDefaults) {
        val clean = defaults.normalized()
        prefs.edit()
            .putString(KEY_PARTICIPANT, clean.participantId)
            .putString(KEY_SESSION_TYPE, clean.sessionType)
            .putString(KEY_ACTIVITY, clean.activityType)
            .putString(KEY_FOOT_STRIKE, clean.footStrikeType)
            .putString(KEY_SPEED, clean.speedText)
            .putString(KEY_ENVIRONMENT, clean.environment)
            .putString(KEY_SURFACE, clean.surface)
            .putString(KEY_WRIST, clean.wristSide)
            .putLong(KEY_DURATION_BITS, java.lang.Double.doubleToRawLongBits(clean.durationTargetSec))
            .putInt(KEY_COUNTDOWN_SEC, clean.countdownSec)
            .putBoolean(KEY_AUDIO, clean.countdownAudioEnabled)
            .putBoolean(KEY_HAPTIC, clean.countdownHapticEnabled)
            .putBoolean(KEY_CHART, clean.chartEnabled)
            .putString(KEY_THEME, clean.themePreference.name)
            .putString(KEY_SYNC_URL, clean.laptopSyncUrl.trim())
            .putString(KEY_SYNC_PIN, clean.laptopSyncPin.trim())
            .apply()
    }

    private companion object {
        const val PREF_NAME = "watch_clock_collector_prefs"
        const val KEY_PARTICIPANT = "participant_id"
        const val KEY_SESSION_TYPE = "session_type"
        const val KEY_ACTIVITY = "activity_type"
        const val KEY_FOOT_STRIKE = "foot_strike_type"
        const val KEY_SPEED = "speed_text"
        const val KEY_ENVIRONMENT = "environment"
        const val KEY_SURFACE = "surface"
        const val KEY_WRIST = "wrist_side"
        const val KEY_DURATION_BITS = "duration_bits"
        const val KEY_COUNTDOWN_SEC = "countdown_sec"
        const val KEY_AUDIO = "countdown_audio"
        const val KEY_HAPTIC = "countdown_haptic"
        const val KEY_CHART = "chart_enabled"
        const val KEY_THEME = "theme_preference"
        const val KEY_SYNC_URL = "laptop_sync_url"
        const val KEY_SYNC_PIN = "laptop_sync_pin"
    }
}
