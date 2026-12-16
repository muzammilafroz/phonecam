package io.github.muzammilafroz.phonecam.camera

import org.junit.Assert.assertArrayEquals
import org.junit.Assert.assertEquals
import org.junit.Assert.assertTrue
import org.junit.Test
import java.nio.ByteBuffer

class YuvFramesTest {

    /** A synthetic picture: luma (x, y) = 10*y + x, V = 100 + 10*cy + cx, U = 200 + 10*cy + cx. */
    private fun lumaAt(x: Int, y: Int) = (10 * y + x).toByte()
    private fun vAt(x: Int, y: Int) = (100 + 10 * y + x).toByte()
    private fun uAt(x: Int, y: Int) = (200 + 10 * y + x).toByte()

    private fun expectedNv21(w: Int, h: Int): ByteArray {
        val out = ByteArray(YuvFrames.nv21Size(w, h))
        var o = 0
        for (y in 0 until h) for (x in 0 until w) out[o++] = lumaAt(x, y)
        for (y in 0 until h / 2) for (x in 0 until w / 2) {
            out[o++] = vAt(x, y)
            out[o++] = uAt(x, y)
        }
        return out
    }

    /** One plane with [rowStride] and [pixelStride]; the last row ends at its last pixel. */
    private fun plane(w: Int, h: Int, rowStride: Int, pixelStride: Int, value: (Int, Int) -> Byte): ByteBuffer {
        val size = (h - 1) * rowStride + (w - 1) * pixelStride + 1
        val bytes = ByteArray(size) { 0x55 } // padding bytes must never be copied
        for (y in 0 until h) for (x in 0 until w) bytes[y * rowStride + x * pixelStride] = value(x, y)
        return ByteBuffer.wrap(bytes)
    }

    @Test
    fun nv21SizeIsOneAndAHalfBytesPerPixel() {
        assertEquals(1280 * 720 * 3 / 2, YuvFrames.nv21Size(1280, 720))
    }

    @Test
    fun planarPlanesWithRowPadding() {
        val w = 8
        val h = 6
        val y = plane(w, h, rowStride = 12, pixelStride = 1, ::lumaAt)
        val u = plane(w / 2, h / 2, rowStride = 7, pixelStride = 1, ::uAt)
        val v = plane(w / 2, h / 2, rowStride = 7, pixelStride = 1, ::vAt)
        val out = ByteArray(YuvFrames.nv21Size(w, h))
        val scratch = ByteArray(YuvFrames.scratchSize(w, 1, 1, 1))
        YuvFrames.yuv420ToNv21(w, h, y, 12, 1, u, 7, 1, v, 7, 1, out, scratch)
        assertArrayEquals(expectedNv21(w, h), out)
    }

    @Test
    fun semiPlanarChromaSharingOneBufferLikeRealCameras() {
        // Typical camera output: one interleaved VUVU… chroma block; the V plane starts at its
        // first byte, the U plane one byte later; pixel stride 2; rows padded.
        val w = 8
        val h = 4
        val rowStride = 10
        val chroma = ByteArray((h / 2 - 1) * rowStride + w) { 0x55 }
        for (cy in 0 until h / 2) for (cx in 0 until w / 2) {
            chroma[cy * rowStride + 2 * cx] = vAt(cx, cy)
            chroma[cy * rowStride + 2 * cx + 1] = uAt(cx, cy)
        }
        val v = ByteBuffer.wrap(chroma, 0, chroma.size - 1).slice()
        val u = ByteBuffer.wrap(chroma, 1, chroma.size - 1).slice()
        val y = plane(w, h, rowStride = rowStride, pixelStride = 1, ::lumaAt)
        val out = ByteArray(YuvFrames.nv21Size(w, h))
        val scratch = ByteArray(YuvFrames.scratchSize(w, 1, 2, 2))
        YuvFrames.yuv420ToNv21(w, h, y, rowStride, 1, u, rowStride, 2, v, rowStride, 2, out, scratch)
        assertArrayEquals(expectedNv21(w, h), out)
    }

    @Test
    fun lumaWithPixelStrideTwoAndBuffersNotAtPositionZero() {
        val w = 4
        val h = 2
        val raw = plane(w, h, rowStride = 9, pixelStride = 2, ::lumaAt).array()
        val shifted = ByteArray(raw.size + 3) { 0x77 }
        raw.copyInto(shifted, 3)
        val y = ByteBuffer.wrap(shifted).apply { position(3) }
        val u = plane(w / 2, h / 2, rowStride = 2, pixelStride = 1, ::uAt)
        val v = plane(w / 2, h / 2, rowStride = 2, pixelStride = 1, ::vAt)
        val out = ByteArray(YuvFrames.nv21Size(w, h))
        YuvFrames.yuv420ToNv21(w, h, y, 9, 2, u, 2, 1, v, 2, 1, out, ByteArray(YuvFrames.scratchSize(w, 2, 1, 1)))
        assertArrayEquals(expectedNv21(w, h), out)
        assertEquals("the caller's buffer position is untouched", 3, y.position())
    }

