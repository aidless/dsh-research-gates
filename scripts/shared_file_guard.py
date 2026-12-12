#!/usr/bin/env python3
"""共享文件写前守卫：读→改之间若别人动过，写之前就 exit 2。

背景（台账里 111 条「并发/共享态」、零专用闸）：
本仓库多会话并行，`AGENTS.md` 第 7 条只说了「写前读最新态、写后复验」，
但没有任何东西会在别人改过时让写入停手。于是靠人记，记不住就留 `.bak`。

协议（三步，claim 不是锁，只覆盖「读→写」窗口）：
  1. 读完文件立刻：  python3 scripts/shared_file_guard.py claim <path>
  2. 写之前再验一次：python3 scripts/shared_file_guard.py verify <path>
     - exit 0 = 与你读到的字节一致，可以写
     - exit 2 = 别人改过（CHANGED / CREATED / DELETED），重读后再决定
     - exit 3 = 没有 claim 或已过期
  3. 写完：          python3 scripts/shared_file_guard.py release <path>

无状态备选：check <path> --sha <你读到的 sha256>，比对当前字节。

判据：内容 sha256 为准；mtime 只作诊断（touch 不改内容不算变更）。
状态目录默认 ~/.local/state/shared-file-guard，可用 SHARED_FILE_GUARD_DIR 覆盖。
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

DEFAULT_TTL = 24 * 3600
EXIT_OK, EXIT_CHANGED, EXIT_NO_CLAIM = 0, 2, 3


def state_dir() -> Path:
    p = os.environ.get("SHARED_FILE_GUARD_DIR")
    d = Path(p).expanduser() if p else Path.home() / ".local" / "state" / "shared-file-guard"
    d.mkdir(parents=True, exist_ok=True)
    return d


def claim_path(path: Path, d: Path) -> Path:
    key = hashlib.sha256(str(path).encode("utf-8")).hexdigest()[:16]
    return d / f"{key}.json"


def snapshot(path: Path) -> dict:
    if not path.exists():
        return {"state": "absent"}
    st = path.stat()
    return {
        "state": "present",
        "sha256": hashlib.sha256(path.read_bytes()).hexdigest(),
        "size": st.st_size,
        "mtime_ns": st.st_mtime_ns,
    }


def load_claim(path: Path, d: Path) -> dict | None:
    p = claim_path(path, d)
    if not p.exists():
        return None
    try:
        return json.loads(p.read_text(encoding="utf-8"))
    except json.JSONDecodeError:
        return None


def describe(s: dict) -> str:
    if s["state"] == "absent":
        return "absent"
    return f"sha={s['sha256'][:12]} size={s['size']} mtime_ns={s['mtime_ns']}"


def cmd_claim(path: Path, d: Path, ttl: int) -> int:
    d.mkdir(parents=True, exist_ok=True)
    cur = snapshot(path)
    rec = {
        "path": str(path),
        "claimed_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "expires_at": time.time() + ttl,
        "ttl": ttl,
        "pid": os.getpid(),
        "session": os.environ.get("OPENCODE_SESSION_ID", ""),
        **cur,
    }
    tmp = claim_path(path, d).with_suffix(".tmp")
    tmp.write_text(json.dumps(rec, ensure_ascii=False, indent=2), encoding="utf-8")
    tmp.replace(claim_path(path, d))
    print(f"CLAIM {path} {describe(cur)}")
    return EXIT_OK


def cmd_verify(path: Path, d: Path, as_json: bool) -> int:
    rec = load_claim(path, d)
    if rec is None:
        print(f"NO_CLAIM {path}")
        return EXIT_NO_CLAIM
    if time.time() > rec.get("expires_at", 0):
        print(f"EXPIRED {path} claimed_at={rec.get('claimed_at')}")
        return EXIT_NO_CLAIM

    now = snapshot(path)
    before = {k: rec.get(k) for k in ("state", "sha256", "size", "mtime_ns")}

    if before["state"] == "absent" and now["state"] == "present":
        verdict, rc = "CREATED", EXIT_CHANGED
    elif before["state"] == "present" and now["state"] == "absent":
        verdict, rc = "DELETED", EXIT_CHANGED
    elif before["state"] == "present" and before["sha256"] != now.get("sha256"):
        verdict, rc = "CHANGED", EXIT_CHANGED
    else:
        verdict, rc = "OK", EXIT_OK

    note = ""
    if verdict == "OK" and before["state"] == "present" and before["mtime_ns"] != now["mtime_ns"]:
        note = " (mtime 变化但内容相同)"

    if as_json:
        print(
            json.dumps(
                {"path": str(path), "verdict": verdict, "before": before, "now": now},
                ensure_ascii=False,
            )
        )
    else:
        print(f"VERIFY {verdict} {path}{note}")
        if rc != EXIT_OK:
            print(f"  before: {describe(before)}")
            print(f"  now:    {describe(now)}")
            print(
                f"  claimed_at={rec.get('claimed_at')} pid={rec.get('pid')} session={rec.get('session') or '-'}"
            )
            print("  处理：重读文件、确认改动归属，再重新 claim；不要直接覆盖。")
    return rc


def cmd_release(path: Path, d: Path) -> int:
    p = claim_path(path, d)
    if p.exists():
        p.unlink()
        print(f"RELEASE {path}")
    else:
        print(f"NO_CLAIM {path}")
    return EXIT_OK


def cmd_check(path: Path, expect_sha: str) -> int:
    now = snapshot(path)
    if now["state"] == "absent":
        print(f"CHECK ABSENT {path}")
        return EXIT_CHANGED
    if now["sha256"] == expect_sha.lower():
        print(f"CHECK OK {path} {describe(now)}")
        return EXIT_OK
    print(f"CHECK CHANGED {path}")
    print(f"  expected sha={expect_sha[:12]}")
    print(f"  now      {describe(now)}")
    return EXIT_CHANGED


def selftest() -> int:
    import tempfile

    checks: list[tuple[str, bool]] = []
    with tempfile.TemporaryDirectory() as td:
        d = Path(td) / "state"
        f = Path(td) / "shared.md"
        f.write_text("v1", encoding="utf-8")

        rc = cmd_claim(f, d, DEFAULT_TTL)
        checks.append(("claim 存在文件 rc=0", rc == EXIT_OK))

        rc = cmd_verify(f, d, as_json=False)
        checks.append(("未改动 verify rc=0", rc == EXIT_OK))

        f.write_text("v2", encoding="utf-8")
        rc = cmd_verify(f, d, as_json=False)
        checks.append(("改内容 verify rc=2", rc == EXIT_CHANGED))

        # touch 不改内容：不应判红
        f.write_text("v2", encoding="utf-8")
        os.utime(f, None)
        cmd_claim(f, d, DEFAULT_TTL)
        rc = cmd_verify(f, d, as_json=False)
        checks.append(("只改 mtime verify rc=0", rc == EXIT_OK))

        # 读时不存在、写时被创建
        g = Path(td) / "new.md"
        cmd_claim(g, d, DEFAULT_TTL)
        g.write_text("created", encoding="utf-8")
        rc = cmd_verify(g, d, as_json=False)
        checks.append(("缺席→创建 rc=2", rc == EXIT_CHANGED))

        # 没有 claim
        h = Path(td) / "noclaim.md"
        rc = cmd_verify(h, d, as_json=False)
        checks.append(("无 claim rc=3", rc == EXIT_NO_CLAIM))

        # 过期
        cmd_claim(f, d, ttl=-1)
        rc = cmd_verify(f, d, as_json=False)
        checks.append(("过期 rc=3", rc == EXIT_NO_CLAIM))

        # 无状态 check
        sha = hashlib.sha256(f.read_bytes()).hexdigest()
        checks.append(("check 同 sha rc=0", cmd_check(f, sha) == EXIT_OK))
        checks.append(("check 异 sha rc=2", cmd_check(f, "0" * 64) == EXIT_CHANGED))

        # 删除
        cmd_claim(f, d, DEFAULT_TTL)
        f.unlink()
        rc = cmd_verify(f, d, as_json=False)
        checks.append(("删除 rc=2", rc == EXIT_CHANGED))

    for name, ok in checks:
        print(("PASS " if ok else "FAIL ") + name)
    return 0 if all(ok for _, ok in checks) else 2


def prove_red() -> int:
    """真入口反证：起子进程 claim，改文件，再 verify 必须 rc=2。"""
    import subprocess
    import tempfile

    with tempfile.TemporaryDirectory() as td:
        env = dict(os.environ, SHARED_FILE_GUARD_DIR=str(Path(td) / "state"))
        target = Path(td) / "victim.txt"
        target.write_text("before", encoding="utf-8")
        cli = [sys.executable, str(Path(__file__).resolve())]

        c1 = subprocess.run(cli + ["claim", str(target)], env=env, capture_output=True, text=True)
        target.write_text("after", encoding="utf-8")
        c2 = subprocess.run(cli + ["verify", str(target)], env=env, capture_output=True, text=True)

        ok = c1.returncode == 0 and c2.returncode == EXIT_CHANGED and "CHANGED" in c2.stdout
        print("PASS 子进程入口对真实改动判红" if ok else "FAIL 真实改动没被判红")
        print("  " + (c2.stdout.strip().splitlines() or ["<no output>"])[0])
        return 0 if ok else 2


def main() -> int:
    ap = argparse.ArgumentParser(description="共享文件写前守卫")
    ap.add_argument("--selftest", action="store_true")
    ap.add_argument("--prove-red", action="store_true")
    sub = ap.add_subparsers(dest="cmd")

    p = sub.add_parser("claim", help="读完文件后登记当前字节")
    p.add_argument("path")
    p.add_argument("--ttl", type=int, default=DEFAULT_TTL)

    p = sub.add_parser("verify", help="写之前核对是否被改过")
    p.add_argument("path")
    p.add_argument("--json", action="store_true")

    p = sub.add_parser("release", help="写完释放登记")
    p.add_argument("path")

    p = sub.add_parser("check", help="无状态核对：当前内容是否等于给定 sha")
    p.add_argument("path")
    p.add_argument("--sha", required=True)

    p = sub.add_parser("status", help="查看当前登记")
    p.add_argument("path")
    a = ap.parse_args()

    if a.selftest:
        return selftest()
    if a.prove_red:
        return prove_red()
    if not a.cmd:
        ap.print_help()
        return EXIT_NO_CLAIM

    d = state_dir()
    path = Path(a.path).expanduser().resolve()

    if a.cmd == "claim":
        return cmd_claim(path, d, a.ttl)
    if a.cmd == "verify":
        return cmd_verify(path, d, a.json)
    if a.cmd == "release":
        return cmd_release(path, d)
    if a.cmd == "check":
        return cmd_check(path, a.sha)
    if a.cmd == "status":
        rec = load_claim(path, d)
        print(json.dumps(rec, ensure_ascii=False, indent=2) if rec else f"NO_CLAIM {path}")
        return EXIT_OK
    return EXIT_NO_CLAIM


if __name__ == "__main__":
    sys.exit(main())
