    private fun syntheticLoop(outgoing: Boolean): Boolean {
        val seconds = InstrumentationRegistry.getArguments().getString("signal_seconds")!!.toLong()
        require(seconds in 30L..620L)
        val fields = "encoded_packets decoded_packets received_rtp_packets plc_slots late_packets " +
            "future_rejected_packets skipped_playout_slots dropped_capture expired_render_samples " +
            "window_blocked_packets max_feedback_cycle_ms remote_clock_valid capture_clock_calibrated " +
            "target_bitrate_bps terminal_feedback tx_bytes rx_bytes arrival_after_nominal_due_packets " +
            "noise_after_nominal_due_packets noise_before_due_admitted_after_due_packets " +
            "max_rx_post_noise_wait_us max_rx_validation_us max_source_ready_to_commit_us"
        val keys = fields.split(' ')
        val start = SystemClock.elapsedRealtime()
        var deadline = start + 60_000L
        // Measure the full interval on each endpoint before initiating hangup.
        // End and lane close travel independently; observe teardown via retired().
        val measureMs = seconds * 1000 + if (outgoing) 2_000 else 0
        var measured = false
        var first = 0L
        var callId: String? = null
        var telecomId: String? = null
        var epoch = 0L
        var lastDecode = 0L
        var lastProgress = 0L
        var longest = 0L
        var continuous = true
        var next = start
        File(app.cacheDir, "synthetic-profile.csv").bufferedWriter().use { out ->
            out.appendLine("ms,nano_ms,phase,epoch,under,queue,healthy,rtt_us,cwin,inflight,rtt2_us,cwin2,inflight2," +
                "pto,ack_age_us,pto2,ack_age2_us,packets_received,transport_sent,transport_received," + keys.joinToString(","))
            while (SystemClock.elapsedRealtime() < deadline) {
                val now = SystemClock.elapsedRealtime()
                val nanoMs = System.nanoTime() / 1_000_000
                val ui = CallUi.state.value
                val c = ui.call
                if (c != null) {
                    if (callId == null) callId = c.callId
                    check(callId == c.callId)
                    if (ui.telecomActive && ui.telecomCallId != null) {
                        if (telecomId == null) telecomId = ui.telecomCallId.toString()
                        check(telecomId == ui.telecomCallId.toString())
                    }
                    val audio = ui.audio
                    val stats = if (c.mediaHandle == 0L) null else JSONObject(CallMediaJni.stats(c.mediaHandle))
                    val decoded = stats?.optLong("decoded_packets") ?: 0L
                    val healthy = audio?.let { JSONObject(it.playbackCompensation).opt("healthy") }
                    val transport = stats?.optJSONObject("native_transport")?.optJSONObject("native_capture")
                    val paths = transport?.optJSONArray("paths")
                    val row = listOf(now, nanoMs, c.phase.name, c.mediaEpoch, audio?.underruns, audio?.maxQueueSamples, healthy) +
                        (0..1).flatMap { i ->
                            val path = paths?.optJSONObject(i)
                            listOf(path?.opt("smoothed_rtt_us"), path?.opt("cwin"), path?.opt("bytes_in_transit"))
                        } + (0..1).flatMap { i ->
                            val path = paths?.optJSONObject(i)
                            listOf(path?.opt("consecutive_pto"), path?.opt("highest_ack_age_us"))
                        } + listOf(transport?.opt("packets_received"), transport?.opt("data_sent"), transport?.opt("data_received"))
                    out.appendLine((row + keys.map { stats?.opt(it) }).joinToString(",") { it?.toString().orEmpty() })
                    if (c.phase == CallPhase.ENDED) break
                    if (first == 0L && c.phase == CallPhase.ACTIVE && decoded > 0) {
                        first = now
                        epoch = c.mediaEpoch.toLong()
                        lastProgress = now
                        deadline = first + measureMs + 1_000
                    }
                    if (first != 0L) {
                        if (c.phase != CallPhase.ACTIVE || epoch != c.mediaEpoch.toLong()) continuous = false
                        longest = maxOf(longest, now - lastProgress)
                        if (decoded > lastDecode) lastProgress = now
                        lastDecode = decoded
                        if (audio != null && audio.maxQueueSamples > 640) continuous = false
                        if (now - first >= measureMs) {
                            measured = true
                            break
                        }
                    }
                } else if (first != 0L) continuous = false
                next = maxOf(now + 1, next + 100)
                SystemClock.sleep((next - SystemClock.elapsedRealtime()).coerceAtLeast(1))
            }
        }
        // An unsuccessful interval must still let the caller drive normal hangup.
        return first > 0 && telecomId != null && continuous && longest < 1000 && measured
    }

    private fun requireSyntheticTarget() {
        // A stock .gate has the same package and signer but sends microphone audio.
        check(app.packageName == "org.dmsg.client.gate")
        check(CallAudio::class.java.getDeclaredField("signal").type.name == "org.dmsg.client.SyntheticAudio")
    }

    @Test fun syntheticOutgoing() {
        requireSyntheticTarget()
        microphonePermission()
        ActivityScenario.launch<CallActivity>(Intent(app, CallActivity::class.java).putExtra("peer", peer)).use { ui ->
            try {
                check(syntheticLoop(true))
            } finally {
                if (CallUi.state.value.call?.phase != CallPhase.ENDED) {
                    ui.onActivity { it.findViewById<Button>(R.id.call_hangup).performClick() }
                }
                retired(CallEndReason.LOCAL_ENDED)
            }
        }
    }

    @Test fun syntheticIncoming() {
        requireSyntheticTarget()
        microphonePermission()
        listen().use {
            incoming()
            activity().use { ui ->
                ui.onActivity { it.findViewById<Button>(R.id.call_accept).performClick() }
                val complete = syntheticLoop(false)
                retired(CallEndReason.REMOTE_ENDED, 10_000)
                check(complete)
            }
        }
    }