    /** Reference: rotate clockwise by mapping each source pixel, then mirror the output. */
    private fun reference(src: ByteArray, w: Int, h: Int, degrees: Int, mirror: Boolean): ByteArray {
        val out = ByteArray(src.size)
        fun place(px: Int, py: Int, pw: Int, ph: Int): Pair<Int, Int> {
            var (ox, oy) = when (degrees) {
                0 -> px to py
                90 -> (ph - 1 - py) to px
                180 -> (pw - 1 - px) to (ph - 1 - py)
                else -> py to (pw - 1 - px)
            }
            val outW = if (degrees % 180 == 0) pw else ph
            if (mirror) ox = outW - 1 - ox
            return ox to oy
        }
        val outW = if (degrees % 180 == 0) w else h
        for (y in 0 until h) for (x in 0 until w) {
            val (ox, oy) = place(x, y, w, h)
            out[oy * outW + ox] = src[y * w + x]
        }
        val cw = w / 2
        val ch = h / 2
        val outCw = outW / 2
        for (y in 0 until ch) for (x in 0 until cw) {
            val (ox, oy) = place(x, y, cw, ch)
            val s = w * h + (y * cw + x) * 2
            val d = w * h + (oy * outCw + ox) * 2
            out[d] = src[s]
            out[d + 1] = src[s + 1]
        }
        return out
    }

    @Test
    fun rotateAndMirrorMatchTheReferenceForEveryCombination() {
        val w = 8
        val h = 6
        val src = ByteArray(YuvFrames.nv21Size(w, h)) { (it * 7 + 3).toByte() }
        for (degrees in listOf(0, 90, 180, 270)) for (mirror in listOf(false, true)) {
            val dst = ByteArray(src.size)
            YuvFrames.rotateNv21(src, w, h, degrees, mirror, dst)
            assertArrayEquals("rotation $degrees mirror $mirror", reference(src, w, h, degrees, mirror), dst)
        }
    }

    @Test
    fun rotate90MovesTheTopLeftCornerToTheTopRight() {
        // 2x2 luma "a b / c d" turned clockwise is "c a / d b".
        val src = byteArrayOf(1, 2, 3, 4, 50, 60)
        val dst = ByteArray(src.size)
        YuvFrames.rotateNv21(src, 2, 2, 90, false, dst)
        assertArrayEquals(byteArrayOf(3, 1, 4, 2, 50, 60), dst)
        YuvFrames.rotateNv21(src, 2, 2, 0, true, dst)
        assertArrayEquals("mirror only", byteArrayOf(2, 1, 4, 3, 50, 60), dst)
    }

    @Test
    fun fourQuarterTurnsGiveTheOriginalBack() {
        val w = 6
        val h = 4
        val src = ByteArray(YuvFrames.nv21Size(w, h)) { it.toByte() }
        var cur = src
        var cw = w
        var ch = h
        repeat(4) {
            val next = ByteArray(src.size)
            YuvFrames.rotateNv21(cur, cw, ch, 90, false, next)
            cur = next
            cw = ch.also { ch = cw }
        }
        assertArrayEquals(src, cur)
    }

    @Test
    fun normalizeRoundsToQuarterTurns() {
        assertEquals(0, YuvFrames.normalize(360))
        assertEquals(270, YuvFrames.normalize(-90))
        assertEquals(90, YuvFrames.normalize(450))
        assertEquals(180, YuvFrames.normalize(180))
    }

    @Test
    fun fillCropKeepsTheTargetAspectRatioWithEvenEdges() {
        assertArrayEquals("already 16:9", intArrayOf(0, 0, 1280, 720), YuvFrames.fillCrop(1280, 720, 1280, 720))
        assertArrayEquals("4:3 loses top and bottom", intArrayOf(0, 180, 1920, 1260), YuvFrames.fillCrop(1920, 1440, 1280, 720))
        val portrait = YuvFrames.fillCrop(720, 1280, 1280, 720)
        assertArrayEquals("portrait: a 16:9 strip from the middle", intArrayOf(0, 438, 720, 842), portrait)
        val wide = YuvFrames.fillCrop(2000, 720, 1280, 720)
        assertArrayEquals("too wide loses the sides", intArrayOf(360, 0, 1640, 720), wide)
        val odd = YuvFrames.fillCrop(1000, 777, 16, 9)
        assertArrayEquals("rounded down to even sizes and offsets", intArrayOf(0, 106, 1000, 668), odd)
        for (r in listOf(portrait, wide, odd)) {
            assertTrue(r[0] % 2 == 0 && r[1] % 2 == 0 && (r[2] - r[0]) % 2 == 0 && (r[3] - r[1]) % 2 == 0)
        }
        assertArrayEquals("unusable target: whole frame", intArrayOf(0, 0, 640, 480), YuvFrames.fillCrop(640, 480, 0, 9))
    }

    @Test
    fun lumaStatsGivesMeanAndPeakOfTheSamples() {
        val w = 64
        val h = 36
        val uniform = plane(w, h, rowStride = 64, pixelStride = 1) { _, _ -> 16 }
        assertEquals(YuvFrames.LumaStats(16, 16), YuvFrames.lumaStats(uniform, 64, 1, w, h))

        // One bright sample among 32x18: the mean barely moves, the peak shows it.
        val spot = plane(w, h, rowStride = 64, pixelStride = 1) { x, y -> if (x == 1 && y == 1) 250.toByte() else 0 }
        val stats = YuvFrames.lumaStats(spot, 64, 1, w, h)
        assertEquals(250, stats.peak)
        assertEquals(0, stats.mean)

        val bright = plane(w, h, rowStride = 130, pixelStride = 2) { _, _ -> 200.toByte() }
        assertEquals(YuvFrames.LumaStats(200, 200), YuvFrames.lumaStats(bright, 130, 2, w, h))
    }
}
