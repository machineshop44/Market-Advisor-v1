package com.marketadvisor.companion

import android.util.Base64
import org.json.JSONObject
import java.io.InputStream
import java.io.OutputStreamWriter
import java.net.HttpURLConnection
import java.net.URL
import java.util.zip.GZIPInputStream
import javax.net.ssl.SSLSocketFactory
import java.security.KeyStore
import java.security.cert.CertificateException
import java.security.cert.X509Certificate
import javax.net.ssl.HostnameVerifier
import javax.net.ssl.HttpsURLConnection
import javax.net.ssl.SSLContext
import javax.net.ssl.SSLHandshakeException
import javax.net.ssl.SSLPeerUnverifiedException
import javax.net.ssl.TrustManager
import javax.net.ssl.TrustManagerFactory
import javax.net.ssl.X509TrustManager
import java.net.ConnectException
import java.net.SocketTimeoutException
import java.net.UnknownHostException
import java.util.Locale

class MonitorApiException(
    message: String,
    val httpCode: Int = 0,
    val lockoutSeconds: Int? = null,
    val kind: String = KIND_HTTP,
) : Exception(message) {
    companion object {
        const val KIND_HTTP = "http"
        const val KIND_TLS = "tls_pin"
        const val KIND_NETWORK = "network"
    }
}

object MonitorApi {
    data class BrokerInfo(
        val connected: Boolean,
        val liveTrading: Boolean,
        val reauthNeeded: Boolean,
        val armed: Boolean,
        val ddPause: Boolean = false,
        val ddReason: String = "",
        val environment: String = "",
        val sandboxNoBp: Boolean = false,
        val liveZeroBp: Boolean = false,
        val buyEnginesParked: Boolean = false,
        val buyingPower: Double? = null,
        val protectiveStops: Boolean? = null,
    )

    data class ClusterHeat(
        val name: String,
        val count: Int,
        val max: Int,
        val full: Boolean,
        val held: List<String>,
    )

    data class ProtectiveHealth(
        val missingCount: Int,
        val expected: Int,
        val tracked: Int,
        val ok: Boolean,
        val fractionalNaCount: Int = 0,
        val cryptoNaCount: Int = 0,
    )

    /** Combined portfolio heat (open risk / session / DD). */
    data class PortfolioHeat(
        val openRiskDollars: Double = 0.0,
        val openRiskPct: Double = 0.0,
        val sessionRiskUsedPct: Double = 0.0,
        val ddPaused: Boolean = false,
        val ddReason: String = "",
        val peakDdWorstPct: Double = 0.0,
        val present: Boolean = false,
    )

    data class BrokerBalance(
        val equity: Double = 0.0,
        val cash: Double = 0.0,
        val dayPnl: Double = 0.0,
    )

    data class RecentTrade(
        val timestamp: String = "",
        val broker: String = "",
        val side: String = "",
        val ticker: String = "",
        val status: String = "",
    )

    data class LockedCapital(
        val total: Double = 0.0,
        val count: Int = 0,
        val byBroker: Map<String, Double> = emptyMap(),
        val countByBroker: Map<String, Int> = emptyMap(),
        val present: Boolean = false,
    )

    data class ShadowGuard(
        val status: String = "",
        val tip: String = "",
        val tighten: Boolean = false,
        val sizeMult: Double = 1.0,
        val present: Boolean = false,
    )

    data class FracPolicy(
        val preferWholeShares: Boolean = true,
        val allowTtpOnly: Boolean = true,
        val present: Boolean = false,
    )

    data class EtradeInfo(
        val environment: String = "",
        val sandboxNoBp: Boolean = false,
        val liveZeroBp: Boolean = false,
        val buyEnginesParked: Boolean = false,
        val buyingPower: Double? = null,
        val note: String = "",
        val protectiveStops: Boolean = false,
        val present: Boolean = false,
    )

    data class WalkForwardPart(
        val note: String = "",
        val oosNetSum: Double? = null,
        val oosSteps: Int? = null,
        val nTrades: Int? = null,
    )

    data class WalkForward(
        val journal: WalkForwardPart = WalkForwardPart(),
        val bar: WalkForwardPart = WalkForwardPart(),
        val present: Boolean = false,
    )

    data class SignalAlert(
        val id: String = "",
        val ticker: String = "",
        val engine: String = "",
        val score: Double = 0.0,
        val broker: String = "",
        val reason: String = "",
    )

    data class AdvisorPending(
        val id: String = "",
        val broker: String = "",
        val ticker: String = "",
        val dollars: Double = 0.0,
        val score: Double = 0.0,
        val engine: String = "",
        val aiVerdict: String = "",
        val aiBrief: String = "",
        val aiDetail: String = "",
    )

