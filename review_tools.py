"""Small dialogs for scan setup and read-only file review."""
from pathlib import Path
import tkinter as tk
from tkinter import ttk, filedialog, messagebox
import time
import queue
import threading
import os
import scan_state as state
import next_features as features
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
            if not features.paths(roots):
                roots = ["경로 정보 손상"]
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


def preview(path, detail=False):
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
                im.thumbnail((2048,2048) if detail else (370,280))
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
    win.geometry("940x620")
    images = []
    tools = ttk.Frame(win)
    tools.grid(row=1,column=0,columnspan=2,pady=8)
    zoom = tk.DoubleVar(value=1)
    def redraw(*args):
        from PIL import ImageTk
        for canvas, original in images:
            factor = min(410/original.width,350/original.height,1)*zoom.get()
            size = tuple(max(1,int(d*factor)) for d in original.size)
            canvas.photo = ImageTk.PhotoImage(original.resize(size),master=canvas)
            canvas.delete("all")
            canvas.create_image(0,0,anchor="nw",image=canvas.photo)
            canvas.configure(scrollregion=(0,0,*size))
    def scale(value):
        zoom.set(value)
        if images:
            redraw()
    for value in (.5,1,1.5,2,3,4):
        ttk.Button(tools,text=f"{value*100:g}%",command=lambda v=value: scale(v)).pack(side="left")
    ttk.Label(tools,text="  100% = 창 맞춤 · 드래그로 이동").pack(side="left")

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
                out.put(preview(path, detail=True))
            except Exception as exc:
                out.put((str(exc),None))
        def show(widget, out):
            try:
                text, image = out.get_nowait()
            except queue.Empty:
                widget.after(60,show,widget,out)
                return
            if image is not None:
                widget.pack_forget()
                canvas=tk.Canvas(widget.master,background="#eef2f7",width=400,height=340)
                canvas.pack(fill="both",expand=True)
                canvas.bind("<ButtonPress-1>",lambda e: e.widget.scan_mark(e.x,e.y))
                canvas.bind("<B1-Motion>",lambda e: e.widget.scan_dragto(e.x,e.y,gain=1))
                images.append((canvas,image))
                redraw()
            else:
                widget.insert("end",text)
            widget.configure(state="disabled")
        q = queue.Queue()
        threading.Thread(target=load,args=(entry.path,q),daemon=True).start()
        show(view,q)
    win.rowconfigure(0,weight=1)

def dashboard(app):
    win = tk.Toplevel(app.root)
    win.title("디스크 통계 · 현재 검사 결과")
    rows = features.totals(app.plan,app._picked)
    ttk.Label(win,text="드라이브별 중복 파일 현황",font=("",14,"bold")).pack(anchor="w",padx=18,pady=12)
    headers = ("드라이브","그룹","파일","중복 그룹 총량","정리 가능","선택 용량")
    tree = ttk.Treeview(win,columns=headers,show="headings",height=min(10,max(2,len(rows))))
    for i,h in enumerate(headers):
        tree.heading(h,text=h)
        tree.column(h,width=145 if i>2 else 90,anchor="center")
    tree.pack(fill="both",expand=True,padx=18)
    for drive, groups, count, size, reclaim, picked in rows:
        tree.insert("","end",values=(drive,groups,count,*map(core.human_size,(size,reclaim,picked))))
    total=sum(r[4] for r in rows)
    ttk.Label(win,text=f"전체 정리 가능 {core.human_size(total)}  ·  선택 {core.human_size(sum(r[5] for r in rows))}").pack(anchor="w",padx=18,pady=10)
    for drive,_,_,_,amount,_ in rows:
        row=ttk.Frame(win)
        row.pack(fill="x",padx=18,pady=3)
        ttk.Label(row,text=drive,width=12).pack(side="left")
        ttk.Progressbar(row,value=amount,maximum=max(1,total)).pack(side="left",fill="x",expand=True)
        ttk.Label(row,text=f"  {amount/max(1,total):.1%}").pack(side="right")
    ttk.Label(win,text="전체 결과 기준 · 같은 그룹이 여러 드라이브에 표시될 수 있습니다. 격리 이동은 공간을 확보하지 않습니다.").pack(padx=18,pady=12)


def quarantine_restore(app, log_dir=None):
    """격리한 파일을 골라 원래 자리로 되돌리는 창."""
    if app._busy:
        return None
    win, box, bar = choose(app.root, "격리 파일 복원 · 원래 자리에 같은 이름의 파일이 있으면 건너뜁니다")
    box.configure(selectmode="extended")
    entries = []

    def refresh():
        entries[:] = features.quarantined(log_dir)
        box.delete(0, "end")
        for e in entries:
            box.insert("end", f"{e.when[:16].replace('T', ' ')}   "
                       f"{core.human_size(e.size)}   {e.original}")
        if not entries:
            box.insert("end", "격리 폴더에 남아 있는 파일이 없습니다.")

    def run():
        picked = [entries[i] for i in box.curselection() if i < len(entries)]
        if not picked:
            return
        if not messagebox.askyesno(
                "격리 파일 복원",
                f"{len(picked):,}개 파일을 원래 자리로 되돌릴까요?\n"
                "원래 자리에 같은 이름의 파일이 있으면 덮어쓰지 않고 건너뜁니다.",
                parent=win):
            return
        try:
            done, failed = features.restore_quarantined(picked, log_dir)
        except OSError as exc:
            messagebox.showwarning("격리 파일 복원", f"복원 기록을 만들 수 없습니다.\n{exc}",
                                   parent=win)
            return
        app._log(f"격리 복원: 성공 {len(done):,}개, 실패 {len(failed):,}개")
        for entry, reason in failed[:20]:
            app._log(f"  [복원 실패] {entry.original} - {reason}")
        refresh()
        text = f"성공 {len(done):,}개 / 실패 {len(failed):,}개"
        if failed:
            text += "\n\n" + "\n".join(f"{e.original}\n  → {r}" for e, r in failed[:5])
        messagebox.showinfo("격리 파일 복원", text, parent=win)

    refresh()
    ttk.Button(bar, text="모두 선택",
               command=lambda: entries and box.selection_set(0, "end")).pack(side="left")
    ttk.Button(bar, text="선택 복원", command=run).pack(side="right")
    win.restore_run = run          # 테스트용
    return win
