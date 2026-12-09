# Pavilion POS (Android)

A small Android app that opens Pavilion's register full screen and lets the phone itself take cards with
**Square Tap to Pay**. Everything else (menu, orders, cash, gift cards…) is Pavilion's own web page. How the page and
the app talk: [docs/pos-bridge.md](../docs/pos-bridge.md).

This guide assumes Linux and no Android experience. It goes from nothing to an APK on a staff phone.

- [1. What you need](#1-what-you-need)
- [2. Build and run a debug version](#2-build-and-run-a-debug-version)
- [3. Register the app with Square](#3-register-the-app-with-square)
- [4. Test in Square's sandbox](#4-test-in-squares-sandbox)
- [5. A real-money test](#5-a-real-money-test)
- [6. The release key (do this once, back it up)](#6-the-release-key-do-this-once-back-it-up)
- [7. Release a version](#7-release-a-version)
- [8. Install on staff phones](#8-install-on-staff-phones)
- [9. Troubleshooting](#9-troubleshooting)
- [10. Limits](#10-limits)

## 1. What you need

**On your computer**

1. **Android Studio** (it includes the Android SDK and a Java runtime). Download the Linux `.tar.gz` from
   <https://developer.android.com/studio>, then:

   ```bash
   sudo tar -xzf ~/Downloads/android-studio-*-linux.tar.gz -C /opt
   ```

   ```bash
   /opt/android-studio/bin/studio.sh
   ```

   Follow the setup wizard with the standard choices. Ubuntu/Debian may also need
   `sudo apt install libc6:i386 libncurses6:i386 libstdc++6:i386 lib32z1 libbz2-1.0:i386` (the wizard says so if it
   does).
2. In Android Studio, **Open** the `android/` folder of this repo (not the repo root). The first sync downloads Gradle
   9.3, the Android Gradle plugin and Square's SDK; it takes a few minutes. If it asks to install **Android SDK
   Platform 37** or build tools, say yes (Tools → SDK Manager has them too).
3. To use the command line too, point Gradle at the SDK once:

   ```bash
   echo "sdk.dir=$HOME/Android/Sdk" > android/local.properties
   ```

   (`local.properties` is ignored by git.)

**A phone** (an emulator can't do Tap to Pay):

- Android 9 or newer with **NFC** (Settings → Connected devices → Connection preferences → NFC: on).
- Google Play services, a screen lock (PIN/pattern), and not rooted.
- **No Square card reader paired** with the Square SDK on this phone: a paired reader hides Tap to Pay.
- For development: **Developer options** and **USB debugging** on (Settings → About phone → tap *Build number* seven
  times, then Settings → System → Developer options → USB debugging). **Square refuses real Tap to Pay while Developer
  options is on** (the SDK reports `DEVICE_DEVELOPER_MODE`; the register says "Developer options are on"). So running
  from Android Studio is for everything else; to test a real tap, build an APK (Build → Build App Bundle(s) / APK(s) →
  Build APK(s), or a release), install it on the phone as in section 8, and turn Developer options **off** (Settings →
  System → Developer options → the switch at the top). Sandbox testing isn't affected.

## 2. Build and run a debug version

From Android Studio: plug the phone in with USB, accept the "Allow USB debugging?" prompt on the phone, pick it in the
device list at the top and press **Run** (the green triangle).

From a terminal:

```bash
cd android
```

```bash
./gradlew testDebugUnitTest assembleDebug
```

```bash
adb install -r app/build/outputs/apk/debug/app-debug.apk
```

(`adb` is in `~/Android/Sdk/platform-tools/`.)

The debug build is called **Pavilion POS** too but installs as `ca.pavilion.pos.debug`, next to a release build.

**First start**

1. Type the Pavilion server's address, e.g. `pavilion.example.com`. Only `https://` works: the app checks that it is
   a Pavilion server (`/pos-app/version.json`) before saving it. Change it later from the app's *Settings* shortcut
   (long-press the icon) or the gear on the error screen.
2. The register opens. Pavilion's usual rules apply: register this phone as a device on Pavilion's device setup page
   (or open a kiosk link with `?device-token=…` once), then sign in with a PIN.
3. Allow the permissions the app asks for (location, phone, nearby devices, microphone). Square needs them to take
   payments; the microphone is also Pavilion's Talk button.
4. Once someone is signed in, the app gets Square's details from Pavilion and Tap to Pay gets ready. In Canada,
   Square asks once about analytics: answer it.

**Local Pavilion server?** The app only talks HTTPS. Use a tunnel that gives you an HTTPS address for
`manage.py runserver` (ngrok, Cloudflare Tunnel…), and add that host to `EXTRA_HOSTS`.

## 3. Register the app with Square

In the [Square Developer Console](https://developer.squareup.com/apps), open the application whose id is Pavilion's
`SQUARE_APPLICATION_ID` (the one the admin's Payments page connects with). Pavilion sends that id to the app, so
there's nothing to type into the app.

1. **Mobile Payments SDK → Add signature** (one per package and key, in **Production**):
   - package `ca.pavilion.pos` with the **release** key's SHA-256 (section 6);
   - optionally package `ca.pavilion.pos.debug` with your **debug** key's SHA-256, to test real payments from a
     debug build. Your debug key's fingerprint:

     ```bash
     keytool -list -v -keystore ~/.android/debug.keystore -alias androiddebugkey -storepass android -keypass android | grep SHA256
     ```

   Square's form may want the fingerprint without colons (`AB:CD:…` → `ABCD…`); if it refuses one form, try the other.
2. **OAuth scopes**: the store's connection already asks for `PAYMENTS_WRITE`, `PAYMENTS_WRITE_IN_PERSON` and
   `MERCHANT_PROFILE_READ`, which is what the SDK needs. Nothing to add. (Square recommends the smallest scopes for the
   token on the phone. Pavilion's connection has more, for orders, refunds and Terminals. A separate, narrower
   connection for the app is possible later: see [docs/pos-bridge.md](../docs/pos-bridge.md#credentials).)
3. The seller account must be **activated for card processing** in Canada (the Square Dashboard says so if not).
4. Production payments need the OAuth connection (admin → Payments → Connect with Square). A personal access token
   only works in the sandbox.

## 4. Test in Square's sandbox

Point a Pavilion server at Square's sandbox (`SQUARE_ENVIRONMENT=sandbox`, a sandbox `SQUARE_APPLICATION_ID`, and
either `SQUARE_ACCESS_TOKEN`/`SQUARE_LOCATION_ID` from the sandbox app's Credentials page or a sandbox OAuth
connection). Install a **debug** build and connect it to that server.

- In the sandbox, Square shows a floating **mock reader** button (debug builds only; release builds don't contain
  it). Take a card on the register, then use the mock reader to "tap" a test card. Square's test cards and amounts
  decide the outcome (approved, declined…).
- What it tests: the whole flow end to end: the register asks Pavilion for a tap checkout, the app charges it, Pavilion
  checks the payment with Square's API (amount, currency, reference, location), the order is placed; cancelling and
  failures; the error messages.
- What it can't: real Tap to Pay (NFC, the phone's security checks, Square's attestation) never runs in the sandbox;
  there are no real cards, PINs or tips.

## 5. A real-money test

With a release build (or a debug build whose signature you added), on the production server:

1. Ring up something cheap ($1), choose Card, and tap a real card (or your phone's wallet) on the back of the phone.
2. Check that the order is placed, that the payment shows in the Square Dashboard with Pavilion's checkout id as its
   reference, and that the register's History shows it.
3. Refund it from the register's History (or the admin's order page) and check the refund in Square.

## 6. The release key (do this once, back it up)

> **On Windows**, `keytool` isn't on the PATH: use the copy inside Android Studio, in PowerShell with `&` in front and
> `$HOME` instead of `~`:
>
> ```powershell
> & "C:\Program Files\Android\Android Studio\jbr\bin\keytool.exe" -genkeypair -v -keystore "$HOME\pavilion-release.jks" -alias pavilion -keyalg RSA -keysize 4096 -validity 10000
> ```
>
> The other `keytool` commands below work the same way. The base64 for the GitHub secret:
> `[Convert]::ToBase64String([IO.File]::ReadAllBytes("$HOME\pavilion-release.jks")) | Set-Clipboard`.

Android only installs an update signed with **the same key** as the installed app. Lose the key and every phone has to
uninstall the app (and you register a new signature with Square). **Back the keystore and its passwords up** somewhere
safe and separate (a password manager, an encrypted USB stick). Never commit it: `*.jks`, `*.keystore` and
`keystore.properties` are ignored by git.

1. Make the key (outside the repo; it asks for a password and a name, any name works):

   ```bash
   keytool -genkeypair -v -keystore ~/pavilion-release.jks -alias pavilion -keyalg RSA -keysize 4096 -validity 10000
   ```

2. Its SHA-256 for Square (section 3):

   ```bash
   keytool -list -v -keystore ~/pavilion-release.jks -alias pavilion | grep SHA256
   ```

3. Add four **GitHub Actions secrets** (repo → Settings → Secrets and variables → Actions → New repository secret):

   | Secret | Value |
   | --- | --- |
   | `ANDROID_KEYSTORE_BASE64` | the keystore as one line: `base64 -w0 ~/pavilion-release.jks` |
   | `ANDROID_KEYSTORE_PASSWORD` | the keystore password |
   | `ANDROID_KEY_ALIAS` | `pavilion` (the `-alias` above) |
   | `ANDROID_KEY_PASSWORD` | the key password (the same as the keystore's unless you chose another) |

   To paste the base64 without it showing in your terminal: `base64 -w0 ~/pavilion-release.jks | xclip -selection clipboard`.

**Signing locally instead** (optional): create `android/keystore.properties` (ignored by git):

```properties
storeFile=/home/you/pavilion-release.jks
storePassword=…
keyAlias=pavilion
keyPassword=…
```

then `./gradlew assembleRelease -PpavilionVersion=1.0.0`. The signed APK is
`app/build/outputs/apk/release/app-release.apk`.

## 7. Release a version

Versions are `X.Y.Z`; the Android version code is `X×10000 + Y×100 + Z` (so `1.2.3` → `10203`), and every release
must be higher than the last.

```bash
git tag android-v1.0.0
```

```bash
git push origin android-v1.0.0
```

GitHub Actions (`.github/workflows/android.yml`) runs the tests, builds a signed release APK, checks its signature and
publishes a GitHub Release with `pavilion-pos-1.0.0.apk`. Phones running the app see "Update to 1.0.0" the next
time it starts (Pavilion's `/pos-app/version.json` reads the newest release; it checks GitHub at most every 10
minutes).

The workflow also builds and tests every push that changes `android/**`. Pavilion's Docker image leaves `android/`
out (`.dockerignore`).

If the repo is private, phones can't download from GitHub Releases without signing in. Make the releases reachable
(a public repo, or put the APK somewhere public and change `payments/pos_app.py: latest_release`). Set
`POS_APP_GITHUB_REPO` if the releases live in another repo.

## 8. Install on staff phones

1. On the phone, open Pavilion's **Downloads** page (Apps → Downloads, `/apps/downloads`) in Chrome and tap
   *Download the APK* (on a computer, scan its QR code with the phone instead). It always offers the newest release;
   the release's GitHub page works too.
2. Open it. Android says Chrome isn't allowed to install apps: tap **Settings**, turn on **Allow from this source**,
   go back, and **Install**. (Settings → Apps → Special app access → Install unknown apps → Chrome, if you need to find
   it again.) Play Protect may warn about an unknown app: choose *Install anyway*.
3. Open Pavilion POS and do the first start (section 2).
4. For updates, the app asks once to be allowed to install its own updates ("Allow from this source" for Pavilion
   POS). After that, *Download and install* is enough.

## 9. Troubleshooting

The register says why Tap to Pay is off ("Tap to Pay is off: …") and falls back to the Terminal or the QR code.
The app's settings screen (long-press the icon → Settings) shows the Tap to Pay status, Square's own settings and
"Check for updates".

| Problem | What to do |
| --- | --- |
| "Sign in on the register…" | Tap to Pay gets ready only once someone is signed in on the register |
| "Pavilion couldn't give the phone Square's details" | Connect Square on the admin's Payments page (production needs OAuth) |
| "A Square reader is paired…" | Open Square settings in the app's settings and forget the reader |
| "Square's account changed…" | Close the app fully and open it again |
| "NFC is off" / "Location is off" | Turn them on; the register notices when you come back |
| "Developer options are on" | Turn Developer options off (the switch at the top of Settings → System → Developer options) |
| "couldn't connect securely to Square" | Check the signature is registered with Square for this package (`ca.pavilion.pos` or `.debug`) and key |
| "Update Android System WebView" | Update it (and Chrome) from the Play Store |
| Gradle can't find `android-37` | Install SDK Platform 37 in Android Studio's SDK Manager |
| The update won't install | It must be signed with the same key; a debug build can't update a release build or the reverse |

Logs: `adb logcat | grep -i -E "pavilion|square"`.

## 10. Limits

- **Some Canadian cards need an offline PIN, which Tap to Pay can't take.** Square then declines or asks for another
  card. Keep a fallback: the register's Square Terminal (if paired) or the QR code for the customer's phone. The
  register falls back to them by itself whenever Tap to Pay isn't available; for a card that needs a PIN, cancel and
  use the Terminal or the QR code. (The QR code shows when the register has no Terminal.)
- No tipping on Tap to Pay in this version.
- If the register page reloads while Square's payment screen is open, the register loses that payment's result. Check
  the Square Dashboard before charging again; "Check with Square" only works on the same page.
- The APK is large (around 150 MB): Square's SDK forbids R8 shrinking.
- One card payment at a time.
- The Bouncy Castle version Square's SDK brings is left as it is; don't override it.