    data class AdvisorInfo(
        val count: Int = 0,
        val pending: List<AdvisorPending> = emptyList(),
        val present: Boolean = false,
    )

    data class OvernightScorecard(
        val grade: String = "",
        val label: String = "",
        val tip: String = "",
        val present: Boolean = false,
    )

    data class Status(
        val controlsEnabled: Boolean,
        val autoTrader: Map<String, Boolean>,
        val brokers: Map<String, BrokerInfo>,
        val banner: String,
        val mode: String,
        val market: String,
        val tls: Boolean,
        val fingerprint: String,
        val combinedEquity: Double,
        val combinedCash: Double,
        val combinedPnl: Double,
        val clusterHeat: List<ClusterHeat> = emptyList(),
        val protectiveHealth: ProtectiveHealth = ProtectiveHealth(0, 0, 0, true),
        val portfolioHeat: PortfolioHeat = PortfolioHeat(),
        val shadowGuard: ShadowGuard = ShadowGuard(),
        val fracPolicy: FracPolicy = FracPolicy(),
        val etrade: EtradeInfo = EtradeInfo(),
        val walkForward: WalkForward = WalkForward(),
        val lockedCapital: LockedCapital = LockedCapital(),
        val halted: Boolean = false,
        val signalAlert: SignalAlert? = null,
        val advisor: AdvisorInfo = AdvisorInfo(),
        val overnightScorecard: OvernightScorecard = OvernightScorecard(),
        val brokerBalances: Map<String, BrokerBalance> = emptyMap(),
        val recentTrades: List<RecentTrade> = emptyList(),
        val recentLog: List<String> = emptyList(),
        val queue: List<String> = emptyList(),
        val updatedAt: String = "",
        val app: String = "",
        val version: String = "",
        val exitBlocked: List<ExitBlocked> = emptyList(),
        val holdings: List<Holding> = emptyList(),
        val radar: List<RadarHit> = emptyList(),
        val capitalLine: String = "",
        val traderDigest: String = "",
        val endpoints: List<String> = emptyList(),
    )

    data class ExitBlocked(
        val ticker: String = "",
        val state: String = "",
    )

    data class Holding(
        val broker: String = "",
        val ticker: String = "",
        val shares: Double = 0.0,
        val cost: Double = 0.0,
        val action: String = "",
    )

    data class RadarHit(
        val ticker: String = "",
        val engine: String = "",
        val broker: String = "",
        val score: Double = 0.0,
        val reason: String = "",
    )

    data class AutoResult(val ok: Boolean, val error: String?, val lockoutSeconds: Int? = null)

    private fun authHeader(user: String, pass: String): String? {
        if (user.isBlank()) return null
        val raw = "$user:$pass"
        val b64 = Base64.encodeToString(raw.toByteArray(Charsets.UTF_8), Base64.NO_WRAP)
        return "Basic $b64"
    }

    private fun pinnedTrustManager(expectedFp: String): X509TrustManager {
        val expected = TlsPin.normalize(expectedFp)
        val defaultTm = TrustManagerFactory.getInstance(TrustManagerFactory.getDefaultAlgorithm()).run {
            init(null as KeyStore?)
            trustManagers.filterIsInstance<X509TrustManager>().first()
        }
        return object : X509TrustManager {
            override fun getAcceptedIssuers(): Array<X509Certificate> = defaultTm.acceptedIssuers

            override fun checkClientTrusted(chain: Array<out X509Certificate>?, authType: String?) {
                defaultTm.checkClientTrusted(chain, authType)
            }

            override fun checkServerTrusted(chain: Array<out X509Certificate>?, authType: String?) {
                if (chain.isNullOrEmpty()) throw CertificateException("Empty certificate chain")
                val leaf = chain[0]
                val got = TlsPin.normalize(TlsPin.certFingerprint(leaf))
                if (expected.isNotBlank()) {
                    if (got == expected) return
                    // Hostname checks are off while pinned, so only the pinned cert is accepted.
                    throw CertificateException("TLS fingerprint mismatch. Expected pin from PC Settings.")
                }
                try {
                    defaultTm.checkServerTrusted(chain, authType)
                } catch (e: CertificateException) {
                    throw CertificateException(
                        "Untrusted TLS cert. Paste the PC fingerprint into Companion Settings.",
                        e,
                    )
                }
            }
        }
    }

    private var cachedPin: String? = null
    private var cachedFactory: SSLSocketFactory? = null

    @Synchronized
    private fun socketFactory(pinFp: String): SSLSocketFactory {
        val pin = TlsPin.normalize(pinFp)
        cachedFactory?.let { if (cachedPin == pin) return it }
        val ctx = SSLContext.getInstance("TLS")
        ctx.init(null, arrayOf<TrustManager>(pinnedTrustManager(pin)), null)
        cachedPin = pin
        cachedFactory = ctx.socketFactory
        return ctx.socketFactory
    }

