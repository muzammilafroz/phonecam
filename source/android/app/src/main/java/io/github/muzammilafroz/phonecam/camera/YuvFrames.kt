package io.github.muzammilafroz.phonecam.camera

import java.nio.ByteBuffer

/**
 * The byte-array maths of the capture pipeline (brief 5.5): YUV_420_888 planes to NV21, NV21
 * rotation and mirroring, the "Fill" crop, and the luma numbers for the black-frame detector.
 *
 * Plain Kotlin with no Android imports, so it is unit-tested on the JVM. Nothing here allocates
 * per frame except [lumaStats]'s tiny result: callers pass reused buffers.
 *
 * NV21 layout for a `w`×`h` picture (both even): `w*h` luma bytes, row by row, then `w*h/2`
 * chroma bytes: for each 2×2 block one V byte followed by one U byte, row by row.
 */
object YuvFrames {

    /** Bytes of an NV21 picture of [width]×[height] (both even). */
    fun nv21Size(width: Int, height: Int): Int = width * height + width * height / 2

    /**
     * Copies one YUV_420_888 image into [out] as NV21.
     *
     * Handles any row stride, a pixel stride of 1 (planar) or 2 (semi-planar, the usual camera
     * case), and planes whose last row is shorter than the row stride (camera buffers end at the
     * last pixel). Buffers are read with absolute positions from their current position; their
     * own position is not changed.
     *
     * @param width the picture width; must be even (round odd camera sizes down first).
     * @param height the picture height; must be even.
     * @param out at least [nv21Size] bytes.
     * @param scratch a reused row buffer of at least [scratchSize] bytes.
     */
    fun yuv420ToNv21(
        width: Int,
        height: Int,
        y: ByteBuffer,
        yRowStride: Int,
        yPixelStride: Int,
        u: ByteBuffer,
        uRowStride: Int,
        uPixelStride: Int,
        v: ByteBuffer,
        vRowStride: Int,
        vPixelStride: Int,
        out: ByteArray,
        scratch: ByteArray,
    ) {
        require(width > 0 && height > 0 && width % 2 == 0 && height % 2 == 0) { "width and height must be even" }
        require(out.size >= nv21Size(width, height)) { "output buffer too small" }
        require(yPixelStride >= 1 && uPixelStride >= 1 && vPixelStride >= 1) { "bad pixel stride" }

        var o = 0
        val ySrc = y.duplicate()
        val yBase = y.position()
        if (yPixelStride == 1) {
            for (row in 0 until height) {
                ySrc.position(yBase + row * yRowStride)
                ySrc.get(out, o, width)
                o += width
            }
        } else {
            val len = (width - 1) * yPixelStride + 1
            for (row in 0 until height) {
                ySrc.position(yBase + row * yRowStride)
                ySrc.get(scratch, 0, len)
                var i = 0
                repeat(width) {
                    out[o++] = scratch[i]
                    i += yPixelStride
                }
            }
        }

        // Chroma: one V and one U sample per 2x2 block. Read one row of each plane into the two
        // halves of the scratch buffer, then interleave V, U.
        val cw = width / 2
        val ch = height / 2
        val uLen = (cw - 1) * uPixelStride + 1
        val vLen = (cw - 1) * vPixelStride + 1
        require(scratch.size >= uLen + vLen) { "scratch buffer too small" }
        val uSrc = u.duplicate()
        val vSrc = v.duplicate()
        val uBase = u.position()
        val vBase = v.position()
        for (row in 0 until ch) {
            vSrc.position(vBase + row * vRowStride)
            vSrc.get(scratch, 0, vLen)
            uSrc.position(uBase + row * uRowStride)
            uSrc.get(scratch, vLen, uLen)
            var vi = 0
            var ui = vLen
            repeat(cw) {
                out[o++] = scratch[vi]
                out[o++] = scratch[ui]
                vi += vPixelStride
                ui += uPixelStride
            }
        }
    }

    /** Bytes of scratch space [yuv420ToNv21] needs for this geometry. */
    fun scratchSize(width: Int, yPixelStride: Int, uPixelStride: Int, vPixelStride: Int): Int {
        val cw = width / 2
        val yLen = (width - 1) * yPixelStride + 1
        val chroma = (cw - 1) * uPixelStride + 1 + (cw - 1) * vPixelStride + 1
        return maxOf(yLen, chroma)
    }

    /**
     * Rotates an NV21 picture clockwise by [degrees] (0, 90, 180 or 270) and then, with
     * [mirror], flips the result left-right. Writes into [dst] (at least [nv21Size] bytes; it
     * must not be [src]). For 90 and 270 the output is [height]×[width].
     */
    fun rotateNv21(src: ByteArray, width: Int, height: Int, degrees: Int, mirror: Boolean, dst: ByteArray) {
        require(width > 0 && height > 0 && width % 2 == 0 && height % 2 == 0) { "width and height must be even" }
        require(src.size >= nv21Size(width, height) && dst.size >= nv21Size(width, height)) { "buffer too small" }
        require(src !== dst) { "rotate needs a separate output buffer" }
        val lumaSize = width * height
        copyPlane(src, 0, dst, 0, width, height, normalize(degrees), mirror, 1)
        copyPlane(src, lumaSize, dst, lumaSize, width / 2, height / 2, normalize(degrees), mirror, 2)
    }

