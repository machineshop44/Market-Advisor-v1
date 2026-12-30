package com.marketadvisor.companion

import android.Manifest
import android.content.Intent
import android.content.pm.PackageManager
import android.net.ConnectivityManager
import android.net.Network
import android.net.Uri
import android.os.Build
import android.os.Bundle
import android.os.SystemClock
import android.view.View
import android.widget.EditText
import android.widget.TextView
import android.widget.Toast
import androidx.activity.result.contract.ActivityResultContracts
import androidx.appcompat.app.AlertDialog
import androidx.appcompat.app.AppCompatActivity
import androidx.core.content.ContextCompat
import androidx.lifecycle.lifecycleScope
import com.google.android.material.switchmaterial.SwitchMaterial
import com.marketadvisor.companion.databinding.ActivityMainBinding
import com.marketadvisor.companion.databinding.ItemBrokerArmBinding
import kotlinx.coroutines.CancellationException
import kotlinx.coroutines.Dispatchers
import kotlinx.coroutines.Job
import kotlinx.coroutines.delay
import kotlinx.coroutines.isActive
import kotlinx.coroutines.launch
import kotlinx.coroutines.withContext
import java.text.NumberFormat
import java.util.Locale

class MainActivity : AppCompatActivity() {
    private lateinit var binding: ActivityMainBinding
    private var pollJob: Job? = null
    private var refreshJob: Job? = null
    private var syncingUi = false
    private var tlsRenewShown = false
    private var statusEpoch = 0L
    private var page = 0
    private var companionVersion = ""
    private var failures = 0
    private var lastGoodAt = 0L
    private var netCallback: ConnectivityManager.NetworkCallback? = null
    /** Broker whose confirm dialog is open — poll must not overwrite that switch mid-tap. */
    private var dialogBroker: String? = null
    private val moneyFmt: NumberFormat = NumberFormat.getCurrencyInstance(Locale.US)

    private data class BrokerRow(
        val name: String,
        val binding: ItemBrokerArmBinding,
    )

    private lateinit var brokerRows: List<BrokerRow>

    private val notifyPermission = registerForActivityResult(
        ActivityResultContracts.RequestPermission(),
    ) { /* optional — background poll still works without toast spam */ }

    /** Authorize URL of the in-flight OAuth — reused on retry so the desk's request token stays valid. */
    private var pendingAuthorizeUrl: String? = null

    /** Id of the proposal the Approve button is about to send. */
    private var advisorTopId: String = ""

    private val etradeAuth = registerForActivityResult(
        ActivityResultContracts.StartActivityForResult(),
    ) { res ->
        val code = res.data?.getStringExtra(EtradeAuthActivity.EXTRA_CODE)?.trim().orEmpty()
        when {
            res.resultCode == EtradeAuthActivity.RESULT_RESTART -> startEtradeReauth()
            res.resultCode == RESULT_OK && code.isNotBlank() -> completeEtradeReauth(code)
        }
    }

    private fun launchEtradeAuth(authorizeUrl: String) {
        pendingAuthorizeUrl = authorizeUrl
        etradeAuth.launch(
            Intent(this, EtradeAuthActivity::class.java)
                .putExtra(EtradeAuthActivity.EXTRA_URL, authorizeUrl),
        )
    }

    override fun onCreate(savedInstanceState: Bundle?) {
        super.onCreate(savedInstanceState)
        binding = ActivityMainBinding.inflate(layoutInflater)
        setContentView(binding.root)
        ReauthNotifier.ensureChannel(this)
        if (Build.VERSION.SDK_INT >= 33) {
            val granted = ContextCompat.checkSelfPermission(
                this,
                Manifest.permission.POST_NOTIFICATIONS,
            ) == PackageManager.PERMISSION_GRANTED
            if (!granted) {
                notifyPermission.launch(Manifest.permission.POST_NOTIFICATIONS)
            }
        }

        val versionName = try {
            packageManager.getPackageInfo(packageName, 0).versionName ?: "—"
        } catch (_: PackageManager.NameNotFoundException) {
            "—"
        }
        companionVersion = getString(R.string.version_label, versionName)
        title = "${getString(R.string.app_title)} · $companionVersion"
        binding.versionLabel.text = companionVersion
        binding.footerVersion.text = "${getString(R.string.app_title)} · $companionVersion"
        binding.setupVersion.text = "${getString(R.string.app_title)} · $companionVersion"
        binding.swipe.setColorSchemeColors(ContextCompat.getColor(this, R.color.accent_hover))
        binding.swipe.setProgressBackgroundColorSchemeColor(ContextCompat.getColor(this, R.color.panel))
        pages().forEachIndexed { i, (tab, _) -> tab.setOnClickListener { showPage(i) } }
        showPage(savedInstanceState?.getInt(STATE_PAGE) ?: 0)

        brokerRows = listOf(
            BrokerRow("Robinhood", binding.rowRobinhood),
            BrokerRow("Coinbase", binding.rowCoinbase),
            BrokerRow("E*TRADE", binding.rowEtrade),
        )
        for (row in brokerRows) {
            row.binding.brokerName.text = row.name
            row.binding.brokerSwitch.setOnCheckedChangeListener { _, checked ->
                if (syncingUi) return@setOnCheckedChangeListener
                confirmAuto(row.name, checked, row.binding.brokerSwitch)
            }
            row.binding.btnReauth.setOnClickListener {
                when (row.name) {
                    "E*TRADE" -> startEtradeReauth()
                    "Robinhood" -> startRobinhoodReauth()
                }
            }
        }

        binding.btnSettings.setOnClickListener {
            startActivity(Intent(this, SettingsActivity::class.java))
        }
        binding.btnHaltAll.setOnClickListener { confirmHaltAll() }
        binding.btnEodRun.setOnClickListener { confirmEodRun() }
        binding.btnAdvisorApprove.setOnClickListener { confirmAdvisorApprove() }
        binding.btnAdvisorReject.setOnClickListener { confirmAdvisorReject() }
        binding.btnHaltAll.isEnabled = false
        binding.btnEodRun.isEnabled = false
        binding.btnAdvisorApprove.isEnabled = false
        binding.btnAdvisorReject.isEnabled = false
        binding.btnScanSetupQr.setOnClickListener {
            startActivity(Intent(this, SettingsActivity::class.java))
        }
        binding.swipe.setOnRefreshListener { refreshStatus(force = true) }

        updateSetupOverlay()
    }