    private fun open(url: String, user: String, pass: String, method: String, pinFp: String): HttpURLConnection {
        val conn = (URL(url).openConnection() as HttpURLConnection).apply {
            requestMethod = method
            connectTimeout = 8000
            readTimeout = 15000
            useCaches = false
            instanceFollowRedirects = false
            setRequestProperty("Accept", "application/json")
            setRequestProperty("Cache-Control", "no-store")
            setRequestProperty("Accept-Encoding", "identity")
            setRequestProperty("X-MA-Accept", "gzip")
            authHeader(user, pass)?.let { setRequestProperty("Authorization", it) }
        }
        if (conn is HttpsURLConnection) {
            conn.sslSocketFactory = socketFactory(pinFp)
            conn.hostnameVerifier = HostnameVerifier { _, _ -> pinFp.isNotBlank() }
        }
        return conn
    }

    private fun mapConnectError(e: Exception): Nothing {
        if (e is MonitorApiException) throw e
        val chain = generateSequence<Throwable>(e) { it.cause }.take(8).toList()
        val pinProblem = chain.any { it is CertificateException || it is SSLPeerUnverifiedException } ||
            (e is SSLHandshakeException && (e.message ?: "").lowercase().let {
                it.contains("fingerprint") || it.contains("certificat") || it.contains("trust anchor")
            })
        if (pinProblem) {
            throw MonitorApiException(
                "TLS fingerprint mismatch. Rescan the PC setup QR to renew the pin.",
                kind = MonitorApiException.KIND_TLS,
            )
        }
        val msg = when (e) {
            is SocketTimeoutException -> "Market Advisor did not answer in time."
            is ConnectException -> "Could not connect to Market Advisor."
            is UnknownHostException -> "Could not find the Market Advisor address."
            else -> e.message ?: e.javaClass.simpleName
        }
        throw MonitorApiException(msg, kind = MonitorApiException.KIND_NETWORK)
    }

    private fun execute(conn: HttpURLConnection): Pair<Int, String> {
        return try {
            val code = conn.responseCode
            code to readBody(conn, code)
        } catch (e: Exception) {
            mapConnectError(e)
        } finally {
            conn.disconnect()
        }
    }

    private fun readBody(conn: HttpURLConnection, code: Int): String {
        val stream: InputStream = (if (code in 200..299) conn.inputStream else conn.errorStream) ?: return ""
        val body = if (conn.contentEncoding.equals("gzip", ignoreCase = true)) GZIPInputStream(stream) else stream
        return body.use { it.readBytes().toString(Charsets.UTF_8) }
    }

    private fun parseErrorMessage(text: String, code: Int): Pair<String, Int?> {
        return try {
            val json = JSONObject(text.ifBlank { "{}" })
            val err = json.optString("error", "").takeIf { it.isNotBlank() }
            val lockout = if (json.has("lockout_seconds")) json.optInt("lockout_seconds") else null
            val msg = when {
                err != null -> err
                code == 401 -> "Unauthorized"
                code == 403 -> "Forbidden"
                else -> "HTTP $code"
            }
            msg to lockout
        } catch (_: Exception) {
            val fallback = when (code) {
                401 -> "Unauthorized"
                403 -> "Forbidden"
                else -> text.ifBlank { "HTTP $code" }
            }
            fallback to null
        }
    }

    private fun optDoubleOrNull(obj: JSONObject?, key: String): Double? {
        if (obj == null || !obj.has(key) || obj.isNull(key)) return null
        return try {
            obj.getDouble(key)
        } catch (_: Exception) {
            null
        }
    }

    private fun optIntOrNull(obj: JSONObject?, key: String): Int? {
        if (obj == null || !obj.has(key) || obj.isNull(key)) return null
        return try {
            obj.getInt(key)
        } catch (_: Exception) {
            null
        }
    }

    private fun parseWalkPart(obj: JSONObject?): WalkForwardPart {
        if (obj == null) return WalkForwardPart()
        return WalkForwardPart(
            note = obj.optString("note", ""),
            oosNetSum = optDoubleOrNull(obj, "oos_net_sum"),
            oosSteps = optIntOrNull(obj, "oos_steps"),
            nTrades = optIntOrNull(obj, "n_trades"),
        )
    }

    private fun parseSignalAlert(obj: JSONObject?): SignalAlert? {
        if (obj == null) return null
        val id = obj.optString("id", "").trim()
        if (id.isBlank()) return null
        return SignalAlert(
            id = id,
            ticker = obj.optString("ticker", ""),
            engine = obj.optString("engine", ""),
            score = obj.optDouble("score", 0.0),
            broker = obj.optString("broker", ""),
            reason = obj.optString("reason", ""),
        )
    }

