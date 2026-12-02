# OFFLet Android app

This is an Android app launcher for `https://offlet.in/app/`. It opens the live
OFFLet web app in a Chrome Custom Tab, with a browser fallback, so feature
updates do not need a new APK. Android package ID: `in.offlet.app`.

## Build an APK

The **Build Android APK** GitHub Actions workflow builds the app when Android
files change on `firaao-deploy`, or when started manually from the Actions tab.
Download the `offlet-android-apk` artifact for a test install. A debug APK is
signed with a temporary CI key and is not suitable for distributing updates.

For a persistent, signed release APK, create and securely back up a release
keystore. Never commit it or share its passwords:

```powershell
keytool -genkeypair -v -keystore offlet-release.jks -alias offlet `
  -keyalg RSA -keysize 2048 -validity 10000
[Convert]::ToBase64String([IO.File]::ReadAllBytes("offlet-release.jks"))
```

Add the base64 output and the keystore password, alias (`offlet`), and key
password as GitHub Actions secrets named `ANDROID_KEYSTORE_BASE64`,
`ANDROID_KEYSTORE_PASSWORD`, `ANDROID_KEY_ALIAS`, and `ANDROID_KEY_PASSWORD`.
The workflow will then build a release APK signed with that key. Keep the
keystore safe: future APK updates must use the same signing key.

## Full-screen TWA mode

The app currently uses a Custom Tab, which does not require domain
verification. A future upgrade to full-screen Trusted Web Activity mode
requires the Android app's signing certificate to be published as a Digital
Asset Links statement on `offlet.in`. The workflow prints the signing
certificate's SHA-256 fingerprint. Add it to the production server environment:

```text
ANDROID_TWA_PACKAGE_ID=in.offlet.app
ANDROID_TWA_SHA256_CERT_FINGERPRINTS=AA:BB:...:FF
```

For multiple trusted signing certificates, use a comma-separated list. Restart
the web application and verify that
`https://offlet.in/.well-known/assetlinks.json` returns the app association.
Once the production server has the release fingerprint configured, the Android
app can be upgraded to a verified full-screen TWA.

On an Android device, download the APK, allow installation from the browser or
file manager when prompted, and install it. Do not send release keystore files
or passwords through chat or commit them to the repository.