    override fun onSaveInstanceState(outState: Bundle) {
        super.onSaveInstanceState(outState)
        outState.putInt(STATE_PAGE, page)
    }

    private fun pages(): List<Pair<TextView, View>> = listOf(
        binding.tabHome to binding.pageHome,
        binding.tabPortfolio to binding.pagePortfolio,
        binding.tabAdvisor to binding.pageAdvisor,
        binding.tabJournal to binding.pageJournal,
    )

    private fun showPage(index: Int) {
        val all = pages()
        page = index.coerceIn(0, all.lastIndex)
        all.forEachIndexed { i, (tab, body) ->
            tab.isSelected = i == page
            body.visibility = if (i == page) View.VISIBLE else View.GONE
        }
        binding.mainScroll.scrollTo(0, 0)
    }

    override fun onResume() {
        super.onResume()
        updateSetupOverlay()
        if (!needsSetup()) {
            ReauthPollWorker.schedule(this)
            watchNetwork()
            startPolling()
        } else {
            pollJob?.cancel()
            pollJob = null
        }
    }

    override fun onPause() {
        super.onPause()
        pollJob?.cancel()
        pollJob = null
        netCallback?.let { cb ->
            runCatching { getSystemService(ConnectivityManager::class.java)?.unregisterNetworkCallback(cb) }
        }
        netCallback = null
    }

    /** Reconnect right away when the phone moves between Wi-Fi and cellular. */
    private fun watchNetwork() {
        if (netCallback != null) return
        val cm = getSystemService(ConnectivityManager::class.java) ?: return
        val cb = object : ConnectivityManager.NetworkCallback() {
            private var current: Network? = cm.activeNetwork

            override fun onAvailable(network: Network) {
                if (network == current) return
                current = network
                runOnUiThread {
                    if (netCallback !== this) return@runOnUiThread
                    failures = 0
                    setLink("Switching network", R.color.warn)
                    refreshStatus(force = true)
                    startPolling()
                }
            }

            override fun onLost(network: Network) {
                if (network == current) current = null
            }
        }
        if (runCatching { cm.registerDefaultNetworkCallback(cb) }.isSuccess) netCallback = cb
    }

    private fun needsSetup(): Boolean {
        val url = Prefs.baseUrl(this)
        val fp = Prefs.fingerprint(this)
        if (fp.isBlank()) return true
        return try {
            val host = Uri.parse(url).host?.lowercase(Locale.US).orEmpty()
            host.isBlank() || host == "127.0.0.1" || host == "localhost" || host == "::1"
        } catch (_: Exception) {
            true
        }
    }

    private fun updateSetupOverlay() {
        val show = needsSetup()
        binding.setupOverlay.visibility = if (show) View.VISIBLE else View.GONE
    }

    private fun showTlsRenewDialog() {
        if (tlsRenewShown || isFinishing) return
        tlsRenewShown = true
        AlertDialog.Builder(this)
            .setTitle(R.string.tls_pin_renew_title)
            .setMessage(R.string.tls_pin_renew_body)
            .setNegativeButton(android.R.string.cancel, null)
            .setPositiveButton(R.string.open_companion_settings) { _, _ ->
                startActivity(Intent(this, SettingsActivity::class.java))
            }
            .show()
    }

    private fun startPolling() {
        pollJob?.cancel()
        pollJob = lifecycleScope.launch {
            while (isActive) {
                val inflight = refreshJob
                if (inflight != null && inflight.isActive) {
                    inflight.join()
                } else {
                    refreshStatus()
                    refreshJob?.join()
                }
                delay(if (failures in 1..2) 1000 else 3000)
            }
        }
    }

    private fun money(n: Double): String = moneyFmt.format(n)

    private fun pnlColor(n: Double): Int = ContextCompat.getColor(
        this,
        when {
            n > 0.001 -> R.color.ok
            n < -0.001 -> R.color.danger
            else -> R.color.text
        },
    )

    private fun setPill(view: TextView, armed: Boolean) {
        view.text = if (armed) "ON" else "OFF"
        view.setBackgroundResource(if (armed) R.drawable.bg_pill_on else R.drawable.bg_pill_off)
        view.setTextColor(
            ContextCompat.getColor(this, if (armed) R.color.ok else R.color.muted),
        )
    }

    private fun setContentStale(stale: Boolean) {
        binding.contentColumn.alpha = if (stale) 0.55f else 1f
    }

