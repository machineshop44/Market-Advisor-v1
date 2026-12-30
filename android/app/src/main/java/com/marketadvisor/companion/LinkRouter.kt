package com.marketadvisor.companion

import android.content.Context
import android.net.ConnectivityManager
import android.net.NetworkCapabilities
import java.net.URI

/** Picks the home or away address for the network the phone is on. */
object LinkRouter {
    enum class Net { NONE, WIFI, CELLULAR, OTHER }

    @Volatile private var lastNetKey = ""

    fun isHome(url: String): Boolean {
        val host = try { URI(url).host ?: "" } catch (_: Exception) { "" }.lowercase()
        if (host.endsWith(".local") || host == "localhost" || host.startsWith("127.")) return true
        val p = host.split('.').mapNotNull { it.toIntOrNull() }
        if (p.size != 4) return false
        return p[0] == 10 || (p[0] == 172 && p[1] in 16..31) || (p[0] == 192 && p[1] == 168)
    }

    fun label(url: String): String = if (isHome(url)) "Home Wi-Fi" else "Away"

    fun network(ctx: Context): Net {
        val cm = ctx.getSystemService(ConnectivityManager::class.java) ?: return Net.OTHER
        val caps = cm.getNetworkCapabilities(cm.activeNetwork ?: return Net.NONE) ?: return Net.NONE
        return when {
            caps.hasTransport(NetworkCapabilities.TRANSPORT_VPN) -> Net.OTHER
            caps.hasTransport(NetworkCapabilities.TRANSPORT_WIFI) ||
                caps.hasTransport(NetworkCapabilities.TRANSPORT_ETHERNET) -> Net.WIFI
            caps.hasTransport(NetworkCapabilities.TRANSPORT_CELLULAR) -> Net.CELLULAR
            else -> Net.OTHER
        }
    }

    private fun netKey(ctx: Context): String {
        val cm = ctx.getSystemService(ConnectivityManager::class.java)
        return "${network(ctx)}:${cm?.activeNetwork}"
    }

    fun candidates(ctx: Context): List<String> {
        val base = Prefs.baseUrl(ctx)
        val pinned = Prefs.fingerprint(ctx).isNotBlank()
        // Other addresses are only safe to try when the TLS pin proves it is the same PC.
        val all = if (pinned) Prefs.allUrls(ctx).filter { it == base || it.startsWith("https://") } else listOf(base)
        val net = network(ctx)
        val active = Prefs.activeUrl(ctx)
        val sameNet = netKey(ctx) == lastNetKey
        val home = all.filter { isHome(it) }
        val away = all.filterNot { isHome(it) }
        val ordered = when (net) {
            Net.CELLULAR -> away + home
            Net.WIFI -> home + away
            else -> listOf(active) + all
        }.distinct()
        return if (sameNet && active in ordered) listOf(active) + (ordered - active) else ordered
    }

    fun fetchStatus(ctx: Context): MonitorApi.Status {
        val user = Prefs.username(ctx)
        val pass = Prefs.password(ctx)
        val fp = Prefs.fingerprint(ctx)
        val net = network(ctx)
        if (net == Net.NONE) {
            throw MonitorApiException("Phone has no network connection.", kind = MonitorApiException.KIND_NETWORK)
        }
        val key = netKey(ctx)
        val list = candidates(ctx)
        var first: MonitorApiException? = null
        var pinError: MonitorApiException? = null
        for ((i, url) in list.withIndex()) {
            val home = isHome(url)
            val connect = when {
                list.size == 1 -> 8000
                home && net == Net.CELLULAR -> 1500
                home -> 2500
                i == 0 && key == lastNetKey -> 8000
                else -> 6000
            }
            try {
                val status = MonitorApi.fetchStatus(url, user, pass, fp, connectMs = connect)
                if (fp.isNotBlank()) Prefs.setLearnedUrls(ctx, status.endpoints)
                Prefs.setActiveUrl(ctx, url)
                lastNetKey = key
                return status
            } catch (e: MonitorApiException) {
                if (e.kind == MonitorApiException.KIND_HTTP) throw e
                if (e.kind == MonitorApiException.KIND_TLS) {
                    // A different device can hold the same private address on another Wi-Fi.
                    if (!home || list.size == 1) pinError = e else if (first == null) first = e
                } else if (first == null) {
                    first = e
                }
            }
        }
        lastNetKey = ""
        if (pinError != null) throw pinError
        if (list.all { isHome(it) } && net == Net.CELLULAR) {
            throw MonitorApiException(
                "Only a home Wi-Fi address is saved. Open the app once on home Wi-Fi with the updated desktop, or rescan the setup QR.",
                kind = MonitorApiException.KIND_NETWORK,
            )
        }
        throw first ?: MonitorApiException("Cannot reach Market Advisor.", kind = MonitorApiException.KIND_NETWORK)
    }
}
