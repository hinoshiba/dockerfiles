"""Exercise interactive Screen startup, detach, and restart with an isolated home."""
import argparse
import contextlib
import fcntl
import os
from pathlib import Path
import pty
import re
import signal
import struct
import subprocess
import tempfile
import termios
import threading
import time
import uuid

from apple_runtime_smoke import split_image

REPO = Path(__file__).resolve().parents[1]


@contextlib.contextmanager
def terminal(command, environment):
    master, slave = pty.openpty()
    fcntl.ioctl(slave, termios.TIOCSWINSZ, struct.pack("HHHH", 38, 116, 0, 0))
    try:
        process = subprocess.Popen(command, env=environment, stdin=slave, stdout=slave, stderr=slave,
                                   start_new_session=True)
    finally:
        os.close(slave)
    output = bytearray()

    def read_display():
        while True:
            try:
                chunk = os.read(master, 8192)
            except OSError:
                return
            if not chunk:
                return
            output.extend(chunk)
            del output[:-8192]

    reader = threading.Thread(target=read_display, daemon=True)
    reader.start()
    try:
        yield process, master
        try:
            status = process.wait(15)
        except subprocess.TimeoutExpired as error:
            raise TimeoutError(f"Terminal remained open. {bytes(output[-1200:])!r}") from error
        if status:
            raise RuntimeError(f"Make exited with {process.returncode}. {bytes(output)!r}")
    finally:
        if process.poll() is None:
            os.killpg(process.pid, signal.SIGKILL)
            process.wait()
        os.close(master)
        reader.join(timeout=1)


def wait_for(probe, process):
    deadline = time.monotonic() + 90
    while time.monotonic() < deadline:
        if probe():
            return
        if process.poll() is not None:
            raise RuntimeError(f"Make exited before Screen was ready ({process.returncode})")
        time.sleep(.15)
    raise TimeoutError("Screen did not reach the expected session and window state")


def exercise(home, args, custom):
    creator, target, tag = split_image(args.image)
    if target != "workbench":
        raise ValueError("Supply a workbench image with an explicit tag")
    runtime = "container" if args.engine == "apple" else "docker"
    name = "screen-test-" + uuid.uuid4().hex[:12]
    env = dict(os.environ, HOME=str(home), TERM="xterm-256color")
    if runtime == "docker" and not env.get("DOCKER_HOST"):
        env["DOCKER_HOST"] = subprocess.check_output(
            ["docker", "context", "inspect", "--format", "{{.Endpoints.docker.Host}}"], text=True).strip()
    make = ["make", "--no-print-directory", "-C", str(REPO), "target=workbench",
            f"engine={args.engine}", f"creater={creator}", f"tag={tag}", f"cname={name}",
            f"work_dir={home}", "ssh_agent=n", "ssh_files=n", "docker_socket=n", "autorm=n"]
    profile = home / ".screen_layout"
    if custom:
        profile.write_text("screen -t userleft 0 /bin/bash\nscreen -t userright 1 /bin/bash\nselect 0\n")
    names = ["userleft", "userright"] if custom else ["vim", "bash", "bash"]
    marker = home / "work" / "invocations"

    def screen(*options):
        # The entrypoint switches to the same workbench user as normal Make attach.
        return subprocess.run([runtime, "exec", name, "/usr/local/bin/exec_user.sh", "screen", *options],
                              env=env, capture_output=True, text=True, timeout=12)

    def attached():
        listing = screen("-ls").stdout
        return len(re.findall(r"\d+\.profile-check\s", listing)) == 1 and "(Attached)" in listing

    def window_titles():
        windows = screen("-S", "profile-check", "-Q", "windows")
        if windows.returncode:
            return []
        return re.findall(r"(?:^|  +)\d+\S*\s+(\S+)", windows.stdout)

    screen_logs = home / ".shared_cache" / "screen-log"

    try:
        for boot in range(2):
            if boot:
                subprocess.run([runtime, "stop", name], env=env, check=True, capture_output=True, timeout=45)
            previous_sizes = {path: path.stat().st_size for path in screen_logs.glob("*.log")}

            def ready():
                if not marker.exists() or not attached() or window_titles() != names:
                    return False
                if custom:
                    return True
                # The initial layout also says vim. Require Vim's own title from this boot.
                for path in screen_logs.glob("*.log"):
                    with path.open("rb") as log:
                        log.seek(previous_sizes.get(path, 0))
                        if b"\x1bkvim\x1b\\" in log.read():
                            return True
                return False

            with terminal(make + ['cmd=cd /tmp && echo run >> "$HOME/work/invocations" && exec screen -S profile-check'], env) as (process, master):
                wait_for(ready, process)
                if marker.read_text().splitlines() != ["run"] * (boot + 1):
                    raise AssertionError("The interactive command ran more than once per launch")
                os.write(master, b"\x14d")  # Shipped Screen escape key is Ctrl-T.
            with terminal(make + ["attach", "cmd=exec screen -r profile-check"], env) as (process, _):
                wait_for(attached, process)
                screen("-S", "profile-check", "-X", "quit").check_returncode()
            subprocess.run([runtime, "exec", name, "true"], env=env, check=True, timeout=10)
    finally:
        subprocess.run(make + ["stop"], env=env, check=True, capture_output=True, timeout=60)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--engine", choices=("apple", "docker"), default="apple")
    parser.add_argument("--image", default="hinoshiba/workbench:latest")
    parser.add_argument("--pairs", type=int, default=1, help="Fresh default/custom pairs, two boots each")
    options = parser.parse_args()
    if options.pairs < 1:
        parser.error("--pairs must be positive")
    for pair in range(options.pairs):
        for custom_layout in (False, True):
            with tempfile.TemporaryDirectory(prefix="screen home ") as directory:
                exercise(Path(directory).resolve(), options, custom_layout)
            print(f"pair {pair + 1}, custom={custom_layout}: fresh and retained boots passed", flush=True)
