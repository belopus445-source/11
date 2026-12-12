package com.ollfx.gillacap;

import android.app.Notification;
import android.app.NotificationChannel;
import android.app.NotificationManager;
import android.content.Intent;
import android.net.VpnService;
import android.os.ParcelFileDescriptor;
import android.util.Log;

import java.io.ByteArrayOutputStream;
import java.io.File;
import java.io.FileInputStream;
import java.io.FileOutputStream;
import java.io.FileWriter;
import java.io.InputStream;
import java.io.IOException;
import java.net.DatagramPacket;
import java.net.DatagramSocket;
import java.net.InetAddress;
import java.net.InetSocketAddress;
import java.net.Socket;
import java.util.Arrays;
import java.util.HashMap;
import java.util.Map;

/**
 * Transparent IPv4/IPv6 TCP/UDP forwarder on a VpnService tun (v3).
 * Every flow is spliced to its real destination through a protected socket,
 * while game->server bytes are scanned for a Photon Auth frame (cmd 0xE6)
 * carrying the session token (param 0xDD). The game is never modified.
 */
public class CapService extends VpnService {
    private static final String TAG = "gillacap";
    private static final int MTU = 1500;
    private static final int MAXBUF = 262144;

    private ParcelFileDescriptor tun;
    private Thread tunThread;
    private volatile boolean running;
    private FileOutputStream tunOut;
    private int ipId = 0x1234;

    private final Map<String, Flow> flows = new HashMap<String, Flow>();

    /** so PhotonClient can protect() its sockets while our VPN is up */
    static CapService current;
    static boolean protectSocket(Socket s) {
        CapService c = current;
        return c == null || c.protect(s);
    }

    private static final class Flow {
        boolean udp;
        Socket tcp;
        DatagramSocket udpSock;
        Thread up;
        long ourSeq;
        long gameSeq;
        long ourIsn;
        ByteArrayOutputStream scan = new ByteArrayOutputStream();
        String label;
    }

    // ---------------- lifecycle ----------------

    @Override
    public void onCreate() {
        super.onCreate();
        current = this;
        NotificationManager nm = (NotificationManager) getSystemService(NOTIFICATION_SERVICE);
        NotificationChannel ch = new NotificationChannel("cap", "Capture", NotificationManager.IMPORTANCE_LOW);
        nm.createNotificationChannel(ch);
        Notification n = new Notification.Builder(this, "cap")
                .setContentTitle("GillaCap")
                .setContentText("capturing Photon token")
                .setSmallIcon(android.R.drawable.ic_menu_info_details)
                .build();
        startForeground(1, n);
    }

    @Override
    public int onStartCommand(Intent intent, int flags, int id) {
        if (tunThread != null) return START_STICKY;
        try {
            tun = new Builder()
                    .setSession("gillacap")
                    .setMtu(MTU)
                    .addAddress("10.77.0.2", 32)
                    .addAddress("fd77::2", 128)
                    .addRoute("0.0.0.0", 0)
                    .addRoute("::", 0)
                    .establish();
        } catch (Exception e) {
            Log.e(TAG, "vpn establish failed", e);
            stopSelf();
            return START_NOT_STICKY;
        }
        running = true;
        tunThread = new Thread(new Runnable() { public void run() { tunLoop(); } }, "gillacap-tun");
        tunThread.start();
        Log.i(TAG, "capture started v3");
        return START_STICKY;
    }

    @Override
    public void onDestroy() {
        running = false;
        current = null;
        try { if (tun != null) tun.close(); } catch (IOException ignored) {}
        super.onDestroy();
    }

    // ---------------- tun loop ----------------

