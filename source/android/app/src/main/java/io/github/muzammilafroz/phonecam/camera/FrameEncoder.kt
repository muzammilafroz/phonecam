package io.github.muzammilafroz.phonecam.camera

import android.graphics.ImageFormat
import android.graphics.Rect
import android.graphics.YuvImage
import android.util.Log
import java.io.ByteArrayOutputStream
import java.util.concurrent.ExecutorService
import java.util.concurrent.Executors
import java.util.concurrent.RejectedExecutionException
import java.util.concurrent.atomic.AtomicBoolean

/**
 * The dedicated encoder thread (brief 5.5): NV21 → rotate/flip → crop → JPEG with
 * `YuvImage.compressToJpeg` (a software encoder: libjpeg-turbo on the CPU).
 *
 * One frame at a time: the analyzer [claim]s the encoder (getting the input buffer to copy the
 * camera planes into), then hands it over with [encode]; while a frame is being encoded,
 * [claim] returns null and the analyzer drops the camera frame. Buffers are reused.
 *
 * Every encode is timed (rotation + crop + JPEG) and reported to [onEncoded] (the frame-rate
 * governor). With `adb shell setprop log.tag.PhoneCamEncoder DEBUG`, the average is logged
 * every 10 s; frames themselves are never logged.
 */
class FrameEncoder(private val onEncoded: (encodeMs: Double) -> Unit) {

    /** Where encoded frames go. Called on the encoder thread. */
    interface Sink {
        /** JPEG quality 0..100 for the next frame (the client's adaptive quality). */
        fun jpegQuality(): Int

        /** One JPEG: the first [length] bytes of [jpeg] (a reused buffer: copy what you keep). */
        fun onJpeg(jpeg: ByteArray, length: Int)
    }

    /** A `ByteArrayOutputStream` whose buffer can be read without a copy. */
    private class Output(size: Int) : ByteArrayOutputStream(size) {
        fun bytes(): ByteArray = buf
    }

    private val executor: ExecutorService = Executors.newSingleThreadExecutor { r ->
        Thread(r, "PhoneCam-encoder").apply { priority = Thread.NORM_PRIORITY + 1 }
    }
    private val busy = AtomicBoolean(false)

    // The input buffer is written by the analyzer only while it holds the claim, and read by the
    // encoder thread after `executor.execute` (which orders the two).
    private var input = ByteArray(0)
    private var rotated = ByteArray(0)
    private val jpeg = Output(256 * 1024)

    private var logWindowStart = System.nanoTime()
    private var lastEncodeWarning = System.nanoTime() - LOG_EVERY_NS // encoder thread only
    private var logCount = 0
    private var logTotalMs = 0.0

    /** True while a frame is being encoded. */
    val isBusy: Boolean get() = busy.get()

    /**
     * Analyzer thread: reserves the encoder and returns an input buffer of at least [size]
     * bytes to fill with one NV21 frame, or null if a frame is still being encoded. After a
     * successful claim call either [encode] or [release].
     */
    fun claim(size: Int): ByteArray? {
        if (!busy.compareAndSet(false, true)) return null
        if (input.size < size) input = ByteArray(size)
        return input
    }

    /** Analyzer thread: gives a claim back without encoding. */
    fun release() = busy.set(false)

    /**
     * Analyzer thread, after [claim]: encodes the [width]×[height] NV21 frame in the claimed
     * buffer on the encoder thread: turned clockwise by [rotation] degrees, mirrored with
     * [mirror], with [fill] cropped to the [targetWidth]:[targetHeight] aspect ratio; then
     * hands the JPEG to [sink] and releases the claim.
     */
    fun encode(width: Int, height: Int, rotation: Int, mirror: Boolean, fill: Boolean, targetWidth: Int, targetHeight: Int, sink: Sink) {
        try {
            executor.execute {
                try {
                    encodeNow(width, height, rotation, mirror, fill, targetWidth, targetHeight, sink)
                } catch (e: RuntimeException) {
                    // At most one line every 10 s (LOG_EVERY_NS): never flood the log.
                    val now = System.nanoTime()
                    if (now - lastEncodeWarning > LOG_EVERY_NS) {
                        lastEncodeWarning = now
                        Log.w(TAG, "A frame couldn't be encoded (${e.javaClass.simpleName}).")
                    }
                } finally {
                    busy.set(false)
                }
            }
        } catch (_: RejectedExecutionException) {
            busy.set(false) // shutting down
        }
    }

    /** Stops the encoder thread (frames still queued are dropped). */
    fun shutdown() {
        executor.shutdownNow()
    }

    private fun encodeNow(width: Int, height: Int, rotation: Int, mirror: Boolean, fill: Boolean, targetWidth: Int, targetHeight: Int, sink: Sink) {
        val start = System.nanoTime()
        var w = width
        var h = height
        var data = input
        if (rotation != 0 || mirror) {
            val size = YuvFrames.nv21Size(width, height)
            if (rotated.size < size) rotated = ByteArray(size)
            YuvFrames.rotateNv21(input, width, height, rotation, mirror, rotated)
            data = rotated
            if (rotation == 90 || rotation == 270) {
                w = height
                h = width
            }
        }
        val crop = if (fill) YuvFrames.fillCrop(w, h, targetWidth, targetHeight) else intArrayOf(0, 0, w, h)
        jpeg.reset()
        val quality = sink.jpegQuality().coerceIn(1, 100)
        val ok = YuvImage(data, ImageFormat.NV21, w, h, null).compressToJpeg(Rect(crop[0], crop[1], crop[2], crop[3]), quality, jpeg)
        val ms = (System.nanoTime() - start) / 1_000_000.0
        onEncoded(ms)
        logTiming(ms)
        if (ok && jpeg.size() > 0) sink.onJpeg(jpeg.bytes(), jpeg.size())
    }

    private fun logTiming(ms: Double) {
        logCount++
        logTotalMs += ms
        val now = System.nanoTime()
        if (now - logWindowStart >= LOG_EVERY_NS) {
            if (Log.isLoggable(TAG, Log.DEBUG)) {
                Log.d(TAG, "Encode time: %.1f ms average over %d frames".format(java.util.Locale.ROOT, logTotalMs / logCount, logCount))
            }
            logWindowStart = now
            logCount = 0
            logTotalMs = 0.0
        }
    }

    private companion object {
        const val TAG = "PhoneCamEncoder"
        const val LOG_EVERY_NS = 10_000_000_000L
    }
}
