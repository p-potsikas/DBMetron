#!/usr/bin/env bash
# Run on each managed Ubuntu 24.04 host. This script does not format disks.
set -euo pipefail
DATA="${1:-/data}"
sudo apt-get update
sudo apt-get install -y docker.io openssh-server chrony iproute2 python3
sudo usermod -aG docker "$USER"
sudo systemctl enable --now docker ssh chrony
sudo swapoff -a
echo "vm.max_map_count=1048575" | sudo tee /etc/sysctl.d/99-cassandra.conf >/dev/null
sudo sysctl --system >/dev/null
sudo mkdir -p "$DATA"
findmnt -T "$DATA"
echo "Verify that $DATA is on the intended disk. Sign out and back in to activate Docker group membership."
echo "Swap is disabled until reboot. To disable it permanently, review the swap entry in /etc/fstab."
