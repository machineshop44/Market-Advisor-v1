package com.marketadvisor.companion

import android.content.Context

object Prefs {
    private const val NAME = "ma_companion"
    private const val KEY_URL = "base_url"
    private const val KEY_USER = "username"
    private const val KEY_PASS = "password"
    private const val KEY_FP = "tls_fingerprint"
    private const val KEY_ALT = "alt_url"
    private const val KEY_LEARNED = "learned_urls"
    private const val KEY_ACTIVE = "active_url"

    private fun sp(ctx: Context) = ctx.getSharedPreferences(NAME, Context.MODE_PRIVATE)

    fun normalize(url: String): String {
        val u = url.trim()
        if (u.isEmpty()) return ""
        val withScheme = if (u.contains("://")) u else "https://$u"
        return if (withScheme.endsWith("/")) withScheme else "$withScheme/"
    }

    fun baseUrl(ctx: Context): String =
        normalize(sp(ctx).getString(KEY_URL, "https://127.0.0.1:8791/")!!)

    fun altUrl(ctx: Context): String = normalize(sp(ctx).getString(KEY_ALT, "") ?: "")

    fun learnedUrls(ctx: Context): List<String> =
        (sp(ctx).getString(KEY_LEARNED, "") ?: "").split('\n').filter { it.isNotBlank() }

    fun username(ctx: Context): String = sp(ctx).getString(KEY_USER, "") ?: ""

    fun password(ctx: Context): String = sp(ctx).getString(KEY_PASS, "") ?: ""

    fun fingerprint(ctx: Context): String = sp(ctx).getString(KEY_FP, "") ?: ""

    /** Every address this phone knows for the desktop. */
    fun allUrls(ctx: Context): List<String> =
        (listOf(baseUrl(ctx), altUrl(ctx)) + learnedUrls(ctx)).filter { it.isNotBlank() }.distinct()

    /** The address that answered last. */
    fun activeUrl(ctx: Context): String {
        val active = sp(ctx).getString(KEY_ACTIVE, "") ?: ""
        return if (active.isNotBlank() && active in allUrls(ctx)) active else baseUrl(ctx)
    }

    fun setActiveUrl(ctx: Context, url: String) {
        if (sp(ctx).getString(KEY_ACTIVE, "") != url) sp(ctx).edit().putString(KEY_ACTIVE, url).apply()
    }

    fun setLearnedUrls(ctx: Context, urls: List<String>) {
        val clean = urls.map { normalize(it) }.filter { it.startsWith("https://") }.distinct().take(6)
        if (clean.isEmpty() || clean == learnedUrls(ctx)) return
        sp(ctx).edit().putString(KEY_LEARNED, clean.joinToString("\n")).apply()
    }

    fun save(ctx: Context, url: String, user: String, pass: String, fingerprint: String, alt: String = altUrl(ctx)) {
        val changed = normalize(url) != baseUrl(ctx) || fingerprint.trim() != fingerprint(ctx)
        val edit = sp(ctx).edit()
            .putString(KEY_URL, normalize(url))
            .putString(KEY_ALT, normalize(alt))
            .putString(KEY_USER, user.trim())
            .putString(KEY_PASS, pass)
            .putString(KEY_FP, fingerprint.trim())
        if (changed) edit.remove(KEY_LEARNED).remove(KEY_ACTIVE)
        edit.apply()
    }
}
