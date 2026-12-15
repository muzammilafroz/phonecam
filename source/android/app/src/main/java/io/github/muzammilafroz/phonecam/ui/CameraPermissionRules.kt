package io.github.muzammilafroz.phonecam.ui

/**
 * Did the user refuse the camera for good (brief 5.6: then "PhoneCam needs the camera" and a
 * button to the app's settings)? Pure Kotlin (unit-tested).
 *
 * Android doesn't say so directly. It only says whether it would show a rationale
 * (`shouldShowRequestPermissionRationale`), which is false both before the very first request
 * and once it won't ask any more; and a prompt dismissed with Back or a tap outside returns
 * "denied" without changing anything. So the answer compares the rationale before and after
 * the request:
 * - true after: denied once, Android will ask again;
 * - true before, false after: denied after an earlier denial ("Don't ask again", or the second
 *   denial on Android 11+): for good;
 * - false before and after: either the first prompt was dismissed, or Android answered by
 *   itself because it won't ask any more. Unclear: the next Start asks again, and if that ends
 *   the same way (or it was already "for good"), it is for good.
 */
object CameraPermissionRules {
    enum class Verdict {
        /** Android will show its prompt again: explain and ask at the next Start. */
        ASK_AGAIN,

        /** No sign of a prompt: ask once more at the next Start. */
        UNCLEAR,

        /** Android won't ask any more: point to the app's settings. */
        FOR_GOOD,
    }

    fun afterDenial(rationaleBefore: Boolean, rationaleAfter: Boolean, unclearBefore: Boolean, forGoodBefore: Boolean): Verdict = when {
        rationaleAfter -> Verdict.ASK_AGAIN
        rationaleBefore -> Verdict.FOR_GOOD
        unclearBefore || forGoodBefore -> Verdict.FOR_GOOD
        else -> Verdict.UNCLEAR
    }
}
