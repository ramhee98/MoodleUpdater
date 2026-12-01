"""Pre-flight check that the backups, the dump and the staged clone fit on disk."""
import logging
import os
import shutil

# Extra room required on top of the estimate: sizes change while copying, a new
# Moodle version is usually a bit larger, and a full disk takes the site down.
DEFAULT_MARGIN = 0.10

GB = 1024 ** 3


def _existing_ancestor(path):
    """path, or its nearest parent that exists (target folders may not exist yet)."""
    path = os.path.abspath(path)
    while not os.path.exists(path):
        parent = os.path.dirname(path)
        if parent == path:
            break
        path = parent
    return path


def check_disk_space(needs, margin=DEFAULT_MARGIN, disk_usage=None):
    """needs: list of (label, location, bytes). Needs on the same filesystem are
    added up, since the backup, the dump and the clone are written at the same time.
    Logs the result per filesystem and returns True if everything fits."""
    by_device = {}
    for label, location, size in needs:
        if not size:
            continue
        anchor = _existing_ancestor(location)
        device = os.stat(anchor).st_dev
        entry = by_device.setdefault(device, {"anchor": anchor, "size": 0, "labels": []})
        entry["size"] += size
        entry["labels"].append(f"{label} ~{size / GB:.2f} GB")

    ok = True
    for entry in by_device.values():
        required = int(entry["size"] * (1 + margin))
        free = (disk_usage or shutil.disk_usage)(entry["anchor"]).free
        details = ", ".join(entry["labels"])
        if free < required:
            ok = False
            logging.error(f"Not enough free disk space on the filesystem of {entry['anchor']}: "
                          f"{free / GB:.2f} GB free, about {required / GB:.2f} GB needed ({details}, "
                          f"plus {margin:.0%} margin).")
        else:
            logging.info(f"Disk space OK on the filesystem of {entry['anchor']}: {free / GB:.2f} GB free, "
                         f"about {required / GB:.2f} GB needed ({details}).")
    return ok
