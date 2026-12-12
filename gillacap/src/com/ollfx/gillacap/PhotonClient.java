package com.ollfx.gillacap;

import java.io.ByteArrayOutputStream;
import java.io.InputStream;
import java.io.OutputStream;
import java.net.InetSocketAddress;
import java.net.Socket;
import java.nio.charset.StandardCharsets;
import java.util.ArrayList;
import java.util.LinkedHashMap;
import java.util.List;
import java.util.Map;

/**
 * Minimal Photon load-balancing client: init + auth + lobby stats + join +
 * game list. Ported from tools/gilla-servers.c (the proven PC client).
 */
public class PhotonClient {

    // ops
    static final int OP_GETGAMELIST = 0xD9, OP_LOBBYSTATS = 0xDD,
            OP_JOINLOBBY = 0xE5, OP_LEAVELOBBY = 0xE4, OP_AUTH = 0xE6;
    // param keys
    static final int PK_APPID = 0xE0, PK_APPVERSION = 0xDC, PK_REGION = 0xD2,
            PK_LOBBYNAME = 0xD5, PK_LOBBYTYPE = 0xD4, PK_LOBBYSTATS = 0xD3,
            PK_TOKEN = 0xDD, PK_ADDRESS = 0xE6, PK_CLIENTAUTHTYPE = 0xD9,
            PK_GAMELIST = 0xDE,
            PK_MAXPLAYERS = 0xFF, PK_ISOPEN = 0xFD, PK_ISVISIBLE = 0xFE,
            PK_PLAYERCOUNT = 0xFC, PK_REMOVED = 0xFB;
    // cmds
    static final int CMD_INIT = 0, CMD_INITRESP = 1, CMD_OP = 2, CMD_OPRESP = 3, CMD_EVENT = 4;

    public static class Room {
        public String name = "", kind = "";
        public int players = 0, maxplayers = 0;
        public boolean open = true, visible = true, removed = false;
    }

    /** lets the caller protect() sockets when our VPN is up */
    public interface Protector { boolean protect(Socket s); }

    // ---------------- writer ----------------
    static class W extends ByteArrayOutputStream {
        void u8(int v) { write(v & 0xFF); }
        void be32(int v) { u8(v >>> 24); u8(v >>> 16); u8(v >>> 8); u8(v); }
        void raw(byte[] b) { write(b, 0, b.length); }
        void cuint(long v) {
            while (v >= 0x80) { u8((int) ((v & 0x7F) | 0x80)); v >>>= 7; }
            u8((int) v);
        }
        void str(String s) {
            byte[] b = s.getBytes(StandardCharsets.UTF_8);
            u8(0x07); cuint(b.length); raw(b);
        }
        void typeByte(int v) {
            if (v == 0) u8(34); else { u8(3); u8(v); }
        }
        void typeBool(boolean b) { u8(b ? 28 : 27); }
    }

    /** parameter table: [count][bare key byte][typed value]... (GpBinaryV18 op params) */
    static W table(Map<Object, Object> p) {
        W w = new W();
        w.u8(p.size());
        for (Map.Entry<Object, Object> e : p.entrySet()) {
            Object k = e.getKey();
            if (k instanceof Integer) w.u8(((Integer) k).intValue());
            else {
                byte[] kb = ((String) k).getBytes(StandardCharsets.UTF_8);
                for (byte b : kb) w.u8(b);
            }
            Object v = e.getValue();
            if (v instanceof String) w.str((String) v);
            else if (v instanceof Boolean) w.typeBool(((Boolean) v).booleanValue());
            else if (v instanceof Integer) w.typeByte(((Integer) v).intValue());
            else if (v instanceof byte[]) { byte[] rb = (byte[]) v; w.raw(rb); } // raw value incl. typecode
            else w.typeBool(false);
        }
        return w;
    }