    fun fetchStatus(
        baseUrl: String, user: String, pass: String, pinFp: String,
        connectMs: Int = 8000, readMs: Int = 15000,
    ): Status {
        val conn = try {
            open("${baseUrl.trimEnd('/')}/api/status", user, pass, "GET", pinFp)
        } catch (e: Exception) {
            mapConnectError(e)
        }
        conn.connectTimeout = connectMs
        conn.readTimeout = readMs
        val (code, text) = execute(conn)
        if (code !in 200..299) {
            val (msg, lockout) = parseErrorMessage(text, code)
            throw MonitorApiException(msg, httpCode = code, lockoutSeconds = lockout)
        }
        val json = try {
            JSONObject(text)
        } catch (e: Exception) {
            throw MonitorApiException("Unexpected reply from Market Advisor.", kind = MonitorApiException.KIND_NETWORK)
        }
        val autos = mutableMapOf<String, Boolean>()
        val autoObj = json.optJSONObject("auto_trader")
        if (autoObj != null) {
            val keys = autoObj.keys()
            while (keys.hasNext()) {
                val k = keys.next()
                autos[k] = autoObj.optBoolean(k, false)
            }
        }
        val brokers = mutableMapOf<String, BrokerInfo>()
        val brokersObj = json.optJSONObject("brokers")
        if (brokersObj != null) {
            val keys = brokersObj.keys()
            while (keys.hasNext()) {
                val k = keys.next()
                val o = brokersObj.optJSONObject(k) ?: continue
                val armed = if (o.has("armed")) {
                    o.optBoolean("armed", false)
                } else {
                    autos[k] == true
                }
                val protectiveStops = if (o.has("protective_stops") && !o.isNull("protective_stops")) {
                    o.optBoolean("protective_stops", true)
                } else {
                    null
                }
                brokers[k] = BrokerInfo(
                    connected = o.optBoolean("connected", false),
                    liveTrading = o.optBoolean("live_trading", true),
                    reauthNeeded = o.optBoolean("reauth_needed", false),
                    armed = armed,
                    ddPause = o.optBoolean("dd_pause", false),
                    ddReason = o.optString("dd_reason", ""),
                    environment = o.optString("environment", ""),
                    sandboxNoBp = o.optBoolean("sandbox_no_bp", false),
                    liveZeroBp = o.optBoolean("live_zero_bp", false),
                    buyEnginesParked = o.optBoolean("buy_engines_parked", false),
                    buyingPower = if (o.has("buying_power") && !o.isNull("buying_power")) {
                        o.optDouble("buying_power")
                    } else null,
                    protectiveStops = protectiveStops,
                )
            }
        }
        val combined = json.optJSONObject("balances")?.optJSONObject("combined")
        val clusters = mutableListOf<ClusterHeat>()
        val chArr = json.optJSONArray("cluster_heat")
        if (chArr != null) {
            for (i in 0 until chArr.length()) {
                val o = chArr.optJSONObject(i) ?: continue
                val held = mutableListOf<String>()
                val heldArr = o.optJSONArray("held")
                if (heldArr != null) {
                    for (j in 0 until heldArr.length()) {
                        val t = heldArr.optString(j, "")
                        if (t.isNotBlank()) held += t
                    }
                }
                clusters += ClusterHeat(
                    name = o.optString("name", ""),
                    count = o.optInt("count", 0),
                    max = o.optInt("max", 2),
                    full = o.optBoolean("full", false),
                    held = held,
                )
            }
        }
        val phObj = json.optJSONObject("protective_health")
        val ph = if (phObj != null) {
            ProtectiveHealth(
                missingCount = phObj.optInt("missing_count", 0),
                expected = phObj.optInt("expected", 0),
                tracked = phObj.optInt("tracked", 0),
                ok = phObj.optBoolean("ok", true),
                fractionalNaCount = phObj.optInt("fractional_na_count", 0),
                cryptoNaCount = phObj.optInt("crypto_na_count", 0),
            )
        } else {
            ProtectiveHealth(0, 0, 0, true)
        }

        val heatObj = json.optJSONObject("portfolio_heat")
        val heatCombined = heatObj?.optJSONObject("combined")
        val portfolioHeat = if (heatCombined != null) {
            PortfolioHeat(
                openRiskDollars = heatCombined.optDouble("open_risk_dollars", 0.0),
                openRiskPct = heatCombined.optDouble("open_risk_pct", 0.0),
                sessionRiskUsedPct = heatCombined.optDouble("session_risk_used_pct", 0.0),
                ddPaused = heatCombined.optBoolean("dd_paused", false),
                ddReason = heatCombined.optString("dd_reason", ""),
                peakDdWorstPct = heatCombined.optDouble("peak_dd_worst_pct", 0.0),
                present = true,
            )
        } else {
            PortfolioHeat()
        }

        val lockedObj = json.optJSONObject("locked_capital")
        val lockedCapital = if (lockedObj != null) {
            val byB = mutableMapOf<String, Double>()
            val countByB = mutableMapOf<String, Int>()
            val byBrokerObj = lockedObj.optJSONObject("by_broker")
            if (byBrokerObj != null) {
                val keys = byBrokerObj.keys()
                while (keys.hasNext()) {
                    val k = keys.next()
                    val row = byBrokerObj.optJSONObject(k)
                    val v = row?.optDouble("value", 0.0) ?: byBrokerObj.optDouble(k, 0.0)
                    val c = row?.optInt("count", 0) ?: 0
                    if (v > 0.001) byB[k] = v
                    if (c > 0) countByB[k] = c
                }
            }
            LockedCapital(
                total = lockedObj.optDouble("total", 0.0),
                count = lockedObj.optInt("count", 0),
                byBroker = byB,
                countByBroker = countByB,
                present = true,
            )
        } else {
            LockedCapital()
        }

        val sgObj = json.optJSONObject("shadow_guard")
        val shadowGuard = if (sgObj != null && sgObj.length() > 0) {
            ShadowGuard(
                status = sgObj.optString("status", ""),
                tip = sgObj.optString("tip", ""),
                tighten = sgObj.optBoolean("tighten", false),
                sizeMult = sgObj.optDouble("size_mult", 1.0),
                present = true,
            )
        } else {
            ShadowGuard()
        }

        val fpObj = json.optJSONObject("frac_policy")
        val fracPolicy = if (fpObj != null) {
            FracPolicy(
                preferWholeShares = fpObj.optBoolean("prefer_whole_shares", true),
                allowTtpOnly = fpObj.optBoolean("allow_ttp_only", true),
                present = true,
            )
        } else {
            FracPolicy()
        }

        val etObj = json.optJSONObject("etrade")
        val etrade = if (etObj != null) {
            EtradeInfo(
                environment = etObj.optString("environment", ""),
                sandboxNoBp = etObj.optBoolean("sandbox_no_bp", false),
                liveZeroBp = etObj.optBoolean("live_zero_bp", false),
                buyEnginesParked = etObj.optBoolean("buy_engines_parked", false),
                buyingPower = if (etObj.has("buying_power") && !etObj.isNull("buying_power")) {
                    etObj.optDouble("buying_power")
                } else null,
                note = etObj.optString("note", ""),
                protectiveStops = etObj.optBoolean("protective_stops", false),
                present = true,
            )
        } else {
            EtradeInfo()
        }

        val wfObj = json.optJSONObject("walk_forward")
        val walkForward = if (wfObj != null) {
            WalkForward(
                journal = parseWalkPart(wfObj.optJSONObject("journal")),
                bar = parseWalkPart(wfObj.optJSONObject("bar")),
                present = true,
            )
        } else {
            WalkForward()
        }

        val brokerBalances = mutableMapOf<String, BrokerBalance>()
        val balRoot = json.optJSONObject("balances")
        if (balRoot != null) {
            val balKeys = balRoot.keys()
            while (balKeys.hasNext()) {
                val k = balKeys.next()
                if (k == "combined") continue
                val o = balRoot.optJSONObject(k) ?: continue
                brokerBalances[k] = BrokerBalance(
                    equity = o.optDouble("equity", 0.0),
                    cash = o.optDouble("cash", 0.0),
                    dayPnl = o.optDouble("day_pnl", 0.0),
                )
            }
        }

        val recentTrades = mutableListOf<RecentTrade>()
        val tradesArr = json.optJSONArray("recent_trades")
        if (tradesArr != null) {
            for (i in 0 until tradesArr.length()) {
                val o = tradesArr.optJSONObject(i) ?: continue
                recentTrades += RecentTrade(
                    timestamp = o.optString("timestamp", ""),
                    broker = o.optString("broker", ""),
                    side = o.optString("side", ""),
                    ticker = o.optString("ticker", ""),
                    status = o.optString("status", ""),
                )
            }
        }

        val recentLog = mutableListOf<String>()
        val logArr = json.optJSONArray("recent_log")
        if (logArr != null) {
            for (i in 0 until logArr.length()) {
                val line = logArr.optString(i, "").trim()
                if (line.isNotBlank()) recentLog += line
            }
        }

        val queue = mutableListOf<String>()
        val queueArr = json.optJSONArray("queue")
        if (queueArr != null) {
            for (i in 0 until queueArr.length()) {
                val q = queueArr.optString(i, "").trim()
                if (q.isNotBlank()) queue += q
            }
        }

        val advisorObj = json.optJSONObject("advisor")
        val advisor = if (advisorObj != null) {
            val pending = mutableListOf<AdvisorPending>()
            val arr = advisorObj.optJSONArray("pending")
            if (arr != null) {
                for (i in 0 until arr.length()) {
                    val o = arr.optJSONObject(i) ?: continue
                    pending += AdvisorPending(
                        id = o.optString("id", ""),
                        broker = o.optString("broker", ""),
                        ticker = o.optString("ticker", ""),
                        dollars = o.optDouble("dollars", 0.0),
                        score = o.optDouble("score", 0.0),
                        engine = o.optString("engine", ""),
                        aiVerdict = o.optString("ai_verdict", ""),
                        aiBrief = o.optString("ai_brief", ""),
                        aiDetail = o.optString("ai_detail", ""),
                    )
                }
            }
            AdvisorInfo(
                count = advisorObj.optInt("count", pending.size),
                pending = pending,
                present = true,
            )
        } else {
            AdvisorInfo()
        }

        val ocObj = json.optJSONObject("overnight_scorecard")
        val overnightScorecard = if (ocObj != null && ocObj.length() > 0) {
            OvernightScorecard(
                grade = ocObj.optString("grade", ""),
                label = ocObj.optString("label", ""),
                tip = ocObj.optString("tip", ""),
                present = true,
            )
        } else {
            OvernightScorecard()
        }

        val exitBlocked = mutableListOf<ExitBlocked>()
        val blockedArr = json.optJSONArray("exit_blocked")
        if (blockedArr != null) {
            for (i in 0 until blockedArr.length()) {
                val o = blockedArr.optJSONObject(i) ?: continue
                val ticker = o.optString("ticker", "").trim()
                if (ticker.isBlank()) continue
                exitBlocked += ExitBlocked(
                    ticker = ticker,
                    state = o.optString("state", "unsettled hold"),
                )
            }
        }

        val holdings = mutableListOf<Holding>()
        val holdArr = json.optJSONArray("holdings")
        if (holdArr != null) {
            for (i in 0 until holdArr.length()) {
                val o = holdArr.optJSONObject(i) ?: continue
                val ticker = o.optString("ticker", "").trim()
                if (ticker.isBlank()) continue
                holdings += Holding(
                    broker = o.optString("broker", ""),
                    ticker = ticker,
                    shares = o.optDouble("shares", 0.0),
                    cost = o.optDouble("cost", 0.0),
                    action = o.optString("action", ""),
                )
            }
        }

        val radar = mutableListOf<RadarHit>()
        val radarArr = json.optJSONArray("desk_radar")
        if (radarArr != null) {
            val n = minOf(radarArr.length(), 8)
            for (i in 0 until n) {
                val o = radarArr.optJSONObject(i) ?: continue
                val ticker = o.optString("ticker", "").trim()
                if (ticker.isBlank()) continue
                radar += RadarHit(
                    ticker = ticker,
                    engine = o.optString("engine", ""),
                    broker = o.optString("broker", ""),
                    score = o.optDouble("score", 0.0),
                    reason = o.optString("reason", ""),
                )
            }
        }

        val cap = json.optJSONObject("capital_planner")
        val capitalLine = if (cap != null && cap.optString("ticker", "").isNotBlank()) {
            val tick = cap.optString("ticker", "")
            val dep = cap.optDouble("deployable", 0.0)
            val aim = cap.optDouble("aim", 0.0)
            val skip = cap.optString("skip_reason", "").trim()
            val base = String.format(Locale.US, "Capital [%s]: deploy $%,.2f · aim $%,.2f", tick, dep, aim)
            if (skip.isNotBlank()) "$base · $skip" else base
        } else {
            ""
        }
        val traderDigest = json.optJSONObject("trader")?.optString("digest", "")?.trim().orEmpty()

        return Status(
            controlsEnabled = json.optBoolean("controls_enabled", false),
            autoTrader = autos,
            brokers = brokers,
            banner = json.optString("banner", ""),
            mode = json.optString("mode", ""),
            market = json.optString("market", ""),
            tls = json.optBoolean("tls", false),
            fingerprint = json.optString("cert_fingerprint", ""),
            combinedEquity = combined?.optDouble("equity", 0.0) ?: 0.0,
            combinedCash = combined?.optDouble("cash", 0.0) ?: 0.0,
            combinedPnl = combined?.optDouble("day_pnl", 0.0) ?: 0.0,
            clusterHeat = clusters,
            protectiveHealth = ph,
            portfolioHeat = portfolioHeat,
            shadowGuard = shadowGuard,
            fracPolicy = fracPolicy,
            etrade = etrade,
            walkForward = walkForward,
            lockedCapital = lockedCapital,
            halted = json.optBoolean("halted", false),
            signalAlert = parseSignalAlert(json.optJSONObject("signal_alert")),
            advisor = advisor,
            overnightScorecard = overnightScorecard,
            brokerBalances = brokerBalances,
            recentTrades = recentTrades,
            recentLog = recentLog,
            queue = queue,
            updatedAt = json.optString("updated_at", ""),
            app = json.optString("app", ""),
            version = json.optString("version", ""),
            exitBlocked = exitBlocked,
            holdings = holdings,
            radar = radar,
            capitalLine = capitalLine,
            traderDigest = traderDigest,
            endpoints = json.optJSONObject("companion_endpoints")?.let { ep ->
                listOf("home", "away").flatMap { kind ->
                    val arr = ep.optJSONArray(kind) ?: return@flatMap emptyList<String>()
                    (0 until arr.length()).map { arr.optString(it, "") }.filter { it.isNotBlank() }
                }
            } ?: emptyList(),
        )
    }