    private void tunLoop() {
        FileInputStream in = new FileInputStream(tun.getFileDescriptor());
        tunOut = new FileOutputStream(tun.getFileDescriptor());
        byte[] buf = new byte[MTU + 256];
        try {
            while (running) {
                int n = in.read(buf);
                if (n < 20) continue;
                int ver = (buf[0] >> 4) & 0xF;
                if (ver == 4) {
                    int ihl = (buf[0] & 0xF) * 4;
                    if (ihl < 20 || n < ihl) continue;
                    int proto = buf[9] & 0xFF;
                    byte[] srcIp = Arrays.copyOfRange(buf, 12, 16);
                    byte[] dstIp = Arrays.copyOfRange(buf, 16, 20);
                    if (proto == 6) handleTcp(buf, ihl, n, srcIp, dstIp, false);
                    else if (proto == 17) handleUdp(buf, ihl, n, srcIp, dstIp, false);
                } else if (ver == 6 && n >= 40) {
                    int proto = buf[6] & 0xFF;
                    byte[] srcIp = Arrays.copyOfRange(buf, 8, 24);
                    byte[] dstIp = Arrays.copyOfRange(buf, 24, 40);
                    if (proto == 6) handleTcp(buf, 40, n, srcIp, dstIp, true);
                    else if (proto == 17) handleUdp(buf, 40, n, srcIp, dstIp, true);
                }
            }
        } catch (Exception e) {
            if (running) Log.e(TAG, "tun loop died", e);
        }
    }

    // ---------------- TCP ----------------

    private void handleTcp(byte[] buf, int t, int n, byte[] srcIp, byte[] dstIp, boolean v6) throws IOException {
        if (n < t + 20) return;
        int sport = be16(buf, t);
        int dport = be16(buf, t + 2);
        long seq = be32(buf, t + 4);
        int doff = ((buf[t + 12] >> 4) & 0xF) * 4;
        if (doff < 20 || n < t + doff) return;
        int flags = buf[t + 13] & 0xFF;
        int dataOff = t + doff;
        int dataLen = n - dataOff;
        String key = "t" + ipStr(srcIp) + ":" + sport + ">" + ipStr(dstIp) + ":" + dport;

        if ((flags & 0x02) != 0) { // SYN
            Flow ex;
            synchronized (flows) { ex = flows.get(key); }
            if (ex != null && !ex.udp) { // retransmitted SYN: just re-ack
                writePkt(tcpPkt(dstIp, srcIp, dport, sport, ex.ourIsn, ex.gameSeq, 0x12, null, v6));
                return;
            }
            final Flow f = new Flow();
            f.udp = false;
            f.ourIsn = 0x4F4F4C49L;
            f.ourSeq = f.ourIsn + 1;
            f.gameSeq = seq + 1;
            f.label = key;
            try {
                Socket s = new Socket();
                s.bind(new InetSocketAddress(0)); // force fd creation before protect
                if (!protect(s)) Log.e(TAG, "PROTECT FAILED tcp " + key);
                s.connect(new InetSocketAddress(InetAddress.getByAddress(dstIp), dport), 8000);
                s.setTcpNoDelay(true);
                f.tcp = s;
            } catch (Exception e) {
                Log.e(TAG, "upstream connect failed " + key + " " + e);
                writePkt(tcpPkt(dstIp, srcIp, dport, sport, 0, seq + 1, 0x04, null, v6));
                return;
            }
            synchronized (flows) { flows.put(key, f); }
            Log.i(TAG, "FLOW " + key);
            final byte[] sIp = dstIp, dIp = srcIp;
            final int sP = dport, dP = sport;
            final boolean fv6 = v6;
            f.up = new Thread(new Runnable() {
                public void run() { upstreamTcp(f, sIp, dIp, sP, dP, fv6); }
            }, "up-" + key);
            f.up.setDaemon(true);
            f.up.start();
            writePkt(tcpPkt(sIp, dIp, sP, dP, f.ourIsn, f.gameSeq, 0x12, null, v6));
            return;
        }

        Flow f;
        synchronized (flows) { f = flows.get(key); }
        if (f == null) return;

        if (dataLen > 0) {
            if (seq != f.gameSeq) {
                writePkt(tcpPkt(dstIp, srcIp, dport, sport, f.ourSeq, f.gameSeq, 0x10, null, v6));
                return;
            }
            byte[] data = Arrays.copyOfRange(buf, dataOff, n);
            f.gameSeq = seq + dataLen;
            if (f.scan.size() < MAXBUF) f.scan.write(data);
            String tok = findToken(data);
            if (tok == null && f.scan.size() > 0) tok = findToken(f.scan.toByteArray());
            if (tok != null) {
                saveToken(tok);
                try { // dump the whole upstream stream around the auth for protocol study
                    File dir = getExternalFilesDir(null);
                    if (dir == null) dir = getFilesDir();
                    FileOutputStream o = new FileOutputStream(new File(dir, "token-stream.bin"));
                    o.write(f.scan.toByteArray());
                    o.close();
                } catch (Exception ignored) {}
                Log.i(TAG, "TOKENFLOW " + key + " scanlen=" + f.scan.size());
            }
            if (contains(data, (byte) 0xE6) || contains(data, (byte) 0xDD)) dumpChunk(key, data);
            try {
                f.tcp.getOutputStream().write(data);
            } catch (IOException e) {
                closeFlow(key, f);
                writePkt(tcpPkt(dstIp, srcIp, dport, sport, f.ourSeq, f.gameSeq, 0x04, null, v6));
                return;
            }
            writePkt(tcpPkt(dstIp, srcIp, dport, sport, f.ourSeq, f.gameSeq, 0x10, null, v6));
        } else if ((flags & 0x01) != 0) {
            f.gameSeq = seq + 1;
            writePkt(tcpPkt(dstIp, srcIp, dport, sport, f.ourSeq, f.gameSeq, 0x11, null, v6));
            closeFlow(key, f);
        } else if ((flags & 0x04) != 0) {
            closeFlow(key, f);
        }
    }

