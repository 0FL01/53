package org.dmsg.client

import java.io.File
import java.security.SecureRandom
import kotlin.math.PI
import kotlin.math.cos
import kotlin.math.sin

/** Detached gate only. No PCM persisted. Capture and render own disjoint state until join. */
internal class SyntheticAudio(private val epoch: Long) {
    // 12 symbols x 120 ms: sync, sequence, independent payload, CRC-9. No shared seed.
    private val payloads = SecureRandom().let { rng -> IntArray(512) { rng.nextInt(4096) } }
    private val started = LongArray(payloads.size)
    private val wave = Array(10) { k -> ShortArray(160) { i ->
        val phase = i * 2 * PI / 160
        (4700 * sin((5 + 2 * k) * phase) + 1300 * sin(26 * phase) + 750 * cos(29 * phase)).toInt().toShort()
    } }
    private var noise = 53
    private var word = 0
    var mutedBatches = 0L

    // Per AudioRecord read, before any use of the microphone samples.
    fun replace(pcm: ShortArray, offset: Int, count: Int, position: Long) {
        val symbol = (position / 1920).toInt()
        val seq = symbol / 12
        val part = symbol % 12
        if (started[seq] == 0L) {
            started[seq] = System.nanoTime() / 1_000_000
            val data = (seq shl 12) or payloads[seq]
            var crc = 0
            for (shift in 20 downTo 0) {
                val bit = (crc ushr 8) xor ((data ushr shift) and 1)
                crc = (crc shl 1) and 511
                if (bit != 0) crc = crc xor 0x11
            }
            word = (data shl 9) or crc
        }
        val bin = if (part < 2) 8 + part else (word ushr (3 * (11 - part))) and 7
        for (i in offset until offset + count) {
            noise = noise * 1664525 + 1013904223
            pcm[i] = (wave[bin][i] + (noise shr 22)).toShort()
        }
    }

    // Goertzel over consecutive 10 ms of pulled PCM, not AudioTrack priming or retries.
    private val coef = DoubleArray(10) { 2 * cos((5 + 2 * it) * 2 * PI / 160) }
    private val q1 = DoubleArray(10)
    private val q2 = DoubleArray(10)
    private val times = LongArray(80_000)
    private val bins = IntArray(times.size)
    private var received = 0
    private var used = 0
    private var energy = 0.0

    fun inspect(pcm: ShortArray, count: Int) {
        for (i in 0 until count) {
            val x = pcm[i].toDouble()
            energy += x * x
            for (k in coef.indices) {
                val y = x + coef[k] * q1[k] - q2[k]
                q2[k] = q1[k]
                q1[k] = y
            }
            if (++used < 160) continue
            var bin = -1
            var best = energy * 20
            for (k in coef.indices) {
                val power = q1[k] * q1[k] + q2[k] * q2[k] - coef[k] * q1[k] * q2[k]
                if (energy > 160 * 10000 && power > best) {
                    best = power
                    bin = k
                }
            }
            times[received] = System.nanoTime() / 1_000_000
            bins[received++] = bin
            used = 0
            energy = 0.0
            q1.fill(0.0)
            q2.fill(0.0)
        }
    }

    fun save(cache: File) {
        File(cache, "synthetic-$epoch.csv").bufferedWriter().use { out ->
            for (i in started.indices) if (started[i] != 0L) {
                out.appendLine("T,$epoch,${started[i]},$i,${payloads[i]}")
            }
            for (i in 0 until received) out.appendLine("R,$epoch,${times[i]},${bins[i]}")
            if (started[0] != 0L || received != 0) out.appendLine("M,$epoch,$mutedBatches")
        }
    }
}