    private fun setLink(label: String, colorRes: Int) {
        val color = ContextCompat.getColor(this, colorRes)
        binding.linkPill.text = "● $label"
        binding.linkPill.setTextColor(color)
    }

    private fun brokerBalanceLine(bal: MonitorApi.BrokerBalance?): String {
        if (bal == null) return ""
        return String.format(
            Locale.US,
            "%s equity · %s cash · %s day",
            money(bal.equity),
            money(bal.cash),
            money(bal.dayPnl),
        )
    }

    private fun brokerSubtitle(
        name: String,
        info: MonitorApi.BrokerInfo?,
        etrade: MonitorApi.EtradeInfo,
        locked: MonitorApi.LockedCapital,
    ): String {
        if (info == null && name != "E*TRADE") return ""
        val bits = mutableListOf<String>()
        if (info != null) {
            bits += when {
                info.reauthNeeded -> "Reauth needed"
                info.connected -> "Connected"
                else -> "Disconnected"
            }
            if (info.ddPause) {
                val ddBit = if (info.ddReason.isNotBlank()) {
                    val short = if (info.ddReason.length > 28) {
                        info.ddReason.take(25) + "…"
                    } else {
                        info.ddReason
                    }
                    "DD pause · $short"
                } else {
                    "DD pause"
                }
                bits += ddBit
            }
            val lk = locked.byBroker[name]
            val lkCnt = locked.countByBroker[name]
            if (lk != null && lk > 0.01) {
                bits += if (lkCnt != null && lkCnt > 0) {
                    String.format(Locale.US, "locked $%,.0f (%d)", lk, lkCnt)
                } else {
                    String.format(Locale.US, "locked $%,.0f", lk)
                }
            }
            if (!info.liveTrading) bits += "live trading off"
            info.buyingPower?.let { bp ->
                if (name != "E*TRADE") {
                    bits += String.format(Locale.US, "BP $%,.0f", bp)
                }
            }
        }
        if (name == "E*TRADE") {
            when {
                info?.reauthNeeded == true -> { /* already in bits */ }
                info?.sandboxNoBp == true || etrade.sandboxNoBp -> bits += "Sandbox/no BP"
                info?.liveZeroBp == true || etrade.liveZeroBp -> bits += "Live/$0 BP"
                info?.buyEnginesParked == true || etrade.buyEnginesParked -> bits += "buys parked"
                !info?.environment.isNullOrBlank() -> bits += info!!.environment
                etrade.environment.isNotBlank() -> bits += etrade.environment
            }
            val bp = info?.buyingPower ?: etrade.buyingPower
            if (bp != null) {
                bits += String.format(Locale.US, "BP $%,.2f", bp)
            }
            bits += "stops N/A"
        }
        return bits.joinToString(" · ")
    }

    private fun formatWalkPart(label: String, part: MonitorApi.WalkForwardPart): String? {
        val note = part.note.trim()
        if (note.isNotBlank()) {
            val short = if (note.length > 48) note.take(45) + "…" else note
            return "$label $short"
        }
        if (part.oosSteps != null) {
            val net = part.oosNetSum?.let { String.format(Locale.US, "%.2f", it) } ?: "—"
            return "$label ${part.oosSteps} OOS · net $net"
        }
        if (part.nTrades != null) {
            val net = part.oosNetSum?.let { String.format(Locale.US, "%.2f", it) } ?: "—"
            return "$label ${part.nTrades} trades · OOS $net"
        }
        return null
    }

    private fun formatHoldings(rows: List<MonitorApi.Holding>): String {
        if (rows.isEmpty()) return "No holdings published"
        return rows.take(12).joinToString("\n") { h ->
            val cost = if (h.cost > 0) String.format(Locale.US, "cost $%.2f", h.cost) else "cost ?"
            val act = h.action.trim().let { if (it.isBlank()) "" else " · $it" }
            String.format(Locale.US, "%s · %s · %s sh · %s%s", h.ticker, h.broker.ifBlank { "?" }, trimQty(h.shares), cost, act)
        }
    }

    private fun trimQty(shares: Double): String {
        return String.format(Locale.US, "%.4f", shares).trimEnd('0').trimEnd('.').ifBlank { "0" }
    }

    private fun formatRadar(hits: List<MonitorApi.RadarHit>): String {
        if (hits.isEmpty()) return "Nothing on the radar"
        return hits.take(6).joinToString("\n") { h ->
            val eng = h.engine.trim().let { if (it.isBlank()) "" else " · $it" }
            "${h.ticker}$eng · score ${h.score.toInt()}"
        }
    }

    private fun formatRecentTrades(trades: List<MonitorApi.RecentTrade>): String {
        if (trades.isEmpty()) return "No recent trades"
        return trades.takeLast(8).joinToString("\n") { t ->
            val ts = t.timestamp.takeLast(8).ifBlank { "—" }
            val side = t.side.ifBlank { "?" }
            val tick = t.ticker.ifBlank { "?" }
            val st = t.status.ifBlank { "—" }
            "$ts  ${t.broker}  $side $tick  $st"
        }
    }

    private fun formatActivityLog(lines: List<String>): String {
        if (lines.isEmpty()) return "Waiting for desktop activity…"
        return lines.takeLast(18).joinToString("\n")
    }

