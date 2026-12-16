package io.github.muzammilafroz.phonecam.core.stream

/**
 * The frame window (brief 4.3): never more than [maxInFlight] frames unacknowledged. While the
 * window is full only the NEWEST frame is kept as "pending" (an older pending frame is
 * replaced and dropped); it is sent as soon as an ack frees a slot, unless it has become older
 * than [maxPendingAgeMs] by then (a stale picture is worse than waiting for the next one).
 *
 * Pure bookkeeping, no I/O, not thread-safe: [PhoneCamClient] uses it under its lock.
 *
 * @param F the frame type (the client uses `ByteArray`-backed frames; tests use anything).
 */
class FlowControl<F : Any>(maxInFlight: Int, private val maxPendingAgeMs: Long = DEFAULT_MAX_PENDING_AGE_MS) {
    var maxInFlight: Int = checkMax(maxInFlight)
        private set

    /** Frames sent and not yet acknowledged. */
    var inFlight: Int = 0
        private set

    /** Frames that were replaced by a newer one (or went stale) before they could be sent. */
    var droppedPending: Long = 0
        private set

    private val sentAt = ArrayDeque<Long>()
    private var pending: F? = null
    private var pendingSince = 0L

    /** True if a frame offered now would be sent at once. */
    val hasRoom: Boolean get() = inFlight < maxInFlight

    /** True if a frame is waiting for a free slot. */
    val hasPending: Boolean get() = pending != null

    /**
     * Offer a new frame at [nowMs]. Returns the frame to send now (the same one, and the
     * window counts it as in flight), or null if it was kept as the pending frame (replacing,
     * and dropping, any older pending frame).
     */
    fun offer(frame: F, nowMs: Long): F? {
        if (inFlight < maxInFlight) {
            if (pending != null) {
                // Can't normally happen (pending is only kept while full), but the newer frame wins.
                pending = null
                droppedPending++
            }
            markSent(nowMs)
            return frame
        }
        if (pending != null) droppedPending++
        pending = frame
        pendingSince = nowMs
        return null
    }

    /** Count one more frame in flight, sent at [nowMs] (for the ack-time FIFO). */
    private fun markSent(nowMs: Long) {
        inFlight++
        sentAt.addLast(nowMs)
    }

    /** What happened when an ack arrived. */
    data class AckResult<F>(
        /** Milliseconds between sending the acknowledged frame and its ack, or null if unknown. */
        val rttMs: Long?,
        /** The pending frame to send now (already counted as in flight), or null. */
        val sendNow: F?,
    )

    /**
     * An ack arrived at [nowMs]. Acks come in order, so it belongs to the oldest frame in
     * flight. An ack with nothing in flight (a stale or duplicate ack) changes nothing.
     */
    fun onAck(nowMs: Long): AckResult<F> {
        if (inFlight == 0) return AckResult(null, null)
        inFlight--
        val sent = sentAt.removeFirstOrNull()
        val rtt = sent?.let { (nowMs - it).coerceAtLeast(0L) }
        var next: F? = null
        val p = pending
        if (p != null && inFlight < maxInFlight) {
            pending = null
            if (nowMs - pendingSince <= maxPendingAgeMs) {
                markSent(nowMs)
                next = p
            } else {
                droppedPending++
            }
        }
        return AckResult(rtt, next)
    }

    /**
     * Take back a frame that [offer]/[onAck] returned but that could not be sent after all
     * (the socket refused it): it no longer counts as in flight.
     */
    fun unsend() {
        if (inFlight > 0) {
            inFlight--
            sentAt.removeLastOrNull()
        }
    }

    /** Forget everything (new connection). [maxInFlight] comes from the laptop's welcome. */
    fun reset(maxInFlight: Int = this.maxInFlight) {
        this.maxInFlight = checkMax(maxInFlight)
        inFlight = 0
        sentAt.clear()
        pending = null
    }

    private fun checkMax(value: Int): Int {
        require(value >= 1) { "maxInFlight must be at least 1" }
        return value
    }

    companion object {
        const val DEFAULT_MAX_PENDING_AGE_MS = 1_000L
    }
}