    // ---------------- reader ----------------
    static class R {
        byte[] b; int p, end;
        R(byte[] b, int off, int len) { this.b = b; this.p = off; this.end = off + len; }
        int u8() { return (p < end) ? (b[p++] & 0xFF) : -1; }
        long cuint() {
            long v = 0; int sh = 0;
            while (p < end) {
                int x = b[p++] & 0xFF;
                v |= (long) (x & 0x7F) << sh;
                if ((x & 0x80) == 0) return v;
                sh += 7; if (sh > 28) break;
            }
            return -1;
        }
        byte[] raw(int n) {
            if (n < 0 || end - p < n) return null;
            byte[] r = new byte[n];
            System.arraycopy(b, p, r, 0, n); p += n;
            return r;
        }
    }

    static long unzig(long z) { return (z >>> 1) ^ -(z & 1); }

    /** parse one value; returns Integer/Long/Double/Float/Boolean/String/byte[]/Map/List or null */
    static Object rdValue(R r) {
        int code = r.u8();
        if (code < 0) return null;
        return rdValueCode(r, code);
    }

    static Object rdValueCode(R r, int code) {
        switch (code) {
            case 0: case 8: return null;
            case 27: return Boolean.FALSE;
            case 28: return Boolean.TRUE;
            case 2: { int v = r.u8(); return v > 0; }
            case 3: return (long) r.u8();
            case 34: return 0L;
            case 4: { byte[] x = r.raw(2); return (x == null) ? null : (long) (short) ((x[0] & 0xFF) | ((x[1] & 0xFF) << 8)); }
            case 29: return 0L;
            case 5: { byte[] x = r.raw(4); return (x == null) ? null : (Object) Float.intBitsToFloat(le32(x)); }
            case 32: return 0f;
            case 6: { byte[] x = r.raw(8); return (x == null) ? null : (Object) Double.longBitsToDouble(le64(x)); }
            case 33: return 0d;
            case 7: {
                long n = r.cuint();
                byte[] x = r.raw((int) n);
                return (x == null) ? null : new String(x, StandardCharsets.UTF_8);
            }
            case 9: { long z = r.cuint(); return (int) unzig(z); }
            case 10: { long z = r.cuint(); return unzig(z); }
            case 11: return (long) r.u8();
            case 12: return -(long) r.u8();
            case 13: { byte[] x = r.raw(2); return (x == null) ? null : (long) ((x[0] & 0xFF) | ((x[1] & 0xFF) << 8)); }
            case 14: { byte[] x = r.raw(2); return (x == null) ? null : -(long) ((x[0] & 0xFF) | ((x[1] & 0xFF) << 8)); }
            case 15: return (long) r.u8();
            case 16: return -(long) r.u8();
            case 17: { byte[] x = r.raw(2); return (x == null) ? null : (long) ((x[0] & 0xFF) | ((x[1] & 0xFF) << 8)); }
            case 18: { byte[] x = r.raw(2); return (x == null) ? null : -(long) ((x[0] & 0xFF) | ((x[1] & 0xFF) << 8)); }
            case 30: return 0;
            case 31: return 0L;
            case 20: return rdDict(r);
            case 21: return rdTable(r);
            case 23: {
                long n = r.cuint();
                if (n < 0 || n > 4096) return null;
                List<Object> a = new ArrayList<>();
                for (long i = 0; i < n; i++) a.add(rdValue(r));
                return a;
            }
            case 0x43: {
                long n = r.cuint();
                return r.raw((int) n);
            }
            case 0x47: case 0x49: {
                long n = r.cuint();
                if (n < 0 || n > 4096) return null;
                List<Object> a = new ArrayList<>();
                for (long i = 0; i < n; i++) {
                    if (code == 0x49) { long z = r.cuint(); a.add((int) unzig(z)); }
                    else a.add(rdValue(r));
                }
                return a;
            }
            default: {
                if (code >= 0x80) {
                    long n = r.cuint();
                    return r.raw((int) n);
                }
                if ((code & 0x40) != 0) {
                    long n = r.cuint();
                    if (n < 0 || n > 4096) return null;
                    List<Object> a = new ArrayList<>();
                    for (long i = 0; i < n; i++) a.add(rdValue(r));
                    return a;
                }
                return null;
            }
        }
    }

