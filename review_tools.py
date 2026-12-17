"""Small dialogs for scan setup and read-only file review."""
from pathlib import Path
import tkinter as tk
from tkinter import ttk, filedialog, messagebox
import time
import queue
import threading
import os
import scan_state as state
import dup_core as core


def choose(root, title):
    win = tk.Toplevel(root)
    win.title(title)
    win.transient(root)
    win.grab_set()
    box = tk.Listbox(win, width=90, height=10, exportselection=False)
    box.pack(fill="both", expand=True, padx=12, pady=12)
    scroll = ttk.Scrollbar(win, orient="horizontal", command=box.xview)
    scroll.pack(fill="x", padx=12)
    box.configure(xscrollcommand=scroll.set)
    bar = ttk.Frame(win)
    bar.pack(fill="x", padx=12, pady=10)
    return win, box, bar


def exclusions(app):
    win, box, bar = choose(app.root, "제외 폴더 · 하위 폴더와 빈 폴더 정리에도 적용")
    for path in app.exclusions:
        box.insert("end", path)
    def add():
        p = filedialog.askdirectory(parent=win, mustexist=True)
        if p and os.path.normpath(p) not in box.get(0,"end"):
            box.insert("end", os.path.normpath(p))
    def apply():
        app.set_exclusions(list(box.get(0,"end")))
        win.destroy()
    ttk.Button(bar,text="폴더 추가",command=add).pack(side="left")
    ttk.Button(bar,text="선택 제거",command=lambda: box.curselection() and box.delete(box.curselection()[0])).pack(side="left")
    ttk.Button(bar,text="적용",command=apply).pack(side="right")


def history(app):
    win, box, bar = choose(app.root, "미완료 검사 · 다른 창에서 진행 중인 작업도 표시됩니다")
    jobs = []
    def refresh():
        jobs[:] = state.sessions()
        box.delete(0, "end")
        for stamp, job in jobs:
            date = time.strftime("%Y-%m-%d %H:%M", time.localtime(stamp))
            roots = job.get("roots", [])
            box.insert("end", f"{date}   {'통합' if job.get('combined') else '일반'}   "
                       f"{'원본 보호' if job.get('protect') else ''}   " + " | ".join(map(str, roots or [])))
        if jobs:
            box.selection_set(0)
        else:
            box.insert("end","이어갈 검사가 없습니다.")
    def action(remove):
        if not jobs or not box.curselection():
            return
        job = jobs[box.curselection()[0]][1]
        if remove:
            if messagebox.askyesno("목록에서 제거","이 검사 설정만 지울까요? 파일과 해시 캐시는 유지됩니다.",parent=win):
                state.finish(job.get("id"))
                refresh()
        else:
            win.destroy()
            app._resume(job)
    refresh()
    ttk.Button(bar,text="선택 기록 지우기",command=lambda: action(True)).pack(side="left")
    ttk.Button(bar,text="선택 검사 이어하기",command=lambda: action(False)).pack(side="right")


def preview(path):
    path = Path(path)
    st = path.lstat()
    if core._is_cloud_only(st) or core._is_link_stat(st):
        return "온라인 전용 파일 또는 링크는 미리보기를 생략합니다.", None
    if path.suffix.lower() in (".jpg",".jpeg",".png",".bmp",".gif",".webp",".tiff",".tif"):
        try:
            from PIL import Image, ImageOps
            with Image.open(path) as im:
                if im.width * im.height > 40000000:
                    return "4천만 화소 초과 · 미리보기 생략", None
                im.thumbnail((370,280))
                return "", ImageOps.exif_transpose(im).convert("RGB")
        except ImportError:
            return "이미지 미리보기는 Pillow가 필요합니다.", None
    with path.open("rb") as f:
        data = f.read(4096)
    if b'\0' not in data:
        for codec in ('utf-8-sig','cp949'):
            try:
                return data.decode(codec)[:2000], None
            except UnicodeDecodeError:
                pass
    return "바이너리 · 앞 128바이트\n" + data[:128].hex(" "), None


def compare(app):
    item = app._context_item
    if not item or app._busy:
        return
    items = app._all_groups[item.cluster_id]
    other = next((it for it in items if it.keep and it is not item),
                 next((it for it in items if it is not item), None))
    if other is None:
        return
    win = tk.Toplevel(app.root)
    win.title("사본 비교 · 검사 당시 정보와 현재 미리보기")
    win.geometry("880x550")
    for col, entry in enumerate((item,other)):
        win.columnconfigure(col,weight=1,uniform="pane")
        pane = ttk.Frame(win,padding=12)
        pane.grid(row=0,column=col,sticky="nsew")
        ttk.Label(pane,text=("유지" if entry.keep else "삭제 후보") + "   " + str(entry.size) + " B   " +
                  time.strftime("%Y-%m-%d %H:%M:%S",time.localtime(entry.mtime))).pack(anchor="w")
        ttk.Label(pane,text=entry.path + "\nSHA-256  " + (entry.digest or "없음"),wraplength=395).pack(anchor="w",pady=8)
        view = tk.Text(pane,width=44,height=18,wrap="char")
        view.pack(fill="both",expand=True)
        def load(path, out):
            try:
                out.put(preview(path))
            except Exception as exc:
                out.put((str(exc),None))
        def show(widget, out):
            try:
                text, image = out.get_nowait()
            except queue.Empty:
                widget.after(60,show,widget,out)
                return
            if image is not None:
                from PIL import ImageTk
                widget.photo = ImageTk.PhotoImage(image,master=widget)
                widget.image_create("end",image=widget.photo)
            else:
                widget.insert("end",text)
            widget.configure(state="disabled")
        q = queue.Queue()
        threading.Thread(target=load,args=(entry.path,q),daemon=True).start()
        show(view,q)
    win.rowconfigure(0,weight=1)
