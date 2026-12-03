# OFFLet Android app

This is an Android app launcher for `https://offlet.in/app/`. It opens the live
OFFLet web app as a full-screen Trusted Web Activity (TWA), with a browser
fallback, so feature updates do not need a new APK. Android package ID:
`in.offlet.app`.

The app can only hide browser UI after `offlet.in` verifies the APK's signing
certificate through Digital Asset Links. Until that is configured, Android
will open the site with browser UI.

## Build an APK

The **Build Android APK** GitHub Actions workflow builds the app when Android
files change on `firaao-deploy`, or when started manually from the Actions tab.
For a direct download, use the `OFFLet.apk` file on the
[latest Android release](https://github.com/drbirla2904/looprewards/releases/latest).
After downloading it on the phone, tap the APK and confirm Android's install
prompt. Android requires this confirmation for apps installed outside Google
Play; a website cannot silently install an APK. The workflow artifact remains
available for troubleshooting.

Debug APKs use temporary CI signing keys and are for testing only. Release APKs
without a configured release keystore use Android's debug key. Either kind of
debug-key APK may require uninstalling an older build before installing a new
one, and is not suitable for distributing updates.

The app prefers Chrome for full-screen Trusted Web Activity mode without
changing the phone's default browser. If Chrome is not installed or the site
does not verify the APK's signing certificate through Digital Asset Links, the
app falls back to a browser tab with its address bar.

For full-screen TWA mode and persistent APK updates, create and securely back
up a release keystore. Never commit it or share its passwords:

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

## Configure full-screen TWA

After building a release APK, copy the SHA-256 fingerprint printed by the
workflow. Add it to the production server environment:

```text
ANDROID_TWA_PACKAGE_ID=in.offlet.app
ANDROID_TWA_SHA256_CERT_FINGERPRINTS=AA:BB:...:FF
```

For multiple trusted signing certificates, use a comma-separated list. Restart
the web application and verify that
`https://offlet.in/.well-known/assetlinks.json` returns the app association
with the exact package ID and fingerprint. Install an APK signed with that
same certificate. Debug APKs from CI use temporary keys and will not be
trusted across builds.

On an Android device, download the APK, allow installation from the browser or
file manager when prompted, and install it. Do not send release keystore files
or passwords through chat or commit them to the repository.
