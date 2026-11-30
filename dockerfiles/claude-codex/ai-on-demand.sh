#!/bin/bash
# Invoked through one of the two guest-owned links created by the entrypoint.
set -eu
tool=${0##*/}
case "$tool" in codex|claude) ;; *) exit 2 ;; esac
stage=${0%/*}
guest_path=$PATH

# Let plugin-management subprocesses see the real commands. Restore the
# original PATH for the final CLI so its integrations can start the other tool.
IFS=: read -ra directories <<< "$PATH"
PATH="${HOME}/.local/bin"
for directory in "${directories[@]}"; do
	[[ "$directory" == "$stage" ]] || PATH+=":$directory"
done
export PATH

# Another process in this VM may already be preparing the same tool.
exec 9>"$stage/$tool.lock"
flock -x 9
if [[ "$(readlink "$stage/$tool")" == /usr/local/libexec/ai-on-demand ]]; then
	if [[ ${AI_TOOLS:-on-demand} == on-demand-latest ]]; then
		prefix="$stage/npm-$tool"
		if [[ ! -f "$stage/$tool.installed" || ! -x "$prefix/bin/$tool" ]]; then
			/usr/local/libexec/install-latest-ai "$tool" "$prefix" >&2
			: > "$stage/$tool.installed"
		fi
		PATH="$prefix/bin:$PATH"
		export PATH
	elif [[ "$tool" == claude ]]; then
		python3 /usr/local/bin/setup_cached_claude.py cached >&2
	fi
	program=$(type -P "$tool") || { echo "Cannot find the $tool executable." >&2; exit 1; }
	if bash /usr/local/bin/setup_skills.sh "$tool" >&2; then
		ln -sfT -- "$program" "$stage/$tool.ready"
		mv -Tf -- "$stage/$tool.ready" "$stage/$tool"
	else
		echo "Some $tool plugins could not be prepared. The next invocation will retry." >&2
	fi
else
	program=$(readlink "$stage/$tool")
fi
exec 9>&-
export PATH=$guest_path
exec "$program" "$@"
