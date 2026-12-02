"""Exercise interactive Screen startup, detach, and restart with an isolated home."""
import argparse
import contextlib
import fcntl
import json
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
from screen_readiness import GUEST_STATE, TITLE, initial_display, observations, vim_pane_visible

REPO = Path(__file__).resolve().parents[1]


@contextlib.contextmanager
def terminal(command, environment, *, rows=38, columns=116, transcript=None):
    master, slave = pty.openpty()
    fcntl.ioctl(slave, termios.TIOCSWINSZ, struct.pack("HHHH", rows, columns, 0, 0))
    try:
        process = subprocess.Popen(command, env=environment, stdin=slave, stdout=slave, stderr=slave,
                                   start_new_session=True)
    finally:
        os.close(slave)
    output = transcript if transcript is not None else bytearray()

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


def exercise(home, args, custom, pair, records):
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

    def guest(*options):
        # The entrypoint switches to the same workbench user as normal Make attach.
        return subprocess.run([runtime, "exec", name, "/usr/local/bin/exec_user.sh", *options],
                              env=env, capture_output=True, text=True, timeout=12)

    def screen(*options):
        return guest('screen', *options)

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
            record = dict(pair=pair, layout='custom' if custom else 'default', boot=boot+1)
            records.append(record)
            started = time.monotonic()
            try:
                if boot:
                    subprocess.run([runtime, "stop", name], env=env, check=True, capture_output=True, timeout=45)
                previous_sizes = {path: path.stat().st_size for path in screen_logs.glob("*.log")}

                def ready():
                    if not marker.exists() or marker.read_text().splitlines().count('run') < boot + 1:
                        return False
                    if 'markerObservedSeconds' not in record:
                        record['markerObservedSeconds'] = round(time.monotonic() - started, 3)
                    if not custom:
                        # Repeated -Q windows displays a status message; during it
                        # Screen 4.9 can stop reading the selected window's PTY.
                        for path in screen_logs.glob("*.log"):
                            with path.open("rb") as log:
                                log.seek(previous_sizes.get(path, 0))
                                if TITLE in log.read():
                                    break
                        else:
                            return False
                        display = initial_display(guest, lambda *a: screen('-S', 'profile-check', *a))
                        if not vim_pane_visible(display):
                            return False
                        record['initialDisplay'] = display
                    return attached() and window_titles() == names

                command = ['cmd=cd /tmp && echo run >> "$HOME/work/invocations" && exec screen -S profile-check']
                transcript = bytearray()

                def observe(probe, process, phase):
                    try:
                        wait_for(probe, process)
                    except (TimeoutError, RuntimeError, subprocess.TimeoutExpired):
                        if args.diagnostics_dir:
                            try:
                                record['diagnostic'] = observations(runtime, name, env, home, previous_sizes, process,
                                                                    phase, record, transcript, args.diagnostics_dir,
                                                                    args.diagnostic_action)
                            except (OSError, ValueError, subprocess.SubprocessError) as diagnostic_error:
                                record['diagnosticError'] = type(diagnostic_error).__name__
                        raise

                with terminal(make + command, env, transcript=transcript) as (process, master):
                    observe(ready, process, 'initial')
                    if args.observe_display and not custom:
                        state = guest('python3', '-I', '-c', GUEST_STATE)
                        if state.returncode == 0:
                            record['vimState'] = [p for p in json.loads(state.stdout) if p['name'] in ('vim','vi')]
                    if marker.read_text().splitlines() != ["run"] * (boot + 1):
                        raise AssertionError("The interactive command ran more than once per launch")
                    os.write(master, b"\x14d")  # Shipped Screen escape key is Ctrl-T.
                transcript.clear()
                with terminal(make + ["attach", "cmd=exec screen -r profile-check"], env, transcript=transcript) as (process, _):
                    observe(attached, process, 'reattach')
                    screen("-S", "profile-check", "-X", "quit").check_returncode()
                subprocess.run([runtime, "exec", name, "true"], env=env, check=True, timeout=10)
                record['status'] = 'passed'
            except (AssertionError, OSError, RuntimeError, subprocess.SubprocessError) as error:
                record.update(status='failed', error=type(error).__name__)
                if not args.keep_going:
                    raise
            finally:
                record['seconds'] = round(time.monotonic() - started, 3)
                print(f"pair {pair}, {record['layout']}, boot {boot+1}: {record.get('status','interrupted')}", flush=True)
    finally:
        subprocess.run(make + ["stop"], env=env, check=True, capture_output=True, timeout=60)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--engine", choices=("apple", "docker"), default="apple")
    parser.add_argument("--image", default="hinoshiba/workbench:latest")
    parser.add_argument("--pairs", type=int, default=1, help="Fresh default/custom pairs, two boots each")
    parser.add_argument("--diagnostics-dir", type=Path, help="Private directory for passive readiness data and PTY tails on failure")
    parser.add_argument("--diagnostic-action", choices=('resize', 'redraw'), default='redraw',
                        help="After a failure capture, retry only the outer PTY resize or the guest Vim redraw")
    parser.add_argument("--observe-display", action="store_true", help="Capture the untouched initial Vim window and its PTY size on successful boots")
    parser.add_argument("--receipt", type=Path, help="Write a new JSON file with every attempted boot")
    parser.add_argument("--keep-going", action="store_true", help="Continue after a failed boot and exit unsuccessfully at the end")
    options = parser.parse_args()
    if options.pairs < 1:
        parser.error("--pairs must be positive")
    records = []
    receipt = options.receipt.open('x') if options.receipt else None
    try:
        for pair in range(1, options.pairs + 1):
            for custom_layout in (False, True):
                with tempfile.TemporaryDirectory(prefix="screen home ") as directory:
                    exercise(Path(directory).resolve(), options, custom_layout, pair, records)
    finally:
        if receipt:
            with receipt:
                json.dump(dict(image=options.image, engine=options.engine, requestedPairs=options.pairs,
                               boots=records), receipt, indent=2)
                receipt.write('\n')
    if any(row.get('status') != 'passed' for row in records):
        raise SystemExit(1)