    fun setArmed(
        baseUrl: String,
        user: String,
        pass: String,
        pinFp: String,
        broker: String,
        armed: Boolean,
    ): AutoResult {
        val conn = open("${baseUrl.trimEnd('/')}/api/auto", user, pass, "POST", pinFp)
        conn.doOutput = true
        conn.setRequestProperty("Content-Type", "application/json; charset=utf-8")
        val body = JSONObject()
            .put("broker", broker)
            .put("armed", armed)
            .toString()
        OutputStreamWriter(conn.outputStream, Charsets.UTF_8).use { it.write(body) }
        val code = conn.responseCode
        val text = readBody(conn, code)
        return try {
            val json = JSONObject(text.ifBlank { "{}" })
            val err = json.optString("error", "")
            val lockout = if (json.has("lockout_seconds")) json.optInt("lockout_seconds") else null
            AutoResult(
                ok = json.optBoolean("ok", code in 200..299),
                error = err.takeIf { it.isNotBlank() } ?: if (code !in 200..299) {
                    parseErrorMessage(text, code).first
                } else {
                    null
                },
                lockoutSeconds = lockout,
            )
        } catch (_: Exception) {
            val (msg, lockout) = parseErrorMessage(text, code)
            AutoResult(ok = code in 200..299, error = msg, lockoutSeconds = lockout)
        }
    }

