#!/bin/bash
# Run as root in a disposable AI image. Use its real entrypoint and both shims.
set -euo pipefail
export LOCAL_WHOAMI=ai_fixture LOCAL_UID=1777 LOCAL_GID=1777 WORK_DIR=/tmp
export DOCKER_SOCKET_DISABLED=1 AI_TOOLS=on-demand SKILLS_REFRESH=1
test -x /usr/local/libexec/ai-on-demand

# Model an installer that fails once and a successful installed Claude that
# delegates to another CLI. No network access or interactive session is needed.
cat > /usr/local/bin/setup_cached_claude.py <<'PY'
import os
from pathlib import Path
import sys
assert os.geteuid() == 1777 and sys.argv[1:] == ['cached']
home = Path.home()
attempt = home / 'claude-attempt'
if not attempt.exists():
    attempt.touch()
    sys.exit(12)
binary = home / '.local/bin/claude'
binary.parent.mkdir(parents=True, exist_ok=True)
binary.write_text('#!/bin/bash\nexec codex "$@"\n')
binary.chmod(0o700)
PY
cat > /usr/local/bin/setup_skills.sh <<'SH'
set -eu
test "$(id -u)" = 1777
test "$SKILLS_REFRESH" = 1
printf '%s\n' "$1" >> "$HOME/fixture-skills"
if [ "$1" = codex ] && [ ! -e "$HOME/fixture-retry" ]; then
    touch "$HOME/fixture-retry"
    exit 1
fi
SH
rm -f /usr/local/bin/codex
cat > /usr/local/bin/codex <<'SH'
#!/bin/bash
[[ "$1" == 'a quoted argument' ]] || exit 77
printf '%s\n' "$2"
exit "$3"
SH
chmod 755 /usr/local/bin/codex
/usr/local/bin/exec_user.sh bash -euc '
    test "$(cat "$HOME/fixture-skills")" = local
    status=0
    claude "a quoted argument" wrong 0 || status=$?
    test "$status" = 12
    test "$(claude "a quoted argument" retry 0)" = retry
    test "$(grep -cx claude "$HOME/fixture-skills")" = 1
    test "$(grep -cx codex "$HOME/fixture-skills")" = 1
    for number in 1 2 3; do codex "a quoted argument" "$number" 0 & done
    wait
    test "$(grep -cx codex "$HOME/fixture-skills")" = 2
    test "$(claude "a quoted argument" completed 0)" = completed
    status=0
    codex "a quoted argument" failure 23 || status=$?
    test "$status" = 23
'
