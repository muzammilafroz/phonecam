package io.github.muzammilafroz.phonecam.ui

import androidx.annotation.StringRes
import io.github.muzammilafroz.phonecam.R
import io.github.muzammilafroz.phonecam.core.pairing.PairLink
import io.github.muzammilafroz.phonecam.core.pairing.PairResult

/**
 * A message card on the main screen (pairing results, "PhoneCam was stopped…", …). It stays
 * until the user dismisses it, also across rotation and process death (the activity keeps it in
 * its saved state), so it must never hold a secret: [text] is at most the laptop's name.
 *
 * @property text the laptop's name for [Kind.PAIRED] / [Kind.ALREADY_PAIRED] (null = unknown).
 * @property number seconds to wait for [Kind.RATE_LIMITED].
 */
data class UiMessage(val kind: Kind, val text: String? = null, val number: Int = 0) {

    /** What a message card can offer besides "OK". */
    enum class Action { NONE, KEEP_RUNNING_HELP }

    enum class Kind(@StringRes val res: Int, val action: Action = Action.NONE) {
        /** "Paired with <laptop>." + the Chrome clean-up note of brief 5.3. */
        PAIRED(R.string.msg_paired),

        /** Same laptop (fingerprint and token already stored): only its new address was saved. */
        ALREADY_PAIRED(R.string.msg_already_paired),

        /** 401. */
        CODE_EXPIRED(R.string.msg_code_expired),

        /** 429 (with [number] seconds). */
        RATE_LIMITED(R.string.msg_rate_limited),

        /** 403 from the laptop's peer filter (or an Origin refusal). */
        REFUSED(R.string.msg_refused),

        /** The address in the link is not on this phone's hotspot (or allowed Wi-Fi). */
        LINK_NOT_ON_HOTSPOT(R.string.msg_link_not_on_hotspot),

        /** Any other malformed pairing link. */
        LINK_BROKEN(R.string.msg_link_broken),

        /** The server at that address isn't the laptop whose code was scanned. */
        WRONG_CERTIFICATE(R.string.msg_wrong_certificate),

        /** No connection to the laptop. */
        UNREACHABLE(R.string.msg_unreachable),

        /** 500. */
        SERVER_ERROR(R.string.msg_server_error),

        /** 400 or an unexpected answer. */
        UNEXPECTED(R.string.msg_unexpected),

        /** The keystore couldn't encrypt the token. */
        SAVE_FAILED(R.string.msg_save_failed),

        /** "Forget this laptop" done. */
        FORGOTTEN(R.string.msg_forgotten),

        /** The session-active flag was set but nothing ran: an OEM battery manager (or similar). */
        STOPPED_BY_PHONE(R.string.msg_stopped_by_phone, Action.KEEP_RUNNING_HELP),

        /** ApplicationExitInfo.REASON_USER_REQUESTED: Active apps "Stop", Recents, Force stop. */
        STOPPED_BY_USER(R.string.msg_stopped_by_user),

        /** The app was updated during a session. */
        STOPPED_BY_UPDATE(R.string.msg_stopped_by_update),
    }

    companion object {
        /** The card for a refused pairing link (never shows the link itself). */
        fun forLinkError(error: PairLink.Error): UiMessage =
            UiMessage(if (error == PairLink.Error.NOT_ON_HOTSPOT) Kind.LINK_NOT_ON_HOTSPOT else Kind.LINK_BROKEN)

        /** The card for a pairing attempt's [result] (brief 5.3 wording). */
        fun forPairResult(result: PairResult): UiMessage = when (result) {
            is PairResult.Success -> UiMessage(Kind.PAIRED, result.laptop.takeIf { it.isNotBlank() })
            PairResult.InvalidCode -> UiMessage(Kind.CODE_EXPIRED)
            is PairResult.RateLimited -> UiMessage(Kind.RATE_LIMITED, number = result.retryAfterS)
            is PairResult.Refused -> UiMessage(Kind.REFUSED)
            PairResult.CertificateMismatch -> UiMessage(Kind.WRONG_CERTIFICATE)
            is PairResult.Unreachable -> UiMessage(Kind.UNREACHABLE)
            PairResult.ServerError -> UiMessage(Kind.SERVER_ERROR)
            PairResult.BadRequest, is PairResult.Unexpected -> UiMessage(Kind.UNEXPECTED)
        }

        /**
         * How to say "wait [seconds]": whole minutes (rounded up) from one minute on, else
         * seconds. Returns the count and whether it is in minutes.
         */
        fun waitTime(seconds: Int): Pair<Int, Boolean> {
            val s = seconds.coerceAtLeast(1)
            return if (s >= 60) Pair((s + 59) / 60, true) else Pair(s, false)
        }
    }
}
