package ca.pavilion.pos.update

import org.json.JSONObject

/** The server's /pos-app/version.json (payments/pos_app.py): the newest release of this app. */
data class VersionInfo(val versionCode: Int, val versionName: String, val apkUrl: String, val notes: String) {
    companion object {
        const val APP_ID = "pavilion-pos"

        /** Whether this JSON is a Pavilion server's answer (used to check a typed server address). */
        fun isPavilion(json: JSONObject) = json.optString("app") == APP_ID

        /** The release in `json` if it's newer than `current` and downloadable over HTTPS, else null. */
        fun newerThan(json: JSONObject, current: Int): VersionInfo? {
            if (!isPavilion(json)) return null
            val code = json.optInt("versionCode", 0)
            val url = json.optString("apkUrl")
            if (code <= current || !url.startsWith("https://")) return null
            return VersionInfo(code, json.optString("versionName", code.toString()), url, json.optString("notes"))
        }
    }
}
