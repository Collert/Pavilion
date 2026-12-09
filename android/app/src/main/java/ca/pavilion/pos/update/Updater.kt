package ca.pavilion.pos.update

import android.app.PendingIntent
import android.content.Intent
import android.content.pm.PackageInstaller
import android.net.Uri
import android.os.Handler
import android.os.Looper
import android.provider.Settings
import android.util.Log
import android.widget.Toast
import androidx.appcompat.app.AlertDialog
import androidx.appcompat.app.AppCompatActivity
import ca.pavilion.pos.BuildConfig
import ca.pavilion.pos.Http
import ca.pavilion.pos.R
import java.net.HttpURLConnection
import java.net.URL
import java.util.concurrent.Executors

/**
 * Updates without Google Play: the Pavilion server says which release is newest (/pos-app/version.json); if it's newer
 * than this one, staff are asked, the APK is downloaded and handed to Android's package installer, which asks them to
 * confirm. Android only installs it over this app if it's signed with the same key, so nobody else's APK can replace it.
 */
class Updater(private val activity: AppCompatActivity, private val origin: String) {

    private val main = Handler(Looper.getMainLooper())
    private val io = Executors.newSingleThreadExecutor()

    /** Ask the server; `quiet` = say nothing when there's no update (the check on launch). */
    fun check(quiet: Boolean) {
        io.execute {
            val info = runCatching { VersionInfo.newerThan(Http.getJson("$origin/pos-app/version.json"), BuildConfig.VERSION_CODE) }
            main.post {
                if (activity.isFinishing) return@post
                info.fold(onSuccess = { newer ->
                    if (newer != null) offer(newer)
                    else if (!quiet) Toast.makeText(activity, R.string.update_none, Toast.LENGTH_SHORT).show()
                }, onFailure = {
                    Log.w(TAG, "Couldn't check for updates", it)
                    if (!quiet) Toast.makeText(activity, R.string.update_check_failed, Toast.LENGTH_SHORT).show()
                })
            }
        }
    }

    private fun offer(info: VersionInfo) {
        AlertDialog.Builder(activity)
            .setTitle(activity.getString(R.string.update_title, info.versionName))
            .setMessage(listOf(activity.getString(R.string.update_message), info.notes).filter { it.isNotBlank() }.joinToString("\n\n"))
            .setPositiveButton(R.string.update_install) { _, _ -> install(info) }
            .setNegativeButton(R.string.later, null)
            .show()
    }

    private fun install(info: VersionInfo) {
        if (!activity.packageManager.canRequestPackageInstalls()) {
            // Android asks once per app: "Install unknown apps" for Pavilion POS
            AlertDialog.Builder(activity)
                .setTitle(R.string.update_allow_title)
                .setMessage(R.string.update_allow_message)
                .setPositiveButton(R.string.open_settings) { _, _ ->
                    activity.startActivity(Intent(Settings.ACTION_MANAGE_UNKNOWN_APP_SOURCES, Uri.parse("package:${activity.packageName}")))
                }
                .setNegativeButton(R.string.later, null)
                .show()
            return
        }
        Toast.makeText(activity, R.string.update_downloading, Toast.LENGTH_LONG).show()
        io.execute {
            val installer = activity.packageManager.packageInstaller
            val sessionId = installer.createSession(PackageInstaller.SessionParams(PackageInstaller.SessionParams.MODE_FULL_INSTALL))
            try {
                installer.openSession(sessionId).use { session ->
                    val connection = URL(info.apkUrl).openConnection() as HttpURLConnection
                    connection.connectTimeout = 15_000
                    connection.readTimeout = 60_000
                    try {
                        if (connection.responseCode !in 200..299) throw IllegalStateException("HTTP ${connection.responseCode}")
                        val length = connection.contentLengthLong
                        session.openWrite("pavilion-pos.apk", 0, length).use { out ->
                            connection.inputStream.use { it.copyTo(out) }
                            session.fsync(out)
                        }
                    } finally {
                        connection.disconnect()
                    }
                    val done = PendingIntent.getBroadcast(activity, sessionId, Intent(activity, InstallResultReceiver::class.java),
                        PendingIntent.FLAG_UPDATE_CURRENT or PendingIntent.FLAG_MUTABLE)  // the installer adds its result
                    session.commit(done.intentSender)
                }
            } catch (e: Exception) {
                Log.w(TAG, "Update failed", e)
                installer.abandonSession(sessionId)
                main.post { Toast.makeText(activity, R.string.update_failed, Toast.LENGTH_LONG).show() }
            }
        }
    }

    companion object {
        private const val TAG = "PavilionUpdate"
    }
}
