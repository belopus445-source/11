package com.ollfx.gillacap;

import android.app.Activity;
import android.content.Intent;
import android.net.VpnService;
import android.os.Bundle;
import android.view.View;
import android.widget.Button;
import android.widget.LinearLayout;
import android.widget.TextView;

public class MainActivity extends Activity {
    private static final int REQ_CONSENT = 1;
    private TextView status;

    @Override
    protected void onCreate(Bundle savedInstanceState) {
        super.onCreate(savedInstanceState);
        android.util.Log.i("gillacap", "MainActivity onCreate");
        LinearLayout root = new LinearLayout(this);
        root.setOrientation(LinearLayout.VERTICAL);
        root.setPadding(48, 96, 48, 48);

        TextView title = new TextView(this);
        title.setText("GillaCap - Photon token capturer");
        title.setTextSize(20);
        root.addView(title);

        status = new TextView(this);
        status.setText("\nTap Start, then launch Gilla and sign in.\n"
                + "The token is written to files/token.txt");
        status.setTextSize(14);
        root.addView(status);

        Button b = new Button(this);
        b.setText("Start capture");
        b.setOnClickListener(new View.OnClickListener() {
            @Override
            public void onClick(View v) {
                tryStart();
            }
        });
        root.addView(b);
        setContentView(root);
        tryStart();
    }

    private void tryStart() {
        Intent consent = VpnService.prepare(MainActivity.this);
        if (consent != null) {
            status.setText("Waiting for VPN consent...");
            startActivityForResult(consent, REQ_CONSENT);
        } else {
            start();
        }
    }

    @Override
    protected void onActivityResult(int requestCode, int resultCode, Intent data) {
        if (requestCode == REQ_CONSENT && resultCode == RESULT_OK) {
            start();
        } else if (requestCode == REQ_CONSENT) {
            status.setText("VPN consent denied.");
        }
    }

    private void start() {
        Intent i = new Intent(this, CapService.class);
        startForegroundService(i);
        status.setText("Capture running. Launch Gilla now.");
    }
}
