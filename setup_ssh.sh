#!/usr/bin/env bash
# Configure passwordless SSH (ed25519) from P1 to all remote nodes in cluster.env
# using a single interactive prompt for the shared password, then print an environment
# consistency check (driver, firmware, kernel, NIC, model dir, docker, zstd, free RAM).
#
# Run on P1: bash setup_ssh.sh
set -euo pipefail
cd "$(dirname "$0")"
source cluster.env
D=${D:-${D1:-}}
SSH_D=${SSH_D:-${SSH_D1:-}}

roles=(p1)
ips=("$P1")
hosts=(localhost)
for n in 2 3 4 5 6 7; do
  pv="P$n"; sv="SSH_P$n"
  if [[ -n ${!pv:-} ]]; then
    roles+=("p$n"); ips+=("${!pv}"); hosts+=("${!sv:-${!pv}}")
  fi
done
roles+=(d); ips+=("$D"); hosts+=("${SSH_D:-$D}")
for n in 2 3 4 5 6 7; do
  dv="D$n"; sv="SSH_D$n"
  if [[ -n ${!dv:-} ]]; then
    roles+=("d$n"); ips+=("${!dv}"); hosts+=("${!sv:-${!dv}}")
  fi
done
n_nodes=${#roles[@]}

mkdir -p "$HOME/.ssh"
chmod 700 "$HOME/.ssh"
key="$HOME/.ssh/id_ed25519"
if [[ ! -s $key || ! -s ${key}.pub ]]; then
  echo "Generating SSH key: $key"
  ssh-keygen -t ed25519 -N "" -f "$key" -C "$(whoami)@$(hostname)-p1"
fi
pub_b64=$(base64 < "${key}.pub" | tr -d '\n')

pending_idx=()
for ((i=1; i<n_nodes; i++)); do
  if ssh -o BatchMode=yes -o ConnectTimeout=6 -o StrictHostKeyChecking=accept-new "${hosts[$i]}" true 2>/dev/null; then
    echo "  [OK] ${roles[$i]} (${hosts[$i]}): passwordless SSH already configured"
  else
    pending_idx+=("$i")
  fi
done

if ((${#pending_idx[@]} > 0)); then
  pending_hosts=()
  for i in "${pending_idx[@]}"; do
    pending_hosts+=("${roles[$i]}=${hosts[$i]}")
  done
  python3 - "$pub_b64" "${pending_hosts[@]}" <<'PY'
import getpass, os, pty, select, sys, time

pub_b64 = sys.argv[1]
targets = [item.split("=", 1) for item in sys.argv[2:]]
pw = getpass.getpass(f"Enter shared SSH password for {len(targets)} remote node(s): ")
if not pw:
    sys.exit("Empty password; aborted.")

remote_cmd = (
    "set -e; mkdir -p ~/.ssh; chmod 700 ~/.ssh; "
    f"pub=$(printf '%s' '{pub_b64}' | base64 -d); "
    "touch ~/.ssh/authorized_keys; chmod 600 ~/.ssh/authorized_keys; "
    "grep -qxF \"$pub\" ~/.ssh/authorized_keys || printf '%s\\n' \"$pub\" >> ~/.ssh/authorized_keys"
)

def push_key(host, password):
    cmd = [
        "ssh",
        "-o", "StrictHostKeyChecking=accept-new",
        "-o", "PubkeyAuthentication=no",
        "-o", "PreferredAuthentications=password,keyboard-interactive",
        "-o", "NumberOfPasswordPrompts=1",
        "-o", "ConnectTimeout=10",
        host,
        remote_cmd,
    ]
    pid, fd = pty.fork()
    if pid == 0:
        os.execvp("ssh", cmd)
    buf = ""
    out_log = []
    sent_yes = False
    sent_pw = False
    deadline = time.time() + 30
    try:
        eof = False
        while time.time() < deadline:
            r, _, _ = select.select([fd], [], [], 0.5)
            if r:
                try:
                    chunk = os.read(fd, 4096)
                except OSError:
                    eof = True
                    break
                if not chunk:
                    eof = True
                    break
                txt = chunk.decode("utf-8", "replace")
                out_log.append(txt)
                buf = (buf + txt.lower())[-512:]
                if "continue connecting" in buf and not sent_yes:
                    os.write(fd, b"yes\n")
                    sent_yes = True
                    buf = ""
                elif "password:" in buf and not sent_pw:
                    time.sleep(0.1)
                    os.write(fd, (password + "\n").encode("utf-8"))
                    sent_pw = True
                    buf = ""
            wpid, status = os.waitpid(pid, os.WNOHANG)
            if wpid == pid:
                code = os.WEXITSTATUS(status) if os.WIFEXITED(status) else 1
                return code, "".join(out_log)
        if eof:
            _, status = os.waitpid(pid, 0)
            code = os.WEXITSTATUS(status) if os.WIFEXITED(status) else 1
            return code, "".join(out_log)
        try:
            os.kill(pid, 9)
        except OSError:
            pass
        os.waitpid(pid, 0)
        return 124, "".join(out_log) + "\nTimed out waiting for ssh"
    finally:
        try:
            os.close(fd)
        except OSError:
            pass

for role, host in targets:
    code, log = push_key(host, pw)
    if code != 0:
        clean = "\n".join(ln for ln in log.splitlines() if "password:" not in ln.lower()).strip()
        if clean:
            print(clean, file=sys.stderr)
        sys.exit(f"SSH key install failed on {role} ({host}, exit={code}); aborting immediately to prevent account lockout.")
    print(f"  [INSTALLED] {role} ({host})")
PY
fi

echo ""
echo "[Verify] Testing passwordless SSH & checking environment consistency across $n_nodes nodes..."
probe='
  drv=$(grep -m1 "^Version=" /usr/local/Ascend/driver/version.info 2>/dev/null | cut -d= -f2)
  [[ -n $drv ]] || drv=MISSING
  fw=$(grep -m1 "^Version=" /usr/local/Ascend/firmware/version.info 2>/dev/null | cut -d= -f2)
  [[ -n $fw ]] || fw=MISSING
  kern=$(uname -r)
  nic=$(ip -4 -o addr show | awk -v ip="$1" "{split(\$4,a,\"/\"); if(a[1]==ip){sub(/@.*/,\"\",\$2);print \$2}}" | head -1)
  [[ -n $nic ]] || nic="NOT_LOCAL"
  mdl=$([[ -s "$2/config.json" ]] && echo "OK" || echo "MISSING")
  dkr=$(command -v docker >/dev/null 2>&1 && echo "OK" || echo "MISSING")
  zst=$(command -v zstd >/dev/null 2>&1 && echo "OK" || echo "MISSING")
  mem=$(awk "/MemAvailable:/{printf \"%.0fG\", \$2/1024/1024}" /proc/meminfo 2>/dev/null || echo "?")
  printf "%-14s drv=%-10s fw=%-13s nic=%-10s model=%-7s docker=%-3s zstd=%-3s avail=%-6s kern=%s\n" \
    "$(hostname)" "$drv" "$fw" "$nic" "$mdl" "$dkr" "$zst" "$mem" "$kern"
'
for ((i=0; i<n_nodes; i++)); do
  printf "%-3s %-15s " "${roles[$i]}" "${ips[$i]}"
  if [[ $i == 0 ]]; then
    bash -c "$probe" _ "${ips[$i]}" "$MODEL_DIR"
  else
    ssh -o BatchMode=yes -o ConnectTimeout=8 "${hosts[$i]}" "bash -c $(printf '%q' "$probe") _ $(printf '%q' "${ips[$i]}") $(printf '%q' "$MODEL_DIR")"
  fi
done
echo ""
echo "Passwordless SSH ready on all $n_nodes nodes."
echo "NOTE: Confirm all nodes share the exact same drv/fw/kern, and nic != NOT_LOCAL before running bash setup_nodes.sh."