    /**
     * Fetch monitor status. [force] cancels an in-flight poll and always starts a new one
     * (needed after arm/disarm/halt so stale ON state cannot win the race).
     */
    private fun refreshStatus(force: Boolean = false) {
        if (!force && refreshJob?.isActive == true) return
        val prior = refreshJob
        val launchEpoch = statusEpoch
        refreshJob = lifecycleScope.launch {
            if (force && prior != null && prior.isActive) {
                prior.cancel()
                runCatching { prior.join() }
            }
            try {
                val status = withContext(Dispatchers.IO) {
                    LinkRouter.fetchStatus(applicationContext)
                }
                // Stale: a newer local control happened while this request was in flight.
                if (launchEpoch != statusEpoch) return@launch
                failures = 0
                lastGoodAt = SystemClock.elapsedRealtime()
                setLink("Connected · ${LinkRouter.label(Prefs.activeUrl(this@MainActivity))}", R.color.ok)
                setContentStale(false)
                val tlsBit = if (status.tls) "HTTPS" else "HTTP"
                val controlsBit = if (status.controlsEnabled) "controls on" else "read-only"
                val haltBit = if (status.halted) " · HALTED" else ""
                val updatedBit = if (status.updatedAt.isNotBlank()) " · ${status.updatedAt}" else ""
                val deskVer = status.version.ifBlank { status.app }.trim()
                binding.versionLabel.text =
                    if (deskVer.isNotBlank()) "$companionVersion · Desk $deskVer" else companionVersion
                binding.statusLine.text =
                    "${status.mode.ifBlank { "—" }} · ${status.market.ifBlank { "—" }} · $controlsBit · $tlsBit$haltBit$updatedBit"
                if (status.exitBlocked.isEmpty()) {
                    binding.exitBlockedLine.visibility = View.GONE
                    binding.exitBlockedLine.text = ""
                } else {
                    binding.exitBlockedLine.visibility = View.VISIBLE
                    binding.exitBlockedLine.text = "Exit blocked: " + status.exitBlocked.joinToString(" · ") {
                        "${it.ticker} — ${it.state.ifBlank { "unsettled hold" }}"
                    }
                }
                val sig = status.signalAlert
                if (sig == null) {
                    binding.signalLine.visibility = View.GONE
                } else {
                    binding.signalLine.visibility = View.VISIBLE
                    val why = sig.reason.trim()
                    binding.signalLine.text = "Signal: ${sig.ticker} · ${sig.engine} · score ${sig.score.toInt()}" +
                        if (why.isNotBlank()) " — $why" else ""
                }
                binding.bannerLine.text = status.banner.ifBlank { "Waiting for desktop…" }
                binding.holdingsLine.text = formatHoldings(status.holdings)
                binding.radarLine.text = formatRadar(status.radar)
                binding.capitalLine.text = status.capitalLine.ifBlank { "Capital: —" }
                val digest = status.traderDigest.trim()
                binding.traderCard.visibility = if (digest.isBlank()) View.GONE else View.VISIBLE
                binding.traderLine.text = digest.take(700)
                binding.metricEquity.text = money(status.combinedEquity)
                binding.metricCash.text = money(status.combinedCash)
                binding.metricPnl.text = money(status.combinedPnl)
                binding.metricPnl.setTextColor(pnlColor(status.combinedPnl))

                val ph = status.protectiveHealth
                val stopParts = mutableListOf<String>()
                if (ph.expected > 0) {
                    stopParts += if (ph.missingCount <= 0) {
                        "OK · ${ph.tracked}/${ph.expected}"
                    } else {
                        "Missing ${ph.missingCount} · ${ph.tracked}/${ph.expected}"
                    }
                }
                if (ph.fractionalNaCount > 0) {
                    stopParts += "frac N/A ${ph.fractionalNaCount}"
                }
                binding.metricStops.text = stopParts.joinToString(" · ").ifBlank { "—" }
                binding.metricStops.setTextColor(
                    ContextCompat.getColor(
                        this@MainActivity,
                        when {
                            ph.missingCount > 0 -> R.color.danger
                            ph.fractionalNaCount > 0 -> R.color.warn
                            ph.expected > 0 -> R.color.ok
                            else -> R.color.muted
                        },
                    ),
                )

                val hot = status.clusterHeat.filter { it.count > 0 || it.full }
                binding.metricClusters.text = if (hot.isEmpty()) {
                    "No cluster load"
                } else {
                    hot.take(3).joinToString(" · ") { c ->
                        val tag = if (c.full) "FULL" else "${c.count}/${c.max}"
                        "${c.name} $tag"
                    }
                }
                binding.metricClusters.setTextColor(
                    ContextCompat.getColor(
                        this@MainActivity,
                        if (hot.any { it.full }) R.color.danger else R.color.text,
                    ),
                )

                val heat = status.portfolioHeat
                if (heat.present) {
                    val riskBits = mutableListOf<String>()
                    riskBits += String.format(
                        Locale.US,
                        "%s (%.1f%%)",
                        money(heat.openRiskDollars),
                        heat.openRiskPct,
                    )
                    riskBits += String.format(Locale.US, "sess %.0f%%", heat.sessionRiskUsedPct)
                    if (heat.ddPaused) riskBits += "DD"
                    if (heat.peakDdWorstPct < -0.001) {
                        riskBits += String.format(Locale.US, "peak %.1f%%", heat.peakDdWorstPct * 100.0)
                    }
                    val locked = status.lockedCapital
                    if (locked.present && locked.total > 0.01) {
                        val lockedTxt = if (locked.count > 0) {
                            String.format(Locale.US, "locked $%,.0f (%d)", locked.total, locked.count)
                        } else {
                            String.format(Locale.US, "locked $%,.0f", locked.total)
                        }
                        riskBits += lockedTxt
                    }
                    if (status.halted) riskBits += "HALTED"
                    binding.metricRisk.text = riskBits.joinToString(" · ")
                    binding.metricRisk.setTextColor(
                        ContextCompat.getColor(
                            this@MainActivity,
                            when {
                                status.halted || heat.ddPaused -> R.color.danger
                                heat.sessionRiskUsedPct >= 80.0 -> R.color.warn
                                else -> R.color.text
                            },
                        ),
                    )
                } else {
                    binding.metricRisk.text = if (status.halted) "HALTED" else "—"
                    binding.metricRisk.setTextColor(
                        ContextCompat.getColor(
                            this@MainActivity,
                            if (status.halted) R.color.danger else R.color.muted,
                        ),
                    )
                }

                val sg = status.shadowGuard
                if (sg.present) {
                    val sgBits = mutableListOf<String>()
                    val st = sg.status.ifBlank { "—" }
                    sgBits += st
                    if (sg.tighten) {
                        sgBits += String.format(Locale.US, "size×%.2f", sg.sizeMult)
                    }
                    binding.metricShadow.text = sgBits.joinToString(" · ")
                    binding.metricShadow.setTextColor(
                        ContextCompat.getColor(
                            this@MainActivity,
                            when {
                                sg.tighten -> R.color.warn
                                sg.status.equals("ok", ignoreCase = true) -> R.color.ok
                                else -> R.color.text
                            },
                        ),
                    )
                } else {
                    binding.metricShadow.text = "—"
                    binding.metricShadow.setTextColor(
                        ContextCompat.getColor(this@MainActivity, R.color.muted),
                    )
                }

                val policyBits = mutableListOf<String>()
                if (status.fracPolicy.present) {
                    val fp = status.fracPolicy
                    policyBits += "Frac: whole=${if (fp.preferWholeShares) "yes" else "no"} · TTP-only=${if (fp.allowTtpOnly) "yes" else "no"}"
                }
                if (status.etrade.present) {
                    val et = status.etrade
                    when {
                        et.sandboxNoBp -> policyBits += "ET sandbox/no BP"
                        et.liveZeroBp -> policyBits += "ET live/${'$'}0 BP · buys parked"
                        et.buyEnginesParked -> policyBits += "ET buys parked"
                        et.note.isNotBlank() -> {
                            val short = if (et.note.length > 64) et.note.take(61) + "…" else et.note
                            policyBits += short
                        }
                        et.environment.isNotBlank() -> policyBits += "ET ${et.environment}"
                    }
                    et.buyingPower?.let { bp ->
                        policyBits += String.format(Locale.US, "ET BP $%,.2f", bp)
                    }
                }
                val oc = status.overnightScorecard
                if (oc.present && oc.grade.isNotBlank()) {
                    policyBits += "Overnight ${oc.grade} · ${oc.label}"
                }
                binding.policyLine.text = policyBits.joinToString(" · ").ifBlank { "—" }
                binding.policyLine.setTextColor(
                    ContextCompat.getColor(
                        this@MainActivity,
                        if (status.etrade.sandboxNoBp || status.etrade.liveZeroBp || status.etrade.buyEnginesParked)
                            R.color.warn else R.color.muted,
                    ),
                )

                val wf = status.walkForward
                if (wf.present) {
                    val parts = listOfNotNull(
                        formatWalkPart("Journal", wf.journal),
                        formatWalkPart("Bar", wf.bar),
                    )
                    binding.walkForwardLine.text = parts.joinToString(" · ").ifBlank { "Walk-forward: —" }
                } else {
                    binding.walkForwardLine.text = "—"
                }

                if (status.queue.isNotEmpty()) {
                    binding.queueLine.visibility = View.VISIBLE
                    binding.queueLine.text = getString(R.string.queue_prefix) + " " +
                        status.queue.take(6).joinToString(" · ")
                } else {
                    binding.queueLine.visibility = View.GONE
                }

                binding.recentTradesLine.text = formatRecentTrades(status.recentTrades)
                binding.activityLogLine.text = formatActivityLog(status.recentLog)

                binding.controlsHint.setText(
                    if (status.controlsEnabled) {
                        R.string.controls_hint
                    } else {
                        R.string.controls_hint_readonly
                    },
                )
                binding.btnHaltAll.isEnabled = status.controlsEnabled
                val adv = status.advisor
                val advPending = adv.pending.firstOrNull()
                advisorTopId = advPending?.id?.trim().orEmpty()
                binding.tabAdvisor.text = if (adv.count > 0) {
                    "${getString(R.string.tab_advisor)} ${adv.count}"
                } else {
                    getString(R.string.tab_advisor)
                }
                binding.advisorLine.text = if (adv.pending.isEmpty()) {
                    "No pending proposals"
                } else {
                    val lines = mutableListOf(
                        "${adv.count} pending",
                    )
                    adv.pending.forEach { p ->
                        val tag = p.aiVerdict.trim().uppercase(Locale.US)
                        val head = String.format(
                            Locale.US,
                            "%s %s ~$%.0f · score %.0f%s",
                            p.broker.ifBlank { "?" },
                            p.ticker.ifBlank { "?" },
                            p.dollars,
                            p.score,
                            if (p.engine.isNotBlank()) " · ${p.engine}" else "",
                        )
                        val brief = p.aiBrief.trim().ifBlank { p.aiDetail.trim() }
                        val ai = when {
                            brief.isNotEmpty() && tag.isNotEmpty() -> "[$tag] $brief"
                            brief.isNotEmpty() -> brief
                            else -> "analyzing…"
                        }
                        lines += head
                        lines += ai
                    }
                    lines.joinToString("\n")
                }
                binding.btnAdvisorApprove.isEnabled =
                    status.controlsEnabled && adv.count > 0
                binding.btnAdvisorReject.isEnabled =
                    status.controlsEnabled && adv.count > 0
                binding.btnEodRun.isEnabled = status.controlsEnabled

                val anyNeedReauth = status.brokers.values.any { it.reauthNeeded }
                val reauthBrokers = status.brokers.filter { it.value.reauthNeeded }.keys.toList()
                ReauthNotifier.maybeNotifyFromStatus(
                    this@MainActivity,
                    reauthNeeded = anyNeedReauth,
                    ddPaused = status.portfolioHeat.ddPaused,
                    halted = status.halted,
                    signalAlert = status.signalAlert,
                    advisorCount = adv.count,
                    reauthBrokers = reauthBrokers,
                )

                syncingUi = true
                for (row in brokerRows) {
                    val info = status.brokers[row.name]
                    val armed = info?.armed ?: (status.autoTrader[row.name] == true)
                    val switchEnabled = status.controlsEnabled &&
                        (info == null || (!info.reauthNeeded && info.connected))
                    row.binding.brokerSwitch.isEnabled = switchEnabled
                    // Don't yank the switch while the user is confirming arm/disarm.
                    if (dialogBroker != row.name) {
                        if (row.binding.brokerSwitch.isChecked != armed) {
                            row.binding.brokerSwitch.isChecked = armed
                        }
                        setPill(row.binding.brokerPill, armed)
                    }

                    val showReauth = status.controlsEnabled &&
                        (info?.reauthNeeded == true) &&
                        (row.name == "E*TRADE" || row.name == "Robinhood")
                    row.binding.btnReauth.visibility = if (showReauth) View.VISIBLE else View.GONE
                    if (showReauth) {
                        row.binding.btnReauth.text = getString(
                            if (row.name == "Robinhood") R.string.reauth_robinhood
                            else R.string.reauth_etrade,
                        )
                    }

                    val balLine = brokerBalanceLine(status.brokerBalances[row.name])
                    if (balLine.isNotBlank()) {
                        row.binding.brokerBalance.visibility = View.VISIBLE
                        row.binding.brokerBalance.text = balLine
                        row.binding.brokerBalance.setTextColor(
                            ContextCompat.getColor(this@MainActivity, R.color.text),
                        )
                    } else {
                        row.binding.brokerBalance.visibility = View.GONE
                    }

                    val detail = brokerSubtitle(row.name, info, status.etrade, status.lockedCapital)
                    if (detail.isNotBlank()) {
                        row.binding.brokerDetail.visibility = View.VISIBLE
                        row.binding.brokerDetail.text = detail
                    } else {
                        row.binding.brokerDetail.visibility = View.GONE
                    }
                }
                syncingUi = false
            } catch (e: CancellationException) {
                throw e
            } catch (e: Exception) {
                if (launchEpoch != statusEpoch) return@launch
                failures += 1
                val transient = e !is MonitorApiException || e.kind == MonitorApiException.KIND_NETWORK
                val recentlyGood = lastGoodAt > 0 && SystemClock.elapsedRealtime() - lastGoodAt < 25_000
                if (transient && failures < 3 && recentlyGood) {
                    setLink("Reconnecting", R.color.warn)
                    return@launch
                }
                setLink("Offline", R.color.danger)
                val detail = when (e) {
                    is MonitorApiException -> {
                        val lock = e.lockoutSeconds
                        if (lock != null && lock > 0) {
                            "${e.message} (lockout ${lock}s)"
                        } else {
                            e.message ?: e.javaClass.simpleName
                        }
                    }
                    else -> e.message ?: e.javaClass.simpleName
                }
                val isTls = e is MonitorApiException && e.kind == MonitorApiException.KIND_TLS
                ReauthNotifier.maybeNotifyUnreachable(
                    this@MainActivity,
                    unreachable = true,
                    tlsPin = isTls,
                )
                binding.statusLine.text = if (isTls) {
                    "TLS pin expired: $detail"
                } else {
                    "Offline / stale: $detail"
                }
                binding.bannerLine.text = if (isTls) {
                    "Renew TLS fingerprint — scan the PC setup QR"
                } else {
                    "Desktop offline or not publishing yet"
                }
                binding.controlsHint.setText(
                    if (isTls) R.string.tls_pin_renew_hint else R.string.controls_hint_offline,
                )
                if (isTls) showTlsRenewDialog()
                setContentStale(true)
                syncingUi = true
                val linkDown = getString(R.string.link_down_broker_detail)
                for (row in brokerRows) {
                    row.binding.brokerSwitch.isEnabled = false
                    row.binding.brokerDetail.visibility = View.VISIBLE
                    row.binding.brokerDetail.text = linkDown
                }
                binding.btnHaltAll.isEnabled = false
                binding.btnEodRun.isEnabled = false
                binding.btnAdvisorApprove.isEnabled = false
                binding.btnAdvisorReject.isEnabled = false
                syncingUi = false
            } finally {
                binding.swipe.isRefreshing = false
            }
        }
    }

