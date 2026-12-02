"""Real-backend Claude Code E2E: talks to the live claude.ai account."""
import asyncio, json, os, pathlib, shutil, socket, subprocess, sys, time, urllib.request

ROOT = pathlib.Path(__file__).resolve().parent.parent
CLAUDE = shutil.which("claude")
WORK = ROOT / "tests" / ".e2e"
LOG = ROOT / "tests" / ".probe" / "e2e.log"

def log(msg):
    with LOG.open("a", encoding="utf-8") as f:
        f.write(f"{time.strftime('%H:%M:%S')} {msg}\n")
    print(msg, flush=True)

def free_port():
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0)); return s.getsockname()[1]

def main():
    LOG.write_text("", encoding="utf-8")
    WORK.mkdir(parents=True, exist_ok=True)
    for f in WORK.iterdir():
        if f.is_file(): f.unlink()
    port = free_port()
    env = dict(os.environ, PYTHONUNBUFFERED="1", PYTHONPATH=str(ROOT))
    srv = subprocess.Popen([sys.executable, "-m", "claudebridge", "serve", "--backend", "auto",
                            "--port", str(port), "--token", "e2e"],
                           cwd=str(ROOT), env=env, stdout=open(ROOT/"tests"/".probe"/"e2e-server.log","w"),
                           stderr=subprocess.STDOUT)
    try:
        deadline = time.time() + 120
        while time.time() < deadline:
            try:
                with urllib.request.urlopen(f"http://127.0.0.1:{port}/health", timeout=2) as r:
                    log(f"health: {json.loads(r.read())}"); break
            except Exception:
                time.sleep(1)
        usage_request = urllib.request.Request(
            f"http://127.0.0.1:{port}/usage", headers={"x-api-key": "e2e"}
        )
        with urllib.request.urlopen(usage_request, timeout=5) as r:
            usage = json.loads(r.read())
        now = time.time()
        exhausted = [
            a for a in usage.get("accounts", [])
            if (a.get("quota") or {}).get("exhausted")
            and float((a.get("quota") or {}).get("resets_at") or 0) > now
        ]
        if exhausted:
            q = exhausted[0]["quota"]
            log(f"quota exhausted ({q.get('window')}, resets in {int(q.get('reset_in', 0) // 60)}m) - live run will 429")
        cfg = WORK / ".claude-config"; cfg.mkdir(exist_ok=True)
        cenv = dict(os.environ)
        cenv.update({
            "ANTHROPIC_BASE_URL": f"http://127.0.0.1:{port}",
            "ANTHROPIC_AUTH_TOKEN": "e2e",
            "ANTHROPIC_MODEL": "claude-sonnet-4-5-20250929",
            "ANTHROPIC_SMALL_FAST_MODEL": "claude-haiku-4-5-20251001",
            "CLAUDE_CONFIG_DIR": str(cfg),
            "CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC": "1",
            "DISABLE_TELEMETRY": "1",
        })
        (WORK / "data.txt").write_text("the secret code is 4242")
        scenarios = [
            ("write", "Create a file named hello.txt containing exactly the text bridge works, "
                      "then confirm you did it.", "Write Read", "hello.txt", "bridge works"),
            ("read", "Read the file data.txt in the current directory and tell me the secret code.",
             "Read", None, "4242"),
            ("bash", "Use Bash to run the command: echo bash-works. Then report its output.",
             "Bash", None, "bash-works"),
        ]
        results = {}
        for name, prompt, tools, fname, expect in scenarios:
            t0 = time.time()
            p = subprocess.run([CLAUDE, "-p", prompt, "--output-format", "json",
                                "--allowedTools", tools],
                               cwd=str(WORK), env=cenv, capture_output=True, text=True, timeout=180)
            dt = time.time() - t0
            try:
                payload = json.loads(p.stdout)
            except Exception:
                payload = {}
            text = str(payload.get("result") or "")
            ok = p.returncode == 0 and expect.lower() in text.lower()
            if fname:
                f = WORK / fname
                ok = ok and f.exists() and expect in f.read_text()
            results[name] = ok
            log(f"[{name}] exit={p.returncode} {dt:.1f}s turns={payload.get('num_turns')} ok={ok} result={text[:180]!r}")
            if not ok:
                log("   stderr=" + p.stderr[:400] + " stdout=" + p.stdout[:400])
        # multi-turn: the same CLI session must reuse the bridge conversation
        subprocess.run([CLAUDE, "-p", "Remember the code 7-7-9 for later.", "--output-format", "json",
                        "--allowedTools", "Read"], cwd=str(WORK), env=cenv,
                       capture_output=True, text=True, timeout=180)
        p2 = subprocess.run([CLAUDE, "--continue", "-p", "What code did I ask you to remember?",
                             "--output-format", "json", "--allowedTools", "Read"],
                            cwd=str(WORK), env=cenv, capture_output=True, text=True, timeout=180)
        text2 = str((json.loads(p2.stdout) if p2.stdout.strip().startswith("{") else {}).get("result") or "")
        ok2 = p2.returncode == 0 and "779" in text2.replace("-", "")
        results["continue"] = ok2
        log(f"[continue] exit={p2.returncode} ok={ok2} result={text2[:180]!r}")

        # long prompt (no tools) - a few kilobytes of filler must still stream
        filler = ("The quick brown fox jumps over the lazy dog. " * 80)[:3600]
        prompt3 = filler + "\nIgnore the text above and reply with exactly: long-ok"
        p3 = subprocess.run([CLAUDE, "-p", prompt3,
                             "--output-format", "json", "--allowedTools", "Read"],
                            cwd=str(WORK), env=cenv, capture_output=True, text=True, timeout=180)
        text3 = str((json.loads(p3.stdout) if p3.stdout.strip().startswith("{") else {}).get("result") or "")
        ok3 = p3.returncode == 0 and "long-ok" in text3
        results["long"] = ok3
        log(f"[long] exit={p3.returncode} ok={ok3} result={text3[:120]!r}")
        log("SUMMARY " + json.dumps(results))
    finally:
        srv.terminate()
        try: srv.wait(timeout=10)
        except Exception: srv.kill()

main()
