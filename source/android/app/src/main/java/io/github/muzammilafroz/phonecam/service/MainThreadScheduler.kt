package io.github.muzammilafroz.phonecam.service

import android.os.Handler
import android.os.Looper
import io.github.muzammilafroz.phonecam.core.Cancellable
import io.github.muzammilafroz.phonecam.core.Scheduler

/**
 * The core [Scheduler] on Android's main thread (core's Timing KDoc): the StreamController,
 * the PhoneCamClient's listener callbacks and timers, and the CameraX binding all run on this
 * one thread, so none of them needs locks between each other.
 *
 * Handler time ("uptime") doesn't count deep sleep, like `Clock.MONOTONIC`; the service holds
 * a partial wake lock while it works anyway.
 *
 * [close] drops every pending task and refuses new ones: nothing scheduled by a finished
 * session can run after the service has stopped.
 */
class MainThreadScheduler : Scheduler {
    private val handler = Handler(Looper.getMainLooper())

    @Volatile
    private var closed = false

    override fun schedule(delayMs: Long, task: () -> Unit): Cancellable {
        if (closed) return Cancellable { }
        val runnable = Runnable { if (!closed) task() }
        handler.postDelayed(runnable, delayMs.coerceAtLeast(0L))
        return Cancellable { handler.removeCallbacks(runnable) }
    }

    /** Cancels everything this scheduler posted and ignores later tasks. */
    fun close() {
        closed = true
        handler.removeCallbacksAndMessages(null) // only this Handler's own messages
    }
}
