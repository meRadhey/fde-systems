# Copyright 2026 Google FDE Systems Authors. All rights reserved.
# macOS Zsh Auto-Sync Hook for Canonical SRE Session Titles
# Enforces deterministic tab & window title sync via pure zsh built-ins.
# Zero subshell overhead ($()), zero external process forks.

_fde_session_precmd() {
  local session_file=""
  local dir="${PWD}"

  if [[ -f ".citc/active_session.json" ]]; then
    session_file=".citc/active_session.json"
  elif [[ -f "../.citc/active_session.json" ]]; then
    session_file="../.citc/active_session.json"
  else
    while [[ "$dir" != "/" && -n "$dir" ]]; do
      if [[ -f "$dir/.citc/active_session.json" ]]; then
        session_file="$dir/.citc/active_session.json"
        break
      fi
      dir="${dir:h}"
    done
  fi

  local title="[TRUNK] CLEAN"

  if [[ -n "$session_file" && -r "$session_file" ]]; then
    local line
    while IFS= read -r line || [[ -n "$line" ]]; do
      if [[ "$line" == *session_title* ]]; then
		title="${line#*\"session_title\": \"}"
		title="${title%%\"*}"
        break
      fi
    done < "$session_file"
  fi

  print -n "\e]0;${title}\a\e]1;${title}\a"
}

if (( $+functions[add-zsh-hook] )); then
  autoload -Uz add-zsh-hook
  add-zsh-hook precmd _fde_session_precmd
else
  if [[ " ${precmd_functions[*]} " != *" _fde_session_precmd "* ]]; then
    precmd_functions+=(_fde_session_precmd)
  fi
fi
