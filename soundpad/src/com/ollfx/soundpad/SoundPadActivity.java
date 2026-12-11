package com.ollfx.soundpad;

import android.app.Activity;
import android.content.res.AssetFileDescriptor;
import android.media.AudioAttributes;
import android.media.SoundPool;
import android.os.Bundle;
import android.view.View;
import android.widget.Button;
import android.widget.LinearLayout;
import android.widget.ScrollView;
import android.widget.SeekBar;
import android.widget.TextView;

import java.io.File;
import java.util.ArrayList;
import java.util.HashMap;
import java.util.List;
import java.util.Map;

public class SoundPadActivity extends Activity {
    private SoundPool pool;
    private float vol = 1.0f;
    private final List<String> names = new ArrayList<String>();
    private final List<Object> sources = new ArrayList<Object>(); // String = asset path, File = file
    private final Map<String, Integer> soundIds = new HashMap<String, Integer>();
    private final List<Integer> streams = new ArrayList<Integer>();
    private TextView status;
    private LinearLayout buttons;

    @Override
    protected void onCreate(Bundle savedInstanceState) {
        super.onCreate(savedInstanceState);
        android.util.Log.i("soundpad", "SoundPadActivity onCreate");

        LinearLayout root = new LinearLayout(this);
        root.setOrientation(LinearLayout.VERTICAL);
        root.setPadding(48, 72, 48, 36);

        TextView title = new TextView(this);
        title.setText("SoundPad");
        title.setTextSize(22);
        root.addView(title);

        status = new TextView(this);
        status.setTextSize(13);
        root.addView(status);

        LinearLayout row = new LinearLayout(this);
        row.setOrientation(LinearLayout.HORIZONTAL);

        Button stop = new Button(this);
        stop.setText("Stop all");
        stop.setOnClickListener(new View.OnClickListener() {
            @Override
            public void onClick(View v) { stopAll(); }
        });
        row.addView(stop);

        TextView vlab = new TextView(this);
        vlab.setText("  vol ");
        row.addView(vlab);

        SeekBar sb = new SeekBar(this);
        sb.setMax(100);
        sb.setProgress(100);
        sb.setLayoutParams(new LinearLayout.LayoutParams(0, LinearLayout.LayoutParams.WRAP_CONTENT, 1f));
        sb.setOnSeekBarChangeListener(new SeekBar.OnSeekBarChangeListener() {
            @Override public void onProgressChanged(SeekBar s, int p, boolean u) { vol = p / 100f; }
            @Override public void onStartTrackingTouch(SeekBar s) {}
            @Override public void onStopTrackingTouch(SeekBar s) {}
        });
        row.addView(sb);
        root.addView(row);

        ScrollView sc = new ScrollView(this);
        buttons = new LinearLayout(this);
        buttons.setOrientation(LinearLayout.VERTICAL);
        sc.addView(buttons);
        root.addView(sc);
        setContentView(root);

        pool = new SoundPool.Builder()
                .setMaxStreams(8)
                .setAudioAttributes(new AudioAttributes.Builder()
                        .setUsage(AudioAttributes.USAGE_GAME)
                        .setContentType(AudioAttributes.CONTENT_TYPE_SONIFICATION)
                        .build())
                .build();

        listSounds();
        buildButtons();
    }

    private void listSounds() {
        names.clear();
        sources.clear();
        try {
            String[] as = getAssets().list("sounds");
            if (as != null) {
                for (String n : as) {
                    if (n.toLowerCase().endsWith(".wav") || n.toLowerCase().endsWith(".ogg")
                            || n.toLowerCase().endsWith(".mp3")) {
                        names.add(strip(n));
                        sources.add("sounds/" + n);
                    }
                }
            }
        } catch (Exception ignored) {}
        scanDir(new File(getExternalFilesDir(null), "sounds"));
        // adb can write here (Android/media/<pkg>) even though Android/data is blocked
        File[] md = getExternalMediaDirs();
        if (md != null && md.length > 0) {
            scanDir(new File(md[0], "sounds"));
            scanDir(md[0]);
        }
        android.util.Log.i("soundpad", "loaded " + names.size() + " sounds");
    }

    private void scanDir(File dir) {
        if (dir == null || !dir.isDirectory()) return;
        File[] fs = dir.listFiles();
        if (fs == null) return;
        for (File f : fs) {
            String n = f.getName().toLowerCase();
            if (n.endsWith(".wav") || n.endsWith(".ogg") || n.endsWith(".mp3")) {
                String disp = strip(f.getName());
                if (names.contains(disp)) continue;
                names.add(disp);
                sources.add(f);
            }
        }
    }

    private String strip(String n) {
        int i = n.lastIndexOf('.');
        return (i > 0) ? n.substring(0, i) : n;
    }

    private void buildButtons() {
        buttons.removeAllViews();
        for (int i = 0; i < names.size(); i++) {
            final int idx = i;
            Button b = new Button(this);
            b.setText(names.get(i));
            b.setAllCaps(false);
            b.setTextSize(15);
            b.setOnClickListener(new View.OnClickListener() {
                @Override
                public void onClick(View v) { play(idx); }
            });
            buttons.addView(b);
        }
        status.setText(names.size() + " sounds loaded\n"
                + "add more: /sdcard/Android/media/com.ollfx.soundpad/sounds/");
    }

    private void play(int idx) {
        String key = names.get(idx) + "@" + idx;
        Integer id = soundIds.get(key);
        if (id == null) {
            try {
                Object src = sources.get(idx);
                int sid;
                if (src instanceof String) {
                    AssetFileDescriptor afd = getAssets().openFd((String) src);
                    sid = pool.load(afd, 1);
                    afd.close();
                } else {
                    sid = pool.load(((File) src).getAbsolutePath(), 1);
                }
                soundIds.put(key, sid);
                id = sid;
            } catch (Exception e) {
                status.setText("load failed: " + names.get(idx) + " " + e);
                return;
            }
        }
        final int sid = id;
        // play once ready (first tap may need a short load)
        pool.setOnLoadCompleteListener(new SoundPool.OnLoadCompleteListener() {
            @Override
            public void onLoadComplete(SoundPool sp, int sampleId, int st) {
                if (st == 0 && sampleId == sid) {
                    int stream = sp.play(sid, vol, vol, 1, 0, 1.0f);
                    if (stream != 0) {
                        synchronized (streams) { streams.add(stream); if (streams.size() > 16) streams.remove(0); }
                    }
                }
            }
        });
        // immediate attempt too (already-loaded case)
        int stream = pool.play(sid, vol, vol, 1, 0, 1.0f);
        if (stream != 0) {
            synchronized (streams) { streams.add(stream); if (streams.size() > 16) streams.remove(0); }
        }
    }

    private void stopAll() {
        synchronized (streams) {
            for (Integer s : streams) pool.stop(s);
            streams.clear();
        }
    }

    @Override
    protected void onDestroy() {
        if (pool != null) pool.release();
        super.onDestroy();
    }
}
