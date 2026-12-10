"""Tap through Meta's UnOfficialApp launch dialog: dump UI, find the positive
button by label, tap its center. Prints what it tapped (or the dump head)."""
import re
import subprocess


def sh(*a):
    return subprocess.run(["adb", "shell", *a], capture_output=True, text=True).stdout


def main() -> None:
    sh("uiautomator", "dump", "/sdcard/ui.xml")
    xml = sh("cat", "/sdcard/ui.xml")
    print("ui bytes", len(xml))
    labels = ("continue", "open", "ok", "launch", "run", "start", "proceed",
              "got it", "understand", "запустить", "продолжить", "открыть",
              "ок", "понятно", "далее", "без отслеживания", "resume",
              "unofficial", "неофициальн")
    best = None
    btns = re.findall(
        r'class="android\.widget\.Button"[^>]*?text="([^"]*)"[^>]*?'
        r'resource-id="([^"]*)"[^>]*?bounds="\[(\d+),(\d+)\]\[(\d+),(\d+)\]"',
        xml)
    if not btns:
        btns = re.findall(
            r'text="([^"]*)"[^>]*?class="android\.widget\.Button"[^>]*?'
            r'bounds="\[(\d+),(\d+)\]\[(\d+),(\d+)\]"', xml)
        btns = [(t, "", a, b, c, d) for (t, a, b, c, d) in btns]
    print("buttons:", [(b[0][:40], b[1], b[2], b[3], b[4], b[5]) for b in btns])
    pos_words = ("continue", "open", "ok", "launch", "run", "start", "proceed",
                 "resume", "запустить", "продолжить", "открыть", "ок",
                 "понятно", "далее", "без отслеживания", "играть")
    for t, rid, x1, y1, x2, y2 in btns:
        if any(w in t.strip().lower() for w in pos_words):
            best = (t, int(x1), int(y1), int(x2), int(y2))
            break
    if not best and btns:
        # prefer resource-id button1, else rightmost button
        b1 = [b for b in btns if b[1].endswith("button1")]
        pick = b1[0] if b1 else sorted(btns, key=lambda b: int(b[4]))[-1]
        best = (pick[0], int(pick[2]), int(pick[3]), int(pick[4]), int(pick[5]))
    if best:
            break
    if not best:
        # AlertDialog positive button: resource-id android:id/button1
        m = re.search(r'resource-id="android:id/button1"[^>]*'
                      r'bounds="\[(\d+),(\d+)\]\[(\d+),(\d+)\]"', xml)
        if m:
            best = ("button1", int(m.group(1)), int(m.group(2)),
                    int(m.group(3)), int(m.group(4)))
    if not best:
        # any clickable node with a non-empty text (last resort: lowest one)
        cands = re.findall(r'text="([^"]+)"[^>]*clickable="true"[^>]*'
                           r'bounds="\[(\d+),(\d+)\]\[(\d+),(\d+)\]"', xml)
        if cands:
            name, x1, y1, x2, y2 = cands[-1]
            best = (name, int(x1), int(y1), int(x2), int(y2))
    if best:
        name, x1, y1, x2, y2 = best
        x, y = (x1 + x2) // 2, (y1 + y2) // 2
        print("tap button %r at %d %d" % (name, x, y))
        sh("input", "tap", str(x), str(y))
    else:
        print("no known button; dump:")
        print(xml[:3500])


if __name__ == "__main__":
    main()
