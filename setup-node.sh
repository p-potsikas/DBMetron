#!/usr/bin/env bash
# DBMetron • Σε κάθε κόμβο, Ubuntu 24.04. Δεν διαμορφώνει δίσκους.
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
echo "Έλεγξε παραπάνω ότι το $DATA είναι στο M.2. Αποσυνδέσου και ξανασυνδέσου για να ισχύσει το docker group."
echo "Το swap έκλεισε μέχρι την επόμενη επανεκκίνηση. Για μόνιμα, βγάλε τη γραμμή swap από το /etc/fstab."
