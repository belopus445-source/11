/* generated for build 487427 (ticket-dump mission) - no current feature
   rows are checked in. An empty registry is intentional: stale indices must
   never be called on a new game build. Run tools/gen_wiring.py with the
   current dump and APK to populate this file. */
#ifndef WIRING_H
#define WIRING_H

enum { WIRE_VOID = 0, WIRE_F32 = 1 };

typedef struct WireTarget {
    const char *name;
    int idx;
    int kind;
    unsigned long rva;
} WireTarget;

/* runtime-filled method table (link-time VA; add il2cpp base) */
#define WIRE_ARRAY_VA 0x65e0548UL
#define WIRE_ARRAY_LEN 181670

static const WireTarget wire_targets[1] = { { 0, 0, 0, 0 } };

#endif