    /**
     * Copies one plane of [pw]×[ph] elements of [bytes] bytes each (1 for luma, 2 for a V+U
     * pair), rotated and mirrored. For source element (x, y) the output index is
     * `start + x*stepX + y*stepY`; the table below is the clockwise rotation, with the mirror
     * applied in the output picture.
     */
    private fun copyPlane(
        src: ByteArray,
        srcOffset: Int,
        dst: ByteArray,
        dstOffset: Int,
        pw: Int,
        ph: Int,
        degrees: Int,
        mirror: Boolean,
        bytes: Int,
    ) {
        val start: Int
        val stepX: Int
        val stepY: Int
        when (degrees) {
            0 -> if (!mirror) {
                start = 0; stepX = 1; stepY = pw
            } else {
                start = pw - 1; stepX = -1; stepY = pw
            }
            90 -> if (!mirror) { // output is ph wide: (x, y) -> (ph-1-y, x)
                start = ph - 1; stepX = ph; stepY = -1
            } else { // -> (y, x)
                start = 0; stepX = ph; stepY = 1
            }
            180 -> if (!mirror) { // (x, y) -> (pw-1-x, ph-1-y)
                start = pw * ph - 1; stepX = -1; stepY = -pw
            } else { // -> (x, ph-1-y)
                start = (ph - 1) * pw; stepX = 1; stepY = -pw
            }
            else -> if (!mirror) { // 270, output is ph wide: (x, y) -> (y, pw-1-x)
                start = (pw - 1) * ph; stepX = -ph; stepY = 1
            } else { // -> (ph-1-y, pw-1-x)
                start = pw * ph - 1; stepX = -ph; stepY = -1
            }
        }
        if (bytes == 1) {
            var s = srcOffset
            for (yy in 0 until ph) {
                var d = dstOffset + start + yy * stepY
                repeat(pw) {
                    dst[d] = src[s++]
                    d += stepX
                }
            }
        } else {
            var s = srcOffset
            for (yy in 0 until ph) {
                var d = start + yy * stepY
                repeat(pw) {
                    val di = dstOffset + d * 2
                    dst[di] = src[s]
                    dst[di + 1] = src[s + 1]
                    s += 2
                    d += stepX
                }
            }
        }
    }

    /** [degrees] as one of 0, 90, 180, 270 (rounded to the nearest quarter turn). */
    fun normalize(degrees: Int): Int {
        val d = ((degrees % 360) + 360) % 360
        return ((d + 45) / 90 % 4) * 90
    }

    /**
     * The "Fill" crop (brief 5.5): the centred part of a [width]×[height] picture with the
     * aspect ratio [targetWidth]:[targetHeight] (the laptop's frame), as
     * `[left, top, right, bottom]`. Every edge is even (NV21 crops must be). The whole picture
     * when it already has that aspect ratio (or the target is unusable).
     */
    fun fillCrop(width: Int, height: Int, targetWidth: Int, targetHeight: Int): IntArray {
        if (targetWidth <= 0 || targetHeight <= 0 || width < 2 || height < 2) return intArrayOf(0, 0, width, height)
        var cropW = width
        var cropH = height
        // Compare width/height with targetWidth/targetHeight without rounding (in Long).
        val lhs = width.toLong() * targetHeight
        val rhs = height.toLong() * targetWidth
        if (lhs > rhs) {
            cropW = (rhs / targetHeight).toInt() and 1.inv() // too wide: keep the height
        } else if (lhs < rhs) {
            cropH = (lhs / targetWidth).toInt() and 1.inv() // too tall: keep the width
        }
        cropW = cropW.coerceIn(2, width)
        cropH = cropH.coerceIn(2, height)
        val left = ((width - cropW) / 2) and 1.inv()
        val top = ((height - cropH) / 2) and 1.inv()
        return intArrayOf(left, top, left + cropW, top + cropH)
    }

    /** Mean and brightest value (0..255) of a sparse grid of luma samples. */
    data class LumaStats(val mean: Int, val peak: Int)

    /**
     * Samples the luma plane [y] on a [gridX]×[gridY] grid of cell centres (cheap enough for
     * every frame) and returns the mean and the brightest sample, for
     * `BlackFrameDetector.onFrame(meanLuma, peakLuma)`.
     */
    fun lumaStats(y: ByteBuffer, rowStride: Int, pixelStride: Int, width: Int, height: Int, gridX: Int = 32, gridY: Int = 18): LumaStats {
        if (width <= 0 || height <= 0) return LumaStats(0, 0)
        val gx = gridX.coerceIn(1, width)
        val gy = gridY.coerceIn(1, height)
        val base = y.position()
        var sum = 0L
        var peak = 0
        for (j in 0 until gy) {
            val row = ((2L * j + 1) * height / (2L * gy)).toInt()
            for (i in 0 until gx) {
                val col = ((2L * i + 1) * width / (2L * gx)).toInt()
                val value = y.get(base + row * rowStride + col * pixelStride).toInt() and 0xFF
                sum += value
                if (value > peak) peak = value
            }
        }
        return LumaStats((sum / (gx * gy)).toInt(), peak)
    }
}
