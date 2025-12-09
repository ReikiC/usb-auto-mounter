#!/usr/bin/env python3
"""
usb-mounter: simple udev-aware USB auto-mounter with persistent slots

Designed to:
- Assign /mnt/001, /mnt/002, ... for USB partitions
- Persist mapping of device identity -> slot in /var/lib/usb-mounter/mapping.json
- Mount on add, unmount on remove (safe unmount), re-mount at boot (scan)
- Use systemd-run via udev rules for async execution

Author: Example implementation for headless servers
"""

import os
import sys
import json
import fcntl
import errno
import subprocess
import time
from pathlib import Path

# Configuration defaults
LIBDIR = '/var/lib/usb-mounter'
MAPPING_FILE = os.path.join(LIBDIR, 'mapping.json')
MOUNT_BASE = '/mnt'
SLOT_FORMAT = '{:03d}'
MAX_SLOTS = 999
LOCKFILE = os.path.join(LIBDIR, 'mapping.lock')

# Ensure base dir
os.makedirs(LIBDIR, exist_ok=True)

# Basic logger
def log(msg):
    print(msg)
    try:
        subprocess.run(['logger', '-t', 'usb-mounter', msg], check=False)
    except Exception:
        pass

# Simple file lock helper around mapping file
class MappingLock:
    def __enter__(self):
        self.fp = open(LOCKFILE, 'w')
        try:
            fcntl.flock(self.fp, fcntl.LOCK_EX)
        except Exception as e:
            pass
        return self
    def __exit__(self, exc_type, exc, tb):
        try:
            fcntl.flock(self.fp, fcntl.LOCK_UN)
            self.fp.close()
        except Exception:
            pass

# Load mapping
def load_mapping():
    try:
        with open(MAPPING_FILE, 'r') as f:
            return json.load(f)
    except Exception:
        return {'slots': {}}

# Save mapping
def save_mapping(mapping):
    tmp = MAPPING_FILE + '.tmp'
    with open(tmp, 'w') as f:
        json.dump(mapping, f, indent=2)
        f.flush()
        os.fsync(f.fileno())
    os.replace(tmp, MAPPING_FILE)

# Utilities to find a device path from a stored identity key
def devpath_from_identity(identity):
    # identity examples: by-uuid:xxxx, by-partuuid:xxxx, by-id:usb-*, by-dev:/dev/sdb1
    if identity.startswith('by-uuid:'):
        uuid = identity[len('by-uuid:'):]
        p = Path('/dev/disk/by-uuid') / uuid
    elif identity.startswith('by-partuuid:'):
        uuid = identity[len('by-partuuid:'):]
        p = Path('/dev/disk/by-partuuid') / uuid
    elif identity.startswith('by-id:'):
        idval = identity[len('by-id:'):]
        p = Path('/dev/disk/by-id') / idval
    elif identity.startswith('by-dev:'):
        return Path(identity[len('by-dev:'):]).resolve()
    else:
        return None

    if p.exists():
        try:
            return Path(p.resolve()).resolve()
        except Exception:
            return Path(p).resolve()
    return None

# Create mountpoint for slot
def mountpoint_for_slot(slot):
    return os.path.join(MOUNT_BASE, SLOT_FORMAT.format(int(slot)))

# Simplistic mount implementation
def mount_device(devnode, mntpoint, fstype=None):
    os.makedirs(mntpoint, exist_ok=True)
    # Safety options: nosuid,nodev,noexec could be used. Leave as defaults for now but set noatime for perf
    options = 'rw,noatime'
    cmd = ['mount']
    if fstype:
        cmd += ['-t', fstype]
    cmd += ['-o', options, str(devnode), mntpoint]
    try:
        subprocess.run(cmd, check=True)
        log(f'Mounted {devnode} -> {mntpoint}')
        return True
    except subprocess.CalledProcessError as e:
        log(f'Failed to mount {devnode} -> {mntpoint} : {e}')
        return False

