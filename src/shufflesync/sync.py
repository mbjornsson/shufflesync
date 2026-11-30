"""Sync audio files onto an iPod.

mirror_sync: wipe, copy, write the database (shuffle always; nano with --wipe).
add_sync: nano-only; add or refresh one playlist, keeping the rest of the library.
"""
import datetime
import shutil
from pathlib import Path
from typing import List

from . import itunessd, itunesdb, itunesdb_reader, manifest, metadata
from .device import DeviceFamily, IpodDevice

FILES_PER_FOLDER = 100
CAPACITY_MARGIN = 1 * 1024 * 1024  # leave 1 MiB headroom


def _filetype(path: Path) -> str:
    ext = path.suffix.lower()
    if ext == ".mp3":
        return "mp3"
    if ext in (".m4a", ".aac"):
        return "aac"
    if ext == ".wav":
        return "wav"
    return "mp3"


def _device_path(folder: str, name: str, colon: bool) -> str:
    parts = ["iPod_Control", "Music", folder, name]
    return (":" + ":".join(parts)) if colon else ("/" + "/".join(parts))


def _existing_device_name(db_path: Path) -> str:
    """The device name = the master playlist's name in the current iTunesDB.
    Returned so a sync preserves it instead of overwriting the iPod's name.
    Falls back to "iPod" when there's no readable existing database."""
    if not db_path.exists():
        return "iPod"
    try:
        parsed = itunesdb_reader.parse(db_path.read_bytes())
    except Exception:
        return "iPod"
    master = next((p for p in parsed.playlists if p.is_master), None)
    return master.name if master and master.name else "iPod"


def existing_content(device: IpodDevice) -> "tuple[int, int]":
    """(track_count, non-master playlist_count) currently on the device; (0, 0)
    if there is no readable database. Used to warn before a --wipe."""
    if not device.db_path.exists():
        return (0, 0)
    try:
        parsed = itunesdb_reader.parse(device.db_path.read_bytes())
    except Exception:
        return (0, 0)
    playlists = [p for p in parsed.playlists if not p.is_master]
    return (len(parsed.tracks), len(playlists))


def mirror_sync(
    device: IpodDevice, source_files: List[Path], playlist_name: str = "shufflesync"
) -> int:
    """Replace the device's music with `source_files` (in order). Returns count."""
    music = device.music_dir
    if music.exists():
        shutil.rmtree(music)
    music.mkdir(parents=True)

    free = shutil.disk_usage(device.root).free - CAPACITY_MARGIN
    used = 0
    copied = []  # (folder, name, src) in order
    skipped = 0
    index = 0

    for src in source_files:
        size = src.stat().st_size
        if used + size > free:
            skipped = len(source_files) - index
            break
        folder = f"F{index // FILES_PER_FOLDER:02d}"
        name = f"T{index + 1:04d}{src.suffix.lower()}"
        (music / folder).mkdir(exist_ok=True)
        shutil.copy2(src, music / folder / name)
        copied.append((folder, name, src))
        used += size
        index += 1

    device.db_path.parent.mkdir(parents=True, exist_ok=True)
    if device.family == DeviceFamily.SHUFFLE_2G:
        tracks = [
            (_device_path(f, n, colon=False), _filetype(s)) for f, n, s in copied
        ]
        device.db_path.write_bytes(itunessd.build_itunessd(tracks))
    else:
        entries = []
        for i, (f, n, s) in enumerate(copied, start=1):
            m = metadata.read_metadata(s)
            entries.append(itunesdb.TrackEntry(
                track_id=i, title=m.title, artist=m.artist, album=m.album,
                genre=m.genre, location=_device_path(f, n, colon=True),
                size=m.size, duration_ms=m.duration_ms, bitrate=m.bitrate,
                sample_rate=m.sample_rate, track_number=m.track_number, year=m.year,
            ))
        device_name = _existing_device_name(device.db_path)
        device.db_path.write_bytes(
            itunesdb.build_itunesdb(entries, playlist_name, device_name=device_name))

    if skipped:
        print(f"Skipped {skipped} track(s): not enough space on device.")
    return len(copied)


def _existing_names(music: Path) -> set:
    f90 = music / "F90"
    return {p.name for p in f90.iterdir() if p.is_file()} if f90.exists() else set()


