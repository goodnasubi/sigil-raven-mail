#!/usr/bin/env bash
set -euo pipefail

sigil_sha=7b34fae86e95624e26fb86a4d3c77a0af54a9de6
sigil_db_sha=9483e36f08c35bfc62b3beeb008a531887506037
herald_sha=c02dd0db5c52d3f5fe455d975c9c11d824b4de42
rune_auth_sha=1aa36a7b571dd6ef1c211edb9514d6398c7d593d
sigix_sha=430b484b4f8d35f313a857974f7d1d63ad06cad3
argus_sha=113aeed4932d841d752d752e77dc767ed6b4c886
rust_version=1.100.0
repo_root=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")/.." && pwd)
scratch=$(mktemp -d)
trap 'rm -rf -- "$scratch"' EXIT

fetch_pinned() {
  local url=$1 sha=$2 dir=$3
  git init -q "$dir"
  git -C "$dir" fetch --no-tags --depth=1 "$url" "$sha"
  git -C "$dir" checkout --detach FETCH_HEAD
  test "$(git -C "$dir" rev-parse HEAD)" = "$sha"
  test -z "$(git -C "$dir" status --porcelain --untracked-files=all)"
}

sigil_root=${SIGIL_SOURCE:-""}
if [[ -z "$sigil_root" ]]; then
  if [[ -d "/home/hatch/workspace/sigil" && "$(git -C /home/hatch/workspace/sigil rev-parse HEAD)" = "$sigil_sha" ]]; then
    sigil_root="/home/hatch/workspace/sigil"
  else
    sigil_root="$scratch/sigil"
    fetch_pinned https://github.com/goodnasubi/sigil.git "$sigil_sha" "$sigil_root"
  fi
fi

test "$(git -C "$sigil_root" rev-parse HEAD)" = "$sigil_sha"
test -z "$(git -C "$sigil_root" status --porcelain --untracked-files=all)"

db_root=${SIGIL_DB_SOURCE:-"$scratch/sigil-db"}
if [[ -z ${SIGIL_DB_SOURCE:-} ]]; then
  fetch_pinned https://github.com/goodnasubi/sigil-db.git "$sigil_db_sha" "$db_root"
fi
test "$(git -C "$db_root" rev-parse HEAD)" = "$sigil_db_sha"
test -z "$(git -C "$db_root" status --porcelain --untracked-files=all)"

herald_root=${HERALD_SOURCE:-"$scratch/herald"}
if [[ -z ${HERALD_SOURCE:-} ]]; then
  fetch_pinned https://github.com/goodnasubi/sigil-herald-queue.git "$herald_sha" "$herald_root"
fi
test "$(git -C "$herald_root" rev-parse HEAD)" = "$herald_sha"
test -z "$(git -C "$herald_root" status --porcelain --untracked-files=all)"

cargo_target=${CARGO_TARGET_DIR:-target}
if [[ ! -x "$sigil_root/$cargo_target/release/sigil" ]]; then
  cd "$sigil_root"
  rustup toolchain install "$rust_version" --profile minimal --component rustfmt --component clippy
  cargo +"$rust_version" fmt --check
  cargo +"$rust_version" clippy --locked --all-targets -- -D warnings
  cargo +"$rust_version" build --locked --release --bin sigil
fi
sigil="$sigil_root/$cargo_target/release/sigil"