    static Map<Object, Object> rdTable(R r) {
        long count = r.cuint();
        if (count < 0 || count > 4096) return null;
        Map<Object, Object> m = new LinkedHashMap<>();
        for (long i = 0; i < count; i++) {
            Object k = rdValue(r);
            Object v = rdValue(r);
            if (k != null) m.put(k, v);
        }
        return m;
    }

    static Map<Object, Object> rdDict(R r) {
        int kc = r.u8(), vc = r.u8();
        if (kc < 0 || vc < 0) return null;
        if (vc == 20) { r.u8(); r.u8(); }
        else if (vc == 23) {
            int c; do { c = r.u8(); } while (c == 23);
            if (c == 20) { r.u8(); r.u8(); }
        }
        long count = r.cuint();
        if (count < 0 || count > 4096) return null;
        Map<Object, Object> m = new LinkedHashMap<>();
        for (long i = 0; i < count; i++) {
            Object k = (kc == 0 || kc == 0x40) ? rdValue(r) : rdValueCode(r, kc);
            Object v = (vc == 0 || vc == 0x40) ? rdValue(r) : rdValueCode(r, vc);
            if (k != null) m.put(k, v);
        }
        return m;
    }

    static int le32(byte[] x) { return (x[0] & 0xFF) | ((x[1] & 0xFF) << 8) | ((x[2] & 0xFF) << 16) | ((x[3] & 0xFF) << 24); }
    static long le64(byte[] x) {
        long v = 0;
        for (int i = 7; i >= 0; i--) v = (v << 8) | (x[i] & 0xFF);
        return v;
    }

    // ---------------- connection ----------------
    static class Conn {
        Socket s;
        InputStream in; OutputStream out;
        ByteArrayOutputStream buf = new ByteArrayOutputStream();
        int bufOff = 0;
        long lastSend = 0;

        boolean connect(String host, int port, Protector prot) {
            try {
                s = new Socket();
                s.bind(new InetSocketAddress(0));
                if (prot != null && !prot.protect(s)) return false;
                s.connect(new InetSocketAddress(host, port), 6000);
                s.setTcpNoDelay(true);
                s.setSoTimeout(200);
                in = s.getInputStream();
                out = s.getOutputStream();
                lastSend = System.currentTimeMillis();
                return true;
            } catch (Exception e) {
                close();
                return false;
            }
        }

        void close() {
            try { if (s != null) s.close(); } catch (Exception ignored) {}
            s = null;
        }

        void sendMsg(int cmd, byte[] payload) {
            W w = new W();
            w.u8(0xFB);
            int total = 9 + payload.length;
            w.be32(total);
            w.u8(0); w.u8(1); // channel 0, reliable
            w.u8(0xF3); w.u8(cmd);
            w.raw(payload);
            try {
                out.write(w.toByteArray());
                out.flush();
            } catch (Exception ignored) {}
            lastSend = System.currentTimeMillis();
        }

        void keepalive() {
            W w = new W();
            w.u8(0xF0);
            w.be32((int) (System.currentTimeMillis() & 0x7FFFFFFF));
            try { out.write(w.toByteArray()); out.flush(); } catch (Exception ignored) {}
            lastSend = System.currentTimeMillis();
        }

