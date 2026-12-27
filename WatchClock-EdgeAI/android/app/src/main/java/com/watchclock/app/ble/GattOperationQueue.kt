package com.watchclock.app.ble

import kotlinx.coroutines.CompletableDeferred
import kotlinx.coroutines.sync.Mutex
import kotlinx.coroutines.sync.withLock
import kotlinx.coroutines.withTimeout

/**
 * Serializes Android BluetoothGatt asynchronous operations so at most one
 * GATT procedure is in-flight at any moment, scoped by connection generation ID.
 */
class GattOperationQueue(
    private val defaultTimeoutMs: Long = 5_000L,
) {
    private val executionMutex = Mutex()
    private val lock = Any()
    private var activeName: String? = null
    private var activeSessionId: Long = 0L
    private var activeDeferred: CompletableDeferred<Any?>? = null

    suspend fun <T> execute(
        operationName: String,
        sessionId: Long = 0L,
        timeoutMs: Long = defaultTimeoutMs,
        starter: () -> Boolean,
    ): T {
        return executionMutex.withLock {
            val deferred = CompletableDeferred<Any?>()
            synchronized(lock) {
                activeName = operationName
                activeSessionId = sessionId
                activeDeferred = deferred
            }

            val accepted = try {
                starter()
            } catch (t: Throwable) {
                clearIfCurrent(deferred)
                throw IllegalStateException("$operationName threw while starting: ${t.message}", t)
            }

            if (!accepted) {
                clearIfCurrent(deferred)
                throw IllegalStateException("$operationName rejected by Android BluetoothGatt")
            }

            try {
                @Suppress("UNCHECKED_CAST")
                withTimeout(timeoutMs) {
                    deferred.await() as T
                }
            } finally {
                clearIfCurrent(deferred)
            }
        }
    }

    fun completeSuccess(value: Any? = Unit, sessionId: Long? = null) {
        val deferred = popActiveIfMatches(sessionId) ?: return
        deferred.complete(value)
    }

    fun completeFailure(message: String, cause: Throwable? = null, sessionId: Long? = null) {
        val (name, deferred) = popActiveWithNameIfMatches(sessionId) ?: return
        deferred.completeExceptionally(
            IllegalStateException("${name ?: "GATT operation"} failed: $message", cause),
        )
    }

    fun cancelAll(reason: String) {
        val (name, deferred) = popActiveWithNameIfMatches(null) ?: return
        deferred.completeExceptionally(
            IllegalStateException("${name ?: "GATT operation"} cancelled: $reason"),
        )
    }

    private fun popActiveIfMatches(sessionId: Long?): CompletableDeferred<Any?>? = synchronized(lock) {
        val current = activeDeferred ?: return@synchronized null
        if (sessionId != null && activeSessionId != 0L && sessionId != activeSessionId) {
            return@synchronized null
        }
        activeDeferred = null
        activeName = null
        activeSessionId = 0L
        current
    }

    private fun popActiveWithNameIfMatches(
        sessionId: Long?,
    ): Pair<String?, CompletableDeferred<Any?>>? = synchronized(lock) {
        val current = activeDeferred ?: return@synchronized null
        if (sessionId != null && activeSessionId != 0L && sessionId != activeSessionId) {
            return@synchronized null
        }
        val name = activeName
        activeDeferred = null
        activeName = null
        activeSessionId = 0L
        name to current
    }

    private fun clearIfCurrent(deferred: CompletableDeferred<Any?>) {
        synchronized(lock) {
            if (activeDeferred === deferred) {
                activeDeferred = null
                activeName = null
                activeSessionId = 0L
            }
        }
    }
}