    fun haltAll(
        baseUrl: String,
        user: String,
        pass: String,
        pinFp: String,
    ): AutoResult {
        val conn = open("${baseUrl.trimEnd('/')}/api/halt", user, pass, "POST", pinFp)
        conn.doOutput = true
        conn.setRequestProperty("Content-Type", "application/json; charset=utf-8")
        OutputStreamWriter(conn.outputStream, Charsets.UTF_8).use { it.write("{}") }
        val code = conn.responseCode
        val text = readBody(conn, code)
        return try {
            val json = JSONObject(text.ifBlank { "{}" })
            val err = json.optString("error", "")
            AutoResult(
                ok = json.optBoolean("ok", code in 200..299),
                error = err.takeIf { it.isNotBlank() } ?: if (code !in 200..299) {
                    parseErrorMessage(text, code).first
                } else {
                    null
                },
            )
        } catch (_: Exception) {
            val (msg, lockout) = parseErrorMessage(text, code)
            AutoResult(ok = code in 200..299, error = msg, lockoutSeconds = lockout)
        }
    }

    fun runEodPass(
        baseUrl: String,
        user: String,
        pass: String,
        pinFp: String,
    ): AutoResult {
        val conn = open("${baseUrl.trimEnd('/')}/api/eod/run", user, pass, "POST", pinFp)
        conn.doOutput = true
        conn.setRequestProperty("Content-Type", "application/json; charset=utf-8")
        OutputStreamWriter(conn.outputStream, Charsets.UTF_8).use { it.write("{}") }
        val code = conn.responseCode
        val text = readBody(conn, code)
        return try {
            val json = JSONObject(text.ifBlank { "{}" })
            AutoResult(
                ok = json.optBoolean("ok", code in 200..299),
                error = json.optString("error", "").takeIf { it.isNotBlank() },
            )
        } catch (_: Exception) {
            val (msg, lockout) = parseErrorMessage(text, code)
            AutoResult(ok = code in 200..299, error = msg, lockoutSeconds = lockout)
        }
    }

