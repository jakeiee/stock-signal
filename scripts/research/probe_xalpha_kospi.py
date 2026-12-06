"""探测 xalpha 能否获取 KOSPI 指数历史数据（绕开东财周末限流）。"""
import traceback

def try_code(code):
    """尝试一个 xalpha 指数代码，返回是否能取历史。"""
    try:
        import xalpha as xa
        info = xa.indexinfo(code=code)
        # 取近 40 天历史
        hist = info.history(start="20260601")
        if hist is None or len(hist) == 0:
            # 另一种调用方式
            hist = info.history()
        if hist is None or len(hist) == 0:
            return (False, f"空数据 code={code}", None)
        last = hist.iloc[-1]
        return (True, f"OK code={code} rows={len(hist)} last_date={hist.index[-1]} "
                      f"close={last.get('close', last.get('price', '?'))}", hist)
    except Exception as e:
        return (False, f"ERR code={code}: {e}", None)


if __name__ == "__main__":
    candidates = ["^KS11", "KS11", "KOSPI", "KS200", "^KS200",
                  "韩国KOSPI", "100001", "sh000001"]
    import xalpha as xa
    print("xalpha version:", getattr(xa, "__version__", "?"))
    ok_any = False
    for c in candidates:
        ok, msg, hist = try_code(c)
        print(f"[{'OK ' if ok else 'FAIL'}] {msg}")
        if ok and not ok_any:
            ok_any = True
            # 展示近 5 行
            try:
                print("   近5行:\n", hist.tail(5).to_string())
            except Exception:
                pass
    print("\n结论:", "xalpha 可取 KOSPI" if ok_any else "xalpha 无法取 KOSPI，需保留东财兜底/其他源")
