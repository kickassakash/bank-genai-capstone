#!/usr/bin/env bash
# One-time setup for a fresh Ubuntu VM: Docker Engine + Compose plugin, git, python, jq.
# Idempotent: safe to re-run.
set -euo pipefail

echo "== System =="
. /etc/os-release && echo "$PRETTY_NAME"
echo "CPUs: $(nproc)   RAM: $(free -h | awk '/Mem:/{print $2}')   Disk free: $(df -h / | awk 'NR==2{print $4}')"

export DEBIAN_FRONTEND=noninteractive
sudo apt-get update -y
sudo apt-get install -y ca-certificates curl gnupg git jq python3 python3-venv python3-pip unzip

if ! command -v docker >/dev/null 2>&1; then
  echo "== Installing Docker Engine from Docker's official apt repository =="
  sudo install -m 0755 -d /etc/apt/keyrings
  sudo curl -fsSL "https://download.docker.com/linux/${ID}/gpg" -o /etc/apt/keyrings/docker.asc
  sudo chmod a+r /etc/apt/keyrings/docker.asc
  echo "deb [arch=$(dpkg --print-architecture) signed-by=/etc/apt/keyrings/docker.asc] https://download.docker.com/linux/${ID} ${VERSION_CODENAME} stable" \
    | sudo tee /etc/apt/sources.list.d/docker.list >/dev/null
  sudo apt-get update -y
  sudo apt-get install -y docker-ce docker-ce-cli containerd.io docker-buildx-plugin docker-compose-plugin
fi

sudo systemctl enable --now docker
sudo usermod -aG docker "$USER"

# Add 4 GB swap if the VM has < 16 GB RAM and no swap (≈15 containers in the stack)
MEM_KB=$(awk '/MemTotal/{print $2}' /proc/meminfo)
if [ "$MEM_KB" -lt 16000000 ] && [ "$(swapon --show | wc -l)" -eq 0 ]; then
  echo "== Adding 4G swap =="
  sudo fallocate -l 4G /swapfile && sudo chmod 600 /swapfile
  sudo mkswap /swapfile && sudo swapon /swapfile
  echo '/swapfile none swap sw 0 0' | sudo tee -a /etc/fstab >/dev/null
fi

mkdir -p "$HOME/bank-genai-capstone"

echo "== Versions =="
sudo docker --version
sudo docker compose version
git --version
python3 --version
echo "BOOTSTRAP OK"