    /** Paint switches/pills immediately after a successful control (before next poll). */
    private fun applyArmedOptimistic(armedByBroker: Map<String, Boolean>) {
        statusEpoch += 1
        syncingUi = true
        for (row in brokerRows) {
            val armed = armedByBroker[row.name] ?: continue
            if (row.binding.brokerSwitch.isChecked != armed) {
                row.binding.brokerSwitch.isChecked = armed
            }
            setPill(row.binding.brokerPill, armed)
        }
        syncingUi = false
    }

    private fun confirmHaltAll() {
        AlertDialog.Builder(this)
            .setTitle(R.string.halt_all)
            .setMessage(R.string.confirm_halt)
            .setNegativeButton(android.R.string.cancel, null)
            .setPositiveButton(android.R.string.ok) { _, _ -> postHaltAll() }
            .show()
    }

    private fun confirmEodRun() {
        AlertDialog.Builder(this)
            .setTitle(R.string.eod_run)
            .setMessage(R.string.confirm_eod)
            .setNegativeButton(android.R.string.cancel, null)
            .setPositiveButton(android.R.string.ok) { _, _ -> postEodRun() }
            .show()
    }

    private fun confirmAdvisorApprove() {
        AlertDialog.Builder(this)
            .setTitle(R.string.advisor_approve_top)
            .setMessage(R.string.confirm_advisor_approve)
            .setNegativeButton(android.R.string.cancel, null)
            .setPositiveButton(android.R.string.ok) { _, _ -> postAdvisorApprove() }
            .show()
    }

