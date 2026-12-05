#!/usr/bin/env python3
"""Signal pipeline runner — entry point for running all signals."""

import sys
import os

# Ensure stock-signal is on path
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from signals.registry import registry
import signals  # noqa: F401 — triggers auto-registration


def main():
    print("=" * 60)
    print("Signal Pipeline Runner")
    print("=" * 60)

    # 1. Show registered signals
    print("\n📋 Registered Signals:")
    for s in registry.list_signals():
        print(f"  L{s['level']} | {s['id']:20s} {s['name']:12s} deps={s['deps']}")
    print(f"  Total: {registry.count()} signals")

    # 2. Validate dependencies
    errors = registry.validate_dependencies()
    if errors:
        print("\n⚠️  Dependency errors:")
        for e in errors:
            print(f"  {e}")
    else:
        print("\n✅ All dependencies valid")

    # 3. Run L2 signals
    print("\n🚀 Running L2 signals...")
    results = registry.run_layer(level=2)

    for sid, r in results.items():
        icon = "✅" if r.ok else "❌"
        print(f"  {icon} {sid:20s} = {r.value if r.ok else r.error}")

    print("\n" + "=" * 60)
    print(f"Done. {sum(1 for r in results.values() if r.ok)}/{len(results)} signals OK")


if __name__ == "__main__":
    main()
