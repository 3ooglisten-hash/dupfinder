"""Scan preferences, recovery, quarantine and disk totals."""
import json
import os
from pathlib import Path
import tempfile
import uuid
import stat
import scan_state as state

VAULT = ".dupfinder-quarantine"


def paths(values):
    return isinstance(values, list) and all(
        isinstance(v, str) and os.path.isabs(v) and "\0" not in v for v in values)


def recover(raw):
    if not isinstance(raw, dict) or not paths(raw.get("roots")) or not raw["roots"]:
        raise ValueError("검사 경로가 손상되었습니다.")
    job = dict(raw)
    if job.get("identities") != state.root_ids(job["roots"]):
        raise ValueError("장치나 폴더가 바뀌었거나 식별 정보가 없습니다.")
    if not paths(job.get("excluded_dirs", [])) or not isinstance(job.get("excluded", ""), str):
        raise ValueError("제외 설정을 확인할 수 없습니다.")
    for name, default in (("protect", True), ("combined", False), ("precise", True)):
        if not isinstance(job.get(name), bool):
            job[name] = default
    job.setdefault("excluded", "")
    job.setdefault("excluded_dirs", [])
    if not isinstance(job.get("id"), str) or not job["id"].isascii() or not job["id"].isalnum():
        job["id"] = uuid.uuid4().hex
    return job


def save(app):
    data = dict(roots=[app.selected_dir.get()]+list(app.compare_dirs),
                combined=app._combined.get(), protect=app._protect.get(),
                precise=app.precise.get(), excluded=app.excluded_exts_var.get(),
                excluded_dirs=list(app.exclusions))
    if not data["roots"][0]:
        data["roots"] = []
    state.BASE.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile("w", encoding="utf8", dir=state.BASE, delete=False) as f:
        json.dump(data,f)
    os.replace(f.name, state.BASE/"preferences.json")


def restore(app):
    data = state.pending_file(state.BASE/"preferences.json")
    if not data or not paths(data.get("roots")) or not paths(data.get("excluded_dirs")):
        return
    if not isinstance(data.get("excluded"), str):
        return
    for key, var in (("combined", app._combined),("precise", app.precise),("protect", app._protect)):
        if isinstance(data.get(key),bool):
            var.set(data[key])
    app.excluded_exts_var.set(data["excluded"])
    app.set_exclusions(data["excluded_dirs"])
    if data["roots"]:
        app.selected_dir.set(data["roots"][0])
        app.compare_dirs = data["roots"][1:]
        app._render_compare_list()
        app._update_folder_display()


def quarantine(item, journal, keeper, protection):
    """Use an exclusive directory and same-volume rename. Never copy/delete."""
    source = Path(item.path)
    folder = source.parent / VAULT
    try:
        if not journal:
            return "격리 기록이 필요합니다"
        if protection and protection.contains(str(source)):
            return "원본 보호"
        folder.mkdir(exist_ok=True)
        info = folder.lstat()
        if (not stat.S_ISDIR(info.st_mode) or getattr(info,"st_file_attributes",0) & 1024
                or info.st_dev != source.lstat().st_dev):
            return "격리 폴더가 링크이거나 다른 장치입니다"
        slot = folder / uuid.uuid4().hex
        slot.mkdir()
        target = slot / source.name
        journal.record(item, "격리 예정", "quarantine", keeper, str(target))
        if journal.write_error:
            return "격리 경로 기록 실패"
        if target.exists() or target.is_symlink():
            return "이미 있는 경로"
        source.rename(target)
        return ""
    except OSError as exc:
        return str(exc)


def totals(plan, picked):
    rows = {}
    for it in plan:
        drive = os.path.splitdrive(it.path)[0].upper() or "로컬"
        row = rows.setdefault(drive,[set(),0,0,0,0])
        row[0].add(it.cluster_id)
        row[1] += 1
        row[2] += it.size
        if not it.keep:
            row[3] += it.size
            if it.cluster_id in picked:
                row[4] += it.size
    return [(key,len(v[0]),*v[1:]) for key,v in sorted(rows.items())]
