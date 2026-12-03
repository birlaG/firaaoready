package in.offlet.app;

import android.app.Activity;
import android.content.ActivityNotFoundException;
import android.content.Intent;
import android.graphics.Color;
import android.net.Uri;
import android.os.Bundle;
import android.widget.Toast;

import java.util.Collections;

import androidx.browser.customtabs.CustomTabColorSchemeParams;
import androidx.browser.customtabs.CustomTabsCallback;
import androidx.browser.customtabs.CustomTabsClient;
import androidx.browser.customtabs.CustomTabsServiceConnection;
import androidx.browser.customtabs.CustomTabsSession;
import androidx.browser.customtabs.CustomTabsIntent;
import androidx.browser.trusted.TrustedWebActivityIntentBuilder;

public final class MainActivity extends Activity {
    private static final Uri START_URL = Uri.parse("https://offlet.in/app/");
    private static final int BRAND_COLOR = Color.rgb(94, 53, 177);
    private static final String CHROME_PACKAGE = "com.android.chrome";

    private boolean serviceBound;
    private boolean launchStarted;
    private String browserPackage;

    private final CustomTabsServiceConnection serviceConnection = new CustomTabsServiceConnection() {
        @Override
        public void onCustomTabsServiceConnected(android.content.ComponentName name, CustomTabsClient client) {
            client.warmup(0L);
            CustomTabsSession session = client.newSession(new CustomTabsCallback());
            if (session == null) {
                openBrowserFallback();
                return;
            }

            try {
                new TrustedWebActivityIntentBuilder(START_URL)
                        .setDefaultColorSchemeParams(
                                new CustomTabColorSchemeParams.Builder().setToolbarColor(BRAND_COLOR).build())
                        .build(session)
                        .launchTrustedWebActivity(MainActivity.this);
                launchStarted = true;
                finish();
            } catch (ActivityNotFoundException exception) {
                openBrowserFallback();
            }
        }

        @Override
        public void onServiceDisconnected(android.content.ComponentName name) {
            if (!launchStarted) {
                openBrowserFallback();
            }
        }
    };

    @Override
    protected void onCreate(Bundle savedInstanceState) {
        super.onCreate(savedInstanceState);
        browserPackage = CustomTabsClient.getPackageName(this, Collections.singletonList(CHROME_PACKAGE));
        if (browserPackage == null) {
            browserPackage = CustomTabsClient.getPackageName(this, null);
        }
        if (browserPackage == null) {
            openBrowserFallback();
            return;
        }

        serviceBound = CustomTabsClient.bindCustomTabsService(this, browserPackage, serviceConnection);
        if (!serviceBound) {
            openBrowserFallback();
        }
    }

    private void openBrowserFallback() {
        if (launchStarted) {
            return;
        }
        launchStarted = true;
        try {
            CustomTabsIntent customTabsIntent = new CustomTabsIntent.Builder()
                    .setShowTitle(true)
                    .setToolbarColor(BRAND_COLOR)
                    .build();
            if (browserPackage != null) {
                customTabsIntent.intent.setPackage(browserPackage);
            }
            customTabsIntent.launchUrl(this, START_URL);
            finish();
        } catch (ActivityNotFoundException exception) {
            try {
                startActivity(new Intent(Intent.ACTION_VIEW, START_URL));
                finish();
            } catch (ActivityNotFoundException noBrowser) {
                Toast.makeText(this, "Install a web browser to open OFFLet.", Toast.LENGTH_LONG).show();
            }
        }
    }

    @Override
    protected void onDestroy() {
        if (serviceBound) {
            unbindService(serviceConnection);
            serviceBound = false;
        }
        super.onDestroy();
    }
}