    private void upstreamTcp(final Flow f, final byte[] sIp, final byte[] dIp, final int sP, final int dP, final boolean v6) {
        byte[] buf = new byte[8192];
        try {
            InputStream in = f.tcp.getInputStream();
            while (running) {
                int n = in.read(buf);
                if (n < 0) break;
                int off = 0;
                while (off < n) {
                    int chunk = Math.min(1400, n - off);
                    byte[] payload = Arrays.copyOfRange(buf, off, off + chunk);
                    writePkt(tcpPkt(sIp, dIp, sP, dP, f.ourSeq, f.gameSeq, 0x18, payload, v6));
                    f.ourSeq += chunk;
                    off += chunk;
                }
            }
        } catch (Exception e) {
            // fall through
        }
        try { writePkt(tcpPkt(sIp, dIp, sP, dP, f.ourSeq, f.gameSeq, 0x11, null, v6)); } catch (Exception ignored) {}
        closeFlow(f.label, f);
    }

    private void closeFlow(String key, Flow f) {
        synchronized (flows) {
            if (flows.get(key) == f) flows.remove(key);
        }
        try { if (f.tcp != null) f.tcp.close(); } catch (IOException ignored) {}
        try { if (f.udpSock != null) f.udpSock.close(); } catch (Exception ignored) {}
    }

    // ---------------- UDP ----------------

    private void handleUdp(byte[] buf, int u, int n, byte[] srcIp, byte[] dstIp, boolean v6) throws IOException {
        if (n < u + 8) return;
        int sport = be16(buf, u);
        int dport = be16(buf, u + 2);
        int ulen = be16(buf, u + 4);
        int payloadLen = Math.min(ulen - 8, n - u - 8);
        if (payloadLen < 0) return;
        final byte[] payload = Arrays.copyOfRange(buf, u + 8, u + 8 + payloadLen);
        String key = "u" + ipStr(srcIp) + ":" + sport + ">" + ipStr(dstIp) + ":" + dport;

        Flow f;
        synchronized (flows) { f = flows.get(key); }
        if (f == null) {
            final Flow nf = new Flow();
            nf.udp = true;
            nf.label = key;
            try {
                DatagramSocket ds = new DatagramSocket(null);
                ds.bind(new InetSocketAddress(0)); // fd exists before protect
                if (!protect(ds)) Log.e(TAG, "PROTECT FAILED udp " + key);
                nf.udpSock = ds;
            } catch (Exception e) {
                Log.e(TAG, "udp socket failed " + key + " " + e);
                return;
            }
            synchronized (flows) { flows.put(key, nf); }
            f = nf;
            Log.i(TAG, "FLOW " + key);
            final byte[] sIp = dstIp, dIp = srcIp;
            final int sP = dport, dP = sport;
            final boolean fv6 = v6;
            f.up = new Thread(new Runnable() {
                public void run() { upstreamUdp(nf, sIp, dIp, sP, dP, fv6); }
            }, "upu-" + key);
            f.up.setDaemon(true);
            f.up.start();
        }
        try {
            DatagramPacket p = new DatagramPacket(payload, payload.length,
                    InetAddress.getByAddress(dstIp), dport);
            f.udpSock.send(p);
            // scan UDP payloads too: Photon realtime often rides UDP
            String tok = findToken(payload);
            if (tok != null) saveToken(tok);
            if (contains(payload, (byte) 0xE6) || contains(payload, (byte) 0xDD)) dumpChunk(key, payload);
        } catch (Exception e) {
            closeFlow(key, f);
        }
    }