        /** 1 = got msg, 0 = timeout, -1 = dead */
        int next(int timeoutMs, long deadline, int[] cmdOut, byte[][] payloadOut) {
            for (;;) {
                byte[] have = buf.toByteArray();
                int avail = have.length - bufOff;
                if (avail >= 1) {
                    int b0 = have[bufOff] & 0xFF;
                    if (b0 == 0xFB) {
                        if (avail >= 9) {
                            int total = ((have[bufOff + 1] & 0xFF) << 24) | ((have[bufOff + 2] & 0xFF) << 16)
                                    | ((have[bufOff + 3] & 0xFF) << 8) | (have[bufOff + 4] & 0xFF);
                            if (total < 9 || total > 16 * 1024 * 1024) return -1;
                            if (avail >= total) {
                                if ((have[bufOff + 7] & 0xFF) != 0xF3) return -1;
                                cmdOut[0] = have[bufOff + 8] & 0xFF;
                                byte[] pl = new byte[total - 9];
                                System.arraycopy(have, bufOff + 9, pl, 0, total - 9);
                                payloadOut[0] = pl;
                                bufOff += total;
                                if (bufOff == have.length) { buf.reset(); bufOff = 0; }
                                return 1;
                            }
                        }
                    } else if (b0 == 0xF0) {
                        if (avail >= 5) {
                            bufOff += 5;
                            if (bufOff >= have.length) { buf.reset(); bufOff = 0; }
                            continue;
                        }
                    } else {
                        int i;
                        for (i = 1; i < avail; i++) if ((have[bufOff + i] & 0xFF) == 0xFB) break;
                        bufOff += i;
                        if (bufOff >= have.length) { buf.reset(); bufOff = 0; }
                        continue;
                    }
                }
                if (deadline > 0 && System.currentTimeMillis() >= deadline) return 0;
                if (System.currentTimeMillis() - lastSend > 2000) keepalive();
                int slice = timeoutMs > 200 ? 200 : timeoutMs;
                if (slice <= 0) return 0;
                try {
                    byte[] tmp = new byte[65536];
                    int rd = in.read(tmp);
                    if (rd < 0) return -1;
                    if (rd == 0) continue;
                    buf.write(tmp, 0, rd);
                } catch (java.net.SocketTimeoutException e) {
                    timeoutMs -= slice;
                } catch (Exception e) {
                    return -1;
                }
            }
        }
    }

    // ---------------- protocol ----------------

    static void doInit(Conn c, String appid) {
        W pl = new W();
        pl.u8(1);      // tcp
        pl.u8(8);      // GpBinaryV18
        pl.u8(17);     // sdk id
        pl.u8(0x41);   // sdk 4.1.x.y
        pl.u8(11);
        pl.u8(0); pl.u8(0);
        StringBuilder a32 = new StringBuilder();
        for (int i = 0; i < appid.length() && a32.length() < 32; i++) {
            char ch = appid.charAt(i);
            if (ch != '-') a32.append(ch);
        }
        byte[] ab = a32.toString().getBytes(StandardCharsets.UTF_8);
        pl.raw(ab);
        c.sendMsg(CMD_INIT, pl.toByteArray());
    }

    static byte[] doAuth(String appid, String version, String region, boolean onNs,
                         byte[] rawToken, String textToken) {
        Map<Object, Object> p = new LinkedHashMap<>();
        if (rawToken != null && rawToken.length > 0) {
            p.put(PK_TOKEN, rawToken);
        } else {
            p.put(PK_APPVERSION, version);
            p.put(PK_APPID, appid);
            if (onNs) p.put(PK_REGION, region);
            p.put(PK_LOBBYSTATS, Boolean.TRUE);
            p.put(PK_CLIENTAUTHTYPE, 0);
            if (textToken != null) p.put(PK_TOKEN, textToken);
        }
        W op = new W();
        op.u8(OP_AUTH);
        W t = table(p);
        op.raw(t.toByteArray());
        return op.toByteArray();
    }

    static class OpResp {
        int code = 0, ret = 0;
        String debug = "";
        Map<Object, Object> table = null;
    }

    /** op-level parameter table: [count8][key8][value]... */
    static Map<Object, Object> parseParams(R rd) {
        int count = rd.u8();
        if (count < 0) return null;
        Map<Object, Object> m = new LinkedHashMap<>();
        for (int i = 0; i < count; i++) {
            int k = rd.u8();
            if (k < 0) return m;
            Object v = rdValue(rd);
            m.put((Object) k, v);
        }
        return m;
    }

    static OpResp parseOp(byte[] pl, boolean isResp) {
        OpResp r = new OpResp();
        R rd = new R(pl, 0, pl.length);
        r.code = rd.u8();
        if (isResp) {
            if (rd.end - rd.p >= 2) {
                r.ret = (short) ((rd.b[rd.p] & 0xFF) | ((rd.b[rd.p + 1] & 0xFF) << 8));
                rd.p += 2;
            }
            Object dbg = rdValue(rd);
            if (dbg instanceof String) r.debug = (String) dbg;
        }
        if (rd.p < rd.end) r.table = parseParams(rd);
        return r;
    }