    fun advisorAction(
        baseUrl: String,
        user: String,
        pass: String,
        pinFp: String,
        proposalId: String,
        action: String,
    ): AutoResult {
        val conn = open("${baseUrl.trimEnd('/')}/api/advisor/approve", user, pass, "POST", pinFp)
        conn.doOutput = true
        conn.setRequestProperty("Content-Type", "application/json; charset=utf-8")
        val body = JSONObject()
            .put("id", proposalId)
            .put("action", action)
            .toString()
        OutputStreamWriter(conn.outputStream, Charsets.UTF_8).use { it.write(body) }
        val code = conn.responseCode
        val text = readBody(conn, code)
        return try {
            val json = JSONObject(text.ifBlank { "{}" })
            AutoResult(
                ok = json.optBoolean("ok", code in 200..299),
                error = json.optString("error", "").takeIf { it.isNotBlank() },
            )
        } catch (_: Exception) {
            val (msg, lockout) = parseErrorMessage(text, code)
            AutoResult(ok = code in 200..299, error = msg, lockoutSeconds = lockout)
        }
    }

    data class OAuthStartResult(
        val ok: Boolean,
        val authorizeUrl: String? = null,
        val error: String? = null,
    )

    data class OAuthCompleteResult(
        val ok: Boolean,
        val armed: Boolean = false,
        val error: String? = null,
    )

