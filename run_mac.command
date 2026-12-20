#!/bin/bash
set -eu
failed() {
  code=$?
  if [ "$code" -ne 0 ]; then
    echo '실행을 마치지 못했습니다. 위 안내를 확인하세요.'
    if [ -t 0 ]; then read -r -p 'Enter를 누르면 창을 닫습니다. ' answer || true; fi
  fi
}
trap failed EXIT
cd "$(dirname "$0")"
for conda_cmd in "${CONDA_EXE:-}" "$(command -v conda || true)" "$HOME/miniforge3/bin/conda" "$HOME/miniconda3/bin/conda" "$HOME/anaconda3/bin/conda" /opt/anaconda3/bin/conda /opt/miniconda3/bin/conda /opt/homebrew/bin/conda /usr/local/bin/conda; do
  [ -x "$conda_cmd" ] && break
done
if [ ! -x "$conda_cmd" ]; then
  base=$("${SHELL:-/bin/zsh}" -ic 'conda info --base' 2>/dev/null | tail -1)
  conda_cmd="$base/bin/conda"
fi
if [ ! -x "$conda_cmd" ]; then
  echo 'conda를 찾지 못했습니다. conda가 되는 터미널에서 이 파일을 실행하세요.'
  exit 1
fi
base=$("$conda_cmd" info --base)
CONDA_EXE="$conda_cmd" "$base/bin/python" -B launch.py "$@"
