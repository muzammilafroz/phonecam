package io.github.muzammilafroz.phonecam.ui

import io.github.muzammilafroz.phonecam.R
import io.github.muzammilafroz.phonecam.ui.OemTips.Maker
import org.junit.Assert.assertEquals
import org.junit.Test

class OemTipsTest {
    @Test
    fun manufacturersAreRecognisedWhateverTheirCase() {
        assertEquals(Maker.VIVO, OemTips.makerOf("vivo"))
        assertEquals(Maker.VIVO, OemTips.makerOf("iQOO"))
        assertEquals(Maker.XIAOMI, OemTips.makerOf("Xiaomi"))
        assertEquals(Maker.XIAOMI, OemTips.makerOf("Redmi"))
        assertEquals(Maker.XIAOMI, OemTips.makerOf("POCO"))
        assertEquals(Maker.OPPO, OemTips.makerOf("OPPO"))
        assertEquals(Maker.REALME, OemTips.makerOf("realme"))
        assertEquals(Maker.ONEPLUS, OemTips.makerOf("OnePlus"))
        assertEquals(Maker.HUAWEI_HONOR, OemTips.makerOf("HUAWEI"))
        assertEquals(Maker.HUAWEI_HONOR, OemTips.makerOf("HONOR"))
        assertEquals(Maker.SAMSUNG, OemTips.makerOf("samsung"))
        assertEquals(Maker.SAMSUNG, OemTips.makerOf("  Samsung "))
    }

    @Test
    fun othersGetTheGeneralTip() {
        for (name in listOf("Google", "motorola", "Nothing", "", null, "Sony", "vivo-ish", "xiaomi inc")) {
            assertEquals(name.toString(), Maker.OTHER, OemTips.makerOf(name))
        }
        assertEquals(R.string.tip_other, OemTips.tipRes(Maker.OTHER))
    }

    @Test
    fun theBrandHelpsOnlyWhenTheManufacturerIsUnknown() {
        assertEquals(Maker.XIAOMI, OemTips.makerOf("Unknown maker", "POCO"))
        assertEquals(Maker.REALME, OemTips.makerOf(null, "realme"))
        // The manufacturer decides when it is known (an OPPO-made OnePlus reports OnePlus).
        assertEquals(Maker.ONEPLUS, OemTips.makerOf("OnePlus", "OPPO"))
    }

    @Test
    fun everyMakerHasItsOwnTipAndTitle() {
        val tips = Maker.entries.map { OemTips.tipRes(it) }
        val titles = Maker.entries.map { OemTips.titleRes(it) }
        assertEquals(Maker.entries.size, tips.toSet().size)
        assertEquals(Maker.entries.size, titles.toSet().size)
        assertEquals(R.string.tip_samsung, OemTips.tipRes(Maker.SAMSUNG))
        assertEquals(R.string.tip_vivo, OemTips.tipRes(Maker.VIVO))
    }
}
