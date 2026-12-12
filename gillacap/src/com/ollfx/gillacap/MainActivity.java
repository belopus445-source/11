package com.ollfx.gillacap;

import android.app.Activity;
import android.content.Intent;
import android.net.VpnService;
import android.os.Bundle;
import android.view.View;
import android.widget.Button;
import android.widget.CheckBox;
import android.widget.LinearLayout;
import android.widget.ScrollView;
import android.widget.TextView;

import java.io.File;
import java.io.FileInputStream;
import java.util.ArrayList;
import java.util.List;

public class MainActivity extends Activity {
    private static final int REQ_CONSENT = 1;
    private TextView status;
    private TextView list;
    private CheckBox showAll;
    private Button refreshBtn;

    @Override
    protected void onCreate(Bundle savedInstanceState) {
        super.onCreate(savedInstanceState);
        android.util.Log.i("gillacap", "MainActivity onCreate");
        LinearLayout root = new LinearLayout(this);
        root.setOrientation(LinearLayout.VERTICAL);
        root.setPadding(48, 72, 48, 36);

        TextView title = new TextView(this);
        title.setText("Gilla Servers");
        title.setTextSize(22);
        root.addView(title);

        status = new TextView(this);
        status.setTextSize(13);
        root.addView(status);

        LinearLayout row = new LinearLayout(this);
        row.setOrientation(LinearLayout.HORIZONTAL);

        refreshBtn = new Button(this);
        refreshBtn.setText("Refresh list");
        refreshBtn.setOnClickListener(new View.OnClickListener() {
            @Override
            public void onClick(View v) { runQuery(); }
        });
        row.addView(refreshBtn);

        showAll = new CheckBox(this);
        showAll.setText("all rooms");
        row.addView(showAll);
        root.addView(row);

        capBtn = new Button(this);
        capBtn.setOnClickListener(new View.OnClickListener() {
            @Override
            public void onClick(View v) { toggleCapture(); }
        });
        root.addView(capBtn);

        ScrollView sc = new ScrollView(this);
        list = new TextView(this);
        list.setTextSize(13);
        list.setTypeface(android.graphics.Typeface.MONOSPACE);
        sc.addView(list);
        root.addView(sc);
        setContentView(root);

        refreshStatus();
        tryStart();
    }

    private Button capBtn;
    private final android.os.Handler ui = new android.os.Handler(android.os.Looper.getMainLooper());

    private void refreshStatus() {
        File tok = tokenFile();
        String t = "token: none (launch Gilla while capture is on)";
        if (tok.exists() && tok.length() > 100) {
            long ageMin = (System.currentTimeMillis() - tok.lastModified()) / 60000;
            t = "token: captured " + ageMin + " min ago";
        }
        boolean on = CapService.current != null;
        status.setText(t + "\ncapture: " + (on ? "running" : "off") + "\n");
        if (capBtn != null) capBtn.setText(on ? "STOP capture (VPN)" : "START capture (VPN)");
    }

    @Override
    protected void onResume() {
        super.onResume();
        refreshStatus();
    }

    private File tokenFile() {
        File dir = getExternalFilesDir(null);
        if (dir == null) dir = getFilesDir();
        return new File(dir, "token.txt");
    }

    private String readToken() {
        try {
            File f = tokenFile();
            if (!f.exists() || f.length() < 100) return null;
            byte[] b = new byte[(int) f.length()];
            FileInputStream in = new FileInputStream(f);
            int off = 0;
            while (off < b.length) {
                int r = in.read(b, off, b.length - off);
                if (r <= 0) break;
                off += r;
            }
            in.close();
            return new String(b, 0, off, "UTF-8").trim();
        } catch (Exception e) {
            return null;
        }
    }

    /** photon AppVersion = the installed game's build code */
    private String gameBuild() {
        try {
            android.content.pm.PackageInfo pi =
                    getPackageManager().getPackageInfo("com.playgilla.gilla", 0);
            return String.valueOf(pi.versionCode);
        } catch (Exception e) {
            return "487427";
        }
    }

    private void toggleCapture() {
        if (CapService.current != null) {
            stopService(new Intent(this, CapService.class));
            // the service clears CapService.current in onDestroy: refresh a moment later
            ui.postDelayed(new Runnable() { public void run() { refreshStatus(); } }, 700);
        } else {
            tryStart();
        }
    }

    private void tryStart() {
        Intent consent = VpnService.prepare(MainActivity.this);
        if (consent != null) {
            status.append("Waiting for VPN consent...\n");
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
            status.append("VPN consent denied.\n");
        }
    }

    private void start() {
        Intent i = new Intent(this, CapService.class);
        startForegroundService(i);
        ui.postDelayed(new Runnable() { public void run() { refreshStatus(); } }, 700);
    }

    private void runQuery() {
        final String ticket = readToken();
        if (ticket == null) {
            list.setText("No token yet.\nTurn capture on and launch Gilla;\nthe sign-in ticket is captured automatically.");
            return;
        }
        refreshBtn.setEnabled(false);
        list.setText("querying...\n");
        final boolean all = showAll.isChecked();
        new Thread(new Runnable() {
            public void run() {
                String[] hosts = {"86.105.169.78", "86.105.169.182", "86.105.169.153", "86.105.169.103"}; // .78 = new cluster (no PK_ADDRESS, token refresh)
                List<PhotonClient.Room> rooms = null;
                String err = "";
                for (String h : hosts) {
                    rooms = PhotonClient.query(h, 4530, ticket,
                            "5b556c07-784d-4c1a-9c56-1a5fc0a3c47b", gameBuild(), "usw",
                            new PhotonClient.Protector() {
                                public boolean protect(java.net.Socket s) {
                                    return CapService.protectSocket(s);
                                }
                            });
                    if (!rooms.isEmpty()) { err = ""; break; }
                    err = PhotonClient.lastError; // auth refused on this host: try the next one
                }
                final List<PhotonClient.Room> fr = rooms;
                final String fe = err;
                runOnUiThread(new Runnable() {
                    public void run() {
                        refreshBtn.setEnabled(true);
                        refreshStatus();
                        if (fr == null || fr.isEmpty()) {
                            list.setText("no rooms\n" + (fe == null ? "" : fe));
                            return;
                        }
                        StringBuilder sb = new StringBuilder();
                        int shown = 0;
                        for (PhotonClient.Room r : fr) {
                            if (r.removed || !r.visible) continue;
                            if (!all && r.players != 1) continue;
                            shown++;
                            sb.append(String.format("%-22s %2d/%-3d %s%s%n",
                                    r.name, r.players, r.maxplayers,
                                    r.kind.length() > 0 ? r.kind : "-",
                                    r.open ? "" : " closed"));
                        }
                        if (shown == 0) {
                            sb.append(all ? "(no rooms)" : "no rooms with 1 player right now\n(" + fr.size() + " rooms total, enable 'all rooms')");
                        } else {
                            sb.append("--- ").append(shown).append(all ? " room(s)" : " room(s) with 1 player").append(" of ").append(fr.size()).append(" ---");
                        }
                        if (fe != null && fe.length() > 0) sb.append("\n[").append(fe).append("]");
                        list.setText(sb.toString());
                    }
                });
            }
        }).start();
    }
}