def _free_name(taken: set, index: int, suffix: str) -> str:
    name = f"S{index:04d}{suffix}"
    while name in taken:
        index += 1
        name = f"S{index:04d}{suffix}"
    taken.add(name)
    return name


def add_sync(device: IpodDevice, source_files: List[Path],
             playlist_name: str = "shufflesync") -> int:
    """Add source_files as a named playlist WITHOUT erasing existing music.
    Idempotent per playlist: a previous run of the same name is pruned first."""
    if device.family != DeviceFamily.NANO_1G_3G:
        raise ValueError("--add is only supported for the iPod nano")
    itunes = device.db_path.parent
    music = device.music_dir

    # 1. Back up before any mutation.
    stamp = datetime.datetime.now().strftime("%Y%m%d-%H%M%S")
    backup = itunes / "shufflesync-backup" / stamp
    backup.mkdir(parents=True, exist_ok=True)
    shutil.copy2(device.db_path, backup / "iTunesDB")
    man_path = itunes / manifest.FILENAME
    if man_path.exists():
        shutil.copy2(man_path, backup / manifest.FILENAME)

    # 2. Parse (fail closed before any copy/delete).
    parsed = itunesdb_reader.parse(device.db_path.read_bytes())

    # 3. Load + reconcile manifest.
    man = manifest.load(itunes)
    man.reconcile(parsed, music)

    # 4. Prune previous run of this playlist. Use .get() so a malformed/old
    #    manifest entry can't raise after the backup (fail-safe).
    prev = man.playlists.pop(playlist_name, {})
    prune_ids = set(prev.get("track_ids", []))
    for rel in prev.get("files", []):
        f = music / rel
        if f.exists():
            f.unlink()
    kept_tracks = [t for t in parsed.tracks if t.track_id not in prune_ids]

    # 5. Copy new files (collision-safe) into F90, honoring free space (only
    #    this run's files count; existing content already fits).
    music.mkdir(parents=True, exist_ok=True)
    taken = _existing_names(music)
    folder = music / "F90"
    folder.mkdir(exist_ok=True)
    next_id = max([t.track_id for t in kept_tracks] + [0]) + 1
    free = shutil.disk_usage(device.root).free - CAPACITY_MARGIN
    used = 0
    skipped = 0
    new_records, new_ids, new_files = [], [], []
    next_tid = next_id
    for src in source_files:
        size = src.stat().st_size
        if used + size > free:
            skipped = len(source_files) - len(new_ids)
            break
        m = metadata.read_metadata(src)  # read before copy so a bad file leaves no orphan
        name = _free_name(taken, len(new_ids) + 1, src.suffix.lower())
        shutil.copy2(src, folder / name)
        tid = next_tid
        next_tid += 1
        loc = f":iPod_Control:Music:F90:{name}"
        new_records.append(itunesdb.track_mhit(itunesdb.TrackEntry(
            track_id=tid, title=m.title, artist=m.artist, album=m.album,
            genre=m.genre, location=loc, size=m.size, duration_ms=m.duration_ms,
            bitrate=m.bitrate, sample_rate=m.sample_rate,
            track_number=m.track_number, year=m.year)))
        new_ids.append(tid)
        new_files.append(f"F90/{name}")
        used += size

    # 6. Reassemble: type 1 (kept verbatim + new) + type 2 (rebuilt master +
    #    user/other-managed non-master verbatim + new managed playlist).
    all_track_records = [t.raw for t in kept_tracks] + new_records
    all_ids = [t.track_id for t in kept_tracks] + new_ids
    kept_playlists = [p.raw for p in parsed.playlists
                      if not p.is_master and p.name != playlist_name]
    existing_master = next((p for p in parsed.playlists if p.is_master), None)
    device_name = existing_master.name if (existing_master and existing_master.name) else "iPod"
    playlist_records = (
        [itunesdb.master_playlist(all_ids, device_name)]
        + kept_playlists
        + [itunesdb.named_playlist(playlist_name, new_ids)]
    )
    blob = itunesdb._mhbd(
        2,
        itunesdb.track_dataset_from_records(all_track_records)
        + itunesdb.playlist_dataset_from_records(playlist_records),
    )
    device.db_path.write_bytes(blob)

    # 7. Update + save manifest.
    man.playlists[playlist_name] = {"track_ids": new_ids, "files": new_files}
    man.save(itunes)

    if skipped:
        print(f"Skipped {skipped} track(s): not enough space on device.")
    return len(new_ids)
