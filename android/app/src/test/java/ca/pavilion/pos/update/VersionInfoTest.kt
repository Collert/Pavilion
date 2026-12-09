package ca.pavilion.pos.update

import org.json.JSONObject
import org.junit.Assert.assertEquals
import org.junit.Assert.assertNull
import org.junit.Test

class VersionInfoTest {
    private fun json(code: Int, url: String = "https://github.com/x/pavilion-pos-1.2.0.apk", app: String = "pavilion-pos") =
        JSONObject().put("app", app).put("versionCode", code).put("versionName", "1.2.0").put("apkUrl", url)

    @Test fun offersOnlyNewerHttpsReleasesFromPavilion() {
        assertEquals(10200, VersionInfo.newerThan(json(10200), 10100)?.versionCode)
        assertNull(VersionInfo.newerThan(json(10100), 10100))
        assertNull(VersionInfo.newerThan(json(10000), 10100))
        assertNull(VersionInfo.newerThan(json(10200, url = "http://example.com/a.apk"), 10100))
        assertNull(VersionInfo.newerThan(json(10200, app = "something-else"), 10100))
        assertNull(VersionInfo.newerThan(JSONObject().put("app", "pavilion-pos").put("versionCode", 0), 10100))  // no release yet
    }
}