    /** pump until an op response with the wanted code */
    static OpResp pumpOp(Conn c, int want, long waitMs) {
        long deadline = System.currentTimeMillis() + waitMs;
        for (;;) {
            int[] cmd = new int[1];
            byte[][] pl = new byte[1][];
            int rc = c.next(250, deadline, cmd, pl);
            if (rc < 0) return null;
            if (rc == 0) {
                if (System.currentTimeMillis() >= deadline) return null;
                continue;
            }
            if (cmd[0] == CMD_INITRESP) continue;
            if (cmd[0] == CMD_OPRESP) {
                OpResp r = parseOp(pl[0], true);
                if (r.code == want || r.code == OP_AUTH) return r;
            }
        }
    }

    static Map<Object, Object> findMap(Map<Object, Object> m, int key) {
        if (m == null) return null;
        Object v = m.get((Object) key);
        return (v instanceof Map) ? (Map<Object, Object>) v : null;
    }

    static String findStr(Map<Object, Object> m, int key) {
        if (m == null) return null;
        Object v = m.get((Object) key);
        return (v instanceof String) ? (String) v : null;
    }

    static long findNum(Map<Object, Object> m, int key) {
        if (m == null) return 0;
        Object v = m.get((Object) key);
        if (v instanceof Number) return ((Number) v).longValue();
        return 0;
    }

    /** one connect + init + auth round */
    static class Round {
        Conn conn = new Conn();
        byte[] newToken = null;
        String master = null;
        String error = null;
    }

    static Round serverRound(String host, int port, byte[] rawToken, String textToken,
                             String appid, String version, String region, Protector prot) {
        Round rr = new Round();
        if (!rr.conn.connect(host, port, prot)) { rr.error = "connect failed " + host + ":" + port; return rr; }
        doInit(rr.conn, appid);
        rr.conn.sendMsg(CMD_OP, doAuth(appid, version, region, rawToken == null, rawToken, textToken));
        OpResp r = pumpOp(rr.conn, OP_AUTH, 12000);
        if (r == null) { rr.error = "no auth response " + host + ":" + port; rr.conn.close(); return rr; }
        if (r.ret != 0) {
            rr.error = "auth refused (" + r.ret + ") " + r.debug;
            rr.conn.close();
            return rr;
        }
        Object tk = (r.table != null) ? r.table.get((Object) PK_TOKEN) : null;
        if (tk instanceof String) {
            W w = new W();
            w.str((String) tk);
            rr.newToken = w.toByteArray(); // raw value incl. typecode, ready to replay
        } else if (tk instanceof byte[]) {
            rr.newToken = (byte[]) tk;
        }
        rr.master = findStr(r.table, PK_ADDRESS);
        return rr;
    }

    /**
     * Full query: auth -> (master) -> lobby stats -> join lobbies -> rooms.
     * Returns rooms; check {@link #lastError}.
     */
    public static String lastError = "";

