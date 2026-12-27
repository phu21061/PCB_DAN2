package com.watchclock.app.ble

import kotlinx.coroutines.async
import kotlinx.coroutines.delay
import kotlinx.coroutines.test.runTest
import org.junit.Assert.assertEquals
import org.junit.Assert.assertFalse
import org.junit.Assert.assertTrue
import org.junit.Test
import java.util.concurrent.atomic.AtomicInteger

class GattOperationQueueTest {

    @Test
    fun `operations execute strictly sequentially without overlap`() = runTest {
        val queue = GattOperationQueue(defaultTimeoutMs = 2_000L)
        val inFlight = AtomicInteger(0)
        val overlapSeen = AtomicInteger(0)
        val order = mutableListOf<String>()

        val first = async {
            queue.execute<String>("op1") {
                if (inFlight.incrementAndGet() > 1) overlapSeen.incrementAndGet()
                true
            }
        }
        delay(20)
        val second = async {
            queue.execute<String>("op2") {
                if (inFlight.incrementAndGet() > 1) overlapSeen.incrementAndGet()
                true
            }
        }

        delay(30)
        order.add("op1")
        inFlight.decrementAndGet()
        queue.completeSuccess("res1")

        delay(30)
        order.add("op2")
        inFlight.decrementAndGet()
        queue.completeSuccess("res2")

        assertEquals("res1", first.await())
        assertEquals("res2", second.await())
        assertEquals(0, overlapSeen.get())
        assertEquals(listOf("op1", "op2"), order)
    }

    @Test
    fun `cancelAll fails active operation on unexpected disconnect`() = runTest {
        val queue = GattOperationQueue(defaultTimeoutMs = 2_000L)
        val deferred = async {
            runCatching {
                queue.execute<Unit>("readStatus", sessionId = 1L) { true }
            }
        }
        delay(20)
        // Completion from an older sessionId must be ignored cleanly.
        queue.completeSuccess(Unit, sessionId = 999L)
        assertFalse(deferred.isCompleted)

        queue.cancelAll("GATT disconnected (status=8)")

        val result = deferred.await()
        assertTrue(result.isFailure)
        assertTrue(result.exceptionOrNull()?.message?.contains("GATT disconnected") == true)
    }

    @Test
    fun `timeout fails stalled GATT operation cleanly`() = runTest {
        val queue = GattOperationQueue(defaultTimeoutMs = 150L)
        val result = runCatching {
            queue.execute<Unit>("stalledOp", sessionId = 2L, timeoutMs = 100L) { true }
        }
        assertTrue(result.isFailure)
    }
}
