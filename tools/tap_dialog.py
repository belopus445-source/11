"""Tap through Meta's system dialogs (unofficial-app / tracking / lock):
dump UI, list buttons, tap the positive one (or button1 / rightmost)."""
import re
import subprocess


def sh(*a):
    return subprocess.run(["adb", "shell", *a], capture_output=True, text=True).stdout


def main() -> None:
    sh("uiautomator", "dump", "/sdcard/ui.xml")
    xml = sh("cat", "/sdcard/ui.xml")
    print("ui bytes", len(xml))
    btns = re.findall(
        r'text="([^"]*)"[^>]*?class="([^"]*Button[^"]*)"[^>]*?'
        r'resource-id="([^"]*)"[^>]*?bounds="\[(\d+),(\d+)\]\[(\d+),(\d+)\]"',
        xml)
    if not btns:
        btns = re.findall(
            r'text="([^"]*)"[^>]*?resource-id="([^"]*)"[^>]*?'
            r'class="([^"]*Button[^"]*)"[^>]*?bounds="\[(\d+),(\d+)\]\[(\d+),(\d+)\]"',
            xml)
        btns = [(t, c, r, x1, y1, x2, y2) for (t, r, c, x1, y1, x2, y2) in btns]
    print("buttons:", [(b[0][:48], b[2], b[3], b[4], b[5], b[6]) for b in btns])
    pos_words = ("continue", "open", "ok", "launch", "run", "start", "proceed",
                 "resume", "запустить", "продолжить", "открыть", "ок",
                 "понятно", "далее", "без отслеживания", "играть")
    best = None
    for t, cls, rid, x1, y1, x2, y2 in btns:
        if any(w in t.strip().lower() for w in pos_words):
            best = (t, int(x1), int(y1), int(x2), int(y2))
            break
    if not best and btns:
        b1 = [b for b in btns if b[2].endswith("button1")]
        pick = b1[0] if b1 else sorted(btns, key=lambda b: int(b[5]))[-1]
        best = (pick[0], int(pick[3]), int(pick[4]), int(pick[5]), int(pick[6]))
    if best:
        name, x1, y1, x2, y2 = best
        x, y = (x1 + x2) // 2, (y1 + y2) // 2
        print("tap button %r at %d %d" % (name[:48], x, y))
        sh("input", "tap", str(x), str(y))
    else:
        print("no buttons found; interactive nodes:")
        for m in re.finditer(r'(text="[^"]*"[^>]*?clickable="true"[^>]*?'
                             r'bounds="\[\d+,\d+\]\[\d+,\d+\]")', xml):
            print(" ", m.group(1)[:220])


if __name__ == "__main__":
    main()
