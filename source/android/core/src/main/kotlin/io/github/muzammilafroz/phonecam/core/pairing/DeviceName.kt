package io.github.muzammilafroz.phonecam.core.pairing

import io.github.muzammilafroz.phonecam.core.Text
import java.text.Normalizer

/** The names the app sends to the laptop (brief 4.2, 4.3). */
object DeviceName {
    /** The laptop cuts names at 60 characters; 54 + " (app)" fits exactly. */
    const val MAX_BASE_CHARS = 54
    const val APP_SUFFIX = " (app)"

    /** Used when the phone reports no usable name at all. */
    const val FALLBACK = "Android phone"

    /**
     * The name shown in the laptop's "Paired phones" list: the user-set device name
     * (`Settings.Global.DEVICE_NAME`) if it isn't blank, else "<manufacturer> <model>" (or just
     * the model when it already starts with the manufacturer, to avoid "samsung Samsung
     * SM-…"). Control and format characters are dropped, whitespace collapsed, the result
     * normalised to NFC, cut to 54 characters (code points, never splitting a surrogate pair),
     * then " (app)" is appended so the user can tell the app's entry from the browser's.
     *
     * NFC before cutting, because the laptop (`security.sanitize_device_name`) normalises to
     * NFC and then cuts at 60: a few characters (for example U+0958, Devanagari "qa") become
     * two code points in NFC, so counted before normalisation they would make the name longer
     * than 60 on the laptop, and its cut would eat " (app)". The name sent is already NFC, so
     * the laptop's normalisation leaves it as it is.
     */
    @JvmStatic
    fun forLaptop(userSetName: String?, manufacturer: String, model: String): String {
        fun tidy(s: String) = Normalizer.normalize(Text.clean(s), Normalizer.Form.NFC)
        var base = tidy(userSetName ?: "")
        if (base.isEmpty()) {
            val maker = tidy(manufacturer)
            val mdl = tidy(model)
            base = when {
                mdl.isEmpty() -> maker
                maker.isEmpty() || mdl.startsWith(maker, ignoreCase = true) -> mdl
                else -> "$maker $mdl"
            }
        }
        if (base.isEmpty()) base = FALLBACK
        base = Text.cutCodePoints(base, MAX_BASE_CHARS).trimEnd()
        return base + APP_SUFFIX
    }

    /** Longest user agent produced by [userAgent]. */
    const val MAX_USER_AGENT = 200

    /**
     * `PhoneCam-Android/<version> (Android <release>; <model>)`, sent in `hello` and as the
     * HTTP `User-Agent`. HTTP headers must be printable ASCII, so control characters are
     * removed and any other non-ASCII character becomes '?'.
     */
    @JvmStatic
    fun userAgent(appVersion: String, androidRelease: String, model: String): String {
        fun part(s: String) = Text.asciiPrintable(Text.clean(s))
        val ua = "PhoneCam-Android/${part(appVersion)} (Android ${part(androidRelease)}; ${part(model)})"
        return Text.cutCodePoints(ua, MAX_USER_AGENT)
    }
}
