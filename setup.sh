#!/bin/bash
# SOURCE this (don't execute it) so the exports and activation reach your shell:
#
#     source setup.sh
#     ./server.py           # http://localhost:8100   (./run.sh also works without this)
#
# Loads the API keys from the *_key.txt files in this folder (kept out of git) and creates/
# activates the Python venv in .venv. Nothing is hardcoded here.

# Directory of this script, so it works no matter where you source it from
# (BASH_SOURCE under bash, $0 under zsh).
_SB_DIR="$(cd "$(dirname "${BASH_SOURCE[0]:-$0}")" && pwd)"

# Keys: each file that exists becomes an environment variable.
_sb_key() {
  if [ -f "$_SB_DIR/$1" ]; then
    export "$2=$(tr -d '\r\n' < "$_SB_DIR/$1")"
    _SB_LOADED="$_SB_LOADED $2"
  fi
}
_SB_LOADED=""
_sb_key gemini_key.txt GEMINI_API_KEY
_sb_key elevenlabs_key.txt ELEVENLABS_API_KEY
_sb_key lumen_key.txt LUMEN_API_KEY
_sb_key pixverse_key.txt PIXVERSE_API_KEY
if [ -n "$_SB_LOADED" ]; then
  echo "storyBoard: loaded$_SB_LOADED"
else
  echo "storyBoard: no *_key.txt files found; image generation needs gemini_key.txt" >&2
fi

# Create the venv on first use, then activate it. A venv has its folder's path written into
# it, so one that came along when the project folder was moved or copied doesn't work: it's
# rebuilt. A failure is reported, not fatal: this file is sourced, so it must never exit your shell.
if [ -f "$_SB_DIR/.venv/bin/activate" ] && ! grep -qF "$_SB_DIR/.venv" "$_SB_DIR/.venv/bin/activate"; then
  echo "storyBoard: .venv was made in another folder; rebuilding it here"
  rm -rf "$_SB_DIR/.venv"
fi
if [ ! -f "$_SB_DIR/.venv/bin/activate" ]; then
  echo "storyBoard: creating the Python venv in .venv (a minute or two)"
  python3 -m venv "$_SB_DIR/.venv" && "$_SB_DIR/.venv/bin/pip" install -q -r "$_SB_DIR/requirements.txt" \
    || echo "storyBoard: couldn't set up .venv" >&2
elif [ "$_SB_DIR/requirements.txt" -nt "$_SB_DIR/.venv/bin/activate" ]; then
  echo "storyBoard: requirements.txt changed; updating .venv"
  "$_SB_DIR/.venv/bin/pip" install -q -r "$_SB_DIR/requirements.txt" && touch "$_SB_DIR/.venv/bin/activate" \
    || echo "storyBoard: couldn't update .venv" >&2
fi
if [ -f "$_SB_DIR/.venv/bin/activate" ]; then
  source "$_SB_DIR/.venv/bin/activate"
  echo "storyBoard: venv active ($(python --version 2>&1))"
fi

unset -f _sb_key
unset _SB_DIR _SB_LOADED
