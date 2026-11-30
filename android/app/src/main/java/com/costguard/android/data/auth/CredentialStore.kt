package com.costguard.android.data.auth

import android.content.Context
import android.content.SharedPreferences
import androidx.security.crypto.EncryptedSharedPreferences
import androidx.security.crypto.MasterKey

/** Connection settings the user can change at runtime. */
data class ConnectionSettings(
    val baseUrl: String,
    val username: String,
    val password: String
)

/**
 * Persists the server URL, username and password.
 *
 * Values live in [EncryptedSharedPreferences] (AES-256, key held in the Android Keystore), so the
 * password is never written to disk in clear text. If the encrypted file cannot be opened (for
 * example a corrupted Keystore entry after a restore), it is wiped and recreated; if even that
 * fails the store degrades to in-memory only. It never falls back to plain SharedPreferences.
 */
class CredentialStore(context: Context) {

    private val prefs: SharedPreferences? = openEncrypted(context.applicationContext)

    // Used only when encrypted storage is unavailable; lost when the process dies.
    private var memory: ConnectionSettings? = null

    fun load(defaultUrl: String): ConnectionSettings {
        val p = prefs ?: return memory ?: ConnectionSettings(defaultUrl, DEFAULT_USERNAME, "")
        return try {
            ConnectionSettings(
                baseUrl = p.getString(KEY_URL, null) ?: defaultUrl,
                username = p.getString(KEY_USER, null) ?: DEFAULT_USERNAME,
                password = p.getString(KEY_PASSWORD, null) ?: ""
            )
        } catch (e: Exception) {
            ConnectionSettings(defaultUrl, DEFAULT_USERNAME, "")
        }
    }

    fun save(settings: ConnectionSettings) {
        val p = prefs
        if (p == null) {
            memory = settings
            return
        }
        p.edit()
            .putString(KEY_URL, settings.baseUrl)
            .putString(KEY_USER, settings.username)
            .putString(KEY_PASSWORD, settings.password)
            .apply()
    }

    companion object {
        const val DEFAULT_USERNAME = "admin"

        private const val FILE_NAME = "costguard_secure_prefs"
        private const val KEY_URL = "base_url"
        private const val KEY_USER = "username"
        private const val KEY_PASSWORD = "password"

        private fun openEncrypted(context: Context): SharedPreferences? {
            fun create(): SharedPreferences {
                val masterKey = MasterKey.Builder(context)
                    .setKeyScheme(MasterKey.KeyScheme.AES256_GCM)
                    .build()
                return EncryptedSharedPreferences.create(
                    context,
                    FILE_NAME,
                    masterKey,
                    EncryptedSharedPreferences.PrefKeyEncryptionScheme.AES256_SIV,
                    EncryptedSharedPreferences.PrefValueEncryptionScheme.AES256_GCM
                )
            }
            return try {
                create()
            } catch (first: Exception) {
                try {
                    context.deleteSharedPreferences(FILE_NAME)
                    create()
                } catch (second: Exception) {
                    null
                }
            }
        }
    }
}
