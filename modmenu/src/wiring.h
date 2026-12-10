/* generated for build 487427 (ticket-dump mission) - wire cheats disabled:
   stale 476774 method indices must never be called on the new game. */
#ifndef WIRING_H
#define WIRING_H

enum { WIRE_VOID = 0, WIRE_F32 = 1 };

typedef struct WireTarget {
    const char *name;
    int idx;
    int kind;
} WireTarget;

/* runtime-filled method table (link-time VA; add il2cpp base) */
#define WIRE_ARRAY_VA 0x65e0548UL
#define WIRE_ARRAY_LEN 181670

static const WireTarget wire_targets[1] = { { 0, 0, 0 } };

#endif