    private fun confirmAdvisorReject() {
        AlertDialog.Builder(this)
            .setTitle(R.string.advisor_reject_all)
            .setMessage(R.string.confirm_advisor_reject)
            .setNegativeButton(android.R.string.cancel, null)
            .setPositiveButton(android.R.string.ok) { _, _ -> postAdvisorReject() }
            .show()
    }

    private fun postEodRun() {
        lifecycleScope.launch {
            statusEpoch += 1
            val url = Prefs.activeUrl(this@MainActivity)
            val user = Prefs.username(this@MainActivity)
            val pass = Prefs.password(this@MainActivity)
            val pin = Prefs.fingerprint(this@MainActivity)
            val result = withContext(Dispatchers.IO) {
                runCatching { MonitorApi.runEodPass(url, user, pass, pin) }
                    .getOrElse { MonitorApi.AutoResult(false, it.message) }
            }
            Toast.makeText(
                this@MainActivity,
                if (result.ok) "EOD check queued on desktop" else (result.error ?: "EOD failed"),
                Toast.LENGTH_LONG,
            ).show()
            refreshStatus(force = true)
        }
    }

    private fun postAdvisorApprove() {
        lifecycleScope.launch {
            statusEpoch += 1
            val url = Prefs.activeUrl(this@MainActivity)
            val user = Prefs.username(this@MainActivity)
            val pass = Prefs.password(this@MainActivity)
            val pin = Prefs.fingerprint(this@MainActivity)
            val result = withContext(Dispatchers.IO) {
                val proposalId = advisorTopId
                runCatching { MonitorApi.advisorAction(url, user, pass, pin, proposalId, "approve") }
                    .getOrElse { MonitorApi.AutoResult(false, it.message) }
            }
            Toast.makeText(
                this@MainActivity,
                if (result.ok) "Advisor approve sent" else (result.error ?: "Approve failed"),
                Toast.LENGTH_LONG,
            ).show()
            refreshStatus(force = true)
        }
    }

