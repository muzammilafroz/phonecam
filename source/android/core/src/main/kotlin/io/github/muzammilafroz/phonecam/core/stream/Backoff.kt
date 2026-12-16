package io.github.muzammilafroz.phonecam.core.stream

/**
 * A delay sequence: [next] returns the delays in order and then repeats the last one forever.
 * [reset] after a success. Not thread-safe (owned by one controller).
 */
class Backoff(delaysMs: List<Long>) {
    private val delays: List<Long> = delaysMs.toList()

    init {
        require(delays.isNotEmpty()) { "at least one delay" }
        require(delays.all { it >= 0 }) { "delays must not be negative" }
    }

    /** How many delays [next] has handed out since the last [reset]. */
    var attempts: Int = 0
        private set

    /** The next delay in milliseconds. */
    fun next(): Long = delays[minOf(attempts, delays.size - 1)].also { attempts++ }

    /** The delay [next] would return, without consuming it. */
    fun peek(): Long = delays[minOf(attempts, delays.size - 1)]

    fun reset() {
        attempts = 0
    }

    companion object {
        /** Reconnect to the laptop: 1, 2, 4, 8, then 10 s forever (brief 4.3). */
        @JvmField
        val RECONNECT_DELAYS_MS: List<Long> = listOf(1_000L, 2_000L, 4_000L, 8_000L, 10_000L)

        /** After the laptop app quit (1001 / `bye`): every 10 s. */
        const val LAPTOP_QUIT_RETRY_MS: Long = 10_000L

        /** Gaps between discovery scans: 30 s, 1 min, 2 min, then every 5 min (brief 5.4). */
        @JvmField
        val DISCOVERY_DELAYS_MS: List<Long> = listOf(30_000L, 60_000L, 120_000L, 300_000L)

        @JvmStatic
        fun reconnect(): Backoff = Backoff(RECONNECT_DELAYS_MS)

        @JvmStatic
        fun laptopQuit(): Backoff = Backoff(listOf(LAPTOP_QUIT_RETRY_MS))

        @JvmStatic
        fun discovery(): Backoff = Backoff(DISCOVERY_DELAYS_MS)
    }
}