    private void upstreamUdp(final Flow f, final byte[] sIp, final byte[] dIp, final int sP, final int dP, final boolean v6) {
        byte[] buf = new byte[65507];
        try {
            while (running) {
                DatagramPacket p = new DatagramPacket(buf, buf.length);
                f.udpSock.receive(p);
                byte[] payload = Arrays.copyOfRange(p.getData(), p.getOffset(), p.getOffset() + p.getLength());
                writePkt(udpPkt(sIp, dIp, sP, dP, payload, v6));
            }
        } catch (Exception e) {
            // socket closed
        }
        closeFlow(f.label, f);
    }

    // ---------------- socks5 ----------------

    private static byte[] readFully(InputStream in, int n) throws IOException {
        byte[] b = new byte[n];
        int o = 0;
        while (o < n) {
            int r = in.read(b, o, n - o);
            if (r < 0) throw new IOException("eof");
            o += r;
        }
        return b;
    }

    /** SOCKS5 CONNECT through the local proxy; false = caller falls back to direct */
    private static boolean socks5Connect(Socket s, byte[] ip, int port) {
        try {
            InputStream in = s.getInputStream();
            java.io.OutputStream out = s.getOutputStream();
            out.write(new byte[] { 5, 1, 0 });
            out.flush();
            byte[] r = readFully(in, 2);
            if ((r[0] & 0xFF) != 5 || (r[1] & 0xFF) != 0) return false;
            byte[] req;
            if (ip.length == 16) {
                req = new byte[22];
                req[3] = 4;
                System.arraycopy(ip, 0, req, 4, 16);
                putBe16(req, 20, port);
            } else {
                req = new byte[10];
                req[3] = 1;
                System.arraycopy(ip, 0, req, 4, 4);
                putBe16(req, 8, port);
            }
            req[0] = 5; req[1] = 1; req[2] = 0;
            out.write(req);
            out.flush();
            byte[] h = readFully(in, 4);
            if ((h[1] & 0xFF) != 0) return false;
            int atyp = h[3] & 0xFF;
            if (atyp == 1) readFully(in, 4 + 2);
            else if (atyp == 4) readFully(in, 16 + 2);
            else if (atyp == 3) {
                byte[] l = readFully(in, 1);
                readFully(in, (l[0] & 0xFF) + 2);
            } else return false;
            return true;
        } catch (Exception e) {
            Log.e(TAG, "socks5 failed: " + e);
            return false;
        }
    }

    // ---------------- packet crafting ----------------

    private synchronized void writePkt(byte[] p) throws IOException {
        if (tunOut != null) tunOut.write(p);
    }

    private synchronized int nextId() { return (ipId++) & 0xFFFF; }

    private byte[] tcpPkt(byte[] sIp, byte[] dIp, int sP, int dP, long seq, long ack, int flags, byte[] payload, boolean v6) {
        int dlen = payload == null ? 0 : payload.length;
        int ipLen = v6 ? 40 : 20;
        int total = ipLen + 20 + dlen;
        byte[] p = new byte[total];
        if (v6) {
            p[0] = 0x60;
            putBe16(p, 4, 20 + dlen);       // payload length
            p[6] = 6;                        // next header TCP
            p[7] = 64;                       // hop limit
            System.arraycopy(sIp, 0, p, 8, 16);
            System.arraycopy(dIp, 0, p, 24, 16);
        } else {
            p[0] = 0x45;
            putBe16(p, 2, total);
            putBe16(p, 4, nextId());
            p[6] = 0x40; p[7] = 0;
            p[8] = 64; p[9] = 6;
            System.arraycopy(sIp, 0, p, 12, 4);
            System.arraycopy(dIp, 0, p, 16, 4);
            putBe16(p, 10, ipCsum(p, 20));
        }
        int t = ipLen;
        putBe16(p, t, sP);
        putBe16(p, t + 2, dP);
        putBe32(p, t + 4, seq);
        putBe32(p, t + 8, ack);
        p[t + 12] = 0x50;
        p[t + 13] = (byte) flags;
        putBe16(p, t + 14, 65535);
        if (dlen > 0) System.arraycopy(payload, 0, p, t + 20, dlen);
        putBe16(p, t + 16, l4Csum(p, sIp, dIp, ipLen, 20 + dlen, 6, v6));
        return p;
    }