    private fun postAdvisorReject() {
        lifecycleScope.launch {
            statusEpoch += 1
            val url = Prefs.activeUrl(this@MainActivity)
            val user = Prefs.username(this@MainActivity)
            val pass = Prefs.password(this@MainActivity)
            val pin = Prefs.fingerprint(this@MainActivity)
            val result = withContext(Dispatchers.IO) {
                runCatching { MonitorApi.advisorAction(url, user, pass, pin, "", "reject_all") }
                    .getOrElse { MonitorApi.AutoResult(false, it.message) }
            }
            Toast.makeText(
                this@MainActivity,
                if (result.ok) "Advisor reject sent" else (result.error ?: "Reject failed"),
                Toast.LENGTH_LONG,
            ).show()
            refreshStatus(force = true)
        }
    }

    private fun startRobinhoodReauth() {
        lifecycleScope.launch {
            val url = Prefs.activeUrl(this@MainActivity)
            val user = Prefs.username(this@MainActivity)
            val pass = Prefs.password(this@MainActivity)
            val pin = Prefs.fingerprint(this@MainActivity)
            val start = withContext(Dispatchers.IO) {
                runCatching { MonitorApi.robinhoodLoginStart(url, user, pass, pin) }
                    .getOrElse { MonitorApi.RhLoginStartResult(false, error = it.message) }
            }
            val note = when {
                start.ok -> start.message ?: "Approve the login in the Robinhood app"
                else -> start.error ?: "Could not start Robinhood login"
            }
            Toast.makeText(this@MainActivity, note, Toast.LENGTH_LONG).show()
            if (start.ok) refreshStatus(force = true)
        }
    }