    public static List<Room> query(String host, int port, String ticket,
                                   String appid, String version, String region,
                                   Protector prot) {
        lastError = "";
        List<Room> rooms = new ArrayList<>();

        Round r1 = serverRound(host, port, null, ticket, appid, version, region, prot);
        if (r1.error != null) { lastError = r1.error; r1.conn.close(); return rooms; }

        // new cluster: the auth answers with a refreshed token and no PK_ADDRESS;
        // the master is then the same host. Always do the master round with the new token.
        String mh = host; int mp = port;
        if (r1.master != null && r1.master.length() > 0) {
            mh = r1.master;
            int ci = mh.lastIndexOf(':');
            if (ci > 0 && mh.substring(ci + 1).matches("\\d+")) {
                mp = Integer.parseInt(mh.substring(ci + 1));
                mh = mh.substring(0, ci);
            }
        }
        r1.conn.close();
        Round r2 = serverRound(mh, mp, r1.newToken, null, appid, version, region, prot);
        if (r2.error != null) { lastError = r2.error; r2.conn.close(); return rooms; }
        Conn mc = r2.conn;

        try {
            // lobby stats: discover live lobby names
            List<String> lobbies = new ArrayList<>();
            {
                W op = new W();
                op.u8(OP_LOBBYSTATS);
                op.u8(0); // empty param table: all lobbies
                mc.sendMsg(CMD_OP, op.toByteArray());
                OpResp r = pumpOp(mc, OP_LOBBYSTATS, 8000);
                if (r != null && r.ret == 0 && r.table != null) {
                    Object names = r.table.get((Object) PK_LOBBYNAME);
                    if (names instanceof List) {
                        for (Object o : (List<?>) names) if (o instanceof String) lobbies.add((String) o);
                    }
                }
            }
            if (lobbies.isEmpty()) {
                lobbies.add("Gilla70lobby");
                lobbies.add("Gilla70MONSTER-lobby");
                lobbies.add("Gilla70SPLASH-lobby");
                lobbies.add("Gilla70SANDBOX-lobby");
            }

            for (String lob : lobbies) {
                Map<Object, Object> p = new LinkedHashMap<>();
                p.put(PK_LOBBYNAME, lob);
                p.put(PK_LOBBYTYPE, 0);
                W op = new W();
                op.u8(OP_JOINLOBBY);
                op.raw(table(p).toByteArray());
                mc.sendMsg(CMD_OP, op.toByteArray());

                long until = System.currentTimeMillis() + 4000;
                boolean got = false;
                while (System.currentTimeMillis() < until) {
                    int[] cmd = new int[1];
                    byte[][] pl = new byte[1][];
                    int rc = mc.next(250, until, cmd, pl);
                    if (rc < 0) break;
                    if (rc == 0) continue;
                    if (cmd[0] == CMD_EVENT) {
                        OpResp er = parseOp(pl[0], false);
                        if (er.code == 230 || er.code == 229) {
                            collectRooms(er.table, rooms, er.code == 230);
                            got = true;
                            if (er.code == 230 && until > System.currentTimeMillis() + 1500)
                                until = System.currentTimeMillis() + 1500;
                        }
                    }
                    if (got && System.currentTimeMillis() + 500 >= until) break;
                }
                W lo = new W();
                lo.u8(OP_LEAVELOBBY); lo.u8(0);
                mc.sendMsg(CMD_OP, lo.toByteArray());
            }
        } finally {
            mc.close();
        }
        return rooms;
    }

    static void collectRooms(Map<Object, Object> t, List<Room> rooms, boolean full) {
        Map<Object, Object> gl = findMap(t, PK_GAMELIST);
        if (gl == null) return;
        for (Map.Entry<Object, Object> e : gl.entrySet()) {
            if (!(e.getKey() instanceof String)) continue;
            String name = (String) e.getKey();
            Room r = null;
            for (Room x : rooms) if (x.name.equals(name)) { r = x; break; }
            if (r == null) { r = new Room(); r.name = name; rooms.add(r); }
            if (!(e.getValue() instanceof Map)) continue;
            Map<?, ?> props = (Map<?, ?>) e.getValue();
            for (Map.Entry<?, ?> pv : props.entrySet()) {
                Object k = pv.getKey();
                Object v = pv.getValue();
                if (k instanceof Number) {
                    int kk = ((Number) k).intValue();
                    long vv = (v instanceof Number) ? ((Number) v).longValue() : 0;
                    if (kk == PK_MAXPLAYERS) r.maxplayers = (int) vv;
                    else if (kk == PK_PLAYERCOUNT) r.players = (int) vv;
                    else if (kk == PK_ISOPEN) r.open = !(v instanceof Boolean) || ((Boolean) v).booleanValue();
                    else if (kk == PK_ISVISIBLE) r.visible = !(v instanceof Boolean) || ((Boolean) v).booleanValue();
                    else if (kk == PK_REMOVED) r.removed = (v instanceof Boolean) && ((Boolean) v).booleanValue();
                } else if (k instanceof String && "kind".equals(k) && v instanceof String) {
                    r.kind = (String) v;
                }
            }
        }
    }
}
