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
    for pat in (r'text="([^"]*)"[^>]*bounds="\[(\d+),(\d+)\]\[(\d+),(\d+)\]"',
                r'content-desc="([^"]*)"[^>]*bounds="\[(\d+),(\d+)\]\[(\d+),(\d+)\]"'):
        for m in re.finditer(pat, xml):
            t = m.group(1).strip().lower()
            if t and any(l in t for l in labels):
                best = (m.group(1), int(m.group(2)), int(m.group(3)),
                        int(m.group(4)), int(m.group(5)))
                break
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