    private fun startEtradeReauth() {
        lifecycleScope.launch {
            val url = Prefs.activeUrl(this@MainActivity)
            val user = Prefs.username(this@MainActivity)
            val pass = Prefs.password(this@MainActivity)
            val pin = Prefs.fingerprint(this@MainActivity)
            val start = withContext(Dispatchers.IO) {
                runCatching { MonitorApi.etradeOauthStart(url, user, pass, pin) }
                    .getOrElse { MonitorApi.OAuthStartResult(false, error = it.message) }
            }
            if (!start.ok || start.authorizeUrl.isNullOrBlank()) {
                Toast.makeText(
                    this@MainActivity,
                    start.error ?: "Could not start E*TRADE OAuth",
                    Toast.LENGTH_LONG,
                ).show()
                return@launch
            }
            launchEtradeAuth(start.authorizeUrl)
        }
    }

    private fun completeEtradeReauth(verifier: String) {
        lifecycleScope.launch {
            val url = Prefs.activeUrl(this@MainActivity)
            val user = Prefs.username(this@MainActivity)
            val pass = Prefs.password(this@MainActivity)
            val pin = Prefs.fingerprint(this@MainActivity)
            val result = withContext(Dispatchers.IO) {
                runCatching { MonitorApi.etradeOauthComplete(url, user, pass, pin, verifier) }
                    .getOrElse { MonitorApi.OAuthCompleteResult(false, error = it.message) }
            }
            if (result.ok) {
                ReauthNotifier.clear(this@MainActivity)
                val note = if (result.armed) {
                    "E*TRADE reauthed and re-armed"
                } else {
                    "E*TRADE reauthed (arm from companion if needed)"
                }
                pendingAuthorizeUrl = null
                Toast.makeText(this@MainActivity, note, Toast.LENGTH_LONG).show()
                refreshStatus(force = true)
            } else {
                // A failed verifier usually means the request token is spent — retry fresh.
                pendingAuthorizeUrl = null
                AlertDialog.Builder(this@MainActivity)
                    .setTitle(R.string.reauth_title)
                    .setMessage(result.error ?: "Reauth failed")
                    .setNegativeButton(android.R.string.cancel, null)
                    .setPositiveButton(R.string.reauth_retry) { _, _ -> startEtradeReauth() }
                    .show()
            }
        }
    }

    private fun postHaltAll() {
        lifecycleScope.launch {
            val url = Prefs.activeUrl(this@MainActivity)
            val user = Prefs.username(this@MainActivity)
            val pass = Prefs.password(this@MainActivity)
            val pin = Prefs.fingerprint(this@MainActivity)
            val result = withContext(Dispatchers.IO) {
                runCatching { MonitorApi.haltAll(url, user, pass, pin) }
                    .getOrElse { MonitorApi.AutoResult(false, it.message) }
            }
            if (result.ok) {
                applyArmedOptimistic(brokerRows.associate { it.name to false })
                Toast.makeText(this@MainActivity, "Halted all brokers", Toast.LENGTH_SHORT).show()
                refreshStatus(force = true)
            } else {
                Toast.makeText(
                    this@MainActivity,
                    result.error ?: "Halt failed",
                    Toast.LENGTH_LONG,
                ).show()
                refreshStatus(force = true)
            }
        }
    }

    private fun confirmAuto(broker: String, armed: Boolean, switch: SwitchMaterial) {
        dialogBroker = broker
        val msg = getString(if (armed) R.string.confirm_arm else R.string.confirm_disarm, broker)
        AlertDialog.Builder(this)
            .setTitle(if (armed) R.string.arm else R.string.disarm)
            .setMessage(msg)
            .setNegativeButton(android.R.string.cancel) { _, _ ->
                dialogBroker = null
                syncingUi = true
                switch.isChecked = !armed
                syncingUi = false
            }
            .setPositiveButton(android.R.string.ok) { _, _ -> postAuto(broker, armed) }
            .setOnCancelListener {
                dialogBroker = null
                syncingUi = true
                switch.isChecked = !armed
                syncingUi = false
            }
            .show()
    }

    private fun postAuto(broker: String, armed: Boolean) {
        lifecycleScope.launch {
            val url = Prefs.activeUrl(this@MainActivity)
            val user = Prefs.username(this@MainActivity)
            val pass = Prefs.password(this@MainActivity)
            val pin = Prefs.fingerprint(this@MainActivity)
            val result = withContext(Dispatchers.IO) {
                runCatching { MonitorApi.setArmed(url, user, pass, pin, broker, armed) }
                    .getOrElse { MonitorApi.AutoResult(false, it.message) }
            }
            dialogBroker = null
            if (result.ok) {
                applyArmedOptimistic(mapOf(broker to armed))
                Toast.makeText(
                    this@MainActivity,
                    if (armed) "Armed $broker" else "Disarmed $broker",
                    Toast.LENGTH_SHORT,
                ).show()
                refreshStatus(force = true)
            } else {
                val err = buildString {
                    append(result.error ?: "Request failed")
                    result.lockoutSeconds?.takeIf { it > 0 }?.let { append(" (lockout ${it}s)") }
                }
                Toast.makeText(this@MainActivity, err, Toast.LENGTH_LONG).show()
                refreshStatus(force = true)
            }
        }
    }

    private companion object {
        const val STATE_PAGE = "page"
    }
}
