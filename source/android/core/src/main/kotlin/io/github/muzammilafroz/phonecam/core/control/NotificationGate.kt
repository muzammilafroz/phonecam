package io.github.muzammilafroz.phonecam.core.control

import io.github.muzammilafroz.phonecam.core.Clock

/**
 * Decides when the service re-posts its ongoing notification (brief 5.2 "update at most every
 * 2–5 s", and the owner's decision about Android 14+ swipes):
 *
 * - A change of [Status] (paused, camera taken, connecting/waiting, streaming again, …) or of
 *   [StatusModel.userPaused] (which switches the Pause/Resume action, and can change while the
 *   status stays e.g. "Connecting…") is meaningful: post it at once, even if the user swiped
 *   the notification away.
 * - Anything else (the fps or quality number in the text) is a refresh: post it at most every
 *   [minRefreshMs], and never after the user swiped the notification away (respect the swipe;
 *   the activity always shows the live state).
 *
 * Call [onDismissed] from the notification's delete intent. Not thread-safe: use it on the
 * service's main/controller thread.
 */
class NotificationGate(private val clock: Clock = Clock.MONOTONIC, private val minRefreshMs: Long = DEFAULT_MIN_REFRESH_MS) {
    private var lastStatus: Status? = null
    private var lastUserPaused: Boolean? = null
    private var lastText: String? = null
    private var lastPostAt: Long? = null

    /** True after the user swiped the notification away, until a meaningful change. */
    var dismissed: Boolean = false
        private set

    /** The user swiped the notification away (its delete intent fired). */
    fun onDismissed() {
        dismissed = true
    }

    /**
     * Should a notification for [model] with [text] (the line it shows, fps included) be posted
     * now? Returns true at most once per change; when it returns true, post it (the gate assumes
     * you did).
     */
    fun shouldPost(model: StatusModel, text: String): Boolean = shouldPost(model.status, model.userPaused, text)

    /** [shouldPost] for a [status] and the Pause/Resume choice [userPaused]. */
    fun shouldPost(status: Status, userPaused: Boolean, text: String): Boolean {
        val now = clock.nowMs()
        val meaningful = status != lastStatus || userPaused != lastUserPaused
        val textChanged = text != lastText
        val post = when {
            meaningful -> true
            !textChanged || dismissed -> false
            else -> lastPostAt.let { it == null || now - it >= minRefreshMs }
        }
        if (post) {
            if (meaningful) dismissed = false
            lastStatus = status
            lastUserPaused = userPaused
            lastText = text
            lastPostAt = now
        }
        return post
    }

    companion object {
        const val DEFAULT_MIN_REFRESH_MS = 3_000L
    }
}
