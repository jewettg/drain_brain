# Source this file: `. tools/activate.sh`
# Flashing/serial tools only: project-local venv with esptool and pyserial.
# For building firmware use `. tools/idf_env.sh` instead (in a fresh shell; don't combine).
ROOT="$(cd "$(dirname "${BASH_SOURCE[0]:-$0}")/.." && pwd)"
. "$ROOT/.venv/bin/activate"
