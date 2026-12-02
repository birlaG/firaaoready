package in.offlet.app;

import android.app.Activity;
import android.content.ActivityNotFoundException;
import android.content.Intent;
import android.graphics.Color;
import android.net.Uri;
import android.os.Bundle;
import android.widget.Toast;

import androidx.browser.customtabs.CustomTabsIntent;

public final class MainActivity extends Activity {
    private static final Uri START_URL = Uri.parse("https://offlet.in/app/");

    @Override
    protected void onCreate(Bundle savedInstanceState) {
        super.onCreate(savedInstanceState);
        openOfflet();
    }

    private void openOfflet() {
        try {
            new CustomTabsIntent.Builder()
                    .setShowTitle(true)
                    .setToolbarColor(Color.rgb(94, 53, 177))
                    .build()
                    .launchUrl(this, START_URL);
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
}