    private byte[] udpPkt(byte[] sIp, byte[] dIp, int sP, int dP, byte[] payload, boolean v6) {
        int dlen = payload.length;
        int ipLen = v6 ? 40 : 20;
        int total = ipLen + 8 + dlen;
        byte[] p = new byte[total];
        if (v6) {
            p[0] = 0x60;
            putBe16(p, 4, 8 + dlen);
            p[6] = 17;
            p[7] = 64;
            System.arraycopy(sIp, 0, p, 8, 16);
            System.arraycopy(dIp, 0, p, 24, 16);
        } else {
            p[0] = 0x45;
            putBe16(p, 2, total);
            putBe16(p, 4, nextId());
            p[6] = 0x40; p[7] = 0;
            p[8] = 64; p[9] = 17;
            System.arraycopy(sIp, 0, p, 12, 4);
            System.arraycopy(dIp, 0, p, 16, 4);
            putBe16(p, 10, ipCsum(p, 20));
        }
        int u = ipLen;
        putBe16(p, u, sP);
        putBe16(p, u + 2, dP);
        putBe16(p, u + 4, 8 + dlen);
        putBe16(p, u + 6, 0);
        System.arraycopy(payload, 0, p, u + 8, dlen);
        int c = l4Csum(p, sIp, dIp, ipLen, 8 + dlen, 17, v6);
        if (v6 && c == 0) c = 0xFFFF;
        putBe16(p, u + 6, c);
        return p;
    }

    // ---------------- checksums ----------------

    private static int ipCsum(byte[] hdr, int len) {
        long s = 0;
        int i = 0;
        while (len > 1) {
            s += ((hdr[i] & 0xFF) << 8) | (hdr[i + 1] & 0xFF);
            i += 2; len -= 2;
        }
        if (len > 0) s += (hdr[i] & 0xFF) << 8;
        while ((s >> 16) != 0) s = (s & 0xFFFF) + (s >> 16);
        return (int) (~s & 0xFFFF);
    }

    /** transport checksum over p[ipOff .. ipOff+l4len) with pseudo header */
    private static int l4Csum(byte[] p, byte[] sIp, byte[] dIp, int ipOff, int l4len, int proto, boolean v6) {
        long s = 0;
        if (v6) {
            for (int i = 0; i < 16; i += 2) {
                s += ((sIp[i] & 0xFF) << 8) | (sIp[i + 1] & 0xFF);
                s += ((dIp[i] & 0xFF) << 8) | (dIp[i + 1] & 0xFF);
            }
        } else {
            s += ((sIp[0] & 0xFF) << 8) | (sIp[1] & 0xFF);
            s += ((sIp[2] & 0xFF) << 8) | (sIp[3] & 0xFF);
            s += ((dIp[0] & 0xFF) << 8) | (dIp[1] & 0xFF);
            s += ((dIp[2] & 0xFF) << 8) | (dIp[3] & 0xFF);
        }
        s += proto;
        s += l4len;
        int i = ipOff;
        int len = l4len;
        while (len > 1) {
            s += ((p[i] & 0xFF) << 8) | (p[i + 1] & 0xFF);
            i += 2; len -= 2;
        }
        if (len > 0) s += (p[i] & 0xFF) << 8;
        while ((s >> 16) != 0) s = (s & 0xFFFF) + (s >> 16);
        return (int) (~s & 0xFFFF);
    }

    // ---------------- token scanning ----------------

