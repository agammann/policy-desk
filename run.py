"""Start both local Policy Desk services from the repository root."""
import argparse
import os
from pathlib import Path
import shutil
import subprocess
import sys
import time

ROOT = Path(__file__).resolve().parent
BACKEND = ROOT / "backend"
FRONTEND = ROOT / "frontend"
PYTHON = BACKEND / ".venv" / ("Scripts/python.exe" if os.name == "nt" else "bin/python")
NEXT = FRONTEND / "node_modules/next/dist/bin/next"


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--setup", action="store_true", help="install locked dependencies first")
    parser.add_argument("--api-port", type=int, default=8000)
    args = parser.parse_args()
    if args.setup:
        pnpm = shutil.which("pnpm")
        if not pnpm:
            parser.error("Install pnpm 11.25.0 first.")
        subprocess.run([sys.executable, "-m", "venv", ".venv"], cwd=BACKEND, check=True)
        subprocess.run([PYTHON, "-m", "pip", "install", "-r", "requirements.lock"], cwd=BACKEND, check=True)
        subprocess.run([pnpm, "install", "--frozen-lockfile"], cwd=FRONTEND, check=True)
    if not PYTHON.exists() or not NEXT.exists():
        parser.error("Run python run.py --setup first.")

    host = "127.0.0.1"
    env = dict(os.environ, NEXT_PUBLIC_API_URL=f"http://{host}:{args.api_port}")
    children = []
    try:
        children.append(subprocess.Popen(
            [PYTHON, "-m", "uvicorn", "main:app", "--host", host, "--port", str(args.api_port)],
            cwd=BACKEND))
        children.append(subprocess.Popen(
            ["node", NEXT, "dev", "--hostname", host, "--port", "3000"], cwd=FRONTEND, env=env))
        while all(child.poll() is None for child in children):
            time.sleep(0.25)
        return next(child.returncode for child in children if child.returncode is not None)
    except KeyboardInterrupt:
        return 0
    finally:
        for child in children:
            if child.poll() is None:
                child.terminate()
        for child in children:
            try:
                child.wait(timeout=5)
            except subprocess.TimeoutExpired:
                child.kill()
                child.wait()


if __name__ == "__main__":
    sys.exit(main())
