"""实测 xalpha 两种海外路径能否取 KOSPI 真实历史。"""
import traceback
import xalpha as xa


def try_index(code, label):
    try:
        info = xa.indexinfo(code=code)
        hist = info.history(start="20260601")
        if hist is None or len(hist) == 0:
            hist = info.price
        if hist is None or len(hist) == 0:
            return (False, f"{label}: 空数据", None)
        cols = list(hist.columns)
        last = hist.iloc[-1]
        return (True, f"{label}: OK rows={len(hist)} cols={cols} "
                      f"last_date={hist.index[-1]} close={last.get('close', '?')}", hist)
    except Exception as e:
        return (False, f"{label}: ERR {type(e).__name__}: {e}", None)


if __name__ == "__main__":
    tests = [
        ("YH-^KS11", "雅虎路径"),
        ("indices/kospi", "investing.com路径"),
    ]
    ok = False
    for code, label in tests:
        ok_, msg, hist = try_index(code, label)
        print(f"[{'OK ' if ok_ else 'FAIL'}] {msg}")
        if ok_ and not ok:
            ok = True
            print("   近5行:\n", hist.tail(5).to_string())
    print("\n=== 结论:", "xalpha 可取 KOSPI ✅" if ok else "xalpha 仍取不到 KOSPI ❌")
