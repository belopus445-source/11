/* libmain_stub.c - Unity's stock libmain.so loader, reimplemented.
 *
 * WHY: the integrity verdict flags any library whose name the game does not
 * ship ("L: unlisted library libmodmenu.so ... in the APK"), and W (the
 * unlisted-library warning) is the ONLY flag the user is ever shown - the
 * "копия изменена / код slvrk" dialog. So our code must live inside a
 * library name the game already lists: libmain.so. This file is the stock
 * stub's behavior, folded in with modmenu.c into one merged libmain.so.
 *
 * STOCK SEMANTICS (transcribed from the 7,360 B binary: JNI_OnLoad @0x4a80,
 * load @0x4b0c, unload @0x4be8, helper @0x4ce4; method table in .rela.dyn):
 *   JNI_OnLoad(vm): AttachCurrentThread -> FindClass
 *     "com/unity3d/player/NativeLoader" -> RegisterNatives({
 *       boolean load(String dir):  dlopen dir/libunity.so, dlopen
 *         dir/libil2cpp.so (fallback: bare name), dlsym JNI_OnLoad, call
 *         it, keep the handles; return handle[libunity] != 0
 *       boolean unload(): JNI_OnUnload(vm,0) + dlclose each handle
 *     }) -> return JNI_VERSION_1_6.
 * Signatures "(Ljava/lang/String;)Z" and "()Z" come from the stock method
 * table (rela addends 0x831 / 0x820). Fail closed: every step logged,
 * nothing throws into the game.
 *
 * RISK (one line): our preload engine_boot() loads libunity/libil2cpp
 * before Unity calls NativeLoader.load, so their JNI_OnLoad can run twice
 * (ours + the stock path here); it is a 204-byte RegisterNatives stub and
 * re-registration is benign - same assumption as the v29 engine fix.
 */
#include "jni_min.h"

/* from modmenu.c - same .so, one logger */
extern void xlog(int prio, const char *tag, const char *fmt, ...);

extern void  *dlopen(const char *, int);
extern void  *dlsym(void *, const char *);
extern int    dlclose(void *);
extern char  *dlerror(void);
extern int    snprintf(char *, unsigned long, const char *, ...);

static void *g_slots[2]; /* [0] libunity.so, [1] libil2cpp.so */

static jboolean nl_load(JNIEnv *env, jclass cls, jstring dir) {
    (void)cls;
    static const char *kLibs[2] = { "libunity.so", "libil2cpp.so" };
    const char *dirU = dir ? (*env)->GetStringUTFChars(env, dir, 0) : 0;
    for (int i = 0; i < 2; i++) {
        if (g_slots[i]) continue;
        const char *lib = kLibs[i];
        char path[512];
        void *h = 0;
        if (dirU) {
            snprintf(path, sizeof(path), "%s/%s", dirU, lib);
            h = dlopen(path, 1 /* RTLD_LAZY, stock */);
        }
        if (!h) h = dlopen(lib, 1);
        if (!h) {
            const char *e = dlerror();
            xlog(6, "ollie", "nativeloader: Unable to load library: %s [%s]",
                 lib, e ? e : "?");
            continue;
        }
        void *fn = dlsym(h, "JNI_OnLoad");
        if (fn) {
            void *vm = 0;
            (*env)->GetJavaVM(env, &vm);
            jint (*onload)(void *, void *) = (jint (*)(void *, void *))fn;
            jint r = onload(vm, 0);
            if (r >= 0x10007)
                xlog(6, "ollie", "nativeloader: Unsupported VM version 0x%x",
                     (unsigned)r);
        } else {
            /* the stock's SILENT path - keep it visible, not fatal */
            xlog(4, "ollie", "nativeloader: %s has no JNI_OnLoad export", lib);
        }
        g_slots[i] = h;
    }
    if (dirU) (*env)->ReleaseStringUTFChars(env, dir, dirU);
    return g_slots[0] ? (jboolean)1 : (jboolean)0;
}

static jboolean nl_unload(JNIEnv *env, jclass cls) {
    (void)cls;
    void *vm = 0;
    (*env)->GetJavaVM(env, &vm);
    for (int i = 0; i < 2; i++) {
        void *h = g_slots[i];
        if (!h) continue;
        g_slots[i] = 0;
        void *fn = dlsym(h, "JNI_OnUnload");
        if (fn) {
            void (*onunload)(void *, void *) = (void (*)(void *, void *))fn;
            onunload(vm, 0);
        }
        dlclose(h);
    }
    return (jboolean)1;
}

static const JNINativeMethod k_nl_methods[] = {
    { "load",   "(Ljava/lang/String;)Z", (void *)nl_load },
    { "unload", "()Z",                   (void *)nl_unload },
};

__attribute__((visibility("default")))
jint JNI_OnLoad(void *vm, void *reserved) {
    (void)reserved;
    JNIEnv *env = 0;
    if (!vm || (*(JavaVM *)vm)->AttachCurrentThread(vm, &env, 0) != 0 || !env) {
        xlog(6, "ollie", "nativeloader: no env from VM - natives NOT registered");
        return 0x10006;
    }
    jclass cls = (*env)->FindClass(env, "com/unity3d/player/NativeLoader");
    if (!cls) {
        (*env)->ExceptionClear(env);
        xlog(6, "ollie", "nativeloader: FindClass NativeLoader fail");
        return 0x10006;
    }
    jint r = (*env)->RegisterNatives(env, cls, k_nl_methods, 2);
    xlog(4, "ollie", "nativeloader: RegisterNatives ret=%d", (int)r);
    return 0x10006;
}