    private static String findToken(byte[] b) {
        int n = b.length;
        // build-495984 photon token: string (0x07) of 516/556 base64 chars, e.g. the
        // "Content-Length: 519" HTTP-init body (07 84 04 + token) or a table value
        for (int i = 0; i + 3 < n; i++) {
            if ((b[i] & 0xFF) != 0x07) continue;
            int p = i + 1, slen = 0, sh = 0; boolean more = true;
            while (p < n && more) {
                int v = b[p] & 0xFF; p++;
                slen |= (v & 0x7F) << sh; sh += 7;
                if ((v & 0x80) == 0) more = false;
            }
            if ((slen == 516 || slen == 556) && p + slen <= n) {
                String s = asciiIfClean(b, p, slen);
                if (s != null && s.matches("[A-Za-z0-9+/=]+")) return s;
            }
        }
        for (int i = 0; i + 3 < n; i++) {
            if ((b[i] & 0xFF) == 0xDD && (b[i + 1] & 0xFF) == 0x07) {
                int p = i + 2;
                int slen = 0, sh = 0;
                boolean more = true;
                while (p < n && more) {
                    int v = b[p] & 0xFF; p++;
                    slen |= (v & 0x7F) << sh;
                    sh += 7;
                    if ((v & 0x80) == 0) more = false;
                }
                if (slen >= 400 && slen < 8000 && p + slen <= n) { // short strings (e.g. 49-char sign-in ticket) are not the photon token
                    String s = asciiIfClean(b, p, slen);
                    if (s != null) return s;
                }
            }
        }
        int best = 0, bestLen = 0, cur = -1, curLen = 0;
        for (int i = 0; i < n; i++) {
            int c = b[i] & 0xFF;
            if (c >= 0x21 && c <= 0x7E) {
                if (cur < 0) cur = i;
                curLen++;
                if (curLen > bestLen) { bestLen = curLen; best = cur; }
            } else {
                cur = -1; curLen = 0;
            }
        }
        if (bestLen >= 40) return new String(b, best, bestLen);
        return null;
    }

    private static String asciiIfClean(byte[] b, int off, int len) {
        for (int i = 0; i < len; i++) {
            int c = b[off + i] & 0xFF;
            if (c < 0x20 || c > 0x7E) return null;
        }
        return new String(b, off, len);
    }

    private String savedToken = null;

    private synchronized void saveToken(String tok) {
        if (tok == null || tok.equals(savedToken)) return;
        savedToken = tok;
        Log.i(TAG, "TOKEN " + tok);
        try {
            File dir = getExternalFilesDir(null);
            if (dir == null) dir = getFilesDir();
            File f = new File(dir, "token.txt");
            FileWriter w = new FileWriter(f);
            w.write(tok);
            w.write("\n");
            w.close();
            Log.i(TAG, "TOKEN SAVED len=" + tok.length() + " -> " + f.getAbsolutePath());
        } catch (Exception e) {
            Log.e(TAG, "token write failed", e);
        }
    }

    private void dumpChunk(String key, byte[] data) {
        Log.i(TAG, "AUTHFRAME " + key + " n=" + data.length);
        try {
            File dir = getExternalFilesDir(null);
            if (dir == null) dir = getFilesDir();
            FileOutputStream o = new FileOutputStream(new File(dir, "auth-frames.bin"), true);
            byte[] hdr = new byte[8];
            putBe32(hdr, 0, key.length());
            putBe32(hdr, 4, data.length);
            o.write(hdr);
            o.write(key.getBytes());
            o.write(data);
            o.close();
        } catch (Exception ignored) {}
    }

    // ---------------- bytes ----------------

    private static boolean contains(byte[] b, byte v) {
        for (int i = 0; i < b.length; i++) if (b[i] == v) return true;
        return false;
    }

    private static int be16(byte[] b, int o) {
        return ((b[o] & 0xFF) << 8) | (b[o + 1] & 0xFF);
    }

    private static long be32(byte[] b, int o) {
        return ((long) (b[o] & 0xFF) << 24) | ((long) (b[o + 1] & 0xFF) << 16)
                | ((long) (b[o + 2] & 0xFF) << 8) | (b[o + 3] & 0xFF);
    }

    private static void putBe16(byte[] b, int o, int v) {
        b[o] = (byte) (v >> 8);
        b[o + 1] = (byte) v;
    }

    private static void putBe32(byte[] b, int o, long v) {
        b[o] = (byte) (v >> 24);
        b[o + 1] = (byte) (v >> 16);
        b[o + 2] = (byte) (v >> 8);
        b[o + 3] = (byte) v;
    }

    private static String ipStr(byte[] ip) {
        if (ip.length == 16) {
            StringBuilder sb = new StringBuilder();
            for (int i = 0; i < 16; i += 2) {
                if (i > 0) sb.append(':');
                sb.append(Integer.toHexString(((ip[i] & 0xFF) << 8) | (ip[i + 1] & 0xFF)));
            }
            return sb.toString();
        }
        return (ip[0] & 0xFF) + "." + (ip[1] & 0xFF) + "." + (ip[2] & 0xFF) + "." + (ip[3] & 0xFF);
    }
}
