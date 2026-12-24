# Source this file: `. tools/idf_env.sh`
# Build environment: ESP-IDF v5.3.2 installed inside this repo (.esp/, git-ignored).
# Use a shell where the .venv is NOT active.
ROOT="$(cd "$(dirname "${BASH_SOURCE[0]:-$0}")/.." && pwd)"
export IDF_TOOLS_PATH="$ROOT/.esp/tools"
export IDF_PATH="$ROOT/.esp/esp-idf"
. "$IDF_PATH/export.sh"
