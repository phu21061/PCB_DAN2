package com.watchclock.app.ui

import androidx.compose.foundation.isSystemInDarkTheme
import androidx.compose.material3.MaterialTheme
import androidx.compose.material3.darkColorScheme
import androidx.compose.material3.lightColorScheme
import androidx.compose.runtime.Composable
import androidx.compose.runtime.CompositionLocalProvider
import androidx.compose.runtime.ReadOnlyComposable
import androidx.compose.runtime.staticCompositionLocalOf
import androidx.compose.ui.graphics.Color
import com.watchclock.app.storage.ThemePreference

private val OutdoorLightColorScheme = lightColorScheme(
    primary = Color(0xFF0B57D0),
    onPrimary = Color.White,
    primaryContainer = Color(0xFFD3E3FD),
    onPrimaryContainer = Color(0xFF041E49),
    secondary = Color(0xFF0E7490),
    onSecondary = Color.White,
    secondaryContainer = Color(0xFFCFFAFE),
    onSecondaryContainer = Color(0xFF083344),
    tertiary = Color(0xFF047857),
    background = Color(0xFFF6F8FC),
    onBackground = Color(0xFF0F172A),
    surface = Color(0xFFFFFFFF),
    onSurface = Color(0xFF0F172A),
    surfaceVariant = Color(0xFFE2E8F0),
    onSurfaceVariant = Color(0xFF334155),
    error = Color(0xFFB91C1C),
    onError = Color.White,
    errorContainer = Color(0xFFFEE2E2),
    onErrorContainer = Color(0xFF7F1D1D),
    outline = Color(0xFF64748B),
)

private val OutdoorDarkColorScheme = darkColorScheme(
    primary = Color(0xFF60A5FA),
    onPrimary = Color(0xFF062044),
    primaryContainer = Color(0xFF1E3A8A),
    onPrimaryContainer = Color(0xFFDBEAFE),
    secondary = Color(0xFF22D3EE),
    onSecondary = Color(0xFF083344),
    secondaryContainer = Color(0xFF164E63),
    onSecondaryContainer = Color(0xFFCFFAFE),
    tertiary = Color(0xFF34D399),
    background = Color(0xFF0B1220),
    onBackground = Color(0xFFF8FAFC),
    surface = Color(0xFF111B2E),
    onSurface = Color(0xFFF8FAFC),
    surfaceVariant = Color(0xFF1E293B),
    onSurfaceVariant = Color(0xFFE2E8F0),
    error = Color(0xFFFF6B6B),
    onError = Color(0xFF3B0606),
    errorContainer = Color(0xFF7F1D1D),
    onErrorContainer = Color(0xFFFEE2E2),
    outline = Color(0xFF94A3B8),
)

data class WatchStatusPalette(
    val passGreen: Color,
    val warningAmber: Color,
    val errorRed: Color,
    val neutralSlate: Color,
)

private val LightStatusPalette = WatchStatusPalette(
    passGreen = Color(0xFF15803D),
    warningAmber = Color(0xFFB45309),
    errorRed = Color(0xFFB91C1C),
    neutralSlate = Color(0xFF475569),
)

private val DarkStatusPalette = WatchStatusPalette(
    passGreen = Color(0xFF4ADE80),
    warningAmber = Color(0xFFFBBF24),
    errorRed = Color(0xFFFF7A7A),
    neutralSlate = Color(0xFFCBD5E1),
)

val LocalStatusPalette = staticCompositionLocalOf { LightStatusPalette }

object StatusColors {
    val PassGreen: Color
        @Composable
        @ReadOnlyComposable
        get() = LocalStatusPalette.current.passGreen

    val WarningAmber: Color
        @Composable
        @ReadOnlyComposable
        get() = LocalStatusPalette.current.warningAmber

    val ErrorRed: Color
        @Composable
        @ReadOnlyComposable
        get() = LocalStatusPalette.current.errorRed

    val NeutralSlate: Color
        @Composable
        @ReadOnlyComposable
        get() = LocalStatusPalette.current.neutralSlate
}

@Composable
fun WatchClockTheme(
    preference: ThemePreference,
    content: @Composable () -> Unit,
) {
    val useDark = when (preference) {
        ThemePreference.SYSTEM -> isSystemInDarkTheme()
        ThemePreference.LIGHT -> false
        ThemePreference.DARK -> true
    }
    val statusPalette = if (useDark) DarkStatusPalette else LightStatusPalette
    CompositionLocalProvider(LocalStatusPalette provides statusPalette) {
        MaterialTheme(
            colorScheme = if (useDark) OutdoorDarkColorScheme else OutdoorLightColorScheme,
            content = content,
        )
    }
}
