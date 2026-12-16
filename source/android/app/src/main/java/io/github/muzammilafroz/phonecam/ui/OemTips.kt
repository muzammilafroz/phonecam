package io.github.muzammilafroz.phonecam.ui

import androidx.annotation.StringRes
import io.github.muzammilafroz.phonecam.R
import java.util.Locale

/**
 * Phone-maker-specific "keep PhoneCam running" tips (brief 3.7, 5.6). Several makers stop
 * background apps despite a foreground service; dontkillmyapp.com lists their menus. The menu
 * names change between OS versions, so the tips use careful wording ("look for …") and the
 * screen always offers the app's own settings page. Pure Kotlin: unit-tested on the JVM.
 */
object OemTips {

    enum class Maker { VIVO, XIAOMI, OPPO, REALME, ONEPLUS, HUAWEI_HONOR, SAMSUNG, OTHER }

    /**
     * The maker for `Build.MANUFACTURER` (and `Build.BRAND` when the manufacturer alone is not
     * known). Case and surrounding spaces don't matter.
     */
    fun makerOf(manufacturer: String?, brand: String? = null): Maker {
        val byManufacturer = match(manufacturer)
        return if (byManufacturer != Maker.OTHER) byManufacturer else match(brand)
    }

    private fun match(name: String?): Maker {
        val n = name?.trim()?.lowercase(Locale.ROOT).orEmpty()
        return when {
            n.isEmpty() -> Maker.OTHER
            n == "vivo" || n == "iqoo" -> Maker.VIVO
            n == "xiaomi" || n == "redmi" || n == "poco" -> Maker.XIAOMI
            n == "oppo" -> Maker.OPPO
            n == "realme" -> Maker.REALME
            n == "oneplus" -> Maker.ONEPLUS
            n == "huawei" || n == "honor" -> Maker.HUAWEI_HONOR
            n == "samsung" -> Maker.SAMSUNG
            else -> Maker.OTHER
        }
    }

    /** The tip text for [maker]. */
    @StringRes
    fun tipRes(maker: Maker): Int = when (maker) {
        Maker.VIVO -> R.string.tip_vivo
        Maker.XIAOMI -> R.string.tip_xiaomi
        Maker.OPPO -> R.string.tip_oppo
        Maker.REALME -> R.string.tip_realme
        Maker.ONEPLUS -> R.string.tip_oneplus
        Maker.HUAWEI_HONOR -> R.string.tip_huawei_honor
        // One UI 6+ honours foreground services of apps targeting Android 14+, so the Samsung
        // tip is a fallback for "if PhoneCam still stops…" (context.md).
        Maker.SAMSUNG -> R.string.tip_samsung
        Maker.OTHER -> R.string.tip_other
    }

    /** The heading above the tip ("Tips for vivo phones", …). */
    @StringRes
    fun titleRes(maker: Maker): Int = when (maker) {
        Maker.VIVO -> R.string.tip_title_vivo
        Maker.XIAOMI -> R.string.tip_title_xiaomi
        Maker.OPPO -> R.string.tip_title_oppo
        Maker.REALME -> R.string.tip_title_realme
        Maker.ONEPLUS -> R.string.tip_title_oneplus
        Maker.HUAWEI_HONOR -> R.string.tip_title_huawei_honor
        Maker.SAMSUNG -> R.string.tip_title_samsung
        Maker.OTHER -> R.string.tip_title_other
    }
}
