package ca.pavilion.pos

import org.junit.Assert.assertEquals
import org.junit.Assert.assertFalse
import org.junit.Assert.assertTrue
import org.junit.Test

class ServerUrlTest {
    private fun origin(input: String) = (ServerUrl.parse(input) as ServerUrl.Parsed.Ok).origin
    private fun reason(input: String) = (ServerUrl.parse(input) as ServerUrl.Parsed.Invalid).reason

    @Test fun keepsOnlyTheOrigin() {
        assertEquals("https://pavilion.example.com", origin("pavilion.example.com"))
        assertEquals("https://pavilion.example.com", origin(" https://Pavilion.Example.com/apps/?x=1 "))
        assertEquals("https://pavilion.example.com", origin("https://pavilion.example.com:443"))
        assertEquals("https://pavilion.example.com:8443", origin("https://pavilion.example.com:8443/"))
    }

    @Test fun httpsOnly() {
        assertEquals(ServerUrl.Reason.NOT_HTTPS, reason("http://pavilion.example.com"))
        assertEquals(ServerUrl.Reason.NOT_HTTPS, reason("ftp://pavilion.example.com"))
        assertEquals(ServerUrl.Reason.EMPTY, reason("   "))
        assertEquals(ServerUrl.Reason.BAD_ADDRESS, reason("https://user:pw@pavilion.example.com"))
        assertEquals(ServerUrl.Reason.BAD_ADDRESS, reason("not an address"))
    }

    @Test fun sameOrigin() {
        val o = "https://pavilion.example.com"
        assertTrue(ServerUrl.isSameOrigin("https://pavilion.example.com/restaurant/register", o))
        assertTrue(ServerUrl.isSameOrigin("https://PAVILION.example.com:443/x", o))
        assertFalse(ServerUrl.isSameOrigin("http://pavilion.example.com/", o))
        assertFalse(ServerUrl.isSameOrigin("https://pavilion.example.com.evil.com/", o))
        assertFalse(ServerUrl.isSameOrigin("https://pavilion.example.com:8443/", o))
        assertFalse(ServerUrl.isSameOrigin("https://squareup.com/", o))
        assertFalse(ServerUrl.isSameOrigin(null, o))
    }
}
