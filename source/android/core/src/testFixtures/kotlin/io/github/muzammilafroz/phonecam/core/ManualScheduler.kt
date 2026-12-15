package io.github.muzammilafroz.phonecam.core

import java.util.PriorityQueue

/**
 * A virtual-time [Scheduler] and [Clock] for tests: nothing runs until the test calls
 * [runPending] or [advanceBy]. Thread-safe, so network threads (OkHttp) may post into it while
 * the test thread pumps it. Tasks run on the thread that pumps.
 *
 * It lives in core's test fixtures, not the shipped library: core's tests use it directly, other
 * modules with `testImplementation(testFixtures(project(":core")))`.
 */
class ManualScheduler(startMs: Long = 1_000_000L) : Scheduler, Clock {
    private class Entry(val dueMs: Long, val seq: Long, val task: () -> Unit) {
        @Volatile var cancelled = false
    }

    private val lock = Any()
    private var now = startMs
    private var seq = 0L
    private val queue = PriorityQueue<Entry>(compareBy<Entry>({ it.dueMs }, { it.seq }))

    override fun nowMs(): Long = synchronized(lock) { now }

    override fun schedule(delayMs: Long, task: () -> Unit): Cancellable {
        val entry = synchronized(lock) {
            Entry(now + delayMs.coerceAtLeast(0L), seq++, task).also { queue.add(it) }
        }
        return Cancellable { entry.cancelled = true }
    }

    /** Number of tasks waiting (cancelled ones excluded). */
    fun pendingCount(): Int = synchronized(lock) { queue.count { !it.cancelled } }

    /** Run every task that is due now (including tasks those tasks schedule for "now"). */
    fun runPending(): Int = advanceTo(nowMs())

    /** Move time forward by [ms], running every task that becomes due, in order. */
    fun advanceBy(ms: Long): Int = advanceTo(nowMs() + ms)

    /** Move time forward to [targetMs] (never backwards), running due tasks in order. */
    fun advanceTo(targetMs: Long): Int {
        var ran = 0
        while (true) {
            val entry = synchronized(lock) {
                val head = queue.peek()
                if (head == null || head.dueMs > targetMs) {
                    if (targetMs > now) now = targetMs
                    null
                } else {
                    queue.poll()
                    if (head.dueMs > now) now = head.dueMs
                    head
                }
            } ?: return ran
            if (!entry.cancelled) {
                entry.task()
                ran++
            }
        }
    }
}