root="$scratch/root"
mkdir -p "$root"
cp "$repo_root"/sigil/*.sigil "$root/"
cp "$repo_root/Sigil.toml" "$root/"
cp -r "$db_root/db" "$root/"
cp "$herald_root"/herald_{queue,persistence}.sigil "$root/"
fetch_pinned https://github.com/goodnasubi/sigil-argus-observe.git "$argus_sha" "$scratch/argus"
cp "$scratch"/argus/argus_{observe,collect,health,query,receive}.sigil "$root/"

"$sigil" fmt --check "$repo_root"/sigil/*.sigil

run_entry() {
  local entry=$1 label=$2 db_base=${3:-} evaluator native
  "$sigil" check --root "$root" "$root/$entry.sigil"
  evaluator=$(RAVEN_TEST_DB="${db_base:+${db_base}-evaluator}" "$sigil" run --root "$root" "$root/$entry.sigil" main | tail -n 1)
  if [[ "$evaluator" != 0 ]]; then
    printf '%s: evaluator test failed (%s)\n' "$label" "$evaluator" >&2
    exit 1
  fi
  "$sigil" build --root "$root" "$root/$entry.sigil" main -o "$scratch/$entry"
  native=$(RAVEN_TEST_DB="${db_base:+${db_base}-native}" "$scratch/$entry" | tail -n 1)
  if [[ "$native" != 0 ]]; then
    printf '%s: native test failed (%s)\n' "$label" "$native" >&2
    exit 1
  fi
  printf '%s: evaluator and native tests passed.\n' "$label"
}

run_entry stage1_core_test "Stage 1 email types and SMTP client core"

run_entry stage2_records_test "Stage 2 send records" "$scratch/records"
python3 "$repo_root/tests/stage2_concurrency.py" "$scratch/stage2_records_test" "$scratch"

# 実 TCP ソケット統合テスト（ループバックモックサーバー）
port_file="$scratch/mock_port.txt"
python3 "$repo_root/tests/mock_smtp_server.py" "$port_file" &
server_pid=$!
while [[ ! -s "$port_file" ]]; do
  sleep 0.05
done

"$sigil" check --root "$root" "$root/stage1_tcp_test.sigil"
"$sigil" build --root "$root" "$root/stage1_tcp_test.sigil" main -o "$scratch/stage1_tcp_test"

cp "$port_file" /tmp/sigil_raven_mock_port.txt
tcp_res=$("$scratch/stage1_tcp_test" | tail -n 1)
rm -f /tmp/sigil_raven_mock_port.txt
wait "$server_pid" || true

if [[ "$tcp_res" != 0 ]]; then
  printf 'Stage 1 TCP live test failed (%s)\n' "$tcp_res" >&2
  exit 1
fi
printf 'Stage 1 TCP live test passed.\n'

# 同一キーの実 SMTP 送信は最初の 1 件だけ接続する。
rm -f "$port_file"
python3 "$repo_root/tests/mock_smtp_server.py" "$port_file" &
server_pid=$!
while [[ ! -s "$port_file" ]]; do
  if ! kill -0 "$server_pid" 2>/dev/null; then
    wait "$server_pid"
    exit 1
  fi
  sleep 0.05
done

result=$(RAVEN_TEST_DB="$scratch/records-smtp" RAVEN_TEST_SMTP_PORT="$(cat "$port_file")" "$scratch/stage2_records_test" | tail -n 1)
wait "$server_pid"
test "$result" = 0
printf 'Stage 2 recorded TCP send test passed.\n'

run_entry stage3_worker_test "Stage 3 Herald retry and DLQ recovery" "$scratch/worker"
python3 "$repo_root/tests/stage3_redelivery.py" "$scratch/stage3_worker_test" "$scratch"

rune_root="$scratch/rune-auth"
sigix_root="$scratch/sigix"
fetch_pinned https://github.com/goodnasubi/sigil-rune-auth.git "$rune_auth_sha" "$rune_root"
fetch_pinned https://github.com/goodnasubi/sigix.git "$sigix_sha" "$sigix_root"
cp "$rune_root/sigil/rune_auth.sigil" "$root/"
"$sigil" check --root "$root" "$root/raven_http_server.sigil" "$root/stage4_token_fixture.sigil"
"$sigil" build --raw-argv --root "$root" "$root/raven_http_server.sigil" main -o "$scratch/raven-http"
"$sigil" build --root "$root" "$root/stage4_token_fixture.sigil" main -o "$scratch/rune-token"
"$sigil" build --root "$sigix_root" "$sigix_root/main.sigil" main -o "$scratch/sigix-server"
python3 "$repo_root/tests/stage4_http.py" "$scratch/raven-http" "$scratch/sigix-server" "$scratch/rune-token"

run_entry stage5_buffer_test "Stage 5 telemetry buffer limits"
"$sigil" check --root "$root" "$root/stage5_argus_fixture.sigil"
"$sigil" build --raw-argv --root "$root" "$root/stage5_argus_fixture.sigil" main -o "$scratch/argus-receiver"
python3 -B "$repo_root/tests/stage5_observability.py" "$scratch/raven-http" "$scratch/rune-token" "$scratch/argus-receiver"