# Unmount with safe retries
def unmount_safe(mntpoint, grace_seconds=15):
    # If not mounted, nothing to do
    if not Path(mntpoint).exists():
        return True
    try:
        # Check if mounted
        res = subprocess.run(['findmnt', '-n', '-o', 'TARGET', '--target', mntpoint], stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
        if res.returncode != 0:
            # Not a mountpoint
            return True
    except Exception:
        pass

    # Try to unmount normally
    try:
        subprocess.run(['umount', mntpoint], check=True)
        log(f'Unmounted {mntpoint}')
        return True
    except subprocess.CalledProcessError:
        log(f'{mntpoint} busy; trying to stop processes that hold it')
        # Ask fuser (if installed) to kill processes on mount
        subprocess.run(['fuser', '-km', mntpoint], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        start = time.time()
        while time.time() - start < grace_seconds:
            try:
                subprocess.run(['umount', mntpoint], check=True)
                log(f'Unmounted {mntpoint} after killing processes')
                return True
            except subprocess.CalledProcessError:
                time.sleep(1)
        # As a last resort, unmount lazy
        try:
            subprocess.run(['umount', '-l', mntpoint], check=True)
            log(f'Lazy unmounted {mntpoint}')
            return True
        except subprocess.CalledProcessError:
            log(f'Failed to unmount {mntpoint}')
            return False

# Allocate next free slot (three digits)
def allocate_slot(mapping):
    used = sorted(int(k) for k in mapping.get('slots', {}).keys())
    for i in range(1, MAX_SLOTS + 1):
        if i not in used:
            return SLOT_FORMAT.format(i)
    raise RuntimeError('No free slots')

# Build identity key from args
def build_id_key(devnode=None, id_serial=None, id_fs_uuid=None, id_partuuid=None):
    if id_partuuid:
        return 'by-partuuid:' + id_partuuid
    if id_fs_uuid:
        return 'by-uuid:' + id_fs_uuid
    if id_serial:
        # id_serial may have slashes or spaces; sanitize for by-id path
        v = str(id_serial).replace(' ', '_')
        return 'by-id:' + v
    if devnode:
        return 'by-dev:' + str(devnode)
    return None

# Add device: mount and assign slot

def handle_add(args):
    # args: devnode id_serial id_fs_uuid id_partuuid fstype
    devnode = args[0] if len(args) > 0 else None
    id_serial = args[1] if len(args) > 1 and args[1] != '' else None
    id_fs_uuid = args[2] if len(args) > 2 and args[2] != '' else None
    id_partuuid = args[3] if len(args) > 3 and args[3] != '' else None
    fstype = args[4] if len(args) > 4 and args[4] != '' else None

    key = build_id_key(devnode, id_serial, id_fs_uuid, id_partuuid)
    if not key:
        log('No identity for device; abort add')
        return 1

    with MappingLock():
        mapping = load_mapping()
        slots = mapping.setdefault('slots', {})
        # see if already a mapping
        for slot, entry in slots.items():
            if entry.get('identity') == key:
                # update devname in case it's new
                slots[slot]['dev'] = devnode
                slots[slot]['fstype'] = fstype
                save_mapping(mapping)
                mnt = mountpoint_for_slot(slot)
                devp = devpath_from_identity(key) or devnode
                if devp is None:
                    log(f'Could not resolve device path for identity {key}, skipping mount')
                    return 1
                if mount_device(devp, mnt, fstype):
                    return 0
                else:
                    return 1

        # allocate new slot
        slot = allocate_slot(mapping)
        mnt = mountpoint_for_slot(slot)
        # record mapping
        slots[slot] = {'identity': key, 'dev': devnode, 'fstype': fstype, 'mnt': mnt, 'label': None}
        save_mapping(mapping)

    # mount outside of lock
    devp = devpath_from_identity(key) or devnode
    if devp is None:
        log(f'Could not resolve device path for identity {key}, abort')
        return 1

    if mount_device(devp, mnt, fstype):
        return 0
    else:
        log('Mount failed; removing mapping to keep consistent')
        # Remove mapping on mount failure
        with MappingLock():
            mapping = load_mapping()
            mapping['slots'].pop(slot, None)
            save_mapping(mapping)
        return 1

# Remove device: unmount, keep mapping but clear dev

def handle_remove(args):
    devnode = args[0] if len(args) > 0 else None
    id_serial = args[1] if len(args) > 1 and args[1] != '' else None
    id_fs_uuid = args[2] if len(args) > 2 and args[2] != '' else None
    id_partuuid = args[3] if len(args) > 3 and args[3] != '' else None

    key = build_id_key(devnode, id_serial, id_fs_uuid, id_partuuid)
    if not key:
        log('No identity for device; abort remove')
        return 1

    with MappingLock():
        mapping = load_mapping()
        for slot, entry in list(mapping.get('slots', {}).items()):
            if entry.get('identity') == key:
                mnt = entry.get('mnt') or mountpoint_for_slot(slot)
                # attempt to unmount safely
                ok = unmount_safe(mnt)
                if ok:
                    # Clear dev path but keep identity mapping for re-attach
                    mapping['slots'][slot]['dev'] = None
                    save_mapping(mapping)
                    log(f'Unmounted and preserved mapping for slot {slot}')
                    return 0
                else:
                    log(f'Failed to unmount {mnt}')
                    return 1

    # identity not found; try find by dev node mapped
    with MappingLock():
        mapping = load_mapping()
        for slot, entry in list(mapping.get('slots', {}).items()):
            if entry.get('dev') == devnode:
                mnt = entry.get('mnt') or mountpoint_for_slot(slot)
                ok = unmount_safe(mnt)
                if ok:
                    mapping['slots'][slot]['dev'] = None
                    save_mapping(mapping)
                    log(f'Unmounted and cleared dev from mapping for slot {slot}')
                    return 0
                else:
                    return 1

    log('Device not in mapping; nothing to do')
    return 0

# Scan boot-time mapping re-mount

def handle_scan(args):
    with MappingLock():
        mapping = load_mapping()

    for slot, entry in mapping.get('slots', {}).items():
        if entry.get('dev'):
            # entry says dev exists; check mount
            mnt = entry.get('mnt') or mountpoint_for_slot(slot)
            res = subprocess.run(['findmnt', '-n', '-o', 'TARGET', '--target', mnt], stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
            if res.returncode == 0:
                log(f'{mnt} already mounted')
                continue
        # try to resolve device via identity
        identity = entry.get('identity')
        devp = devpath_from_identity(identity)
        if devp and devp.exists():
            # attempt mount
            fstype = entry.get('fstype')
            mnt = entry.get('mnt') or mountpoint_for_slot(slot)
            if mount_device(devp, mnt, fstype):
                # update mapping
                with MappingLock():
                    mapping = load_mapping()
                    mapping['slots'][slot]['dev'] = str(devp)
                    save_mapping(mapping)
            else:
                log(f'Cannot mount {devp} -> {mnt}')
        else:
            log(f'Device for slot {slot} not present')

    return 0

# Simple helper to list mapping

def handle_list(args):
    with MappingLock():
        mapping = load_mapping()
    print(json.dumps(mapping, indent=2))
    return 0

# Eject (forget mapping and unmount)

def handle_eject(args):
    # args: slot or identity
    if len(args) == 0:
        print('Usage: usb-mounter eject <SLOT>')
        return 1
    target = args[0]
    with MappingLock():
        mapping = load_mapping()
        if target.isdigit():
            slot = SLOT_FORMAT.format(int(target))
            entry = mapping.get('slots', {}).get(slot)
            if not entry:
                print('No such slot')
                return 1
            mnt = entry.get('mnt') or mountpoint_for_slot(slot)
            if unmount_safe(mnt):
                mapping['slots'].pop(slot, None)
                save_mapping(mapping)
                log(f'Ejected and removed mapping for slot {slot}')
                return 0
            else:
                return 1
        else:
            # search by identity
            for slot, entry in list(mapping.get('slots', {}).items()):
                if entry.get('identity') == target or entry.get('dev') == target:
                    mnt = entry.get('mnt') or mountpoint_for_slot(slot)
                    if unmount_safe(mnt):
                        mapping['slots'].pop(slot, None)
                        save_mapping(mapping)
                        log(f'Ejected and removed mapping for slot {slot}')
                        return 0
                    else:
                        return 1
    return 1

# CLI entry

def usage():
    print('Usage: usb-mounter add|remove|scan|list|eject <args>')


def main():
    if len(sys.argv) < 2:
        usage()
        return 1
    cmd = sys.argv[1]
    args = sys.argv[2:]
    if cmd == 'add':
        return handle_add(args)
    if cmd == 'remove':
        return handle_remove(args)
    if cmd == 'scan':
        return handle_scan(args)
    if cmd == 'list':
        return handle_list(args)
    if cmd == 'eject':
        return handle_eject(args)
    usage()
    return 1

if __name__ == '__main__':
    sys.exit(main())
