/* jni_min.h - minimal JNI ABI for modmenu.c (no system headers).
 *
 * The JNINativeInterface layout is fixed by the JNI spec since 1998.
 * Named members sit at their spec indices; `pad` arrays keep offsets exact.
 * Verify tooling: tools/mkdex.py + patch_apk.py self-check, and the runtime
 * call sites only touch the typed members below.
 */
#ifndef JNI_MIN_H
#define JNI_MIN_H

typedef int    jint;
typedef float  jfloat;
typedef unsigned char jboolean;
typedef void  *jobject;
typedef void  *jclass;
typedef void  *jstring;
typedef void  *jmethodID;
typedef void  *jfieldID;
typedef void  *jarray;
typedef void  *jobjectArray;

typedef struct JNINativeMethod {
    const char *name;
    const char *signature;
    void *fnPtr;
} JNINativeMethod;

typedef struct JNINativeInterface {
    void *reserved0, *reserved1, *reserved2, *reserved3;   /* 0..3 */
    void *pad_4_5[2];                                      /* 4 GetVersion, 5 DefineClass */
    jclass (*FindClass)(void *env, const char *name);      /* 6 */
    void *pad_7_14[8];                                     /* 7..14 */
    jobject (*ExceptionOccurred)(void *env);               /* 15 */
    void *pad16;                                           /* 16 ExceptionDescribe */
    void (*ExceptionClear)(void *env);                     /* 17 */
    void *pad_18_27[10];                                   /* 18..27 */
    jobject (*NewObject)(void *env, jclass, jmethodID, ...); /* 28 */
    void *pad_29_30[2];                                    /* 29,30 */
    jclass (*GetObjectClass)(void *env, jobject);          /* 31 */
    void *pad32;                                           /* 32 */
    jmethodID (*GetMethodID)(void *env, jclass, const char *, const char *); /* 33 */
    jobject (*CallObjectMethod)(void *env, jobject, jmethodID, ...); /* 34 */
    void *pad_35_60[26];                                   /* 35..60 */
    void (*CallVoidMethod)(void *env, jobject, jmethodID, ...); /* 61 */
    void *pad_62_93[32];                                   /* 62..93 */
    jfieldID (*GetFieldID)(void *env, jclass, const char *, const char *); /* 94 */
    jobject (*GetObjectField)(void *env, jobject, jfieldID); /* 95 */
    void *pad_96_112[17];                                  /* 96..112 */
    jmethodID (*GetStaticMethodID)(void *env, jclass, const char *, const char *); /* 113 */
    jobject (*CallStaticObjectMethod)(void *env, jclass, jmethodID, ...); /* 114 */
    void *pad_115_140[26];                                 /* 115..140 */
    void (*CallStaticVoidMethod)(void *env, jclass, jmethodID, ...); /* 141 */
    void *pad_142_166[25];                                 /* 142..166 */
    jstring (*NewStringUTF)(void *env, const char *);      /* 167 */
    void *pad168;                                          /* 168 GetStringUTFLength */
    const char *(*GetStringUTFChars)(void *env, jstring, void *); /* 169 */
    void (*ReleaseStringUTFChars)(void *env, jstring, const char *); /* 170 */
    jint (*GetArrayLength)(void *env, jarray);             /* 171 */
    void *pad172;                                          /* 172 NewObjectArray */
    jobject (*GetObjectArrayElement)(void *env, jobjectArray, jint); /* 173 */
    void *pad_174_214[41];                                 /* 174..214 */
    jint (*RegisterNatives)(void *env, jclass, const JNINativeMethod *, jint); /* 215 */
    void *pad_216_218[3];                                  /* 216..218 */
    jint (*GetJavaVM)(void *env, void **vm);               /* 219 */
    void *pad_220_240[21];                                 /* 220..240 */
} JNINativeInterface;

typedef const struct JNINativeInterface *JNIEnv;

typedef struct JNIInvokeInterface {
    void *reserved0, *reserved1, *reserved2;               /* 0..2 */
    void *DestroyJavaVM;                                   /* 3 */
    jint (*AttachCurrentThread)(void *vm, JNIEnv **penv, void *args); /* 4 */
    void *pad5;                                            /* 5 DetachCurrentThread */
    void *pad6;                                            /* 6 GetEnv */
    void *pad7;                                            /* 7 AttachCurrentThreadAsDaemon */
} JNIInvokeInterface;

typedef const struct JNIInvokeInterface *JavaVM;

#endif /* JNI_MIN_H */