    data class RhLoginStartResult(
        val ok: Boolean,
        val message: String? = null,
        val error: String? = null,
    )

    fun robinhoodLoginStart(
        baseUrl: String,
        user: String,
        pass: String,
        pinFp: String,
    ): RhLoginStartResult {
        val conn = open("${baseUrl.trimEnd('/')}/api/robinhood/login/start", user, pass, "POST", pinFp)
        conn.doOutput = true
        conn.setRequestProperty("Content-Type", "application/json; charset=utf-8")
        OutputStreamWriter(conn.outputStream, Charsets.UTF_8).use { it.write("{}") }
        val code = conn.responseCode
        val text = readBody(conn, code)
        return try {
            val json = JSONObject(text.ifBlank { "{}" })
            RhLoginStartResult(
                ok = json.optBoolean("ok", code in 200..299),
                message = json.optString("message", "").takeIf { it.isNotBlank() },
                error = json.optString("error", "").takeIf { it.isNotBlank() }
                    ?: if (code !in 200..299) parseErrorMessage(text, code).first else null,
            )
        } catch (_: Exception) {
            val (msg, _) = parseErrorMessage(text, code)
            RhLoginStartResult(ok = false, error = msg)
        }
    }

    fun etradeOauthStart(
        baseUrl: String,
        user: String,
        pass: String,
        pinFp: String,
    ): OAuthStartResult {
        val conn = open("${baseUrl.trimEnd('/')}/api/etrade/oauth/start", user, pass, "POST", pinFp)
        conn.doOutput = true
        conn.setRequestProperty("Content-Type", "application/json; charset=utf-8")
        OutputStreamWriter(conn.outputStream, Charsets.UTF_8).use { it.write("{}") }
        val code = conn.responseCode
        val text = readBody(conn, code)
        return try {
            val json = JSONObject(text.ifBlank { "{}" })
            OAuthStartResult(
                ok = json.optBoolean("ok", code in 200..299),
                authorizeUrl = json.optString("authorize_url", "").takeIf { it.isNotBlank() },
                error = json.optString("error", "").takeIf { it.isNotBlank() }
                    ?: if (code !in 200..299) parseErrorMessage(text, code).first else null,
            )
        } catch (_: Exception) {
            val (msg, _) = parseErrorMessage(text, code)
            OAuthStartResult(ok = false, error = msg)
        }
    }

    fun etradeOauthComplete(
        baseUrl: String,
        user: String,
        pass: String,
        pinFp: String,
        verifier: String,
    ): OAuthCompleteResult {
        val conn = open("${baseUrl.trimEnd('/')}/api/etrade/oauth/complete", user, pass, "POST", pinFp)
        conn.doOutput = true
        conn.setRequestProperty("Content-Type", "application/json; charset=utf-8")
        val body = JSONObject().put("verifier", verifier).toString()
        OutputStreamWriter(conn.outputStream, Charsets.UTF_8).use { it.write(body) }
        val code = conn.responseCode
        val text = readBody(conn, code)
        return try {
            val json = JSONObject(text.ifBlank { "{}" })
            OAuthCompleteResult(
                ok = json.optBoolean("ok", code in 200..299),
                armed = json.optBoolean("armed", false),
                error = json.optString("error", "").takeIf { it.isNotBlank() }
                    ?: if (code !in 200..299) parseErrorMessage(text, code).first else null,
            )
        } catch (_: Exception) {
            val (msg, _) = parseErrorMessage(text, code)
            OAuthCompleteResult(ok = false, error = msg)
        }
    }
}
