# USB Mounter (Minimal, udev+systemd-based)

Overview
- Automatically mounts USB partitions to /mnt/001, /mnt/002, ...
- Uses udev to detect add/remove events, and runs a lightweight script via `systemd-run` (no resident daemon)
- Keeps a persistent mapping in `/var/lib/usb-mounter/mapping.json` so slots are stable across reboots
- Includes boot-time scanner (systemd oneshot) that re-mounts mapped devices

Files in this directory (examples):
- `usb-mounter.py` - main script to handle add/remove/scan/list/eject operations
- `udev.rules` - udev rules (drop under `/etc/udev/rules.d/`) to trigger `usb-mounter` on add/remove
- `usb-mounter.service` - systemd oneshot to run scan at boot

Install (example steps, run as root)

1) Copy files to correct locations

```bash
# copy script and unit
sudo cp usb-mounter.py /usr/local/bin/usb-mounter
sudo chmod +x /usr/local/bin/usb-mounter
sudo cp usb-mounter.service /etc/systemd/system/usb-mounter.service

# copy udev rule
sudo cp udev.rules /etc/udev/rules.d/99-usb-mounter.rules

# ensure data dir exists
sudo mkdir -p /var/lib/usb-mounter
sudo chown root:root /var/lib/usb-mounter
sudo chmod 755 /var/lib/usb-mounter
# create an optional empty mapping file
sudo sh -c 'echo "{}" > /var/lib/usb-mounter/mapping.json'
sudo chown root:root /var/lib/usb-mounter/mapping.json
sudo chmod 644 /var/lib/usb-mounter/mapping.json
```

2) Activate service and reload udev rules

```bash
# enable boot-time scan
sudo systemctl daemon-reload
sudo systemctl enable --now usb-mounter.service

# reload udev rules
sudo udevadm control --reload-rules
sudo udevadm trigger
```

3) Test with an inserted USB (partition)

- Plug in a USB stick with a partition (e.g., /dev/sdb1)
- Check whether `/mnt/001` is created and mounted
- Check logs: `journalctl -t usb-mounter` and `systemctl status usb-mounter.service` and `systemd-cgls` for transient tasks

Debugging & Commands

- View mapping: `sudo /usr/local/bin/usb-mounter list`
- Manually add (simulate add): `sudo /usr/local/bin/usb-mounter add /dev/sdb1 SERIAL UUID PARTUUID fstype`
- Manually remove (simulate remove): `sudo /usr/local/bin/usb-mounter remove /dev/sdb1 SERIAL UUID PARTUUID`
- Eject and forget slot: `sudo /usr/local/bin/usb-mounter eject 1`

Notes & Caveats

- This is a minimal solution aimed for headless/production servers; adjust `udev.rules` for additional device families (MMC, NVMe shims, etc.).
- The script uses `by-uuid`, `by-partuuid` or `by-id` to match devices at re-insert/boot; not all USB sticks have PARTUUID; then it will fallback to serial.
- `udev` and `systemd` must be set up on your target host (DGX or other Linux servers usually have these).
- The script attempts safe unmount (kill processes via fuser) and falls back to lazy unmount if needed.
- To change mount options or add encryption/unpack options, edit `mount_device` in the script.

Security

- The script runs with root privileges via `udev -> systemd-run` and writes to `/var/lib/usb-mounter`. This directory should stay owned by root.
- Be careful exposing external USB to system; you can add restrictive mount options.

Enhancements you may add

- Per-slot labels and per-device mount options
- A policy to eject and forget mapping on demand
- Systemd mount units to manage mount lifecycle
- Full handling for encrypted volumes (LUKS) - handle unlock step prior to mount

