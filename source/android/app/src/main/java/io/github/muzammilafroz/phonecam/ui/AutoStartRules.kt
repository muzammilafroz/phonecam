package io.github.muzammilafroz.phonecam.ui

/**
 * May "Start sending when I open the app" start when the main screen is created (owner
 * decision 7)? Any return to PhoneCam the user makes counts: a launch, coming back from Home or
 * Recents, also after the phone killed PhoneCam in the background. A rotation, a pairing link,
 * an alert tap, the screen turning on, or coming back from a settings page PhoneCam opened
 * don't. Pure Kotlin (unit-tested); the activity passes in what Android reports.
 *
 * Coming back to a live activity is decided in `onRestart` (how the user left). This rule is
 * for `onCreate`, which has one trap: when Android recreates the activity (from its saved state
 * after the process was killed, or from Recents) it hands back the ORIGINAL intent that first
 * created the task, not what the app has made of it since. A task first opened by a pairing
 * link (Chrome's "Open the PhoneCam app", the usual first pairing) or by an alert tap therefore
 * replays that link or alert at every recreation. Such a replayed intent is not something the
 * user just did: it is neither acted on (the activity never reads its link again) nor allowed
 * to block the auto-start. A link or alert that really arrives while the activity is being
 * recreated comes through `onNewIntent`, which blocks the auto-start on its own.
 */
object AutoStartRules {
    /** What the intent that created or reached the activity carried. */
    enum class Opened {
        /** The launcher icon, Recents, or anything else without a link or an alert hint. */
        PLAIN,

        /** A `phonecam://pair?…` link. */
        LINK,

        /** An end-of-session alert was tapped. */
        ALERT,
    }

    /**
     * @param opened what the creating intent carried.
     * @param restored the activity is recreated from saved state (`savedInstanceState != null`:
     *   a rotation or resize, or a new process after the phone killed PhoneCam).
     * @param fromHistory the intent carries `FLAG_ACTIVITY_LAUNCHED_FROM_HISTORY` (Recents).
     * @param userLeft from the saved state: the user had left with Home or Recents.
     * @param openedOtherScreen from the saved state: PhoneCam had opened a settings page or a
     *   system dialog.
     */
    fun armedAtCreate(
        opened: Opened,
        restored: Boolean,
        fromHistory: Boolean,
        userLeft: Boolean,
        openedOtherScreen: Boolean,
    ): Boolean = when {
        // Recreated: decide by how the user left, whatever the replayed intent carries. A
        // rotation saves userLeft = false, so it never arms.
        restored -> userLeft && !openedOtherScreen
        // A fresh activity from Recents: the user opened PhoneCam (its intent is a replay).
        fromHistory -> true
        // A fresh launch: a pairing link or an alert tap never starts by itself (brief 5.3).
        else -> opened == Opened.PLAIN
    }
}
