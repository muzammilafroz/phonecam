package io.github.muzammilafroz.phonecam.core

import java.util.concurrent.RejectedExecutionException
import java.util.concurrent.ScheduledExecutorService
import java.util.concurrent.ScheduledFuture
import java.util.concurrent.TimeUnit

/**
 * A monotonic clock in milliseconds. Everything in `core` that measures time takes one, so
 * tests can drive time by hand (`ManualScheduler` in core's test fixtures is also a [Clock]).
 *
 * The value has no fixed origin: only differences between two readings mean anything.
 */
fun interface Clock {
    fun nowMs(): Long

    companion object {
        /** `System.nanoTime()` in milliseconds: never jumps when the wall clock is changed. */
        @JvmField
        val MONOTONIC: Clock = Clock { System.nanoTime() / 1_000_000L }
    }
}

/** A scheduled task that can be cancelled. Cancelling twice, or after it ran, is harmless. */
fun interface Cancellable {
    fun cancel()
}

/**
 * Runs tasks later, or as soon as possible, on ONE thread (or with the same guarantees: tasks
 * never run concurrently and run in the order they became due).
 *
 * Production: [ExecutorScheduler] around a single-thread `ScheduledExecutorService`, or (on
 * Android) an implementation backed by a `Handler`. Tests: `ManualScheduler` (test fixtures).
 */
interface Scheduler {
    /** Run [task] after [delayMs] milliseconds (0 = as soon as possible, after queued tasks). */
    fun schedule(delayMs: Long, task: () -> Unit): Cancellable

    /** Run [task] as soon as possible, after the tasks already queued. */
    fun execute(task: () -> Unit) {
        schedule(0L, task)
    }
}

/**
 * A [Scheduler] backed by a `ScheduledExecutorService`. Give it a SINGLE-thread executor
 * (`Executors.newSingleThreadScheduledExecutor()`), otherwise tasks may run concurrently.
 * Tasks submitted after the executor was shut down are silently dropped (the owner is
 * shutting down; nothing should happen any more).
 */
class ExecutorScheduler(private val executor: ScheduledExecutorService) : Scheduler {
    override fun schedule(delayMs: Long, task: () -> Unit): Cancellable {
        val future: ScheduledFuture<*> = try {
            executor.schedule({ task() }, delayMs.coerceAtLeast(0L), TimeUnit.MILLISECONDS)
        } catch (_: RejectedExecutionException) {
            return Cancellable { }
        }
        return Cancellable { future.cancel(false) }
    }
}
